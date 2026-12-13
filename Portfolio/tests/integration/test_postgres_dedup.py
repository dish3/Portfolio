"""
Real PostgreSQL Integration Tests for Phase C2-D.

Requires a disposable local or CI PostgreSQL instance via TEST_POSTGRES_URL, e.g.:
  TEST_POSTGRES_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/nova_test
Never runs against Supabase/production databases.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from app.connectors.base import RawItem
from app.connectors.github import github_connector
from app.core.gemini_client import gemini_client
from app.models.db_models import Connector, PendingChange
from app.schemas.models import PendingChangeCreate
from app.services.approval import ApprovalService
from app.services.github_identity import advisory_lock_id
from app.services.github_polling import poll_configured_github_repositories
from conftest import apply_migration_002, create_pre_002_schema
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


@pytest.mark.asyncio
async def test_postgres_partial_unique_index_and_post_review_requeue(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with pg_session_factory() as session:
        first = PendingChange(
            agent="github_agent",
            entity_type="project",
            proposal_key="github:octocat/pg-demo",
            source_version="sha:111",
            diff={"slug": "pg-demo", "title": "PG Demo"},
            ai_rationale="Initial open proposal",
            decision=None,
        )
        session.add(first)
        await session.commit()

    # Direct second open insert with identical proposal_key must violate uq_pending_changes_open_proposal_key
    async with pg_session_factory() as session:
        dup = PendingChange(
            agent="github_agent",
            entity_type="project",
            proposal_key="github:octocat/pg-demo",
            source_version="sha:222",
            diff={"slug": "pg-demo", "title": "PG Demo Duplicate"},
            ai_rationale="Should fail unique index",
            decision=None,
        )
        session.add(dup)
        with pytest.raises(IntegrityError) as exc_info:
            await session.commit()
        assert "uq_pending_changes_open_proposal_key" in str(exc_info.value.orig)
        await session.rollback()

    # Mark first proposal rejected -> partial unique index now allows a genuinely new update
    async with pg_session_factory() as session:
        row = (await session.execute(select(PendingChange))).scalar_one()
        row.decision = "rejected"
        row.reviewed_at = datetime.now(UTC)
        await session.commit()

    async with pg_session_factory() as session:
        followup = PendingChange(
            agent="github_agent",
            entity_type="project",
            proposal_key="github:octocat/pg-demo",
            source_version="sha:222",
            diff={"slug": "pg-demo", "title": "PG Demo v2"},
            ai_rationale="New commit after rejection",
            decision=None,
        )
        session.add(followup)
        await session.commit()


@pytest.mark.asyncio
async def test_postgres_advisory_lock_lifetime_across_independent_sessions(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    lock_key = advisory_lock_id("project", "github:octocat/lock-test")
    events: list[str] = []
    session_a_acquired = asyncio.Event()

    async def worker_a() -> None:
        async with pg_session_factory() as session_a:
            await session_a.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})
            events.append("a_acquired")
            session_a_acquired.set()
            await asyncio.sleep(0.2)
            events.append("a_committing")
            await session_a.commit()

    async def worker_b() -> None:
        await session_a_acquired.wait()
        async with pg_session_factory() as session_b:
            await session_b.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})
            events.append("b_acquired")
            await session_b.commit()

    await asyncio.gather(worker_a(), worker_b())
    assert events == ["a_acquired", "a_committing", "b_acquired"]


@pytest.mark.asyncio
async def test_postgres_real_async_session_integrity_recovery_and_polling_continuation(
    pg_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with pg_session_factory() as setup_session:
        setup_session.add(Connector(platform="github", enabled=True, last_synced_at=None))
        await setup_session.commit()

    # Pre-insert an open row for repo-one AFTER polling loads its initial snapshots by racing in fake_generate_json
    async def fake_fetch_repository(owner: str, repo: str) -> RawItem:
        return RawItem(
            external_id=f"id-{repo}",
            platform="github",
            payload={
                "name": repo,
                "full_name": f"{owner}/{repo}",
                "description": f"Real PG test for {repo}",
                "html_url": f"https://github.com/{owner}/{repo}",
                "topics": ["postgres"],
                "languages": ["Python"],
                "readme": f"# {repo}",
                "recent_commits": ["Init"],
                "latest_commit_sha": f"sha-{repo}",
            },
        )

    race_inserted = False

    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        nonlocal race_inserted
        if "repo-one" in prompt and not race_inserted:
            race_inserted = True
            async with pg_session_factory() as racer_session:
                await ApprovalService.propose_change(
                    PendingChangeCreate(
                        agent="github_agent",
                        entity_type="project",
                        proposal_key="github:octocat/repo-one",
                        source_version="sha:sha-repo-one",
                        diff={"slug": "repo-one", "title": "Racer Winner"},
                        ai_rationale="Inserted concurrently by another Postgres session",
                    ),
                    db=racer_session,
                )
        return {
            "title": "Poll Result",
            "short_description": "Summary",
            "long_description": "Details",
            "tech_stack": ["Python"],
            "ai_rationale": "Real PG poll",
        }

    monkeypatch.setattr(github_connector, "fetch_repository", fake_fetch_repository)
    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)

    async with pg_session_factory() as poll_session:
        summary = await poll_configured_github_repositories(
            poll_session,
            repositories=["octocat/repo-one", "octocat/repo-two"],
        )

    assert summary.status == "success"
    assert summary.results[0].status == "skipped_duplicate"
    assert summary.results[1].status == "queued"

    async with pg_session_factory() as verify_session:
        rows = (await verify_session.execute(select(PendingChange))).scalars().all()
        assert len(rows) == 2
        conn = (await verify_session.execute(select(Connector).where(Connector.platform == "github"))).scalar_one()
        assert conn.last_synced_at is not None


@pytest.mark.asyncio
async def test_migration_002_executes_via_fixture_path_and_creates_indexes(
    pg_engine: AsyncEngine,
) -> None:
    """Regression test: migration 002 with PostgreSQL (?:www\\.) regex executes cleanly via raw driver SQL."""
    async with pg_engine.begin() as conn:
        await create_pre_002_schema(conn)
        await apply_migration_002(conn, run_twice=True)

        idx_res = await conn.execute(
            text(
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE tablename = 'pending_changes'
                  AND indexname IN ('uq_pending_changes_open_proposal_key', 'idx_pending_changes_proposal_lookup')
                ORDER BY indexname
                """
            )
        )
        indexes = {row[0]: row[1] for row in idx_res.fetchall()}

    assert "uq_pending_changes_open_proposal_key" in indexes
    assert "WHERE ((decision IS NULL) AND (proposal_key IS NOT NULL))" in indexes["uq_pending_changes_open_proposal_key"]
    assert "idx_pending_changes_proposal_lookup" in indexes

    async with pg_engine.begin() as conn:
        await conn.exec_driver_sql("drop table if exists pending_changes cascade;")
        await conn.exec_driver_sql("drop table if exists projects cascade;")
        await conn.exec_driver_sql("drop table if exists connectors cascade;")


@pytest.mark.asyncio
async def test_realistic_legacy_data_migration_and_post_migration_behavior(
    pg_engine: AsyncEngine,
) -> None:
    """
    Inserts representative pre-002 legacy pending_changes rows before running migration 002:
    - one unambiguous open GitHub repo proposal (www. + mixed case + .git + trailing slash)
    - duplicate open proposals for the same repository
    - a previously reviewed (rejected) proposal
    - an ambiguous row lacking entity_id and github_repo_url
    - proposals from two distinct repositories
    """
    async with pg_engine.begin() as conn:
        await create_pre_002_schema(conn)

        legacy_rows = [
            (
                "unambiguous_open",
                "github_agent",
                "project",
                json.dumps(
                    {
                        "slug": "unambiguous-repo",
                        "title": "Unambiguous Repo",
                        "github_repo_url": "https://www.github.com/OctoCat/Unambiguous-Repo.git/",
                    }
                ),
                "Unambiguous legacy open row",
                None,
            ),
            (
                "dup_open_1",
                "github_agent",
                "project",
                json.dumps(
                    {
                        "slug": "dup-legacy-repo",
                        "title": "Dup Legacy 1",
                        "github_repo_url": "https://github.com/octocat/dup-legacy-repo",
                    }
                ),
                "Legacy duplicate open 1",
                None,
            ),
            (
                "dup_open_2",
                "github_agent",
                "project",
                json.dumps(
                    {
                        "slug": "dup-legacy-repo",
                        "title": "Dup Legacy 2",
                        "github_repo_url": "https://github.com/octocat/dup-legacy-repo/",
                    }
                ),
                "Legacy duplicate open 2",
                None,
            ),
            (
                "reviewed_rejected",
                "github_agent",
                "project",
                json.dumps(
                    {
                        "slug": "reviewed-legacy",
                        "title": "Reviewed Legacy",
                        "github_repo_url": "https://github.com/octocat/reviewed-legacy",
                    }
                ),
                "Legacy rejected proposal",
                "rejected",
            ),
            (
                "ambiguous_open",
                "content_agent",
                "project",
                json.dumps({"title": "Ambiguous Draft Without Identity"}),
                "Ambiguous legacy row",
                None,
            ),
            (
                "distinct_alpha",
                "github_agent",
                "project",
                json.dumps(
                    {
                        "slug": "repo-alpha",
                        "title": "Repo Alpha",
                        "github_repo_url": "https://github.com/octocat/repo-alpha",
                    }
                ),
                "Distinct repo alpha",
                None,
            ),
            (
                "distinct_beta",
                "github_agent",
                "project",
                json.dumps(
                    {
                        "slug": "repo-beta",
                        "title": "Repo Beta",
                        "github_repo_url": "https://github.com/octocat/repo-beta",
                    }
                ),
                "Distinct repo beta",
                None,
            ),
        ]

        inserted_ids: dict[str, Any] = {}
        for label, agent, entity_type, diff_json, rationale, decision in legacy_rows:
            res = await conn.execute(
                text(
                    """
                    INSERT INTO pending_changes (agent, entity_type, entity_id, diff, ai_rationale, decision)
                    VALUES (:agent, :entity_type, NULL, CAST(:diff AS jsonb), :rationale, :decision)
                    RETURNING id
                    """
                ),
                {
                    "agent": agent,
                    "entity_type": entity_type,
                    "diff": diff_json,
                    "rationale": rationale,
                    "decision": decision,
                },
            )
            inserted_ids[label] = res.scalar_one()

        await apply_migration_002(conn, run_twice=True)

    session_factory = async_sessionmaker(
        bind=pg_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    try:
        async with session_factory() as session:
            all_rows = {
                row.id: row
                for row in (await session.execute(select(PendingChange))).scalars().all()
            }
            assert len(all_rows) == 7

            # Unambiguous open row was safely backfilled; source_version was NOT invented
            unambig = all_rows[inserted_ids["unambiguous_open"]]
            assert unambig.proposal_key == "github:octocat/unambiguous-repo"
            assert unambig.source_version is None

            # Conflicting open duplicates were preserved untouched (not deleted, not guessed)
            dup1 = all_rows[inserted_ids["dup_open_1"]]
            dup2 = all_rows[inserted_ids["dup_open_2"]]
            assert dup1.proposal_key is None
            assert dup2.proposal_key is None

            # Reviewed proposal was backfilled cleanly without inventing source_version
            reviewed = all_rows[inserted_ids["reviewed_rejected"]]
            assert reviewed.proposal_key == "github:octocat/reviewed-legacy"
            assert reviewed.source_version is None

            # Ambiguous row remained untouched
            ambig = all_rows[inserted_ids["ambiguous_open"]]
            assert ambig.proposal_key is None
            assert ambig.source_version is None

            # Distinct repositories received distinct keys
            assert all_rows[inserted_ids["distinct_alpha"]].proposal_key == "github:octocat/repo-alpha"
            assert all_rows[inserted_ids["distinct_beta"]].proposal_key == "github:octocat/repo-beta"

        # Verify partial unique index rejects a new open row for the backfilled unambiguous repo
        async with session_factory() as session:
            session.add(
                PendingChange(
                    agent="github_agent",
                    entity_type="project",
                    proposal_key="github:octocat/unambiguous-repo",
                    source_version="sha:new",
                    diff={"slug": "unambiguous-repo", "title": "Dup"},
                    ai_rationale="Should violate uq_pending_changes_open_proposal_key",
                    decision=None,
                )
            )
            with pytest.raises(IntegrityError) as exc_info:
                await session.commit()
            orig = exc_info.value.orig
            driver_exc = getattr(orig, "driver_exception", None) or getattr(orig, "__cause__", None)
            assert getattr(orig, "sqlstate", None) == "23505"
            assert getattr(driver_exc, "constraint_name", None) == "uq_pending_changes_open_proposal_key"
            await session.rollback()

        # Verify ApprovalService fallback matching blocks duplicating legacy NULL-key open duplicates
        async with session_factory() as session:
            dup_res = await ApprovalService.propose_change(
                PendingChangeCreate(
                    agent="github_agent",
                    entity_type="project",
                    proposal_key="github:octocat/dup-legacy-repo",
                    source_version="sha:new",
                    diff={
                        "slug": "dup-legacy-repo",
                        "github_repo_url": "https://github.com/octocat/dup-legacy-repo",
                    },
                    ai_rationale="Should match legacy open row",
                ),
                db=session,
            )
            assert dup_res["duplicate_skipped"] is True

        # Verify reviewed legacy repository CAN receive a genuinely new proposal
        async with session_factory() as session:
            new_after_review = await ApprovalService.propose_change(
                PendingChangeCreate(
                    agent="github_agent",
                    entity_type="project",
                    proposal_key="github:octocat/reviewed-legacy",
                    source_version="sha:fresh-commit",
                    diff={
                        "slug": "reviewed-legacy",
                        "github_repo_url": "https://github.com/octocat/reviewed-legacy",
                    },
                    ai_rationale="New commit after legacy rejection",
                ),
                db=session,
            )
            assert new_after_review.get("duplicate_skipped") is not True
            assert new_after_review["proposal_key"] == "github:octocat/reviewed-legacy"
            assert new_after_review["source_version"] == "sha:fresh-commit"
    finally:
        async with pg_engine.begin() as conn:
            await conn.exec_driver_sql("drop table if exists pending_changes cascade;")
            await conn.exec_driver_sql("drop table if exists projects cascade;")
            await conn.exec_driver_sql("drop table if exists connectors cascade;")


@pytest.mark.asyncio
async def test_postgres_real_sqlstate_unique_recovery_and_not_null_propagation(
    pg_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Forces a genuine PostgreSQL IntegrityError (23505 / uq_pending_changes_open_proposal_key)
    inside ApprovalService.propose_change to verify real asyncpg SQLSTATE/constraint recovery,
    and verifies a non-unique IntegrityError (23502 NOT NULL) propagates without recovery.
    """
    async with pg_session_factory() as seed_session:
        seed_session.add(
            PendingChange(
                agent="github_agent",
                entity_type="project",
                proposal_key="github:octocat/pg-race-real",
                source_version="sha:win",
                diff={"slug": "pg-race-real", "title": "Winner"},
                ai_rationale="Winning concurrent insert",
                decision=None,
            )
        )
        await seed_session.commit()

    # Bypass pre-check in ApprovalService.propose_change by returning empty rows on the first SELECT only
    async with pg_session_factory() as race_session:
        original_execute = race_session.execute
        skipped_first_select = False

        async def racing_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal skipped_first_select
            sql_str = str(stmt)
            if "FROM pending_changes" in sql_str and not skipped_first_select:
                skipped_first_select = True
                res = await original_execute(
                    select(PendingChange).where(PendingChange.proposal_key == "__never_match__")
                )
                return res
            return await original_execute(stmt, *args, **kwargs)

        monkeypatch.setattr(race_session, "execute", racing_execute)
        recovered = await ApprovalService.propose_change(
            PendingChangeCreate(
                agent="github_agent",
                entity_type="project",
                proposal_key="github:octocat/pg-race-real",
                source_version="sha:lose",
                diff={"slug": "pg-race-real", "title": "Loser"},
                ai_rationale="Should hit real Postgres 23505 and recover winning row",
            ),
            db=race_session,
        )
        assert recovered["duplicate_skipped"] is True
        assert recovered["skip_reason"] == "open_duplicate"
        assert recovered["diff"]["title"] == "Winner"

    # Now verify a real PostgreSQL NOT NULL IntegrityError (23502) inside ApprovalService.propose_change
    # is NOT swallowed even though an open row exists for the same proposal_key
    async with pg_session_factory() as err_session:
        original_err_execute = err_session.execute
        bypassed_precheck = False

        async def bypass_precheck_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal bypassed_precheck
            if "FROM pending_changes" in str(stmt) and not bypassed_precheck:
                bypassed_precheck = True
                return await original_err_execute(
                    select(PendingChange).where(PendingChange.proposal_key == "__never_match__")
                )
            return await original_err_execute(stmt, *args, **kwargs)

        monkeypatch.setattr(err_session, "execute", bypass_precheck_execute)
        bad_proposal = PendingChangeCreate.model_construct(
            agent=None,
            entity_type="project",
            entity_id=None,
            proposal_key="github:octocat/pg-race-real",
            source_version="sha:bad",
            diff={"slug": "pg-race-real", "title": "Bad"},
            ai_rationale="Non-empty rationale",
        )
        with pytest.raises(IntegrityError) as exc_info:
            await ApprovalService.propose_change(bad_proposal, db=err_session)
        assert getattr(exc_info.value.orig, "sqlstate", None) == "23502"


@pytest.mark.asyncio
async def test_legacy_pending_row_with_valid_entity_id_and_repo_url(
    pg_engine: AsyncEngine,
) -> None:
    """
    Inserts pre-migration legacy PendingChange rows with proposal_key IS NULL and a valid entity_id
    referencing an existing Project:
    1. Valid entity_id + valid diff.github_repo_url -> migration 002 backfills proposal_key while
       preserving entity_id and leaving source_version NULL; ApprovalService rejects duplicates.
    2. Valid entity_id + no diff.github_repo_url -> proposal_key stays NULL after migration 002,
       and ApprovalService still prevents duplication via entity_id fallback matching.
    """
    async with pg_engine.begin() as conn:
        await create_pre_002_schema(conn)

        proj1_res = await conn.execute(
            text(
                """
                INSERT INTO projects (slug, title, source, github_repo_url, status)
                VALUES (
                    'legacy-entity-repo',
                    'Legacy Entity Repo',
                    'github',
                    'https://github.com/octocat/legacy-entity-repo',
                    'published'
                )
                RETURNING id
                """
            )
        )
        proj1_id = proj1_res.scalar_one()

        proj2_res = await conn.execute(
            text(
                """
                INSERT INTO projects (slug, title, source, github_repo_url, status)
                VALUES (
                    'legacy-entity-no-url',
                    'Legacy Entity No URL',
                    'github',
                    'https://github.com/octocat/legacy-entity-no-url',
                    'published'
                )
                RETURNING id
                """
            )
        )
        proj2_id = proj2_res.scalar_one()

        legacy_with_url_id = (
            await conn.execute(
                text(
                    """
                    INSERT INTO pending_changes (agent, entity_type, entity_id, diff, ai_rationale, decision)
                    VALUES (
                        'github_agent',
                        'project',
                        :entity_id,
                        CAST(:diff AS jsonb),
                        'Pre-migration proposal with valid entity_id and github_repo_url',
                        NULL
                    )
                    RETURNING id
                    """
                ),
                {
                    "entity_id": proj1_id,
                    "diff": json.dumps(
                        {
                            "slug": "legacy-entity-repo",
                            "title": "Legacy Entity Repo v2",
                            "github_repo_url": "https://github.com/OctoCat/Legacy-Entity-Repo.git",
                        }
                    ),
                },
            )
        ).scalar_one()

        legacy_entity_only_id = (
            await conn.execute(
                text(
                    """
                    INSERT INTO pending_changes (agent, entity_type, entity_id, diff, ai_rationale, decision)
                    VALUES (
                        'github_agent',
                        'project',
                        :entity_id,
                        CAST(:diff AS jsonb),
                        'Pre-migration proposal with valid entity_id but no URL in diff',
                        NULL
                    )
                    RETURNING id
                    """
                ),
                {
                    "entity_id": proj2_id,
                    "diff": json.dumps({"title": "Refined Summary Only"}),
                },
            )
        ).scalar_one()

        await apply_migration_002(conn, run_twice=True)

    session_factory = async_sessionmaker(
        bind=pg_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    try:
        async with session_factory() as session:
            row_with_url = (
                await session.execute(select(PendingChange).where(PendingChange.id == legacy_with_url_id))
            ).scalar_one()
            assert row_with_url.entity_id == proj1_id
            assert row_with_url.proposal_key == "github:octocat/legacy-entity-repo"
            assert row_with_url.source_version is None

            row_entity_only = (
                await session.execute(select(PendingChange).where(PendingChange.id == legacy_entity_only_id))
            ).scalar_one()
            assert row_entity_only.entity_id == proj2_id
            assert row_entity_only.proposal_key is None
            assert row_entity_only.source_version is None

        # ApprovalService must block duplicating the backfilled entity_id + URL row
        async with session_factory() as session:
            dup1 = await ApprovalService.propose_change(
                PendingChangeCreate(
                    agent="github_agent",
                    entity_type="project",
                    entity_id=proj1_id,
                    proposal_key="github:octocat/legacy-entity-repo",
                    source_version="sha:new-commit",
                    diff={
                        "slug": "legacy-entity-repo",
                        "title": "Duplicate Proposal",
                        "github_repo_url": "https://github.com/octocat/legacy-entity-repo",
                    },
                    ai_rationale="Should be skipped as open duplicate",
                ),
                db=session,
            )
            assert dup1["duplicate_skipped"] is True
            assert dup1["skip_reason"] == "open_duplicate"
            assert dup1["id"] == legacy_with_url_id

        # ApprovalService must also block duplicating the NULL-key row via entity_id fallback
        async with session_factory() as session:
            dup2 = await ApprovalService.propose_change(
                PendingChangeCreate(
                    agent="github_agent",
                    entity_type="project",
                    entity_id=proj2_id,
                    proposal_key="github:octocat/legacy-entity-no-url",
                    source_version="sha:new-commit-2",
                    diff={
                        "slug": "legacy-entity-no-url",
                        "title": "Duplicate Proposal 2",
                        "github_repo_url": "https://github.com/octocat/legacy-entity-no-url",
                    },
                    ai_rationale="Should be skipped via entity_id fallback",
                ),
                db=session,
            )
            assert dup2["duplicate_skipped"] is True
            assert dup2["skip_reason"] == "open_duplicate"
            assert dup2["id"] == legacy_entity_only_id
    finally:
        async with pg_engine.begin() as conn:
            await conn.exec_driver_sql("drop table if exists pending_changes cascade;")
            await conn.exec_driver_sql("drop table if exists projects cascade;")
            await conn.exec_driver_sql("drop table if exists connectors cascade;")
