"""
Test Suite for Webhook Ingestion Endpoints.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.agents.github_agent import GitHubAgent
from app.connectors.base import RawItem
from app.connectors.github import github_connector
from app.core.config import settings
from app.core.database import get_db
from app.core.gemini_client import gemini_client
from app.models.db_models import (
    GitHubWebhookDelivery,
    GitHubWebhookPayload,
    PendingChange,
    Project,
)
from app.services.knowledge_graph import knowledge_graph_service
from app.services.webhook_replay import (
    mark_webhook_failed,
    mark_webhook_ignored,
    mark_webhook_processed,
    renew_webhook_lease,
)
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.requests import Request


class _ScalarSequence:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def all(self) -> list[Any]:
        return list(self._items)


class _ScalarResult:
    def __init__(self, items: Any) -> None:
        if isinstance(items, list):
            self._items = items
        elif items is None:
            self._items = []
        else:
            self._items = [items]

    def scalars(self) -> _ScalarSequence:
        return _ScalarSequence(self._items)

    def scalar_one_or_none(self) -> Any:
        return self._items[0] if self._items else None


class _IsolatedWebhookSession:
    """In-memory AsyncSession for webhook and GitHubAgent tests without Supabase."""

    def __init__(self) -> None:
        self.pending: dict[UUID, PendingChange] = {}
        self.projects: dict[UUID, Project] = {}
        self.webhook_payloads: dict[str, GitHubWebhookPayload] = {}
        self.webhook_deliveries: dict[UUID, GitHubWebhookDelivery] = {}
        self.commit_calls = 0
        self.rollback_calls = 0

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None and hasattr(obj, "id"):
            obj.id = uuid4()
        if isinstance(obj, PendingChange):
            self.pending[obj.id] = obj
        elif isinstance(obj, Project):
            self.projects[obj.id] = obj
        elif isinstance(obj, GitHubWebhookPayload):
            self.webhook_payloads[obj.payload_sha256] = obj
        elif isinstance(obj, GitHubWebhookDelivery):
            self.webhook_deliveries[obj.delivery_id] = obj

    async def get(self, model_cls: Any, ident: Any) -> Any:
        table = getattr(model_cls, "__tablename__", "")
        if table == "pending_changes":
            return self.pending.get(ident)
        if table == "projects":
            return self.projects.get(ident)
        if table == "github_webhook_payloads":
            return self.webhook_payloads.get(ident)
        if table == "github_webhook_deliveries":
            return self.webhook_deliveries.get(ident)
        return None

    async def delete(self, obj: Any) -> None:
        if isinstance(obj, PendingChange):
            self.pending.pop(obj.id, None)
        elif isinstance(obj, Project):
            self.projects.pop(obj.id, None)
        elif isinstance(obj, GitHubWebhookPayload):
            self.webhook_payloads.pop(obj.payload_sha256, None)
        elif isinstance(obj, GitHubWebhookDelivery):
            self.webhook_deliveries.pop(obj.delivery_id, None)

    async def execute(self, stmt: Any) -> _ScalarResult:
        descs = getattr(stmt, "column_descriptions", [])
        entity = descs[0].get("entity") if descs else None
        table = getattr(entity, "__tablename__", "")
        if table == "pending_changes":
            for criterion in getattr(stmt, "_where_criteria", ()):
                left = getattr(criterion, "left", None)
                right = getattr(criterion, "right", None)
                if getattr(left, "name", None) == "id" and hasattr(right, "value"):
                    return _ScalarResult(self.pending.get(right.value))
            filter_open_only = any(
                "decision IS NULL" in str(c) for c in getattr(stmt, "_where_criteria", ())
            )
            items = [
                p
                for p in self.pending.values()
                if p.entity_type == "project" and (not filter_open_only or p.decision is None)
            ]
            return _ScalarResult(items)
        if table == "projects":
            slug_filter: str | None = None
            for criterion in getattr(stmt, "_where_criteria", ()):
                left = getattr(criterion, "left", None)
                right = getattr(criterion, "right", None)
                if getattr(left, "name", None) == "slug" and hasattr(right, "value"):
                    slug_filter = right.value
                    break
            matched_projects = [
                proj
                for proj in self.projects.values()
                if slug_filter is None or proj.slug == slug_filter
            ]
            return _ScalarResult(matched_projects)
        return _ScalarResult(None)

    async def flush(self) -> None:
        now = datetime.now(UTC)
        for pending in self.pending.values():
            if getattr(pending, "created_at", None) is None:
                pending.created_at = now

    async def commit(self) -> None:
        self.commit_calls += 1

    async def rollback(self) -> None:
        self.rollback_calls += 1

    async def refresh(self, obj: Any) -> None:
        if getattr(obj, "created_at", None) is None and hasattr(obj, "created_at"):
            obj.created_at = datetime.now(UTC)


def _sign_payload(secret: str, raw_body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


@pytest.fixture
def isolated_webhook_env(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, Any]]:
    """Overrides get_db, mocks Gemini API, and provides an ephemeral HMAC secret."""
    session = _IsolatedWebhookSession()
    ephemeral_secret = secrets.token_hex(16)
    original_env = settings.ENVIRONMENT
    original_secret = settings.GITHUB_WEBHOOK_SECRET

    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        return {
            "title": "Autonomous Scheduler",
            "short_description": "Cron-driven serverless scheduler.",
            "long_description": "Automated scheduler repository analyzed in isolated test mode.",
            "tech_stack": ["Python"],
            "ai_rationale": "Mocked Gemini response for offline webhook testing.",
        }

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": f"Authoritative description for {repo}",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": ["cron", "scheduler"],
                "languages": ["Python"],
                "readme": f"# {repo}\nAuthoritative README from GitHub API.",
                "recent_commits": ["Add retry backoff logic"],
                "latest_commit_sha": "abc123def4567890abc123def4567890abc123de",
                "default_branch": "main",
                "pushed_at": "2026-12-08T10:00:00Z",
            },
        )

    async def override_get_db():
        yield session

    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)
    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)
    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    settings.ENVIRONMENT = "development"
    settings.GITHUB_WEBHOOK_SECRET = ephemeral_secret
    try:
        yield {"session": session, "secret": ephemeral_secret}
    finally:
        settings.ENVIRONMENT = original_env
        settings.GITHUB_WEBHOOK_SECRET = original_secret
        target_app.dependency_overrides.pop(get_db, None)


def test_github_webhook_push_event(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """Asserts that valid signed default-branch push events fetch authoritative data and queue a proposal."""
    payload = {
        "ref": "refs/heads/main",
        "after": "abc123def4567890abc123def4567890abc123de",
        "repository": {
            "name": "autonomous-scheduler",
            "full_name": "disha/autonomous-scheduler",
            "description": "Cron-driven serverless scheduler",
            "html_url": "https://github.com/disha/autonomous-scheduler",
            "default_branch": "main",
            "language": "Python",
            "topics": ["cron", "scheduler"],
        },
        "commits": [
            {"id": "abc123def4567890abc123def4567890abc123de", "message": "Add retry backoff logic"}
        ]
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    response = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "queued_for_approval"
    assert data["proposal_agent"] == "github_agent"
    assert data["entity_type"] == "project"
    assert "proposal_id" in data
    saved = next(iter(isolated_webhook_env["session"].pending.values()))
    assert saved.proposal_key == "github:disha/autonomous-scheduler"
    assert saved.source_version == "sha:abc123def4567890abc123def4567890abc123de"


def test_github_webhook_non_default_branch_ignored(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Feature-branch pushes must be ignored without fetching repository content or queueing proposals."""
    fetch_called = False

    async def fail_if_called(owner: str, repo: str) -> RawItem:
        nonlocal fetch_called
        fetch_called = True
        raise AssertionError("fetch_repository should not be called for feature branch")

    monkeypatch.setattr(github_connector, "fetch_repository", fail_if_called)
    payload = {
        "ref": "refs/heads/feature/experimental-ui",
        "after": "111222333444555666777888999000aaabbbcccd",
        "repository": {
            "name": "autonomous-scheduler",
            "full_name": "disha/autonomous-scheduler",
            "html_url": "https://github.com/disha/autonomous-scheduler",
            "default_branch": "main",
        },
        "commits": [{"id": "111222333444555666777888999000aaabbbcccd", "message": "WIP"}],
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    response = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    assert fetch_called is False
    assert len(isolated_webhook_env["session"].pending) == 0


def test_github_webhook_missing_commit_sha_safely_ignored(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Incomplete webhook payloads lacking a commit SHA (both in webhook and authoritative fetch) are skipped."""
    async def fetch_without_sha(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id="id-nosha",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "readme": "# No SHA",
                "recent_commits": [],
                "latest_commit_sha": None,
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", fetch_without_sha)
    payload = {
        "ref": "refs/heads/main",
        "repository": {
            "name": "incomplete-repo",
            "full_name": "disha/incomplete-repo",
            "html_url": "https://github.com/disha/incomplete-repo",
            "default_branch": "main",
        },
        "commits": [],
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    response = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    assert "Missing commit SHA" in response.json()["reason"]
    assert len(isolated_webhook_env["session"].pending) == 0


def test_github_webhook_ignored_empty_repo(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """Asserts that signed events without repository information are cleanly ignored without error."""
    payload = {"action": "ping"}
    raw_body = json.dumps(payload).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    response = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ignored"


@pytest.mark.asyncio
async def test_github_agent_persists_to_pending_changes_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Asserts that GitHubAgent.process_repository creates a record in pending_changes
    and strictly does NOT write directly to live portfolio tables (e.g. projects).
    """
    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        return {
            "title": "Test Agent Persistence Repo",
            "short_description": "Test repository for persistence verification",
            "long_description": "Mocked analysis for offline persistence test.",
            "tech_stack": ["Python"],
            "ai_rationale": "Mocked Gemini analysis verifying pending_changes-only persistence.",
        }

    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)

    db = _IsolatedWebhookSession()
    test_slug = "test-agent-persistence-repo"
    repo_payload = {
        "name": test_slug,
        "full_name": f"disha/{test_slug}",
        "description": "Test repository for persistence verification",
        "html_url": f"https://github.com/disha/{test_slug}",
        "language": "Python",
        "topics": ["ai", "testing"],
        "readme": "A test README for persistence verification.",
        "recent_commits": ["Initial commit", "Feature added"],
    }

    result = await GitHubAgent.process_repository(repo_payload, db=db)
    assert result is not None
    assert result.get("agent") == "github_agent"
    assert result.get("entity_type") == "project"
    assert result.get("id") is not None
    change_id = UUID(str(result["id"]))

    # Verify PendingChange is persisted
    pending_record = await db.get(PendingChange, change_id)
    assert pending_record is not None
    assert pending_record.agent == "github_agent"
    assert pending_record.decision is None
    assert pending_record.diff.get("slug") == test_slug

    # Verify Project table was NOT written to directly by the agent
    proj_res = await db.execute(select(Project).where(Project.slug == test_slug))
    project_record = proj_res.scalar_one_or_none()
    assert project_record is None, "AI Agent must NEVER write directly to live tables"

    # Cleanup test pending_change
    await db.delete(pending_record)
    await db.commit()


def test_webhook_hmac_signature_verification_endpoint(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """Asserts that invalid signature header yields 401 and valid yields 200 when active."""
    payload = {
        "ref": "refs/heads/main",
        "after": "abc123def4567890abc123def4567890abc123de",
        "repository": {
            "name": "sig-test-repo",
            "full_name": "disha/sig-test-repo",
            "default_branch": "main",
        },
        "commits": []
    }
    raw_body = json.dumps(payload).encode("utf-8")

    # 1. Invalid signature -> 401
    res_bad = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": "sha256=badbadbadbad",
        }
    )
    assert res_bad.status_code == 401
    assert isolated_webhook_env["session"].webhook_payloads == {}
    assert isolated_webhook_env["session"].webhook_deliveries == {}

    # 2. Valid signature -> 200
    valid_sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    res_good = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": valid_sig,
        }
    )
    assert res_good.status_code == 200
    assert res_good.json()["status"] == "queued_for_approval"


def test_webhook_missing_secret_fails_closed_in_production(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 4: Production webhooks reject requests when GITHUB_WEBHOOK_SECRET is missing or placeholder."""
    payload = {
        "ref": "refs/heads/main",
        "after": "abc123def4567890abc123def4567890abc123de",
        "repository": {
            "name": "unauth-repo",
            "full_name": "disha/unauth-repo",
            "default_branch": "main",
        },
        "commits": [],
    }
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    for bad_secret in ("", "NOT_CONFIGURED"):
        monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", bad_secret)
        res = client.post(
            "/api/v1/webhooks/github",
            json=payload,
            headers={"X-GitHub-Event": "push"},
        )
        assert res.status_code == 403
    assert isolated_webhook_env["session"].pending == {}


def test_webhook_hmac_enforced_even_in_test_environment_and_rejects_lookalike_hosts(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured GITHUB_WEBHOOK_SECRET is enforced in test env, and lookalike github.com hosts are rejected."""
    from app.services.github_identity import (
        compute_github_proposal_key,
        extract_owner_repo_from_payload,
    )

    assert extract_owner_repo_from_payload({"html_url": "https://evil-github.com/octo/repo"}) is None
    assert compute_github_proposal_key({"html_url": "https://evil-github.com/octo/repo"}) == "url:https://evil-github.com/octo/repo"

    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    payload = {
        "ref": "refs/heads/main",
        "after": "abc123def4567890abc123def4567890abc123de",
        "repository": {
            "name": "test-env-hmac",
            "full_name": "disha/test-env-hmac",
            "default_branch": "main",
        },
        "commits": [],
    }
    res = client.post(
        "/api/v1/webhooks/github",
        json=payload,
        headers={"X-GitHub-Event": "push"},
    )
    assert res.status_code == 401
    assert isolated_webhook_env["session"].pending == {}
    assert isolated_webhook_env["session"].webhook_payloads == {}
    assert isolated_webhook_env["session"].webhook_deliveries == {}


def _build_push_payload(
    *,
    repo_name: str = "autonomous-scheduler",
    commit_sha: str = "abc123def4567890abc123def4567890abc123de",
    branch: str = "main",
) -> dict[str, Any]:
    return {
        "ref": f"refs/heads/{branch}",
        "after": commit_sha,
        "repository": {
            "name": repo_name,
            "full_name": f"disha/{repo_name}",
            "description": "Cron-driven serverless scheduler",
            "html_url": f"https://github.com/disha/{repo_name}",
            "default_branch": "main",
            "language": "Python",
            "topics": ["cron", "scheduler"],
        },
        "commits": [{"id": commit_sha, "message": "Update scheduler"}],
    }


def test_replay_valid_new_delivery_records_state(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """1. Valid new signed delivery claims, processes once, clears lease, and persists processed state."""
    delivery_id = str(uuid4())
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    expected_sha = hashlib.sha256(raw_body).hexdigest()
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sig,
        },
    )

    assert res.status_code == 200
    assert res.json()["status"] == "queued_for_approval"

    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    payload_row = session.webhook_payloads[expected_sha]
    assert payload_row.event_type == "push"
    assert payload_row.status == "processed"
    assert payload_row.attempt_count == 1
    assert payload_row.lease_token is None
    assert payload_row.lease_expires_at is None
    assert payload_row.completed_at is not None
    assert payload_row.last_error_code is None

    delivery_row = session.webhook_deliveries[UUID(delivery_id)]
    assert delivery_row.payload_sha256 == expected_sha


def test_replay_missing_delivery_id_rejected(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2. Signed request missing X-GitHub-Delivery returns 400 and creates no DB records."""
    fetch_called = False

    async def fail_fetch(owner: str, repo: str) -> RawItem:
        nonlocal fetch_called
        fetch_called = True
        raise AssertionError("fetch_repository must not be called")

    monkeypatch.setattr(github_connector, "fetch_repository", fail_fetch)
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": sig,
        },
    )

    assert res.status_code == 400
    assert res.json() == {"detail": "Missing or malformed X-GitHub-Delivery header."}
    assert fetch_called is False
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    assert session.webhook_payloads == {}
    assert session.webhook_deliveries == {}
    assert session.pending == {}


@pytest.mark.parametrize(
    "bad_delivery",
    [
        "",
        "   ",
        "not-a-uuid",
        "12345678123456781234567812345678",
        "12345678-1234-1234-1234-12345678901z",
    ],
)
def test_replay_malformed_delivery_id_rejected(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    bad_delivery: str,
) -> None:
    """3. Malformed X-GitHub-Delivery values fail with HTTP 400 and write no records."""
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": bad_delivery,
            "X-Hub-Signature-256": sig,
        },
    )

    assert res.status_code == 400
    assert res.json() == {"detail": "Missing or malformed X-GitHub-Delivery header."}
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    assert session.webhook_payloads == {}
    assert session.webhook_deliveries == {}


def test_replay_invalid_hmac_creates_no_records(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """4. Invalid HMAC fails before delivery tracking and creates zero DB records."""
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": "sha256=" + ("0" * 64),
        },
    )

    assert res.status_code == 401
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    assert session.webhook_payloads == {}
    assert session.webhook_deliveries == {}
    assert session.pending == {}


def test_replay_same_delivery_id_and_body_returns_duplicate(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5 & 10. Replaying the exact same delivery ID and raw body skips GitHub fetch."""
    fetch_count = 0

    async def counting_fetch(owner: str, repo: str) -> RawItem:
        nonlocal fetch_count
        fetch_count += 1
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Scheduler",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": "abc123def4567890abc123def4567890abc123de",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", counting_fetch)
    delivery_id = str(uuid4())
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": "push",
        "X-GitHub-Delivery": delivery_id,
        "X-Hub-Signature-256": sig,
    }

    first = client.post("/api/v1/webhooks/github", content=raw_body, headers=headers)
    second = client.post("/api/v1/webhooks/github", content=raw_body, headers=headers)

    assert first.status_code == 200
    assert first.json()["status"] == "queued_for_approval"
    assert second.status_code == 200
    assert second.json() == {"status": "ignored", "reason": "Duplicate webhook delivery."}
    assert fetch_count == 1
    assert len(isolated_webhook_env["session"].pending) == 1


def test_replay_same_delivery_id_different_body_returns_409(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """6. Reusing X-GitHub-Delivery with a different signed body returns HTTP 409."""
    delivery_id = str(uuid4())
    raw_one = json.dumps(_build_push_payload(commit_sha="1" * 40)).encode("utf-8")
    raw_two = json.dumps(_build_push_payload(commit_sha="2" * 40)).encode("utf-8")

    res_one = client.post(
        "/api/v1/webhooks/github",
        content=raw_one,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], raw_one),
        },
    )
    res_two = client.post(
        "/api/v1/webhooks/github",
        content=raw_two,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], raw_two),
        },
    )

    assert res_one.status_code == 200
    assert res_two.status_code == 409
    assert res_two.json() == {
        "detail": "X-GitHub-Delivery was previously used with a different payload or event type."
    }
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    assert session.webhook_deliveries[UUID(delivery_id)].payload_sha256 == hashlib.sha256(raw_one).hexdigest()


def test_replay_same_delivery_id_different_event_returns_409(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """7. Reusing X-GitHub-Delivery with the same body and a modified event type returns HTTP 409."""
    delivery_id = str(uuid4())
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    res_one = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sig,
        },
    )
    res_two = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sig,
        },
    )

    assert res_one.status_code == 200
    assert res_two.status_code == 409
    assert res_two.json() == {
        "detail": "X-GitHub-Delivery was previously used with a different payload or event type."
    }


def test_replay_same_body_different_delivery_id_is_duplicate(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """8 & 10. Different X-GitHub-Delivery with identical raw bytes maps cleanly and skips GitHub fetch."""
    fetch_count = 0

    async def counting_fetch(owner: str, repo: str) -> RawItem:
        nonlocal fetch_count
        fetch_count += 1
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Scheduler",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": "abc123def4567890abc123def4567890abc123de",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", counting_fetch)
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    id_one = str(uuid4()).upper()
    id_two = str(uuid4())

    res_one = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": id_one,
            "X-Hub-Signature-256": sig,
        },
    )
    res_two = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": id_two,
            "X-Hub-Signature-256": sig,
        },
    )

    assert res_one.status_code == 200
    assert res_two.status_code == 200
    assert res_two.json() == {"status": "ignored", "reason": "Duplicate webhook payload."}
    assert fetch_count == 1
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    expected_sha = hashlib.sha256(raw_body).hexdigest()
    assert session.webhook_deliveries[UUID(id_one.lower())].payload_sha256 == expected_sha
    assert session.webhook_deliveries[UUID(id_two)].payload_sha256 == expected_sha


def test_replay_same_body_different_event_type_returns_409(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """9. Replay of identical signed bytes with a different X-GitHub-Event header returns HTTP 409."""
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    res_one = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )
    res_two = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "release",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )

    assert res_one.status_code == 200
    assert res_two.status_code == 409
    assert res_two.json() == {
        "detail": "Webhook payload was previously received with a different event type."
    }
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    assert session.webhook_payloads[hashlib.sha256(raw_body).hexdigest()].event_type == "push"


@pytest.mark.asyncio
async def test_replay_concurrent_duplicate_requests_single_fetch(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """11. Concurrent identical deliveries claim atomically so only one worker fetches GitHub."""
    fetch_count = 0
    fetch_started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def synchronized_fetch(owner: str, repo: str) -> RawItem:
        nonlocal fetch_count
        fetch_count += 1
        fetch_started.set()
        await allow_finish.wait()
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Scheduler",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": "abc123def4567890abc123def4567890abc123de",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", synchronized_fetch)
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        async def send_second_while_first_active() -> httpx.Response:
            await fetch_started.wait()
            res = await async_client.post(
                "/api/v1/webhooks/github",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": str(uuid4()),
                    "X-Hub-Signature-256": sig,
                },
            )
            allow_finish.set()
            return res

        first_res, second_res = await asyncio.gather(
            async_client.post(
                "/api/v1/webhooks/github",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": str(uuid4()),
                    "X-Hub-Signature-256": sig,
                },
            ),
            send_second_while_first_active(),
        )

    assert fetch_count == 1
    assert first_res.status_code == 200
    assert first_res.json()["status"] == "queued_for_approval"
    assert second_res.status_code == 200
    assert second_res.json() == {
        "status": "ignored",
        "reason": "Webhook payload is already being processed.",
    }
    assert len(isolated_webhook_env["session"].pending) == 1


def test_replay_failed_processing_retries_safely(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """12. Transient failure releases lease, records sanitized error, returns 503, and permits retry."""
    should_fail = True

    async def flaky_fetch(owner: str, repo: str) -> RawItem:
        if should_fail:
            raise RuntimeError("Upstream 502 Bad Gateway")
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Scheduler",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": "abc123def4567890abc123def4567890abc123de",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", flaky_fetch)
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    delivery_id = str(uuid4())

    failed_res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sig,
        },
    )
    assert failed_res.status_code == 503
    assert failed_res.json() == {"detail": "Webhook processing failed; retry the delivery."}

    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    expected_sha = hashlib.sha256(raw_body).hexdigest()
    payload_row = session.webhook_payloads[expected_sha]
    assert payload_row.status == "failed"
    assert payload_row.lease_token is None
    assert payload_row.lease_expires_at is None
    assert payload_row.last_error_code == "github_fetch:RuntimeError"

    should_fail = False
    retry_res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": sig,
        },
    )
    assert retry_res.status_code == 200
    assert retry_res.json()["status"] == "queued_for_approval"
    assert payload_row.status == "processed"
    assert payload_row.attempt_count == 2
    assert payload_row.last_error_code is None
    assert payload_row.lease_token is None


def test_replay_expired_lease_recovers(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """13. Delivery arriving after an active lease expires recovers processing safely."""
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    expected_sha = hashlib.sha256(raw_body).hexdigest()
    expired_time = datetime.now(UTC) - timedelta(minutes=5)
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    session.webhook_payloads[expected_sha] = GitHubWebhookPayload(
        payload_sha256=expected_sha,
        event_type="push",
        status="processing",
        attempt_count=1,
        lease_token=uuid4(),
        lease_expires_at=expired_time,
        created_at=expired_time - timedelta(minutes=2),
        updated_at=expired_time - timedelta(minutes=2),
        completed_at=None,
        last_error_code=None,
    )

    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )

    assert res.status_code == 200
    assert res.json()["status"] == "queued_for_approval"
    payload_row = session.webhook_payloads[expected_sha]
    assert payload_row.status == "processed"
    assert payload_row.attempt_count == 2
    assert payload_row.lease_token is None


@pytest.mark.asyncio
async def test_replay_stale_lease_owner_fenced_out() -> None:
    """14. Stale lease owner cannot renew or finalize after another worker owns the payload."""
    db = _IsolatedWebhookSession()
    sha = "a" * 64
    active_lease = uuid4()
    stale_lease = uuid4()
    now = datetime.now(UTC)
    db.webhook_payloads[sha] = GitHubWebhookPayload(
        payload_sha256=sha,
        event_type="push",
        status="processing",
        attempt_count=2,
        lease_token=active_lease,
        lease_expires_at=now + timedelta(seconds=120),
        created_at=now,
        updated_at=now,
        completed_at=None,
        last_error_code=None,
    )

    assert await renew_webhook_lease(db, payload_sha256=sha, lease_token=stale_lease) is False
    assert await mark_webhook_processed(db, payload_sha256=sha, lease_token=stale_lease) is False
    assert await mark_webhook_ignored(db, payload_sha256=sha, lease_token=stale_lease) is False
    assert (
        await mark_webhook_failed(
            db,
            payload_sha256=sha,
            lease_token=stale_lease,
            error_code="github_fetch:Timeout",
        )
        is False
    )

    row = db.webhook_payloads[sha]
    assert row.status == "processing"
    assert row.lease_token == active_lease
    assert row.last_error_code is None
    assert await mark_webhook_processed(db, payload_sha256=sha, lease_token=active_lease) is True
    assert row.status == "processed"


def test_replay_ignored_deliveries_remain_deduplicated(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """15. Ignored events enter terminal 'ignored' state and stay deduplicated across replays."""
    raw_body = json.dumps(_build_push_payload(branch="feature/nope")).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    delivery_one = str(uuid4())

    first = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_one,
            "X-Hub-Signature-256": sig,
        },
    )
    second = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )

    assert first.status_code == 200
    assert first.json()["status"] == "ignored"
    assert second.status_code == 200
    assert second.json() == {"status": "ignored", "reason": "Duplicate webhook payload."}

    expected_sha = hashlib.sha256(raw_body).hexdigest()
    payload_row = isolated_webhook_env["session"].webhook_payloads[expected_sha]
    assert payload_row.status == "ignored"
    assert payload_row.lease_token is None


def test_replay_non_push_event_does_not_poison_unseen_push_fingerprint(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 1 (non-push first, push second): Unseen non-push event must not poison later push."""
    fetch_count = 0

    async def counting_fetch(owner: str, repo: str) -> RawItem:
        nonlocal fetch_count
        fetch_count += 1
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Scheduler",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": "abc123def4567890abc123def4567890abc123de",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", counting_fetch)
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    expected_sha = hashlib.sha256(raw_body).hexdigest()
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]

    # 1. Signed non-push delivery arrives first -> ignored without reserving fingerprint or delivery ID
    res_ping = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )
    assert res_ping.status_code == 200
    assert res_ping.json() == {"status": "ignored", "reason": "Unsupported GitHub event 'ping'."}
    assert fetch_count == 0
    assert session.webhook_payloads == {}
    assert session.webhook_deliveries == {}
    assert session.pending == {}

    # 2. Identical signed body later arrives as legitimate push -> succeeds cleanly
    res_push = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )
    assert res_push.status_code == 200
    assert res_push.json()["status"] == "queued_for_approval"
    assert fetch_count == 1
    assert len(session.pending) == 1
    assert session.webhook_payloads[expected_sha].event_type == "push"
    assert session.webhook_payloads[expected_sha].status == "processed"

    # 3. Subsequent push with different delivery ID still hits global fingerprint deduplication
    res_dup = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )
    assert res_dup.status_code == 200
    assert res_dup.json() == {"status": "ignored", "reason": "Duplicate webhook payload."}
    assert fetch_count == 1


def test_replay_push_first_rejects_subsequent_non_push_event_swap(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """Task 1 (push first, non-push second): Recorded push blocks event-header swap with 409."""
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    push_delivery = str(uuid4())
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]

    res_push = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": push_delivery,
            "X-Hub-Signature-256": sig,
        },
    )
    assert res_push.status_code == 200
    assert res_push.json()["status"] == "queued_for_approval"

    # Different delivery ID + same body + non-push header -> 409
    res_new_id_ping = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )
    assert res_new_id_ping.status_code == 409
    assert res_new_id_ping.json() == {
        "detail": "Webhook payload was previously received with a different event type."
    }

    # Reused delivery ID + non-push header -> 409
    res_same_id_ping = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": push_delivery,
            "X-Hub-Signature-256": sig,
        },
    )
    assert res_same_id_ping.status_code == 409
    assert res_same_id_ping.json() == {
        "detail": "X-GitHub-Delivery was previously used with a different payload or event type."
    }
    assert len(session.pending) == 1


def test_replay_non_push_delivery_id_reusable_until_push_claims(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 4:
    A. Unseen non-push delivery ID A + fingerprint X followed by push delivery ID A + Y succeeds.
    B. Two unseen non-push requests reusing delivery ID A2 with different payloads both return 200 ignored.
    """
    fetch_count = 0

    async def counting_fetch(owner: str, repo: str) -> RawItem:
        nonlocal fetch_count
        fetch_count += 1
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Scheduler",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": "abc123def4567890abc123def4567890abc123de",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", counting_fetch)
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    delivery_a = str(uuid4())

    # Part A: unseen non-push (A, X) -> ignored, then push (A, Y) -> queued_for_approval
    non_push_body_x = json.dumps({"zen": "Keep it logically awesome."}).encode("utf-8")
    push_body_y = json.dumps(_build_push_payload(commit_sha="9" * 40)).encode("utf-8")
    push_body_z = json.dumps(_build_push_payload(commit_sha="8" * 40)).encode("utf-8")

    res_ping = client.post(
        "/api/v1/webhooks/github",
        content=non_push_body_x,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": delivery_a,
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], non_push_body_x),
        },
    )
    assert res_ping.status_code == 200
    assert res_ping.json() == {"status": "ignored", "reason": "Unsupported GitHub event 'ping'."}
    assert fetch_count == 0
    assert session.webhook_deliveries == {}

    res_push = client.post(
        "/api/v1/webhooks/github",
        content=push_body_y,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_a,
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], push_body_y),
        },
    )
    assert res_push.status_code == 200
    assert res_push.json()["status"] == "queued_for_approval"
    assert fetch_count == 1
    assert len(session.pending) == 1
    assert UUID(delivery_a) in session.webhook_deliveries

    # Reusing recorded push delivery ID A with a different payload Z returns 409
    res_conflict = client.post(
        "/api/v1/webhooks/github",
        content=push_body_z,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": delivery_a,
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], push_body_z),
        },
    )
    assert res_conflict.status_code == 409

    # Part B: two unseen non-push payloads reusing delivery ID A2 are ignored with zero DB state
    delivery_a2 = str(uuid4())
    for ev, body in (
        ("ping", json.dumps({"zen": "one"}).encode("utf-8")),
        ("release", json.dumps({"action": "published"}).encode("utf-8")),
    ):
        res_np = client.post(
            "/api/v1/webhooks/github",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": ev,
                "X-GitHub-Delivery": delivery_a2,
                "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], body),
            },
        )
        assert res_np.status_code == 200
        assert res_np.json() == {"status": "ignored", "reason": f"Unsupported GitHub event '{ev}'."}

    assert fetch_count == 1
    assert UUID(delivery_a2) not in session.webhook_deliveries


@pytest.mark.parametrize(
    "ref_override",
    [
        None,
        "",
        "   ",
        "main",
        "refs/heads/",
        "refs/tags/v1.0.0",
    ],
)
def test_push_missing_empty_or_invalid_ref_causes_no_fetch(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    ref_override: str | None,
) -> None:
    """Task 2: Missing, empty, or non-branch ref on push ignores safely with zero GitHub fetch."""
    fetch_called = False

    async def fail_fetch(owner: str, repo: str) -> RawItem:
        nonlocal fetch_called
        fetch_called = True
        raise AssertionError("fetch_repository must not run for missing/invalid push ref")

    monkeypatch.setattr(github_connector, "fetch_repository", fail_fetch)
    payload = _build_push_payload()
    if ref_override is None:
        payload.pop("ref", None)
    else:
        payload["ref"] = ref_override

    raw_body = json.dumps(payload).encode("utf-8")
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)

    res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )

    assert res.status_code == 200
    assert res.json()["status"] == "ignored"
    assert fetch_called is False
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    assert session.pending == {}
    assert session.webhook_payloads[hashlib.sha256(raw_body).hexdigest()].status == "ignored"


def test_push_non_default_authoritative_branch_and_untrusted_body_metadata(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2: Authoritative GitHub API metadata governs branch match and proposal content."""

    async def authoritative_fetch(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id="id-auth-repo",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Authoritative GitHub Description",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": ["security"],
                "languages": ["Python"],
                "readme": "# Authoritative README",
                "recent_commits": ["Authoritative commit"],
                "latest_commit_sha": "aaa111bbb222ccc333ddd444eee555fff6667778",
                "default_branch": "main",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", authoritative_fetch)

    # 1. Spoofed body default_branch='feature/x' conflicts with authoritative 'main' -> ignored, no proposal
    spoof_payload = _build_push_payload(branch="feature/spoofed")
    spoof_payload["repository"]["default_branch"] = "feature/spoofed"
    spoof_body = json.dumps(spoof_payload).encode("utf-8")
    res_spoof = client.post(
        "/api/v1/webhooks/github",
        content=spoof_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], spoof_body),
        },
    )
    assert res_spoof.status_code == 200
    assert res_spoof.json()["status"] == "ignored"
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    assert session.pending == {}

    # 2. Valid default-branch push with altered webhook description uses authoritative GitHub fetch
    valid_payload = _build_push_payload(branch="main")
    valid_payload["repository"]["description"] = "UNTRUSTED_WEBHOOK_SPOOF"
    valid_body = json.dumps(valid_payload).encode("utf-8")
    res_valid = client.post(
        "/api/v1/webhooks/github",
        content=valid_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], valid_body),
        },
    )
    assert res_valid.status_code == 200
    assert res_valid.json()["status"] == "queued_for_approval"
    queued = next(iter(session.pending.values()))
    assert "UNTRUSTED_WEBHOOK_SPOOF" not in json.dumps(queued.diff)


@pytest.mark.asyncio
async def test_replay_worker_a_loses_lease_during_ai_fenced_before_proposal(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 4: Worker A losing lease while paused in Gemini AI is fenced before proposal persistence."""
    worker_a_in_ai = asyncio.Event()
    allow_worker_a_resume = asyncio.Event()
    worker_b_in_ai = asyncio.Event()
    allow_worker_b_resume = asyncio.Event()
    ai_calls = 0

    async def gated_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        nonlocal ai_calls
        ai_calls += 1
        call_num = ai_calls
        if call_num == 1:
            worker_a_in_ai.set()
            await allow_worker_a_resume.wait()
        else:
            worker_b_in_ai.set()
            await allow_worker_b_resume.wait()
        return {
            "title": "Fenced Scheduler",
            "short_description": "Lease fencing test.",
            "long_description": "Verifies late worker cannot write proposal after lease expiry.",
            "tech_stack": ["Python"],
            "ai_rationale": "Fenced worker regression test.",
        }

    monkeypatch.setattr(gemini_client, "generate_json", gated_generate_json)
    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    expected_sha = hashlib.sha256(raw_body).hexdigest()
    sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]

    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        task_a = asyncio.create_task(
            async_client.post(
                "/api/v1/webhooks/github",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": str(uuid4()),
                    "X-Hub-Signature-256": sig,
                },
            )
        )
        await worker_a_in_ai.wait()

        # Simulate Worker A's lease expiring while stalled in Gemini AI
        payload_row = session.webhook_payloads[expected_sha]
        lease_a = payload_row.lease_token
        payload_row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=30)

        # Worker B claims the expired lease and pauses in AI while holding lease_b
        task_b = asyncio.create_task(
            async_client.post(
                "/api/v1/webhooks/github",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": str(uuid4()),
                    "X-Hub-Signature-256": sig,
                },
            )
        )
        await worker_b_in_ai.wait()
        lease_b = payload_row.lease_token
        assert lease_b is not None and lease_b != lease_a

        # Resume Worker A first while Worker B still holds active lease_b
        allow_worker_a_resume.set()
        res_a = await task_a
        assert res_a.status_code == 503
        assert session.pending == {}
        assert payload_row.status == "processing"
        assert payload_row.lease_token == lease_b

        # Now let Worker B finish cleanly
        allow_worker_b_resume.set()
        res_b = await task_b
        assert res_b.status_code == 200
        assert res_b.json()["status"] == "queued_for_approval"
        assert len(session.pending) == 1
        assert payload_row.status == "processed"
        assert payload_row.lease_token is None


def test_webhook_rejects_oversized_content_length_before_hmac_and_json(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 5: Oversized requests fail with HTTP 413 before HMAC verification or JSON parsing."""
    from app.api.v1 import webhooks as webhooks_mod

    hmac_called = False

    def fail_if_hmac_called(payload_bytes: bytes, signature_header: str | None, secret: str) -> bool:
        nonlocal hmac_called
        hmac_called = True
        raise AssertionError("verify_github_signature must not run on oversized payload")

    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_MAX_BYTES", 1024)
    monkeypatch.setattr(webhooks_mod, "verify_github_signature", fail_if_hmac_called)

    oversized_body = json.dumps({"padding": "x" * 2048}).encode("utf-8")
    res = client.post(
        "/api/v1/webhooks/github",
        content=oversized_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": "sha256=" + ("a" * 64),
        },
    )

    assert res.status_code == 413
    assert hmac_called is False
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    assert session.webhook_payloads == {}
    assert session.pending == {}


@pytest.mark.asyncio
async def test_webhook_rejects_untrusted_or_missing_content_length_stream_overflow(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 5: Streaming limit enforces max bytes even without Content-Length or with spoofed Content-Length."""
    from app.api.v1 import webhooks as webhooks_mod

    hmac_called = False

    def fail_if_hmac_called(payload_bytes: bytes, signature_header: str | None, secret: str) -> bool:
        nonlocal hmac_called
        hmac_called = True
        raise AssertionError("verify_github_signature must not run on streaming overflow")

    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_MAX_BYTES", 1024)
    monkeypatch.setattr(webhooks_mod, "verify_github_signature", fail_if_hmac_called)

    # 1. Chunked streaming body with no Content-Length header
    async def chunked_overflow():
        yield b"{" + (b"a" * 600)
        yield (b"b" * 600) + b"}"

    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        res_stream = await async_client.post(
            "/api/v1/webhooks/github",
            content=chunked_overflow(),
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": str(uuid4()),
                "X-Hub-Signature-256": "sha256=" + ("b" * 64),
            },
        )
    assert res_stream.status_code == 413
    assert hmac_called is False

    # 2. Spoofed small Content-Length header with overflowing body stream
    chunks = [b"c" * 600, b"d" * 600]

    async def spoofed_receive() -> dict[str, Any]:
        if chunks:
            chunk = chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    spoofed_request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/webhooks/github",
            "headers": [(b"content-length", b"10")],
        },
        receive=spoofed_receive,
    )
    with pytest.raises(HTTPException) as exc_info:
        await webhooks_mod._read_bounded_webhook_body(spoofed_request, 1024)
    assert exc_info.value.status_code == 413


def test_replay_different_fingerprints_and_source_versions_process(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """17 & 19. Distinct commits queue sequentially after prior open proposal review without live-table mutation."""
    shas = ["1" * 40, "2" * 40]
    call_idx = 0

    async def versioned_fetch(owner: str, repo: str) -> RawItem:
        nonlocal call_idx
        sha = shas[call_idx]
        call_idx += 1
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Scheduler",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": sha,
            },
        )

    async def fake_revalidation(paths: list[str]) -> dict[str, Any]:
        return {"triggered": True, "paths": paths}

    admin_key = settings.ADMIN_API_KEY or "test_admin_key"
    monkeypatch.setattr(settings, "ADMIN_API_KEY", admin_key)
    monkeypatch.setattr(github_connector, "fetch_repository", versioned_fetch)
    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidation)

    session: _IsolatedWebhookSession = isolated_webhook_env["session"]

    # 1. Queue first commit proposal
    raw_body_one = json.dumps(_build_push_payload(commit_sha=shas[0])).encode("utf-8")
    res_one = client.post(
        "/api/v1/webhooks/github",
        content=raw_body_one,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], raw_body_one),
        },
    )
    assert res_one.status_code == 200
    assert res_one.json()["status"] == "queued_for_approval"
    first_proposal_id = UUID(res_one.json()["proposal_id"])
    assert session.projects == {}

    # 2. Resolve first proposal via the real admin review workflow (preserving one-open-proposal invariant)
    review_res = client.post(
        f"/api/v1/admin/pending/{first_proposal_id}/review",
        json={"decision": "approved"},
        headers={"X-Admin-API-Key": admin_key},
    )
    assert review_res.status_code == 200
    assert review_res.json()["decision"] == "approved"
    assert review_res.json()["live_tables_mutated"] is True
    assert len(session.projects) == 1

    # 3. Queue genuinely distinct second commit raw body with a new delivery UUID
    raw_body_two = json.dumps(_build_push_payload(commit_sha=shas[1])).encode("utf-8")
    res_two = client.post(
        "/api/v1/webhooks/github",
        content=raw_body_two,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], raw_body_two),
        },
    )
    assert res_two.status_code == 200
    assert res_two.json()["status"] == "queued_for_approval"
    second_proposal_id = UUID(res_two.json()["proposal_id"])

    sha_body_one = hashlib.sha256(raw_body_one).hexdigest()
    sha_body_two = hashlib.sha256(raw_body_two).hexdigest()
    assert sha_body_one != sha_body_two
    assert second_proposal_id != first_proposal_id
    assert call_idx == 2
    assert len(session.webhook_payloads) == 2
    assert session.webhook_payloads[sha_body_one].status == "processed"
    assert session.webhook_payloads[sha_body_two].status == "processed"
    assert session.pending[first_proposal_id].source_version == f"sha:{shas[0]}"
    assert session.pending[second_proposal_id].source_version == f"sha:{shas[1]}"
    assert session.pending[first_proposal_id].source_version != session.pending[second_proposal_id].source_version
    assert session.pending[second_proposal_id].decision is None
    assert len(session.projects) == 1


def test_replay_webhook_and_existing_proposal_coordination_preserved(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
) -> None:
    """18. Existing proposal_key/source_version dedup stays intact when webhook follows polling."""
    session: _IsolatedWebhookSession = isolated_webhook_env["session"]
    existing_id = uuid4()
    session.pending[existing_id] = PendingChange(
        id=existing_id,
        agent="github_agent",
        entity_type="project",
        proposal_key="github:disha/autonomous-scheduler",
        source_version="sha:abc123def4567890abc123def4567890abc123de",
        diff={"title": "Existing polled proposal", "slug": "autonomous-scheduler"},
        ai_rationale="Already queued by polling.",
        decision=None,
    )

    raw_body = json.dumps(_build_push_payload()).encode("utf-8")
    res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": _sign_payload(isolated_webhook_env["secret"], raw_body),
        },
    )

    assert res.status_code == 200
    assert res.json()["status"] == "skipped_duplicate"
    assert res.json()["proposal_id"] == str(existing_id)
    assert len(session.pending) == 1
    assert session.projects == {}


def test_replay_errors_and_logs_do_not_leak_secrets_signatures_or_raw_bodies(
    client: TestClient,
    isolated_webhook_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """20. Error HTTP responses, persisted error codes, and logs never leak secrets, HMACs, or payloads."""
    secret = isolated_webhook_env["secret"]
    canary_payload_marker = "CONFIDENTIAL_WEBHOOK_BODY_TOKEN_98765"
    payload = _build_push_payload()
    payload["head_commit"] = {"message": canary_payload_marker}
    raw_body = json.dumps(payload).encode("utf-8")
    sig = _sign_payload(secret, raw_body)

    async def leaky_fetch(owner: str, repo: str) -> RawItem:
        raise RuntimeError(f"leak secret={secret} sig={sig} body={canary_payload_marker}")

    monkeypatch.setattr(github_connector, "fetch_repository", leaky_fetch)
    caplog.set_level(logging.WARNING)

    res = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": sig,
        },
    )

    assert res.status_code == 503
    response_text = json.dumps(res.json())
    assert secret not in response_text
    assert sig not in response_text
    assert canary_payload_marker not in response_text

    expected_sha = hashlib.sha256(raw_body).hexdigest()
    payload_row = isolated_webhook_env["session"].webhook_payloads[expected_sha]
    assert payload_row.last_error_code == "github_fetch:RuntimeError"

    log_output = caplog.text
    assert secret not in log_output
    assert sig not in log_output
    assert canary_payload_marker not in log_output
