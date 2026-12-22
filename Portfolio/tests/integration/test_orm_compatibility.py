"""
Real PostgreSQL ORM schema compatibility regression tests.

Covers PostgreSQL arrays (text[], uuid[]), NULL array normalization in ProjectResponse,
ApprovalService project creation/update/rollback flows, JSONB round-trips,
unbounded Numeric(asdecimal=False) round-trips, and isolated pgvector checks.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from app.api.v1 import projects as projects_router
from app.core.database import get_db, verify_pgvector_server_support
from app.main import app
from app.models.db_models import (
    Certificate,
    ChatMessage,
    Connector,
    LeetCodeSnapshot,
    PendingChange,
    Project,
    ProjectSkill,
    ResumeVersion,
    Skill,
    TimelineEvent,
    Update,
    Visit,
)
from app.schemas.models import PendingChangeCreate, ProjectResponse, ReviewChangeRequest
from app.services.approval import ApprovalService
from app.services.knowledge_graph import knowledge_graph_service
from sqlalchemy import Numeric, select, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.asyncio
async def test_project_tech_stack_create_non_empty_and_empty_as_pg_text_array(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Section 4A: Project creation with non-empty and empty tech_stack persists as text[]."""
    async with pg_session_factory() as db:
        non_empty = Project(
            slug="orm-pg-non-empty",
            title="ORM Non Empty",
            source="github",
            tech_stack=["Python", "PostgreSQL", "FastAPI"],
            status="published",
        )
        empty = Project(
            slug="orm-pg-empty",
            title="ORM Empty",
            source="github",
            tech_stack=[],
            status="published",
        )
        db.add_all([non_empty, empty])
        await db.commit()
        non_empty_id = non_empty.id
        empty_id = empty.id

    async with pg_session_factory() as db:
        fetched_non_empty = await db.get(Project, non_empty_id)
        fetched_empty = await db.get(Project, empty_id)
        assert fetched_non_empty is not None
        assert fetched_empty is not None
        assert fetched_non_empty.tech_stack == ["Python", "PostgreSQL", "FastAPI"]
        assert fetched_empty.tech_stack == []

        col_type = (
            await db.execute(
                text(
                    "SELECT pg_typeof(tech_stack)::text FROM projects WHERE id = :pid"
                ),
                {"pid": non_empty_id},
            )
        ).scalar_one()
        assert col_type == "text[]"


@pytest.mark.asyncio
async def test_project_tech_stack_update_round_trip(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Section 4B: Updating Project.tech_stack persists cleanly on a fresh session read."""
    async with pg_session_factory() as db:
        project = Project(
            slug="orm-pg-update",
            title="ORM Update",
            source="github",
            tech_stack=["Python"],
            status="published",
        )
        db.add(project)
        await db.commit()
        project_id = project.id

    async with pg_session_factory() as db:
        existing = await db.get(Project, project_id)
        assert existing is not None
        existing.tech_stack = ["TypeScript", "Next.js", "PostgreSQL"]
        await db.commit()

    async with pg_session_factory() as db:
        refreshed = await db.get(Project, project_id)
        assert refreshed is not None
        assert refreshed.tech_stack == ["TypeScript", "Next.js", "PostgreSQL"]


@pytest.mark.asyncio
async def test_project_null_tech_stack_normalized_by_schema_and_endpoint(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Section 4C: Database tech_stack = NULL serializes safely to [] via ProjectResponse and API."""
    project_id = uuid.uuid4()
    async with pg_session_factory() as db:
        await db.execute(
            text(
                """
                INSERT INTO projects (id, slug, title, source, tech_stack, status)
                VALUES (:id, :slug, :title, :source, NULL, 'published')
                """
            ),
            {
                "id": project_id,
                "slug": "orm-pg-null-stack",
                "title": "Null Tech Stack Project",
                "source": "manual",
            },
        )
        await db.commit()

    async with pg_session_factory() as db:
        row = (
            await db.execute(select(Project).where(Project.id == project_id))
        ).scalar_one()
        assert row.tech_stack is None

        validated = ProjectResponse.model_validate(row)
        assert validated.tech_stack == []

        endpoint_list = await projects_router.list_published_projects(tech=None, db=db)
        assert len(endpoint_list) == 1
        assert endpoint_list[0].id == project_id

    async def _override_get_db():
        async with pg_session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get("/api/v1/projects")
            assert resp.status_code == 200
            payload = resp.json()
            assert len(payload) == 1
            assert payload[0]["slug"] == "orm-pg-null-stack"
            assert payload[0]["tech_stack"] == []

            detail_resp = await client.get("/api/v1/projects/orm-pg-null-stack")
            assert detail_resp.status_code == 200
            assert detail_resp.json()["tech_stack"] == []
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_approval_workflow_creates_updates_and_rolls_back_on_error(
    pg_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Section 4D: ApprovalService creates/updates Project.tech_stack and rolls back cleanly."""
    reval_mock = AsyncMock(return_value={"triggered": True, "paths": ["/", "/projects"]})
    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", reval_mock)

    async with pg_session_factory() as db:
        create_proposal = await ApprovalService.propose_change(
            PendingChangeCreate(
                agent="github_agent",
                entity_type="project",
                proposal_key="github:octo/approved-proj",
                source_version="sha-v1",
                diff={
                    "slug": "approved-proj",
                    "title": "Approved Project",
                    "source": "github",
                    "github_repo_url": "https://github.com/octo/approved-proj",
                    "tech_stack": ["Python", "SQLAlchemy", "PostgreSQL"],
                },
                ai_rationale="Initial repo ingest.",
            ),
            db=db,
        )
        create_change_id = create_proposal["id"]

        review_res = await ApprovalService.review_change(
            create_change_id,
            ReviewChangeRequest(decision="approved"),
            db=db,
        )
        assert review_res["decision"] == "approved"
        assert review_res["live_tables_mutated"] is True

    async with pg_session_factory() as db:
        created = (
            await db.execute(select(Project).where(Project.slug == "approved-proj"))
        ).scalar_one()
        assert created.tech_stack == ["Python", "SQLAlchemy", "PostgreSQL"]
        assert created.status == "published"
        project_id = created.id

        update_proposal = await ApprovalService.propose_change(
            PendingChangeCreate(
                agent="github_agent",
                entity_type="project",
                entity_id=project_id,
                proposal_key="github:octo/approved-proj",
                source_version="sha-v2",
                diff={
                    "slug": "approved-proj",
                    "title": "Approved Project v2",
                    "tech_stack": ["Python", "PostgreSQL", "Docker"],
                },
                ai_rationale="Updated dependencies.",
            ),
            db=db,
        )
        update_change_id = update_proposal["id"]

        update_review = await ApprovalService.review_change(
            update_change_id,
            ReviewChangeRequest(decision="approved"),
            db=db,
        )
        assert update_review["decision"] == "approved"

    async with pg_session_factory() as db:
        updated = await db.get(Project, project_id)
        assert updated is not None
        assert updated.title == "Approved Project v2"
        assert updated.tech_stack == ["Python", "PostgreSQL", "Docker"]

        # Propose another creation that collides on unique slug -> triggers DB IntegrityError on commit
        failing_proposal = await ApprovalService.propose_change(
            PendingChangeCreate(
                agent="github_agent",
                entity_type="project",
                proposal_key="github:octo/colliding-proj",
                source_version="sha-v1",
                diff={
                    "slug": "approved-proj",
                    "title": "Duplicate Slug Should Fail",
                    "tech_stack": ["Rust"],
                },
                ai_rationale="Collision test.",
            ),
            db=db,
        )
        failing_change_id = failing_proposal["id"]

        with pytest.raises(IntegrityError):
            await ApprovalService.review_change(
                failing_change_id,
                ReviewChangeRequest(decision="approved"),
                db=db,
            )

    # Fresh session confirms rollback left pending_change unreviewed and existing project untouched
    async with pg_session_factory() as db:
        pending_after = await db.get(PendingChange, failing_change_id)
        assert pending_after is not None
        assert pending_after.decision is None
        assert pending_after.reviewed_at is None

        existing_after = await db.get(Project, project_id)
        assert existing_after is not None
        assert existing_after.title == "Approved Project v2"
        assert existing_after.tech_stack == ["Python", "PostgreSQL", "Docker"]


@pytest.mark.asyncio
async def test_certificate_related_skill_ids_uuid_array_and_null_handling(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Section 4E: Certificate.related_skill_ids round-trips uuid[] as list[uuid.UUID], [], and NULL."""
    skill_1 = uuid.uuid4()
    skill_2 = uuid.uuid4()
    id_null = uuid.uuid4()

    async with pg_session_factory() as db:
        cert_multi = Certificate(
            title="AWS Solutions Architect",
            issuer="AWS",
            related_skill_ids=[skill_1, skill_2],
            status="published",
        )
        cert_empty = Certificate(
            title="Empty Skills Cert",
            issuer="Test Org",
            related_skill_ids=[],
            status="draft",
        )
        db.add_all([cert_multi, cert_empty])
        await db.execute(
            text(
                """
                INSERT INTO certificates (id, title, issuer, related_skill_ids, status)
                VALUES (:id, :title, :issuer, NULL, :status)
                """
            ),
            {
                "id": id_null,
                "title": "Null Skills Cert",
                "issuer": "Test Org",
                "status": "draft",
            },
        )
        await db.commit()
        id_multi, id_empty = cert_multi.id, cert_empty.id

    async with pg_session_factory() as db:
        got_multi = await db.get(Certificate, id_multi)
        got_empty = await db.get(Certificate, id_empty)
        got_null = await db.get(Certificate, id_null)

        assert got_multi is not None
        assert got_multi.related_skill_ids == [skill_1, skill_2]
        assert all(isinstance(val, uuid.UUID) for val in got_multi.related_skill_ids)

        assert got_empty is not None
        assert got_empty.related_skill_ids == []

        assert got_null is not None
        assert got_null.related_skill_ids is None

        pg_col_type = (
            await db.execute(
                text(
                    "SELECT pg_typeof(related_skill_ids)::text FROM certificates WHERE id = :cid"
                ),
                {"cid": id_multi},
            )
        ).scalar_one()
        assert pg_col_type == "uuid[]"

        # Verify ORM column type declaration explicitly uses PostgreSQL ARRAY(UUID)
        cert_col = Certificate.__table__.c.related_skill_ids.type
        assert isinstance(cert_col, ARRAY)
        assert isinstance(cert_col.item_type, PG_UUID)


@pytest.mark.asyncio
async def test_jsonb_round_trips_and_containment_queries(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Section 4F: PendingChange.diff, Connector.config, LeetCodeSnapshot.raw, ResumeVersion.content_json use JSONB."""
    async with pg_session_factory() as db:
        pending = PendingChange(
            agent="github_agent",
            entity_type="project",
            diff={"slug": "jsonb-proj", "nested": {"flags": ["a", "b"], "count": 2}},
            ai_rationale="JSONB round-trip test.",
        )
        connector = Connector(
            platform="github",
            enabled=True,
            config={"repos": ["octo/alpha"], "schedule": {"cron": "0 */6 * * *"}},
        )
        snapshot = LeetCodeSnapshot(
            total_solved=420,
            easy=150,
            medium=210,
            hard=60,
            contest_rating=1980.25,
            raw={"username": "coder", "badges": ["guardian"], "nested": {"rank": 1200}},
        )
        resume = ResumeVersion(
            role_target="ai_engineer",
            content_json={"sections": [{"name": "Projects", "items": ["NOVA"]}]},
            is_current=True,
        )
        db.add_all([pending, connector, snapshot, resume])
        await db.commit()
        p_id, c_id, s_id, r_id = pending.id, connector.id, snapshot.id, resume.id

    async with pg_session_factory() as db:
        # Check PostgreSQL column types and JSONB containment operator `@>`
        pending_q = (
            await db.execute(
                select(PendingChange).where(
                    PendingChange.diff.contains({"nested": {"count": 2}})
                )
            )
        ).scalar_one()
        assert pending_q.id == p_id
        assert pending_q.diff["nested"]["flags"] == ["a", "b"]

        connector_q = (
            await db.execute(
                select(Connector).where(Connector.config.contains({"repos": ["octo/alpha"]}))
            )
        ).scalar_one()
        assert connector_q.id == c_id
        assert connector_q.config["schedule"]["cron"] == "0 */6 * * *"

        snapshot_q = (
            await db.execute(
                select(LeetCodeSnapshot).where(
                    LeetCodeSnapshot.raw.contains({"badges": ["guardian"]})
                )
            )
        ).scalar_one()
        assert snapshot_q.id == s_id
        assert snapshot_q.raw["nested"]["rank"] == 1200

        resume_q = (
            await db.execute(
                select(ResumeVersion).where(
                    ResumeVersion.content_json.contains({"sections": [{"name": "Projects"}]})
                )
            )
        ).scalar_one()
        assert resume_q.id == r_id

        for model_cls, col_name in (
            (PendingChange, "diff"),
            (Connector, "config"),
            (LeetCodeSnapshot, "raw"),
            (ResumeVersion, "content_json"),
        ):
            assert isinstance(model_cls.__table__.c[col_name].type, JSONB)


@pytest.mark.asyncio
async def test_leetcode_contest_rating_unbounded_numeric_float(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Section 4G: LeetCodeSnapshot.contest_rating handles 2145.50 and >9999 as Python float."""
    assert isinstance(LeetCodeSnapshot.__table__.c.contest_rating.type, Numeric)
    assert LeetCodeSnapshot.__table__.c.contest_rating.type.precision is None
    assert LeetCodeSnapshot.__table__.c.contest_rating.type.scale is None

    async with pg_session_factory() as db:
        standard = LeetCodeSnapshot(total_solved=500, contest_rating=2145.50)
        high_rating = LeetCodeSnapshot(total_solved=900, contest_rating=12345.6789)
        db.add_all([standard, high_rating])
        await db.commit()
        id_std, id_high = standard.id, high_rating.id

    async with pg_session_factory() as db:
        got_std = await db.get(LeetCodeSnapshot, id_std)
        got_high = await db.get(LeetCodeSnapshot, id_high)

        assert got_std is not None
        assert isinstance(got_std.contest_rating, float)
        assert got_std.contest_rating == pytest.approx(2145.50)

        assert got_high is not None
        assert isinstance(got_high.contest_rating, float)
        assert got_high.contest_rating == pytest.approx(12345.6789)


@pytest.mark.asyncio
async def test_pgvector_round_trip_when_server_extension_installed(
    pg_session_factory: async_sessionmaker[AsyncSession],
    has_pgvector_extension: bool,
) -> None:
    """Isolated pgvector integration check; fails when NOVA_REQUIRE_PGVECTOR=1 and extension is absent."""
    if not has_pgvector_extension:
        msg = "PostgreSQL server does not have pgvector extension installed."
        if os.environ.get("NOVA_REQUIRE_PGVECTOR", "").strip() == "1":
            pytest.fail(msg)
        pytest.skip(msg)

    vector_vals = [0.001 * ((i % 10) + 1) for i in range(768)]
    async with pg_session_factory() as db:
        ext_installed = (
            await db.execute(
                text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
            )
        ).scalar_one()
        assert ext_installed is True

        skill = Skill(name="VectorSearch", category="concept", proficiency=5, embedding=vector_vals)
        project = Project(
            slug="pgvector-project",
            title="PgVector Project",
            source="github",
            tech_stack=["pgvector"],
            embedding=vector_vals,
        )
        db.add_all([skill, project])
        await db.commit()
        skill_id, project_id = skill.id, project.id

    async with pg_session_factory() as db:
        got_skill = await db.get(Skill, skill_id)
        got_project = await db.get(Project, project_id)
        assert got_skill is not None
        assert len(got_skill.embedding) == 768
        assert list(got_skill.embedding) == pytest.approx(vector_vals, abs=1e-6)

        assert got_project is not None
        assert len(got_project.embedding) == 768
        assert list(got_project.embedding) == pytest.approx(vector_vals, abs=1e-6)

        index_names = (
            await db.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE indexname IN ('idx_projects_embedding', 'idx_skills_embedding')"
                )
            )
        ).fetchall()
        index_map = {row[0]: row[1] for row in index_names}
        assert "idx_projects_embedding" in index_map
        assert "idx_skills_embedding" in index_map
        assert "ivfflat" in index_map["idx_projects_embedding"].lower()
        assert "ivfflat" in index_map["idx_skills_embedding"].lower()

        col_type = (
            await db.execute(
                text(
                    "SELECT format_type(a.atttypid, a.atttypmod) "
                    "FROM pg_attribute a "
                    "WHERE a.attrelid = 'projects'::regclass AND a.attname = 'embedding'"
                )
            )
        ).scalar_one()
        assert col_type == "vector(768)"

        distance = (
            await db.execute(
                text("SELECT embedding <=> embedding FROM projects WHERE id = :pid"),
                {"pid": project_id},
            )
        ).scalar_one()
        assert distance == pytest.approx(0.0, abs=1e-6)


@pytest.mark.asyncio
async def test_pgvector_server_check_fails_closed_in_production_when_extension_missing(
    pg_engine,
    has_pgvector_extension: bool,
) -> None:
    """Task 3 & 6: Server capability check fails in production when PostgreSQL lacks pgvector."""
    if has_pgvector_extension:
        # Ensure the extension is enabled independently of earlier pg_session_factory runs.
        async with pg_engine.begin() as conn:
            await conn.exec_driver_sql("create extension if not exists vector;")
        await verify_pgvector_server_support(pg_engine, "production")
    else:
        with pytest.raises(RuntimeError, match="missing|does not have"):
            await verify_pgvector_server_support(pg_engine, "production")


@pytest.mark.asyncio
async def test_skills_and_project_skills_fk_cascade(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Task 6: Skill non-vector columns and ProjectSkill FK cascade behavior in PostgreSQL."""
    async with pg_session_factory() as db:
        skill = Skill(
            name="PostgreSQL",
            category="tool",
            proficiency=5,
            first_seen=date(2025, 1, 15),
        )
        project = Project(
            slug="cascade-proj",
            title="Cascade Project",
            source="github",
            tech_stack=["PostgreSQL"],
        )
        db.add_all([skill, project])
        await db.flush()

        assoc = ProjectSkill(project_id=project.id, skill_id=skill.id)
        db.add(assoc)
        await db.commit()
        project_id, skill_id = project.id, skill.id

    async with pg_session_factory() as db:
        fetched_skill = await db.get(Skill, skill_id)
        assert fetched_skill is not None
        assert fetched_skill.name == "PostgreSQL"
        assert fetched_skill.category == "tool"
        assert fetched_skill.proficiency == 5
        assert fetched_skill.first_seen == date(2025, 1, 15)

        fetched_project = await db.get(Project, project_id)
        assert fetched_project is not None
        await db.delete(fetched_project)
        await db.commit()

    async with pg_session_factory() as db:
        remaining = (
            await db.execute(
                select(ProjectSkill).where(ProjectSkill.skill_id == skill_id)
            )
        ).scalars().all()
        assert remaining == []
        assert await db.get(Skill, skill_id) is not None


@pytest.mark.asyncio
async def test_timeline_events_and_updates_fk_set_null_and_defaults(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Task 6: TimelineEvent and Update persistence, defaults, and ON DELETE SET NULL."""
    published_dt = datetime(2026, 9, 10, 14, 30, tzinfo=UTC)
    async with pg_session_factory() as db:
        project = Project(
            slug="timeline-update-proj",
            title="Timeline Update Project",
            source="manual",
            started_at=date(2026, 9, 1),
        )
        db.add(project)
        await db.flush()

        event = TimelineEvent(
            type="hackathon",
            title="NOVA Launch",
            description="Built initial OS.",
            date=date(2026, 9, 15),
            related_project_id=project.id,
        )
        update_row = Update(
            source="github",
            raw_content="Shipped v1",
            ai_summary="Initial release completed.",
            media_url="https://example.com/demo.png",
            related_project_id=project.id,
            published_at=published_dt,
        )
        db.add_all([event, update_row])
        await db.commit()
        project_id, event_id, update_id = project.id, event.id, update_row.id

    async with pg_session_factory() as db:
        got_event = await db.get(TimelineEvent, event_id)
        got_update = await db.get(Update, update_id)
        assert got_event is not None
        assert got_event.status == "draft"
        assert got_event.date == date(2026, 9, 15)
        assert got_event.related_project_id == project_id

        assert got_update is not None
        assert got_update.status == "draft"
        assert got_update.published_at == published_dt
        assert got_update.related_project_id == project_id

        proj = await db.get(Project, project_id)
        assert proj is not None
        await db.delete(proj)
        await db.commit()

    async with pg_session_factory() as db:
        event_after = await db.get(TimelineEvent, event_id)
        update_after = await db.get(Update, update_id)
        assert event_after is not None and event_after.related_project_id is None
        assert update_after is not None and update_after.related_project_id is None


@pytest.mark.asyncio
async def test_visits_and_chat_messages_round_trips_and_defaults(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Task 6: Visit and ChatMessage round-trips, defaults, and nullable columns."""
    async with pg_session_factory() as db:
        visit_default = Visit(path="/projects", session_id="sess-1")
        visit_recruiter = Visit(
            path="/",
            country="US",
            referrer="https://github.com",
            is_recruiter_mode=True,
            session_id="sess-2",
        )
        msg_nulls = ChatMessage()
        msg_full = ChatMessage(
            session_id="sess-2",
            role="assistant",
            content="Here are Disha's recent FastAPI projects.",
        )
        db.add_all([visit_default, visit_recruiter, msg_nulls, msg_full])
        await db.commit()
        v1_id, v2_id = visit_default.id, visit_recruiter.id
        m1_id, m2_id = msg_nulls.id, msg_full.id

    async with pg_session_factory() as db:
        got_v1 = await db.get(Visit, v1_id)
        got_v2 = await db.get(Visit, v2_id)
        got_m1 = await db.get(ChatMessage, m1_id)
        got_m2 = await db.get(ChatMessage, m2_id)

        assert got_v1 is not None
        assert got_v1.is_recruiter_mode is False
        assert got_v1.country is None
        assert got_v1.visited_at is not None

        assert got_v2 is not None
        assert got_v2.is_recruiter_mode is True
        assert got_v2.country == "US"

        assert got_m1 is not None
        assert got_m1.session_id is None
        assert got_m1.role is None
        assert got_m1.content is None
        assert got_m1.created_at is not None

        assert got_m2 is not None
        assert got_m2.role == "assistant"
        assert "FastAPI" in (got_m2.content or "")
