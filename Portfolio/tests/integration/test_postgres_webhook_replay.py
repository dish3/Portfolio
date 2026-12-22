"""
PostgreSQL Integration Tests for Persistent GitHub Webhook Replay Protection (Migration 003).

Tests run strictly against a disposable local/CI PostgreSQL instance via TEST_POSTGRES_URL.
Verifies:
- Schema constraints and indexes in github_webhook_payloads and github_webhook_deliveries
- Unique payload fingerprints and unique delivery IDs with multiple deliveries per fingerprint
- HTTP 409 conflict behavior and transaction rollback isolation
- Real multi-connection concurrent atomic claims (SELECT ... FOR UPDATE + ON CONFLICT)
- Transient 503 failure state release and safe retry recovery
- Lease expiration recovery and stale lease_token fencing
- Crash-after-proposal-commit recovery without duplicate pending_changes or live-table writes
"""

import asyncio
import hashlib
import hmac
import json
import secrets
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from app.connectors.base import RawItem
from app.connectors.github import github_connector
from app.core.config import settings
from app.core.database import get_db
from app.core.gemini_client import gemini_client
from app.main import app
from app.models.db_models import PendingChange, Project
from app.schemas.models import PendingChangeCreate
from app.services.approval import ApprovalService
from app.services.webhook_replay import (
    WebhookClaimDecision,
    WebhookLeaseLostError,
    claim_webhook_delivery,
    mark_webhook_failed,
    mark_webhook_ignored,
    mark_webhook_processed,
    persist_fenced_proposal,
    renew_webhook_lease,
)
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from tests.integration.conftest import execute_sql_script, split_sql_statements


def _sign_payload(secret: str, raw_body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _build_push_payload(
    *,
    repo_name: str = "replay-pg-repo",
    commit_sha: str = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
) -> dict[str, Any]:
    return {
        "ref": "refs/heads/main",
        "after": commit_sha,
        "repository": {
            "name": repo_name,
            "full_name": f"disha/{repo_name}",
            "description": "Integration test repository",
            "html_url": f"https://github.com/disha/{repo_name}",
            "default_branch": "main",
            "language": "Python",
            "topics": ["postgresql", "webhooks"],
        },
        "commits": [{"id": commit_sha, "message": "Test replay protection"}],
    }


@pytest.fixture
def pg_webhook_app(
    pg_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, Any]]:
    """Configures FastAPI app dependency overrides to use real disposable PostgreSQL sessions."""
    secret = secrets.token_hex(16)
    original_env = settings.ENVIRONMENT
    original_secret = settings.GITHUB_WEBHOOK_SECRET

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with pg_session_factory() as session:
            yield session

    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        return {
            "title": "Replay Protected Repo",
            "short_description": "PostgreSQL replay verified.",
            "long_description": "End-to-end PostgreSQL integration test repository.",
            "tech_stack": ["Python", "PostgreSQL"],
            "ai_rationale": "PostgreSQL integration test rationale.",
        }

    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)
    app.dependency_overrides[get_db] = override_get_db
    settings.ENVIRONMENT = "development"
    settings.GITHUB_WEBHOOK_SECRET = secret
    try:
        yield {"secret": secret, "session_factory": pg_session_factory}
    finally:
        settings.ENVIRONMENT = original_env
        settings.GITHUB_WEBHOOK_SECRET = original_secret
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_pg_webhook_replay_schema_constraints_and_indexes(
    pg_engine: AsyncEngine,
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Migration 003 tables, CHECK constraints, foreign key, and indexes enforce invariants."""
    async with pg_engine.connect() as conn:
        table_res = await conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' "
                "AND table_name IN ('github_webhook_payloads', 'github_webhook_deliveries')"
            )
        )
        assert {row[0] for row in table_res.fetchall()} == {
            "github_webhook_payloads",
            "github_webhook_deliveries",
        }

        idx_res = await conn.execute(
            text(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = 'public' "
                "AND tablename IN ('github_webhook_payloads', 'github_webhook_deliveries')"
            )
        )
        index_names = {row[0] for row in idx_res.fetchall()}
        assert {
            "idx_github_webhook_payloads_status_lease",
            "idx_github_webhook_payloads_active_lease_expires",
            "idx_github_webhook_deliveries_payload_sha256",
            "idx_github_webhook_deliveries_received_at",
        }.issubset(index_names)

    bad_statements = [
        # Invalid SHA-256 (uppercase / wrong length)
        (
            "INSERT INTO github_webhook_payloads "
            + "(payload_sha256, event_type, status, attempt_count) "
            + "VALUES ('NOT_A_VALID_SHA256', 'push', 'processed', 1)",
            {},
        ),
        # Invalid status
        (
            "INSERT INTO github_webhook_payloads "
            + "(payload_sha256, event_type, status, attempt_count) "
            + "VALUES (:sha, 'push', 'queued', 1)",
            {"sha": "a" * 64},
        ),
        # Negative attempt_count
        (
            "INSERT INTO github_webhook_payloads "
            + "(payload_sha256, event_type, status, attempt_count) "
            + "VALUES (:sha, 'push', 'processed', -1)",
            {"sha": "b" * 64},
        ),
        # processing without lease_token/lease_expires_at
        (
            "INSERT INTO github_webhook_payloads "
            + "(payload_sha256, event_type, status, attempt_count) "
            + "VALUES (:sha, 'push', 'processing', 1)",
            {"sha": "c" * 64},
        ),
        # processed retaining an active lease_token
        (
            "INSERT INTO github_webhook_payloads "
            + "(payload_sha256, event_type, status, attempt_count, lease_token, lease_expires_at) "
            + "VALUES (:sha, 'push', 'processed', 1, :lease, NOW() + INTERVAL '1 minute')",
            {"sha": "d" * 64, "lease": uuid4()},
        ),
        # Delivery referencing missing payload_sha256 (FK violation)
        (
            "INSERT INTO github_webhook_deliveries (delivery_id, payload_sha256) "
            + "VALUES (:did, :sha)",
            {"did": uuid4(), "sha": "f" * 64},
        ),
    ]

    for sql, params in bad_statements:
        async with pg_session_factory() as session:
            with pytest.raises(IntegrityError):
                await session.execute(text(sql), params)
                await session.commit()
            await session.rollback()


@pytest.mark.asyncio
async def test_pg_unique_fingerprints_multiple_deliveries_and_conflicts(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Multiple deliveries can map to one fingerprint while ID/event conflicts return conflicts."""
    sha_one = hashlib.sha256(b"payload-one").hexdigest()
    sha_two = hashlib.sha256(b"payload-two").hexdigest()
    delivery_a = uuid4()
    delivery_b = uuid4()

    async with pg_session_factory() as session:
        claim_a = await claim_webhook_delivery(
            session,
            delivery_id=delivery_a,
            payload_sha256=sha_one,
            event_type="push",
        )
        assert claim_a.decision == WebhookClaimDecision.CLAIMED
        assert claim_a.lease_token is not None
        assert await mark_webhook_processed(
            session,
            payload_sha256=sha_one,
            lease_token=claim_a.lease_token,
        )

    # Same delivery ID + same fingerprint -> DUPLICATE_DELIVERY
    async with pg_session_factory() as session:
        dup_id = await claim_webhook_delivery(
            session,
            delivery_id=delivery_a,
            payload_sha256=sha_one,
            event_type="push",
        )
        assert dup_id.decision == WebhookClaimDecision.DUPLICATE_DELIVERY

    # Different delivery ID + same fingerprint -> DUPLICATE_PAYLOAD mapped in deliveries
    async with pg_session_factory() as session:
        dup_body = await claim_webhook_delivery(
            session,
            delivery_id=delivery_b,
            payload_sha256=sha_one,
            event_type="push",
        )
        assert dup_body.decision == WebhookClaimDecision.DUPLICATE_PAYLOAD

    # Same delivery ID + different fingerprint -> CONFLICT_DELIVERY_MISMATCH, no orphaned sha_two
    async with pg_session_factory() as session:
        conflict_id = await claim_webhook_delivery(
            session,
            delivery_id=delivery_a,
            payload_sha256=sha_two,
            event_type="push",
        )
        assert conflict_id.decision == WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH
        await session.rollback()

    # Different delivery ID + same fingerprint + different event type -> CONFLICT_EVENT_TYPE_MISMATCH
    async with pg_session_factory() as session:
        conflict_event = await claim_webhook_delivery(
            session,
            delivery_id=uuid4(),
            payload_sha256=sha_one,
            event_type="ping",
        )
        assert conflict_event.decision == WebhookClaimDecision.CONFLICT_EVENT_TYPE_MISMATCH

    async with pg_session_factory() as session:
        delivery_count = await session.scalar(
            text("SELECT COUNT(*) FROM github_webhook_deliveries WHERE payload_sha256 = :sha"),
            {"sha": sha_one},
        )
        assert delivery_count == 2
        sha_two_count = await session.scalar(
            text("SELECT COUNT(*) FROM github_webhook_payloads WHERE payload_sha256 = :sha"),
            {"sha": sha_two},
        )
        assert sha_two_count == 0


@pytest.mark.asyncio
async def test_pg_concurrent_claims_and_http_single_fetch(
    pg_webhook_app: dict[str, Any],
    pg_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent PostgreSQL claims elect exactly one worker and block duplicate fetches."""
    # 1. Direct DB-level atomic claim race across 4 independent connections
    race_sha = hashlib.sha256(b"concurrent-db-race").hexdigest()

    async def try_claim() -> WebhookClaimDecision:
        async with pg_session_factory() as session:
            res = await claim_webhook_delivery(
                session,
                delivery_id=uuid4(),
                payload_sha256=race_sha,
                event_type="push",
            )
            return res.decision

    decisions = await asyncio.gather(*(try_claim() for _ in range(4)))
    assert decisions.count(WebhookClaimDecision.CLAIMED) == 1
    assert decisions.count(WebhookClaimDecision.ALREADY_PROCESSING) == 3

    # 2. Full HTTP concurrent webhook race backed by real PostgreSQL sessions
    fetch_count = 0
    fetch_started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def slow_pg_fetch(owner: str, repo: str) -> RawItem:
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
                "description": "Concurrent PG webhook repo",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": "b1b2b3b4b5b6b1b2b3b4b5b6b1b2b3b4b5b6b1b2",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", slow_pg_fetch)
    raw_body = json.dumps(
        _build_push_payload(
            repo_name="concurrent-pg-repo",
            commit_sha="b1b2b3b4b5b6b1b2b3b4b5b6b1b2b3b4b5b6b1b2",
        )
    ).encode("utf-8")
    sig = _sign_payload(pg_webhook_app["secret"], raw_body)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        async def second_request() -> httpx.Response:
            await fetch_started.wait()
            res = await ac.post(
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
            ac.post(
                "/api/v1/webhooks/github",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": str(uuid4()),
                    "X-Hub-Signature-256": sig,
                },
            ),
            second_request(),
        )

    assert fetch_count == 1
    assert first_res.status_code == 200
    assert first_res.json()["status"] == "queued_for_approval"
    assert second_res.status_code == 200
    assert second_res.json() == {
        "status": "ignored",
        "reason": "Webhook payload is already being processed.",
    }

    async with pg_session_factory() as session:
        pending_count = await session.scalar(select(func.count()).select_from(PendingChange))
        project_count = await session.scalar(select(func.count()).select_from(Project))
        assert pending_count == 1
        assert project_count == 0


@pytest.mark.asyncio
async def test_pg_transient_failure_and_retry(
    pg_webhook_app: dict[str, Any],
    pg_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient HTTP 503 failure persists 'failed' without a lease and succeeds on retry."""
    should_fail = True

    async def flaky_fetch(owner: str, repo: str) -> RawItem:
        if should_fail:
            raise RuntimeError("Upstream GitHub 503")
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Retry test",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": "c1c2c3c4c5c6c1c2c3c4c5c6c1c2c3c4c5c6c1c2",
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", flaky_fetch)
    raw_body = json.dumps(
        _build_push_payload(
            repo_name="retry-pg-repo",
            commit_sha="c1c2c3c4c5c6c1c2c3c4c5c6c1c2c3c4c5c6c1c2",
        )
    ).encode("utf-8")
    raw_sha = hashlib.sha256(raw_body).hexdigest()
    sig = _sign_payload(pg_webhook_app["secret"], raw_body)
    delivery_id = str(uuid4())

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        failed_res = await ac.post(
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

        async with pg_session_factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT status, attempt_count, lease_token, last_error_code "
                        "FROM github_webhook_payloads WHERE payload_sha256 = :sha"
                    ),
                    {"sha": raw_sha},
                )
            ).one()
            assert row.status == "failed"
            assert row.attempt_count == 1
            assert row.lease_token is None
            assert row.last_error_code == "github_fetch:RuntimeError"

        should_fail = False
        retry_res = await ac.post(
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

    async with pg_session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT status, attempt_count, lease_token, last_error_code "
                    "FROM github_webhook_payloads WHERE payload_sha256 = :sha"
                ),
                {"sha": raw_sha},
            )
        ).one()
        assert row.status == "processed"
        assert row.attempt_count == 2
        assert row.lease_token is None
        assert row.last_error_code is None


@pytest.mark.asyncio
async def test_pg_lease_expiry_recovery_and_stale_owner_fencing(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Expired leases are recoverable in PostgreSQL and stale lease tokens are strictly fenced."""
    sha = hashlib.sha256(b"lease-expiry-test").hexdigest()
    async with pg_session_factory() as session:
        worker1 = await claim_webhook_delivery(
            session,
            delivery_id=uuid4(),
            payload_sha256=sha,
            event_type="push",
        )
        assert worker1.decision == WebhookClaimDecision.CLAIMED
        assert worker1.lease_token is not None

    # Force lease expiration directly in PostgreSQL
    async with pg_session_factory() as session:
        await session.execute(
            text(
                "UPDATE github_webhook_payloads "
                "SET lease_expires_at = NOW() - INTERVAL '2 minutes' "
                "WHERE payload_sha256 = :sha"
            ),
            {"sha": sha},
        )
        await session.commit()

    async with pg_session_factory() as session:
        worker2 = await claim_webhook_delivery(
            session,
            delivery_id=uuid4(),
            payload_sha256=sha,
            event_type="push",
        )
        assert worker2.decision == WebhookClaimDecision.CLAIMED
        assert worker2.attempt_count == 2
        assert worker2.lease_token is not None
        assert worker2.lease_token != worker1.lease_token

    # Stale worker1 lease token cannot renew or finalize worker2's active lease
    async with pg_session_factory() as session:
        assert await renew_webhook_lease(
            session,
            payload_sha256=sha,
            lease_token=worker1.lease_token,
        ) is False
        assert await mark_webhook_processed(
            session,
            payload_sha256=sha,
            lease_token=worker1.lease_token,
        ) is False
        assert await mark_webhook_ignored(
            session,
            payload_sha256=sha,
            lease_token=worker1.lease_token,
        ) is False
        assert await mark_webhook_failed(
            session,
            payload_sha256=sha,
            lease_token=worker1.lease_token,
            error_code="stale:Worker",
        ) is False

    async with pg_session_factory() as session:
        assert await mark_webhook_processed(
            session,
            payload_sha256=sha,
            lease_token=worker2.lease_token,
        ) is True
        row = (
            await session.execute(
                text(
                    "SELECT status, attempt_count, lease_token, last_error_code "
                    "FROM github_webhook_payloads WHERE payload_sha256 = :sha"
                ),
                {"sha": sha},
            )
        ).one()
        assert row.status == "processed"
        assert row.attempt_count == 2
        assert row.lease_token is None
        assert row.last_error_code is None


@pytest.mark.asyncio
async def test_pg_crash_after_proposal_commit_recovery_no_duplicate_pending(
    pg_webhook_app: dict[str, Any],
    pg_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Stage C7: If worker crashes after ApprovalService commits a pending proposal while the
    payload lease is still 'processing', lease-expiry retry recovers without a second proposal.
    """
    commit_sha = "d1d2d3d4d5d6d1d2d3d4d5d6d1d2d3d4d5d6d1d2"
    repo_name = "crash-recovery-repo"
    raw_body = json.dumps(
        _build_push_payload(repo_name=repo_name, commit_sha=commit_sha)
    ).encode("utf-8")
    raw_sha = hashlib.sha256(raw_body).hexdigest()
    sig = _sign_payload(pg_webhook_app["secret"], raw_body)

    fetch_count = 0

    async def repo_fetch(owner: str, repo: str) -> RawItem:
        nonlocal fetch_count
        fetch_count += 1
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "Crash recovery repository",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": commit_sha,
            },
        )

    monkeypatch.setattr(github_connector, "fetch_repository", repo_fetch)

    # 1. Worker 1 claims delivery and commits a PendingChange before crashing mid-flight
    async with pg_session_factory() as session:
        claim = await claim_webhook_delivery(
            session,
            delivery_id=uuid4(),
            payload_sha256=raw_sha,
            event_type="push",
        )
        assert claim.decision == WebhookClaimDecision.CLAIMED

        proposed = await ApprovalService.propose_change(
            PendingChangeCreate(
                agent="github_agent",
                entity_type="project",
                diff={
                    "slug": repo_name,
                    "title": "Crash Recovery Repo",
                    "short_description": "Committed prior to crash.",
                    "long_description": "Crash recovery pending proposal.",
                    "tech_stack": ["Python"],
                    "github_repo_url": f"https://github.com/disha/{repo_name}",
                },
                ai_rationale="Committed before simulated crash.",
                proposal_key=f"github:disha/{repo_name}",
                source_version=f"sha:{commit_sha}",
            ),
            db=session,
        )
        initial_pending_id = UUID(str(proposed["id"]))

        # Expire the processing lease as if worker 1 died before mark_webhook_processed
        await session.execute(
            text(
                "UPDATE github_webhook_payloads "
                "SET lease_expires_at = :expired "
                "WHERE payload_sha256 = :sha"
            ),
            {"expired": datetime.now(UTC) - timedelta(minutes=3), "sha": raw_sha},
        )
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        # 2. Retry delivery recovers expired lease and completes without duplicating pending_changes
        recovery_res = await ac.post(
            "/api/v1/webhooks/github",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": str(uuid4()),
                "X-Hub-Signature-256": sig,
            },
        )
        assert recovery_res.status_code == 200
        recovery_json = recovery_res.json()
        assert recovery_json["status"] == "skipped_duplicate"
        assert recovery_json["proposal_id"] == str(initial_pending_id)
        assert fetch_count == 1

        # 3. Subsequent delivery is immediately deduplicated without touching GitHub
        replay_res = await ac.post(
            "/api/v1/webhooks/github",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": str(uuid4()),
                "X-Hub-Signature-256": sig,
            },
        )
        assert replay_res.status_code == 200
        assert replay_res.json() == {"status": "ignored", "reason": "Duplicate webhook payload."}
        assert fetch_count == 1

    async with pg_session_factory() as session:
        pending_count = await session.scalar(select(func.count()).select_from(PendingChange))
        project_count = await session.scalar(select(func.count()).select_from(Project))
        assert pending_count == 1
        assert project_count == 0
        payload_status = await session.scalar(
            text("SELECT status FROM github_webhook_payloads WHERE payload_sha256 = :sha"),
            {"sha": raw_sha},
        )
        assert payload_status == "processed"


@pytest.mark.asyncio
async def test_pg_migration_splitter_preserves_comments_quotes_and_dollar_blocks(
    pg_engine: AsyncEngine,
) -> None:
    """
    Task A regression: semicolons inside SQL comments, quoted strings/identifiers, and
    dollar-quoted blocks never split statements prematurely, and execute cleanly on PostgreSQL.
    """
    script = """
    -- Comment with semicolon; should not split here;
    /* Nested /* comment; still ignored; */ outer comment; */
    CREATE TEMP TABLE tmp_sql_splitter_test (
        id integer primary key,
        "col;quoted" text not null
    ) ON COMMIT DROP;
    INSERT INTO tmp_sql_splitter_test (id, "col;quoted")
    VALUES (1, 'semi;colon''quoted'), (2, E'escaped\\';semi');
    DO $blk$
    BEGIN
        INSERT INTO tmp_sql_splitter_test (id, "col;quoted")
        VALUES (3, $$nested;dollar$$);
    END;
    $blk$;
    -- Trailing comment only; ignored safely
    """
    statements = split_sql_statements(script)
    assert len(statements) == 3
    assert statements[0].startswith("CREATE TEMP TABLE tmp_sql_splitter_test")
    assert "'semi;colon''quoted'" in statements[1]
    assert "$blk$" in statements[2]

    for bad_sql in (
        "SELECT 'unterminated;",
        'SELECT "unterminated;',
        "/* unterminated; comment",
        "DO $$ BEGIN SELECT 1; END;",
    ):
        with pytest.raises(ValueError):
            split_sql_statements(bad_sql)

    async with pg_engine.begin() as conn:
        await execute_sql_script(conn, script)
        rows = (
            await conn.execute(
                text('SELECT id, "col;quoted" FROM tmp_sql_splitter_test ORDER BY id')
            )
        ).fetchall()
        assert [(r[0], r[1]) for r in rows] == [
            (1, "semi;colon'quoted"),
            (2, "escaped';semi"),
            (3, "nested;dollar"),
        ]


@pytest.mark.asyncio
async def test_pg_non_push_does_not_poison_push_while_push_blocks_non_push(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Task 1: Unseen non-push never reserves fingerprint; recorded push rejects non-push with conflict."""
    raw_sha = hashlib.sha256(b"pg-non-push-order").hexdigest()
    delivery_ping = uuid4()
    delivery_push = uuid4()

    # 1. Non-push arrives first -> IGNORED_NON_PUSH and zero DB records created
    async with pg_session_factory() as session:
        first_ping = await claim_webhook_delivery(
            session,
            delivery_id=delivery_ping,
            payload_sha256=raw_sha,
            event_type="ping",
        )
        assert first_ping.decision == WebhookClaimDecision.IGNORED_NON_PUSH

    async with pg_session_factory() as session:
        payload_cnt = await session.scalar(
            text("SELECT COUNT(*) FROM github_webhook_payloads WHERE payload_sha256 = :sha"),
            {"sha": raw_sha},
        )
        assert payload_cnt == 0

    # 2. Legitimate push arrives second -> claims and completes cleanly
    async with pg_session_factory() as session:
        push_claim = await claim_webhook_delivery(
            session,
            delivery_id=delivery_push,
            payload_sha256=raw_sha,
            event_type="push",
        )
        assert push_claim.decision == WebhookClaimDecision.CLAIMED
        assert push_claim.lease_token is not None
        assert await mark_webhook_processed(
            session,
            payload_sha256=raw_sha,
            lease_token=push_claim.lease_token,
        )

    # 3. Subsequent non-push replay with same body -> CONFLICT_EVENT_TYPE_MISMATCH / DELIVERY_MISMATCH
    async with pg_session_factory() as session:
        new_id_ping = await claim_webhook_delivery(
            session,
            delivery_id=uuid4(),
            payload_sha256=raw_sha,
            event_type="ping",
        )
        assert new_id_ping.decision == WebhookClaimDecision.CONFLICT_EVENT_TYPE_MISMATCH

    async with pg_session_factory() as session:
        reused_id_ping = await claim_webhook_delivery(
            session,
            delivery_id=delivery_push,
            payload_sha256=raw_sha,
            event_type="ping",
        )
        assert reused_id_ping.decision == WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH


@pytest.mark.asyncio
async def test_pg_worker_a_loses_lease_during_ai_fenced_at_proposal_persistence(
    pg_webhook_app: dict[str, Any],
    pg_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 4: Using independent PostgreSQL sessions, Worker A pauses during Gemini AI,
    Worker B acquires ownership after lease expiry, and Worker A is atomically fenced
    from persisting a proposal while Worker B completes cleanly.
    """
    commit_sha = "e1e2e3e4e5e6e1e2e3e4e5e6e1e2e3e4e5e6e1e2"
    repo_name = "pg-lease-fence-ai"
    raw_body = json.dumps(
        _build_push_payload(repo_name=repo_name, commit_sha=commit_sha)
    ).encode("utf-8")
    raw_sha = hashlib.sha256(raw_body).hexdigest()
    sig = _sign_payload(pg_webhook_app["secret"], raw_body)

    async def repo_fetch(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": "PG AI Lease Fence Repo",
                "html_url": f"https://github.com/{owner}/{repo}",
                "default_branch": "main",
                "latest_commit_sha": commit_sha,
            },
        )

    worker_a_in_ai = asyncio.Event()
    allow_worker_a_resume = asyncio.Event()
    worker_b_in_ai = asyncio.Event()
    allow_worker_b_resume = asyncio.Event()
    ai_calls = 0

    async def gated_pg_ai(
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
            "title": "PG Fenced Repo",
            "short_description": "PostgreSQL fenced persistence.",
            "long_description": "Verified atomic lease fencing before proposal commit.",
            "tech_stack": ["Python", "PostgreSQL"],
            "ai_rationale": "Atomic lease fencing integration test.",
        }

    monkeypatch.setattr(github_connector, "fetch_repository", repo_fetch)
    monkeypatch.setattr(gemini_client, "generate_json", gated_pg_ai)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        task_a = asyncio.create_task(
            ac.post(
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

        # Force Worker A's lease to expire in PostgreSQL while Worker A is paused in AI
        async with pg_session_factory() as session:
            lease_a = await session.scalar(
                text("SELECT lease_token FROM github_webhook_payloads WHERE payload_sha256 = :sha"),
                {"sha": raw_sha},
            )
            await session.execute(
                text(
                    "UPDATE github_webhook_payloads "
                    "SET lease_expires_at = NOW() - INTERVAL '2 minutes' "
                    "WHERE payload_sha256 = :sha"
                ),
                {"sha": raw_sha},
            )
            await session.commit()

        # Worker B reclaims the lease and pauses inside AI holding lease_b
        task_b = asyncio.create_task(
            ac.post(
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

        async with pg_session_factory() as session:
            row_mid = (
                await session.execute(
                    text(
                        "SELECT status, attempt_count, lease_token "
                        "FROM github_webhook_payloads WHERE payload_sha256 = :sha"
                    ),
                    {"sha": raw_sha},
                )
            ).one()
            assert row_mid.status == "processing"
            assert row_mid.attempt_count == 2
            assert row_mid.lease_token is not None and row_mid.lease_token != lease_a
            lease_b = row_mid.lease_token

        # Resume Worker A while Worker B still owns lease_b -> Worker A fenced with 503, 0 proposals
        allow_worker_a_resume.set()
        res_a = await task_a
        assert res_a.status_code == 503

        async with pg_session_factory() as session:
            pending_mid = await session.scalar(select(func.count()).select_from(PendingChange))
            assert pending_mid == 0
            row_after_a = (
                await session.execute(
                    text(
                        "SELECT status, attempt_count, lease_token "
                        "FROM github_webhook_payloads WHERE payload_sha256 = :sha"
                    ),
                    {"sha": raw_sha},
                )
            ).one()
            assert row_after_a.status == "processing"
            assert row_after_a.lease_token == lease_b

        # Let Worker B complete cleanly
        allow_worker_b_resume.set()
        res_b = await task_b
        assert res_b.status_code == 200
        assert res_b.json()["status"] == "queued_for_approval"

    async with pg_session_factory() as session:
        pending_final = await session.scalar(select(func.count()).select_from(PendingChange))
        project_final = await session.scalar(select(func.count()).select_from(Project))
        assert pending_final == 1
        assert project_final == 0
        payload_final = (
            await session.execute(
                text(
                    "SELECT status, attempt_count, lease_token "
                    "FROM github_webhook_payloads WHERE payload_sha256 = :sha"
                ),
                {"sha": raw_sha},
            )
        ).one()
        assert payload_final.status == "processed"
        assert payload_final.attempt_count == 2
        assert payload_final.lease_token is None


async def _observe_blocked_worker(
    observer_session: AsyncSession,
    *,
    holder_pid: int,
    expires_at: datetime,
) -> tuple[bool, bool]:
    """
    Observes whether another session in the current database is actively blocked in PostgreSQL
    on a lock held by `holder_pid`, and whether `clock_timestamp() < expires_at` at that instant.
    Rolling back at the end of each check ends the observer transaction so PostgreSQL refreshes
    its per-transaction pg_stat_activity snapshot on every poll iteration.
    """
    try:
        row = (
            await observer_session.execute(
                text(
                    "SELECT "
                    "  COUNT(*) AS blocked_count, "
                    "  COALESCE(BOOL_AND(clock_timestamp() < :expires_at), FALSE) AS lease_valid "
                    "FROM pg_stat_activity AS sa "
                    "WHERE sa.datname = current_database() "
                    "  AND sa.wait_event_type = 'Lock' "
                    "  AND CAST(:holder_pid AS integer) = ANY(pg_blocking_pids(sa.pid))"
                ),
                {"holder_pid": holder_pid, "expires_at": expires_at},
            )
        ).one()
        return (int(row.blocked_count or 0) >= 1, bool(row.lease_valid))
    finally:
        await observer_session.rollback()


@pytest.mark.asyncio
async def test_pg_persist_fenced_proposal_waits_for_lock_and_rejects_expired_lease(
    pg_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Task 3: Genuine PostgreSQL row-lock contention across lease expiration.
    Session 1 holds a non-mutating FOR UPDATE lock while an independent observer verifies
    Session 2 is blocked on Session 1's lock before lease expiry; after DB clock_timestamp()
    passes lease_expires_at and Session 1 releases its lock, waiting Session 2 evaluates
    post-lock clock_timestamp() and rejects with WebhookLeaseLostError before propose_change.
    """
    raw_sha = hashlib.sha256(b"pg-lock-wait-across-expiry").hexdigest()
    async with pg_session_factory() as setup_session:
        claim = await claim_webhook_delivery(
            setup_session,
            delivery_id=uuid4(),
            payload_sha256=raw_sha,
            event_type="push",
            lease_seconds=5,
        )
        assert claim.decision == WebhookClaimDecision.CLAIMED
        assert claim.lease_token is not None
        lease_token = claim.lease_token

    propose_called = False
    original_propose = ApprovalService.propose_change

    async def spy_propose_change(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal propose_called
        propose_called = True
        return await original_propose(*args, **kwargs)

    monkeypatch.setattr(ApprovalService, "propose_change", spy_propose_change)

    worker_started = asyncio.Event()

    async def run_waiting_worker() -> dict[str, Any]:
        async with pg_session_factory() as worker_session:
            worker_started.set()
            return await persist_fenced_proposal(
                worker_session,
                payload_sha256=raw_sha,
                lease_token=lease_token,
                proposal=PendingChangeCreate(
                    agent="github_agent",
                    entity_type="project",
                    proposal_key="github:disha/lock-wait-repo",
                    source_version="sha:lockwait",
                    diff={"slug": "lock-wait-repo", "title": "Should Not Persist"},
                    ai_rationale="Must be rejected after waiting past lease expiry.",
                ),
            )

    worker_task: asyncio.Task[dict[str, Any]] | None = None
    try:
        async with (
            pg_session_factory() as holder_session,
            pg_session_factory() as observer_session,
        ):
            holder_pid = await holder_session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(holder_pid, int)

            locked_row = (
                await holder_session.execute(
                    text(
                        "SELECT lease_token, lease_expires_at "
                        "FROM github_webhook_payloads WHERE payload_sha256 = :sha FOR UPDATE"
                    ),
                    {"sha": raw_sha},
                )
            ).one()
            assert locked_row.lease_token == lease_token
            expires_at = locked_row.lease_expires_at

            already_expired = await holder_session.scalar(
                text("SELECT clock_timestamp() >= :expires_at"),
                {"expires_at": expires_at},
            )
            assert already_expired is False

            worker_task = asyncio.create_task(run_waiting_worker())
            await asyncio.wait_for(worker_started.wait(), timeout=2.0)

            # Confirm worker_task is genuinely blocked on holder_pid's row lock BEFORE lease expiry.
            lock_observed = False
            observed_before_expiry = False
            for _ in range(80):
                blocked, lease_valid = await _observe_blocked_worker(
                    observer_session,
                    holder_pid=holder_pid,
                    expires_at=expires_at,
                )
                if blocked:
                    lock_observed = True
                    observed_before_expiry = lease_valid
                    break
                if worker_task.done():
                    break
                await asyncio.sleep(0.05)

            assert lock_observed is True
            assert observed_before_expiry is True
            assert not worker_task.done()

            # Hold the non-mutating FOR UPDATE lock until DB clock_timestamp() passes lease_expires_at.
            expired_while_locked = False
            for _ in range(100):
                is_expired = await holder_session.scalar(
                    text("SELECT clock_timestamp() > :expires_at"),
                    {"expires_at": expires_at},
                )
                if is_expired:
                    expired_while_locked = True
                    break
                await asyncio.sleep(0.1)

            assert expired_while_locked is True
            assert not worker_task.done()

            still_blocked, _ = await _observe_blocked_worker(
                observer_session,
                holder_pid=holder_pid,
                expires_at=expires_at,
            )
            assert still_blocked is True

            # Release lock without mutating lease_token.
            await holder_session.rollback()

        with pytest.raises(WebhookLeaseLostError):
            await asyncio.wait_for(worker_task, timeout=5.0)
    finally:
        if worker_task is not None and not worker_task.done():
            worker_task.cancel()
        if worker_task is not None:
            await asyncio.gather(worker_task, return_exceptions=True)

    assert propose_called is False
    async with pg_session_factory() as verify_session:
        pending_count = await verify_session.scalar(select(func.count()).select_from(PendingChange))
        assert pending_count == 0
        payload_row = (
            await verify_session.execute(
                text(
                    "SELECT status, lease_token FROM github_webhook_payloads "
                    "WHERE payload_sha256 = :sha"
                ),
                {"sha": raw_sha},
            )
        ).one()
        assert payload_row.status == "processing"
        assert payload_row.lease_token == lease_token


@pytest.mark.asyncio
async def test_pg_non_push_delivery_id_contract_reusable_until_push_claims(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """
    Task 4:
    A. Unseen non-push delivery ID A + fingerprint X, then push delivery ID A + Y -> push claims.
    B. Two unseen non-push payloads reusing delivery ID A2 -> both IGNORED_NON_PUSH, zero DB rows.
    """
    shared_delivery_a = uuid4()
    sha_x = hashlib.sha256(b"non-push-body-x").hexdigest()
    sha_y = hashlib.sha256(b"push-body-y").hexdigest()
    sha_z = hashlib.sha256(b"push-body-z").hexdigest()

    async with pg_session_factory() as session:
        res_non_push = await claim_webhook_delivery(
            session,
            delivery_id=shared_delivery_a,
            payload_sha256=sha_x,
            event_type="ping",
        )
        assert res_non_push.decision == WebhookClaimDecision.IGNORED_NON_PUSH

    async with pg_session_factory() as session:
        res_push = await claim_webhook_delivery(
            session,
            delivery_id=shared_delivery_a,
            payload_sha256=sha_y,
            event_type="push",
        )
        assert res_push.decision == WebhookClaimDecision.CLAIMED
        assert res_push.lease_token is not None
        assert await mark_webhook_processed(
            session,
            payload_sha256=sha_y,
            lease_token=res_push.lease_token,
        )

    # Recorded push delivery ID A cannot later be reused with fingerprint Z.
    async with pg_session_factory() as session:
        res_conflict = await claim_webhook_delivery(
            session,
            delivery_id=shared_delivery_a,
            payload_sha256=sha_z,
            event_type="push",
        )
        assert res_conflict.decision == WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH

    # Two unseen non-push requests reusing delivery ID A2 create no DB records.
    shared_delivery_a2 = uuid4()
    sha_np1 = hashlib.sha256(b"non-push-1").hexdigest()
    sha_np2 = hashlib.sha256(b"non-push-2").hexdigest()
    for np_sha, ev in ((sha_np1, "ping"), (sha_np2, "release")):
        async with pg_session_factory() as session:
            np_res = await claim_webhook_delivery(
                session,
                delivery_id=shared_delivery_a2,
                payload_sha256=np_sha,
                event_type=ev,
            )
            assert np_res.decision == WebhookClaimDecision.IGNORED_NON_PUSH

    async with pg_session_factory() as session:
        saved_deliveries = await session.scalar(
            text("SELECT COUNT(*) FROM github_webhook_deliveries WHERE delivery_id = :did"),
            {"did": shared_delivery_a2},
        )
        assert saved_deliveries == 0
