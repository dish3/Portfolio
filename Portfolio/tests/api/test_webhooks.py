"""
Test Suite for Webhook Ingestion Endpoints.
"""

import hashlib
import hmac
import json
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.agents.github_agent import GitHubAgent
from app.connectors.base import RawItem
from app.connectors.github import github_connector
from app.core.config import settings
from app.core.database import get_db
from app.core.gemini_client import gemini_client
from app.models.db_models import PendingChange, Project
from fastapi.testclient import TestClient
from sqlalchemy import select


class _ScalarResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _IsolatedWebhookSession:
    """In-memory AsyncSession for webhook and GitHubAgent tests without Supabase."""

    def __init__(self) -> None:
        self.pending: dict[UUID, PendingChange] = {}
        self.projects: dict[UUID, Project] = {}

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if isinstance(obj, PendingChange):
            self.pending[obj.id] = obj
        elif isinstance(obj, Project):
            self.projects[obj.id] = obj

    async def get(self, model_cls: Any, ident: UUID) -> Any:
        table = getattr(model_cls, "__tablename__", "")
        if table == "pending_changes":
            return self.pending.get(ident)
        if table == "projects":
            return self.projects.get(ident)
        return None

    async def delete(self, obj: Any) -> None:
        if isinstance(obj, PendingChange):
            self.pending.pop(obj.id, None)
        elif isinstance(obj, Project):
            self.projects.pop(obj.id, None)

    async def execute(self, stmt: Any) -> _ScalarResult:
        descs = getattr(stmt, "column_descriptions", [])
        entity = descs[0].get("entity") if descs else None
        table = getattr(entity, "__tablename__", "")
        if table == "projects":
            slug_filter: str | None = None
            for criterion in getattr(stmt, "_where_criteria", ()):
                left = getattr(criterion, "left", None)
                right = getattr(criterion, "right", None)
                if getattr(left, "name", None) == "slug" and hasattr(right, "value"):
                    slug_filter = right.value
                    break
            for proj in self.projects.values():
                if slug_filter is None or proj.slug == slug_filter:
                    return _ScalarResult(proj)
        return _ScalarResult(None)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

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

    # 2. Valid signature -> 200
    valid_sig = _sign_payload(isolated_webhook_env["secret"], raw_body)
    res_good = client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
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
    from app.services.github_identity import compute_github_proposal_key, extract_owner_repo_from_payload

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
