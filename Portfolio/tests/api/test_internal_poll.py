"""
Test Suite for Internal Scheduler Security and GitHub Polling Endpoint.
Covers:
- X-Internal-Secret validation (missing, empty, invalid, non-ASCII, unconfigured, valid)
- Production placeholder/missing secret rejection
- GitHub polling with no configured repositories
- Successful GitHub polling -> GitHubAgent -> ApprovalService -> pending_changes
- Partial repository failure handling & accurate summary
- Pending proposal deduplication & no live-table mutation invariant
- Database query and commit failure handling
"""

import asyncio
import hashlib
import hmac
import json
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.connectors.base import RawItem
from app.connectors.github import GitHubConnector, github_connector
from app.connectors.github_auth import GitHubAppAuth
from app.core.config import settings
from app.core.database import get_db
from app.core.gemini_client import gemini_client
from app.core.security import verify_internal_poll_secret
from app.models.db_models import (
    Connector,
    GitHubWebhookDelivery,
    GitHubWebhookPayload,
    PendingChange,
    Project,
)
from app.services.github_polling import poll_configured_github_repositories
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, OperationalError


class _FakeScalarSequence:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def all(self) -> list[Any]:
        return list(self._items)


class _FakeResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalars(self) -> _FakeScalarSequence:
        return _FakeScalarSequence(self._items)

    def scalar_one_or_none(self) -> Any:
        return self._items[0] if self._items else None


class _IsolatedPollSession:
    """In-memory AsyncSession simulating pending_changes, projects, connectors, and DB failures."""

    def __init__(
        self,
        *,
        fail_on_execute: Exception | None = None,
        fail_on_commit: Exception | None = None,
    ) -> None:
        self.pending: dict[UUID, PendingChange] = {}
        self.projects: dict[UUID, Project] = {}
        self.connectors: dict[str, Connector] = {}
        self.webhook_payloads: dict[str, GitHubWebhookPayload] = {}
        self.webhook_deliveries: dict[UUID, GitHubWebhookDelivery] = {}
        self.other_adds: list[Any] = []
        self.commit_calls = 0
        self.rollback_calls = 0
        self.closed = False
        self.fail_on_execute = fail_on_execute
        self.fail_on_commit = fail_on_commit

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if isinstance(obj, PendingChange):
            self.pending[obj.id] = obj
        elif isinstance(obj, Project):
            self.projects[obj.id] = obj
        elif isinstance(obj, Connector):
            self.connectors[obj.platform] = obj
        else:
            self.other_adds.append(obj)

    async def execute(self, stmt: Any) -> _FakeResult:
        if self.fail_on_execute is not None:
            raise self.fail_on_execute

        descs = getattr(stmt, "column_descriptions", [])
        entity = descs[0].get("entity") if descs else None
        table = getattr(entity, "__tablename__", "")

        if table == "pending_changes":
            filter_open_only = any(
                "decision IS NULL" in str(c) for c in getattr(stmt, "_where_criteria", ())
            )
            items = [
                p
                for p in self.pending.values()
                if p.entity_type == "project" and (not filter_open_only or p.decision is None)
            ]
            return _FakeResult(items)

        if table == "projects":
            return _FakeResult(list(self.projects.values()))

        if table == "connectors":
            gh = self.connectors.get("github")
            return _FakeResult([gh] if gh is not None else [])

        # Handle explicit SQLAlchemy UPDATE connectors SET last_synced_at = ...
        stmt_table = getattr(getattr(stmt, "table", None), "name", "")
        if stmt_table == "connectors":
            gh = self.connectors.get("github")
            if gh is not None:
                params = stmt.compile().params
                for k, v in params.items():
                    if "last_synced_at" in k:
                        gh.last_synced_at = v
                        break
            return _FakeResult([])

        return _FakeResult([])

    async def flush(self) -> None:
        now = datetime.now(UTC)
        for pending in self.pending.values():
            if getattr(pending, "created_at", None) is None:
                pending.created_at = now

    async def commit(self) -> None:
        if self.fail_on_commit is not None:
            raise self.fail_on_commit
        self.commit_calls += 1

    async def rollback(self) -> None:
        self.rollback_calls += 1

    async def refresh(self, obj: Any) -> None:
        if getattr(obj, "created_at", None) is None and hasattr(obj, "created_at"):
            obj.created_at = datetime.now(UTC)

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def isolated_poll_env(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, Any]]:
    """Provides an isolated DB session, ephemeral scheduler secret, and mocked Gemini client."""
    session = _IsolatedPollSession()
    ephemeral_secret = secrets.token_hex(16)
    original_env = settings.ENVIRONMENT
    original_secret = settings.INTERNAL_POLL_SECRET
    original_repos = list(settings.GITHUB_REPOSITORIES)

    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        repo_name = "polled-project"
        for line in prompt.splitlines():
            if line.startswith("- Name: "):
                repo_name = line.split("- Name: ", 1)[1].strip()
                break
        return {
            "title": repo_name.replace("-", " ").title(),
            "short_description": f"Automated summary for {repo_name}.",
            "long_description": f"Detailed offline analysis for {repo_name}.",
            "tech_stack": ["Python", "FastAPI"],
            "ai_rationale": f"Queued via scheduled GitHub poll for {repo_name}.",
        }

    async def override_get_db():
        try:
            yield session
        finally:
            await session.close()

    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)
    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    settings.ENVIRONMENT = "development"
    settings.INTERNAL_POLL_SECRET = ephemeral_secret
    settings.GITHUB_REPOSITORIES = []
    try:
        yield {
            "session": session,
            "secret": ephemeral_secret,
            "headers": {"X-Internal-Secret": ephemeral_secret},
        }
    finally:
        settings.ENVIRONMENT = original_env
        settings.INTERNAL_POLL_SECRET = original_secret
        settings.GITHUB_REPOSITORIES = original_repos
        target_app.dependency_overrides.pop(get_db, None)


def test_internal_poll_missing_secret_returns_403(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
) -> None:
    response = client.post("/api/v1/internal/poll/github")
    assert response.status_code == 403


def test_internal_poll_empty_secret_returns_403(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
) -> None:
    response = client.post(
        "/api/v1/internal/poll/github",
        headers={"X-Internal-Secret": ""},
    )
    assert response.status_code == 403


def test_internal_poll_invalid_secret_returns_403(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
) -> None:
    for invalid_header in ("wrong-secret", "   ", "invalid-secret!@#$"):
        response = client.post(
            "/api/v1/internal/poll/github",
            headers={"X-Internal-Secret": invalid_header},
        )
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_verify_internal_poll_secret_utf8_comparison(
    isolated_poll_env: dict[str, Any],
) -> None:
    with pytest.raises(HTTPException) as exc_info:
        await verify_internal_poll_secret(secret="invalid-\u00e9")
    assert exc_info.value.status_code == 403

    assert await verify_internal_poll_secret(secret=isolated_poll_env["secret"]) is True


def test_internal_poll_unconfigured_secret_fails_closed(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
) -> None:
    settings.INTERNAL_POLL_SECRET = ""
    response = client.post(
        "/api/v1/internal/poll/github",
        headers={"X-Internal-Secret": ""},
    )
    assert response.status_code == 403


def test_internal_poll_rejects_placeholder_secret_in_production(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
) -> None:
    settings.ENVIRONMENT = "production"
    settings.INTERNAL_POLL_SECRET = "development_internal_secret_key"
    response = client.post(
        "/api/v1/internal/poll/github",
        headers={"X-Internal-Secret": "development_internal_secret_key"},
    )
    assert response.status_code == 403


def test_internal_poll_valid_secret_succeeds_with_no_repositories(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
) -> None:
    response = client.post(
        "/api/v1/internal/poll/github",
        headers=isolated_poll_env["headers"],
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "skipped"
    assert data["repositories_attempted"] == 0
    assert data["repositories_succeeded"] == 0
    assert data["repositories_failed"] == 0
    assert data["proposals_queued"] == 0
    assert data["results"] == []
    assert isolated_poll_env["session"].closed is True


def test_github_poll_processes_repositories_and_persists_only_pending_changes(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session: _IsolatedPollSession = isolated_poll_env["session"]
    existing_project = Project(
        id=uuid4(),
        slug="alpha-repo",
        title="Existing Alpha",
        source="github",
        github_repo_url="https://github.com/octocat/alpha-repo",
        status="published",
    )
    session.add(existing_project)
    settings.GITHUB_REPOSITORIES = ["octocat/alpha-repo", "octocat/beta-repo"]

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": f"Description for {repo}",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": ["ai"],
                "languages": ["Python"],
                "readme": f"# {repo}",
                "recent_commits": ["Add polling support"],
                "default_branch": "main",
                "pushed_at": "2026-12-07T10:00:00Z",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)

    response = client.post(
        "/api/v1/internal/poll/github",
        headers=isolated_poll_env["headers"],
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["repositories_attempted"] == 2
    assert data["repositories_succeeded"] == 2
    assert data["repositories_failed"] == 0
    assert data["proposals_queued"] == 2
    assert data["proposals_skipped_duplicate"] == 0
    assert [r["status"] for r in data["results"]] == ["queued", "queued"]

    # Verify PendingChange persistence
    assert len(session.pending) == 2
    assert session.commit_calls == 2
    pending_by_slug = {p.diff["slug"]: p for p in session.pending.values()}
    assert set(pending_by_slug.keys()) == {"alpha-repo", "beta-repo"}
    assert pending_by_slug["alpha-repo"].entity_id == existing_project.id
    assert pending_by_slug["beta-repo"].entity_id is None
    assert all(p.decision is None for p in session.pending.values())
    assert all(p.agent == "github_agent" for p in session.pending.values())

    # Verify live tables were NOT mutated during polling
    assert len(session.projects) == 1
    assert session.projects[existing_project.id].title == "Existing Alpha"
    assert session.other_adds == []

    # Second poll run while proposals remain unreviewed must skip duplicates
    second_response = client.post(
        "/api/v1/internal/poll/github",
        headers=isolated_poll_env["headers"],
    )
    assert second_response.status_code == 200
    second_data = second_response.json()
    assert second_data["status"] == "success"
    assert second_data["proposals_queued"] == 0
    assert second_data["proposals_skipped_duplicate"] == 2
    assert [r["status"] for r in second_data["results"]] == ["skipped_duplicate", "skipped_duplicate"]
    assert len(session.pending) == 2


def test_github_poll_handles_partial_repository_failure(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session: _IsolatedPollSession = isolated_poll_env["session"]
    settings.GITHUB_REPOSITORIES = ["octocat/good-repo", "octocat/broken-repo"]

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        if repo == "broken-repo":
            raise RuntimeError("GitHub API error: 404")
        return RawItem(
            external_id="101",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Healthy repo",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": [],
                "languages": ["Python"],
                "readme": "# Good Repo",
                "recent_commits": ["Init"],
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)

    response = client.post(
        "/api/v1/internal/poll/github",
        headers=isolated_poll_env["headers"],
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "partial_failure"
    assert data["repositories_attempted"] == 2
    assert data["repositories_succeeded"] == 1
    assert data["repositories_failed"] == 1
    assert data["proposals_queued"] == 1
    assert data["results"][0]["repository"] == "octocat/good-repo"
    assert data["results"][0]["status"] == "queued"
    assert data["results"][1]["repository"] == "octocat/broken-repo"
    assert data["results"][1]["status"] == "failed"
    assert "404" in data["results"][1]["error"]
    assert len(session.pending) == 1


def test_github_poll_database_query_failure_returns_503_and_rolls_back(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
) -> None:
    failing_session = _IsolatedPollSession(
        fail_on_execute=OperationalError("SELECT 1", {}, Exception("connection refused"))
    )

    async def override_failing_db():
        try:
            yield failing_session
        finally:
            await failing_session.close()

    client.app.dependency_overrides[get_db] = override_failing_db
    settings.GITHUB_REPOSITORIES = ["octocat/hello-world"]

    response = client.post(
        "/api/v1/internal/poll/github",
        headers=isolated_poll_env["headers"],
    )
    assert response.status_code == 503
    assert failing_session.rollback_calls >= 1
    assert failing_session.closed is True


def test_github_poll_database_commit_failure_returns_503_and_rolls_back(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failing_session = _IsolatedPollSession(
        fail_on_commit=OperationalError("INSERT", {}, Exception("disk full"))
    )

    async def override_failing_db():
        try:
            yield failing_session
        finally:
            await failing_session.close()

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id="202",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Repo",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": [],
                "languages": ["Python"],
                "readme": "# Repo",
                "recent_commits": ["Init"],
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)
    client.app.dependency_overrides[get_db] = override_failing_db
    settings.GITHUB_REPOSITORIES = ["octocat/hello-world"]

    response = client.post(
        "/api/v1/internal/poll/github",
        headers=isolated_poll_env["headers"],
    )
    assert response.status_code == 503
    assert failing_session.rollback_calls >= 1
    assert failing_session.closed is True


def test_github_poll_with_mocked_http_connector_pipeline(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    End-to-end integration test mocking GitHub HTTP responses via httpx.MockTransport
    to verify GitHubAppAuth -> GitHubConnector -> GitHubAgent -> ApprovalService -> pending_changes.
    """
    session: _IsolatedPollSession = isolated_poll_env["session"]
    settings.GITHUB_REPOSITORIES = ["octocat/nova-demo"]

    ephemeral_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ephemeral_pem = ephemeral_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    intercepted_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        intercepted_paths.append(path)
        if request.method == "POST" and path == "/app/installations/998877/access_tokens":
            auth_header = request.headers.get("authorization", "")
            assert auth_header.startswith("Bearer ")
            return httpx.Response(
                201,
                json={
                    "token": "ghs_mock_installation_token",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            )
        assert request.headers.get("authorization") == "Bearer ghs_mock_installation_token"
        if path == "/repos/octocat/nova-demo":
            return httpx.Response(
                200,
                json={
                    "id": 999,
                    "name": "nova-demo",
                    "full_name": "octocat/nova-demo",
                    "description": "Demo repo fetched over mocked HTTP",
                    "html_url": "https://github.com/octocat/nova-demo",
                    "topics": ["portfolio", "fastapi"],
                    "default_branch": "main",
                    "pushed_at": "2026-12-07T12:00:00Z",
                },
            )
        if path == "/repos/octocat/nova-demo/readme":
            return httpx.Response(200, text="# NOVA Demo\nBuilt with FastAPI.")
        if path == "/repos/octocat/nova-demo/languages":
            return httpx.Response(200, json={"Python": 12000})
        if path == "/repos/octocat/nova-demo/commits":
            return httpx.Response(200, json=[{"commit": {"message": "Initial commit"}}])
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.connectors.github.httpx.AsyncClient", mock_async_client)
    monkeypatch.setattr("app.connectors.github_auth.httpx.AsyncClient", mock_async_client)

    isolated_app_auth = GitHubAppAuth(
        app_id="123456",
        private_key=ephemeral_pem,
        installation_id="998877",
    )
    connector = GitHubConnector(token="mock_pat_for_test", app_auth=isolated_app_auth)
    monkeypatch.setattr(github_connector, "fetch_repository", connector.fetch_repository)

    response = client.post(
        "/api/v1/internal/poll/github",
        headers=isolated_poll_env["headers"],
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["proposals_queued"] == 1
    assert "/app/installations/998877/access_tokens" in intercepted_paths
    assert "/repos/octocat/nova-demo" in intercepted_paths
    assert len(session.pending) == 1
    saved = next(iter(session.pending.values()))
    assert saved.diff["slug"] == "nova-demo"
    assert saved.diff["github_repo_url"] == "https://github.com/octocat/nova-demo"
    assert saved.decision is None
    assert len(session.projects) == 0


def test_github_poll_sanitizes_errors_and_never_exposes_secrets(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.GITHUB_REPOSITORIES = ["octocat/secret-fetch-fail", "octocat/gemini-fail"]
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "AIzaConfiguredSecretKey987654")
    secret_gh_token = "ghp_FakeGitHubToken123456"

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        if repo == "secret-fetch-fail":
            req = httpx.Request("GET", f"https://user:{secret_gh_token}@api.github.com/repos/octocat/secret-fetch-fail?access_token={secret_gh_token}")
            raise httpx.ReadTimeout(f"timeout with Bearer {secret_gh_token}", request=req)
        return RawItem(
            external_id="555",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Repo",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": [],
                "languages": ["Python"],
                "readme": "# Repo",
                "recent_commits": ["Init"],
                "latest_commit_sha": "aaa111",
            },
        )

    async def failing_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        raise RuntimeError(
            "Upstream error calling https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent?key=AIzaConfiguredSecretKey987654"
        )

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)
    monkeypatch.setattr(gemini_client, "generate_json", failing_generate_json)

    response = client.post(
        "/api/v1/internal/poll/github",
        headers=isolated_poll_env["headers"],
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "failed"
    assert len(data["results"]) == 2

    fetch_err = data["results"][0]["error"]
    agent_err = data["results"][1]["error"]
    assert "ReadTimeout" in fetch_err
    assert secret_gh_token not in fetch_err
    assert "AIzaConfiguredSecretKey987654" not in agent_err
    assert "[REDACTED]" in agent_err


def test_rejected_proposal_not_requeued_for_unchanged_source_but_new_update_queues(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session: _IsolatedPollSession = isolated_poll_env["session"]
    settings.GITHUB_REPOSITORIES = ["octocat/evolving-repo"]
    current_sha = "1111111111111111111111111111111111111111"
    current_commit_msg = "Initial release"

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id="777",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Evolving repo",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": ["ai"],
                "languages": ["Python"],
                "readme": "# Evolving Repo",
                "recent_commits": [current_commit_msg],
                "latest_commit_sha": current_sha,
                "pushed_at": "2026-12-08T10:00:00Z",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)

    # 1. First poll queues proposal for sha 1111...
    r1 = client.post("/api/v1/internal/poll/github", headers=isolated_poll_env["headers"])
    assert r1.status_code == 200
    assert r1.json()["proposals_queued"] == 1
    assert len(session.pending) == 1
    first_proposal = next(iter(session.pending.values()))
    assert first_proposal.proposal_key == "github:octocat/evolving-repo"
    assert first_proposal.source_version == f"sha:{current_sha}"

    # 2. Admin rejects the proposal (Connector row is absent, so last_synced_at is None)
    first_proposal.decision = "rejected"
    first_proposal.reviewed_at = datetime.now(UTC)

    # 3. Repeated poll with identical source data must NOT requeue rejected proposal
    r2 = client.post("/api/v1/internal/poll/github", headers=isolated_poll_env["headers"])
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["status"] == "success"
    assert d2["proposals_queued"] == 0
    assert d2["results"][0]["status"] == "skipped_rejected"
    assert len(session.pending) == 1

    # 4. Genuinely new repository commit arrives -> creates a new PendingChange proposal
    current_sha = "2222222222222222222222222222222222222222"
    current_commit_msg = "Major feature v2"
    r3 = client.post("/api/v1/internal/poll/github", headers=isolated_poll_env["headers"])
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["status"] == "success"
    assert d3["proposals_queued"] == 1
    assert d3["results"][0]["status"] == "queued"
    assert len(session.pending) == 2


class _SharedConcurrentStore:
    """Simulates a PostgreSQL database enforcing uq_pending_changes_open_proposal_key."""

    def __init__(self, *, use_postgres_dialect: bool = False) -> None:
        self.pending: dict[UUID, PendingChange] = {}
        self.projects: dict[UUID, Project] = {}
        self.connectors: dict[str, Connector] = {}
        self.webhook_payloads: dict[str, GitHubWebhookPayload] = {}
        self.webhook_deliveries: dict[UUID, GitHubWebhookDelivery] = {}
        self.advisory_locks_called: list[int] = []
        self.use_postgres_dialect = use_postgres_dialect
        self.integrity_errors_raised = 0


class _DialectStub:
    def __init__(self, name: str) -> None:
        self.name = name


class _BindStub:
    def __init__(self, name: str) -> None:
        self.dialect = _DialectStub(name)


class _ConcurrentPollSession:
    """AsyncSession supporting staged commits, partial unique index IntegrityError, and rollback."""

    def __init__(self, store: _SharedConcurrentStore) -> None:
        self.store = store
        self._staged: list[Any] = []

    def get_bind(self) -> Any:
        if self.store.use_postgres_dialect:
            return _BindStub("postgresql")
        return None

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        self._staged.append(obj)

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql_text = str(stmt)
        if "pg_advisory_xact_lock" in sql_text:
            self.store.advisory_locks_called.append((params or {}).get("lock_id", 0))
            return _FakeResult([])

        descs = getattr(stmt, "column_descriptions", [])
        entity = descs[0].get("entity") if descs else None
        table = getattr(entity, "__tablename__", "")

        if table == "pending_changes":
            return _FakeResult(
                [p for p in self.store.pending.values() if p.entity_type == "project"]
            )
        if table == "projects":
            return _FakeResult(list(self.store.projects.values()))
        if table == "connectors":
            gh = self.store.connectors.get("github")
            return _FakeResult([gh] if gh is not None else [])
        return _FakeResult([])

    async def commit(self) -> None:
        await asyncio.sleep(0)
        for obj in self._staged:
            if isinstance(obj, PendingChange) and obj.decision is None and obj.proposal_key:
                for existing in self.store.pending.values():
                    if (
                        existing.decision is None
                        and existing.entity_type == obj.entity_type
                        and existing.proposal_key == obj.proposal_key
                    ):
                        self.store.integrity_errors_raised += 1
                        raise IntegrityError(
                            "INSERT",
                            {},
                            Exception(
                                'duplicate key value violates unique constraint "uq_pending_changes_open_proposal_key"'
                            ),
                        )
        for obj in self._staged:
            if isinstance(obj, PendingChange):
                self.store.pending[obj.id] = obj
            elif isinstance(obj, Project):
                self.store.projects[obj.id] = obj
        self._staged.clear()

    async def rollback(self) -> None:
        self._staged.clear()

    async def refresh(self, obj: Any) -> None:
        if getattr(obj, "created_at", None) is None and hasattr(obj, "created_at"):
            obj.created_at = datetime.now(UTC)


@pytest.mark.asyncio
async def test_concurrent_polling_cannot_create_duplicate_proposals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _SharedConcurrentStore(use_postgres_dialect=True)
    session_a = _ConcurrentPollSession(store)
    session_b = _ConcurrentPollSession(store)

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        await asyncio.sleep(0.01)
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": f"Concurrent repo {repo}",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": ["concurrency"],
                "languages": ["Python"],
                "readme": "# Concurrent Repo",
                "recent_commits": ["Init"],
                "latest_commit_sha": f"sha-{repo}-v1",
            },
        )

    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        await asyncio.sleep(0.01)
        return {
            "title": "Concurrent Repo",
            "short_description": "Summary",
            "long_description": "Details",
            "tech_stack": ["Python"],
            "ai_rationale": "Concurrent poll test",
        }

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)
    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)

    repos = ["octocat/shared-repo", "octocat/other-repo"]
    res_a, res_b = await asyncio.gather(
        poll_configured_github_repositories(session_a, repositories=repos),
        poll_configured_github_repositories(session_b, repositories=repos),
    )

    assert res_a.status == "success"
    assert res_b.status == "success"
    assert res_a.proposals_queued + res_b.proposals_queued == 2
    assert res_a.proposals_skipped_duplicate + res_b.proposals_skipped_duplicate == 2
    assert len(store.pending) == 2
    assert len(store.advisory_locks_called) >= 2


@pytest.mark.asyncio
async def test_integrity_error_conflict_recovery_returns_existing_without_losing_other_repos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Simulates two independent workers racing past advisory/in-process locks and colliding
    on the database partial unique index (uq_pending_changes_open_proposal_key).
    """
    from app.schemas.models import PendingChangeCreate
    from app.services.approval import ApprovalService

    store = _SharedConcurrentStore(use_postgres_dialect=False)
    preexisting = PendingChange(
        id=uuid4(),
        agent="github_agent",
        entity_type="project",
        entity_id=None,
        proposal_key="github:octocat/race-repo",
        source_version="sha:abc",
        diff={"slug": "race-repo", "title": "Race Repo"},
        ai_rationale="Inserted by winning worker",
        decision=None,
        created_at=datetime.now(UTC),
    )

    class _RaceSession(_ConcurrentPollSession):
        def __init__(self, s: _SharedConcurrentStore) -> None:
            super().__init__(s)
            self._first_execute = True

        async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
            # First pre-check sees empty table (simulating TOCTOU race before winner committed),
            # then winner commits before our commit(), triggering IntegrityError recovery.
            if self._first_execute:
                self._first_execute = False
                return _FakeResult([])
            return await super().execute(stmt, params)

        async def commit(self) -> None:
            self.store.pending[preexisting.id] = preexisting
            await super().commit()

    race_session = _RaceSession(store)
    result = await ApprovalService.propose_change(
        PendingChangeCreate(
            agent="github_agent",
            entity_type="project",
            proposal_key="github:octocat/race-repo",
            source_version="sha:abc",
            diff={"slug": "race-repo", "title": "Race Repo"},
            ai_rationale="Losing worker proposal",
        ),
        db=race_session,
    )

    assert store.integrity_errors_raised == 1
    assert result["duplicate_skipped"] is True
    assert result["id"] == preexisting.id
    assert len(store.pending) == 1


def test_polling_and_webhook_coordinate_to_prevent_duplicate_proposals(
    client: TestClient,
    isolated_poll_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session: _IsolatedPollSession = isolated_poll_env["session"]
    webhook_secret = secrets.token_hex(16)
    original_wh_secret = settings.GITHUB_WEBHOOK_SECRET
    settings.GITHUB_WEBHOOK_SECRET = webhook_secret
    settings.GITHUB_REPOSITORIES = ["octocat/webhook-sync-repo"]

    commit_sha = "abcdef1234567890abcdef1234567890abcdef12"

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id="888",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Synced via both webhook and poll",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": ["sync"],
                "languages": ["Python"],
                "readme": "# Sync Repo",
                "recent_commits": ["Add webhook coordination"],
                "latest_commit_sha": commit_sha,
                "pushed_at": "2026-12-08T12:00:00Z",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)

    def _post_webhook(after_sha: str, commit_msg: str):
        body = json.dumps(
            {
                "ref": "refs/heads/main",
                "after": after_sha,
                "repository": {
                    "name": "webhook-sync-repo",
                    "full_name": "octocat/webhook-sync-repo",
                    "description": "Synced via both webhook and poll",
                    "html_url": "https://github.com/octocat/webhook-sync-repo",
                    "default_branch": "main",
                    "language": "Python",
                    "topics": ["sync"],
                    "pushed_at": "2026-12-08T12:00:00Z",
                },
                "commits": [{"id": after_sha, "message": commit_msg}],
            }
        ).encode("utf-8")
        sig = "sha256=" + hmac.new(webhook_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return client.post(
            "/api/v1/webhooks/github",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": str(uuid4()),
                "X-Hub-Signature-256": sig,
            },
        )

    try:
        # 1. Webhook creates proposal for commit_sha
        wh_resp = _post_webhook(commit_sha, "Add webhook coordination")
        assert wh_resp.status_code == 200
        assert wh_resp.json()["status"] == "queued_for_approval"
        assert len(session.pending) == 1

        # 2. Scheduled poll runs for the same repo/commit -> must skip as duplicate
        poll_resp = client.post("/api/v1/internal/poll/github", headers=isolated_poll_env["headers"])
        assert poll_resp.status_code == 200
        poll_data = poll_resp.json()
        assert poll_data["proposals_queued"] == 0
        assert poll_data["proposals_skipped_duplicate"] == 1
        assert poll_data["results"][0]["status"] == "skipped_duplicate"
        assert len(session.pending) == 1

        # 3. Reject the webhook proposal -> subsequent poll for same commit must skip as skipped_rejected
        existing_row = next(iter(session.pending.values()))
        existing_row.decision = "rejected"
        existing_row.reviewed_at = datetime.now(UTC)

        poll_after_reject = client.post("/api/v1/internal/poll/github", headers=isolated_poll_env["headers"])
        assert poll_after_reject.status_code == 200
        assert poll_after_reject.json()["results"][0]["status"] == "skipped_rejected"
        assert len(session.pending) == 1

        # 4. New commit arrives via webhook -> creates a fresh proposal
        new_sha = "fedcba0987654321fedcba0987654321fedcba09"
        commit_sha = new_sha
        wh_resp_2 = _post_webhook(new_sha, "New feature commit")
        assert wh_resp_2.status_code == 200
        assert wh_resp_2.json()["status"] == "queued_for_approval"
        assert len(session.pending) == 2
        assert len(session.webhook_payloads) == 2
        assert all(p.status == "processed" and p.lease_token is None for p in session.webhook_payloads.values())
    finally:
        settings.GITHUB_WEBHOOK_SECRET = original_wh_secret


class _ExpiringORMObject:
    """Proxy simulating SQLAlchemy ORM attribute expiration after db.rollback()."""

    def __init__(self, obj: Any) -> None:
        object.__setattr__(self, "_obj", obj)
        object.__setattr__(self, "_expired", False)

    def expire(self) -> None:
        object.__setattr__(self, "_expired", True)

    def __getattr__(self, name: str) -> Any:
        if object.__getattribute__(self, "_expired"):
            raise RuntimeError(f"MissingGreenlet simulation: accessed expired attribute '{name}' after rollback")
        return getattr(object.__getattribute__(self, "_obj"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if object.__getattribute__(self, "_expired"):
            raise RuntimeError(f"MissingGreenlet simulation: mutated expired attribute '{name}' after rollback")
        setattr(object.__getattribute__(self, "_obj"), name, value)


@pytest.mark.asyncio
async def test_multi_repo_poll_survives_integrity_error_and_simulated_rollback_expiration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Repo 1 encounters a concurrent unique-constraint IntegrityError triggering db.rollback(),
    which expires all previously loaded ORM instances. Repo 2 must still succeed and Connector
    last_synced_at must still update via explicit SQL UPDATE without MissingGreenlet.
    """
    existing_project = Project(
        id=uuid4(),
        slug="repo-two",
        title="Existing Repo Two",
        source="github",
        github_repo_url="https://github.com/octocat/repo-two",
        status="published",
    )
    connector_row = Connector(id=uuid4(), platform="github", enabled=True, last_synced_at=None)
    winning_repo1 = PendingChange(
        id=uuid4(),
        agent="github_agent",
        entity_type="project",
        entity_id=None,
        proposal_key="github:octocat/repo-one",
        source_version="sha:repo1-sha",
        diff={"slug": "repo-one", "title": "Repo One"},
        ai_rationale="Inserted concurrently by another worker",
        decision=None,
        created_at=datetime.now(UTC),
    )

    class _RollbackExpiringSession:
        def __init__(self) -> None:
            self.pending: dict[UUID, PendingChange] = {}
            self.projects: dict[UUID, Project] = {existing_project.id: existing_project}
            self.connector = connector_row
            self.loaded_proxies: list[_ExpiringORMObject] = []
            self.staged: list[Any] = []
            self.repo1_conflict_injected = False
            self.rollback_calls = 0

        def add(self, obj: Any) -> None:
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            self.staged.append(obj)

        async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
            stmt_table = getattr(getattr(stmt, "table", None), "name", "")
            if stmt_table == "connectors":
                compiled = stmt.compile().params
                for k, v in compiled.items():
                    if "last_synced_at" in k:
                        self.connector.last_synced_at = v
                        break
                return _FakeResult([])

            descs = getattr(stmt, "column_descriptions", [])
            entity = descs[0].get("entity") if descs else None
            table = getattr(entity, "__tablename__", "")
            if table == "pending_changes":
                proxies = [_ExpiringORMObject(p) for p in self.pending.values()]
                self.loaded_proxies.extend(proxies)
                return _FakeResult(proxies)
            if table == "projects":
                proxies = [_ExpiringORMObject(p) for p in self.projects.values()]
                self.loaded_proxies.extend(proxies)
                return _FakeResult(proxies)
            if table == "connectors":
                proxy = _ExpiringORMObject(self.connector)
                self.loaded_proxies.append(proxy)
                return _FakeResult([proxy])
            return _FakeResult([])

        async def commit(self) -> None:
            for obj in self.staged:
                if (
                    isinstance(obj, PendingChange)
                    and obj.proposal_key == "github:octocat/repo-one"
                    and not self.repo1_conflict_injected
                ):
                    self.repo1_conflict_injected = True
                    self.pending[winning_repo1.id] = winning_repo1
                    raise IntegrityError(
                        "INSERT",
                        {},
                        Exception('duplicate key value violates unique constraint "uq_pending_changes_open_proposal_key"'),
                    )
            for obj in self.staged:
                if isinstance(obj, PendingChange):
                    self.pending[obj.id] = obj
            self.staged.clear()

        async def rollback(self) -> None:
            self.rollback_calls += 1
            self.staged.clear()
            for proxy in self.loaded_proxies:
                proxy.expire()

        async def refresh(self, obj: Any) -> None:
            if getattr(obj, "created_at", None) is None and hasattr(obj, "created_at"):
                obj.created_at = datetime.now(UTC)

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": f"Desc for {repo}",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": [],
                "languages": ["Python"],
                "readme": f"# {repo}",
                "recent_commits": ["Init"],
                "latest_commit_sha": f"{repo}-sha",
            },
        )

    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        return {
            "title": "Repo Title",
            "short_description": "Summary",
            "long_description": "Details",
            "tech_stack": ["Python"],
            "ai_rationale": "Test rationale",
        }

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)
    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)

    session = _RollbackExpiringSession()
    summary = await poll_configured_github_repositories(
        session,
        repositories=["octocat/repo-one", "octocat/repo-two"],
    )

    assert summary.status == "success"
    assert summary.repositories_attempted == 2
    assert summary.repositories_succeeded == 2
    assert summary.repositories_failed == 0
    assert summary.results[0].status == "skipped_duplicate"
    assert summary.results[0].proposal_id == str(winning_repo1.id)
    assert summary.results[1].status == "queued"
    assert session.rollback_calls == 1
    assert session.connector.last_synced_at is not None
    repo2_pending = next(p for p in session.pending.values() if p.proposal_key == "github:octocat/repo-two")
    assert repo2_pending.entity_id == existing_project.id


@pytest.mark.asyncio
async def test_non_unique_integrity_error_is_never_swallowed_even_if_open_row_exists() -> None:
    """NOT NULL / FK / CHECK / other IntegrityErrors must roll back and propagate."""
    from app.schemas.models import PendingChangeCreate
    from app.services.approval import ApprovalService

    class _PgOrigStub(Exception):
        def __init__(self, sqlstate: str, constraint_name: str | None = None) -> None:
            super().__init__("constraint failure")
            self.sqlstate = sqlstate
            self.constraint_name = constraint_name

    store = _SharedConcurrentStore()
    winning = PendingChange(
        id=uuid4(),
        agent="github_agent",
        entity_type="project",
        proposal_key="github:octocat/not-null-repo",
        source_version="sha:1",
        diff={"slug": "not-null-repo"},
        ai_rationale="Existing open row",
        decision=None,
        created_at=datetime.now(UTC),
    )

    class _NonUniqueErrorSession(_ConcurrentPollSession):
        def __init__(self, s: _SharedConcurrentStore) -> None:
            super().__init__(s)
            self._precheck = True

        async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
            if self._precheck:
                self._precheck = False
                return _FakeResult([])
            return await super().execute(stmt, params)

        async def commit(self) -> None:
            self.store.pending[winning.id] = winning
            raise IntegrityError("INSERT", {}, _PgOrigStub("23502", None))

    session = _NonUniqueErrorSession(store)
    with pytest.raises(IntegrityError):
        await ApprovalService.propose_change(
            PendingChangeCreate(
                agent="github_agent",
                entity_type="project",
                proposal_key="github:octocat/not-null-repo",
                source_version="sha:1",
                diff={"slug": "not-null-repo"},
                ai_rationale="Valid",
            ),
            db=session,
        )


@pytest.mark.asyncio
async def test_exact_unique_constraint_recovery_reraises_when_no_winning_row_found() -> None:
    """If uq_pending_changes_open_proposal_key fails but no winning row exists, re-raise."""
    from app.schemas.models import PendingChangeCreate
    from app.services.approval import ApprovalService

    class _PgUniqueOrig(Exception):
        sqlstate = "23505"
        constraint_name = "uq_pending_changes_open_proposal_key"

    class _MissingWinnerSession(_ConcurrentPollSession):
        async def commit(self) -> None:
            raise IntegrityError("INSERT", {}, _PgUniqueOrig("unique violation"))

    session = _MissingWinnerSession(_SharedConcurrentStore())
    with pytest.raises(IntegrityError):
        await ApprovalService.propose_change(
            PendingChangeCreate(
                agent="github_agent",
                entity_type="project",
                proposal_key="github:octocat/ghost-repo",
                source_version="sha:1",
                diff={"slug": "ghost-repo"},
                ai_rationale="Valid",
            ),
            db=session,
        )


@pytest.mark.asyncio
async def test_legacy_null_proposal_key_and_ambiguous_rows_handled_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    1. Identifiable legacy open row (proposal_key=None, diff.github_repo_url set) blocks duplicates
       both via poll pre-check and direct ApprovalService.propose_change calls.
    2. Ambiguous legacy open row (proposal_key=None, entity_id=None, no url/slug) is preserved
       and does not block valid new proposals.
    """
    from app.schemas.models import PendingChangeCreate
    from app.services.approval import ApprovalService

    session = _IsolatedPollSession()
    legacy_open = PendingChange(
        id=uuid4(),
        agent="github_agent",
        entity_type="project",
        entity_id=None,
        proposal_key=None,
        source_version=None,
        diff={
            "slug": "legacy-repo",
            "title": "Legacy Repo",
            "github_repo_url": "https://github.com/octocat/legacy-repo",
        },
        ai_rationale="Pre-migration open proposal",
        decision=None,
        created_at=datetime.now(UTC),
    )
    ambiguous_open = PendingChange(
        id=uuid4(),
        agent="content_agent",
        entity_type="project",
        entity_id=None,
        proposal_key=None,
        source_version=None,
        diff={"title": "Ambiguous Legacy Draft"},
        ai_rationale="Missing identifiers",
        decision=None,
        created_at=datetime.now(UTC),
    )
    session.pending[legacy_open.id] = legacy_open
    session.pending[ambiguous_open.id] = ambiguous_open

    # Direct ApprovalService call must not duplicate legacy_open
    direct_result = await ApprovalService.propose_change(
        PendingChangeCreate(
            agent="github_agent",
            entity_type="project",
            proposal_key="github:octocat/legacy-repo",
            source_version="sha:new",
            diff={"slug": "legacy-repo", "github_repo_url": "https://github.com/octocat/legacy-repo"},
            ai_rationale="Direct service call",
        ),
        db=session,
    )
    assert direct_result["duplicate_skipped"] is True
    assert direct_result["id"] == legacy_open.id

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": f"Desc for {repo}",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": [],
                "languages": ["Python"],
                "readme": f"# {repo}",
                "recent_commits": ["Init"],
                "latest_commit_sha": f"sha-{repo}",
            },
        )

    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        return {
            "title": "Brand New Repo",
            "short_description": "Summary",
            "long_description": "Details",
            "tech_stack": ["Python"],
            "ai_rationale": "New repo rationale",
        }

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)
    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)

    summary = await poll_configured_github_repositories(
        session,
        repositories=["octocat/legacy-repo", "octocat/brand-new-repo"],
    )
    assert summary.status == "success"
    assert summary.results[0].status == "skipped_duplicate"
    assert summary.results[0].proposal_id == str(legacy_open.id)
    assert summary.results[1].status == "queued"
    assert ambiguous_open.id in session.pending
    assert len(session.pending) == 3


@pytest.mark.asyncio
async def test_poll_watermark_captures_start_time_and_partial_failure_does_not_advance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    1. A commit pushed while a poll is in flight (pushed_at > poll_started_at) is NOT skipped on next poll.
    2. A partial failure leaves Connector.last_synced_at untouched.
    """
    session = _IsolatedPollSession()
    initial_sync = datetime(2026, 12, 8, 9, 0, 0, tzinfo=UTC)
    connector_row = Connector(id=uuid4(), platform="github", enabled=True, last_synced_at=initial_sync)
    session.add(connector_row)

    mid_poll_push_time: datetime | None = None
    fail_second = False
    commit_sha = "sha-initial"

    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        nonlocal mid_poll_push_time
        if repo == "broken-repo" and fail_second:
            raise RuntimeError("GitHub API error: 503")
        # Simulate another commit arriving right after repo is fetched while poll is still running
        await asyncio.sleep(0.02)
        if mid_poll_push_time is None:
            mid_poll_push_time = datetime.now(UTC)
        return RawItem(
            external_id="901",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Watermark repo",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": [],
                "languages": ["Python"],
                "readme": "# Watermark",
                "recent_commits": ["Init"],
                "latest_commit_sha": commit_sha,
                "pushed_at": mid_poll_push_time.isoformat(),
            },
        )

    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        await asyncio.sleep(0.02)
        return {
            "title": "Watermark Repo",
            "short_description": "Summary",
            "long_description": "Details",
            "tech_stack": ["Python"],
            "ai_rationale": "Watermark test",
        }

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)
    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)

    # 1. Partial failure must NOT advance last_synced_at
    fail_second = True
    partial = await poll_configured_github_repositories(
        session,
        repositories=["octocat/watermark-repo", "octocat/broken-repo"],
    )
    assert partial.status == "partial_failure"
    assert connector_row.last_synced_at == initial_sync

    # Approve the queued proposal so a new commit can be queued later
    only_pending = next(iter(session.pending.values()))
    only_pending.decision = "approved"

    # 2. Successful poll stores poll_started_at (earlier than mid_poll_push_time!)
    fail_second = False
    mid_poll_push_time = None
    commit_sha = "sha-poll-2"
    # Set pushed_at to initial_sync + 1 minute (< poll_started_at) for this clean run, then push mid-poll
    before_poll = datetime.now(UTC)

    async def fetch_during_clean_poll(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id="901",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Watermark repo",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": [],
                "languages": ["Python"],
                "readme": "# Watermark",
                "recent_commits": ["Commit 2"],
                "latest_commit_sha": "sha-poll-2",
                "pushed_at": (before_poll - timedelta(seconds=10)).isoformat(),
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", fetch_during_clean_poll)
    clean_res = await poll_configured_github_repositories(session, repositories=["octocat/watermark-repo"])
    assert clean_res.status == "success"
    stored_watermark = connector_row.last_synced_at
    assert stored_watermark >= before_poll

    # Approve Commit 2, then simulate a commit that landed at stored_watermark + 5ms (during the poll)
    for p in session.pending.values():
        p.decision = "approved"
    in_flight_push_dt = stored_watermark + timedelta(milliseconds=5)

    async def fetch_in_flight_commit(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id="901",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Watermark repo",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": [],
                "languages": ["Python"],
                "readme": "# Watermark",
                "recent_commits": ["In-flight commit"],
                "latest_commit_sha": "sha-in-flight",
                "pushed_at": in_flight_push_dt.isoformat(),
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", fetch_in_flight_commit)
    next_res = await poll_configured_github_repositories(session, repositories=["octocat/watermark-repo"])
    assert next_res.status == "success"
    assert next_res.proposals_queued == 1
    assert next_res.results[0].status == "queued"
