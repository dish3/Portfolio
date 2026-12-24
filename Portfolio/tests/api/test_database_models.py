"""
Test Suite for Database Models & Schema Structure.
Sourced from NOVA_02_Database_Design.md.
"""

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Numeric
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from apps.api.app.models import db_models
from apps.api.app.models.db_models import (
    AdminAuthRateLimit,
    AdminRevokedSession,
    Base,
    Certificate,
    Connector,
    GitHubWebhookDelivery,
    GitHubWebhookPayload,
    LeetCodeSnapshot,
    PendingChange,
    Project,
    ResumeVersion,
    TimelineEvent,
    Update,
)
from apps.api.app.schemas.models import ProjectResponse


def test_required_tables_present() -> None:
    """Verifies that all 12 core tables from NOVA_02 are defined in metadata."""
    table_names = set(Base.metadata.tables.keys())
    expected = {
        "skills",
        "projects",
        "project_skills",
        "certificates",
        "timeline_events",
        "updates",
        "pending_changes",
        "resume_versions",
        "connectors",
        "leetcode_snapshots",
        "visits",
        "chat_messages",
        "github_webhook_payloads",
        "github_webhook_deliveries",
    }
    assert expected.issubset(table_names), f"Missing tables: {expected - table_names}"


def test_no_x_twitter_references_in_schema() -> None:
    """
    CRITICAL INVARIANT TEST:
    Asserts no table name or column name references X or Twitter.
    """
    for table_name, table in Base.metadata.tables.items():
        assert "twitter" not in table_name.lower()
        assert table_name.lower() != "x"
        for column in table.columns:
            assert "twitter" not in column.name.lower()
            assert column.name.lower() != "x"


def test_project_model_structure() -> None:
    """Verifies Project model properties."""
    columns = {c.name for c in Project.__table__.columns}
    required_cols = {
        "id", "slug", "title", "short_description", "long_description",
        "source", "github_repo_url", "live_demo_url", "drive_fallback_url",
        "tech_stack", "status", "started_at", "updated_at"
    }
    assert required_cols.issubset(columns)


def test_pending_changes_structure() -> None:
    """Verifies PendingChange approval queue structure."""
    columns = {c.name for c in PendingChange.__table__.columns}
    required_cols = {
        "id", "agent", "entity_type", "entity_id", "diff",
        "ai_rationale", "created_at", "reviewed_at", "decision"
    }
    assert required_cols.issubset(columns)


def test_pending_changes_index_metadata() -> None:
    """Task 1: Verifies PendingChange index columns and partial predicate match migration 002."""
    indexes_by_name = {idx.name: idx for idx in PendingChange.__table__.indexes}

    unique_idx = indexes_by_name["uq_pending_changes_open_proposal_key"]
    assert unique_idx.unique is True
    assert [col.name for col in unique_idx.columns] == ["entity_type", "proposal_key"]
    where_clause = unique_idx.dialect_options["postgresql"]["where"]
    assert where_clause is not None
    assert "decision IS NULL AND proposal_key IS NOT NULL" in str(where_clause)

    lookup_idx = indexes_by_name["idx_pending_changes_proposal_lookup"]
    assert lookup_idx.unique is False
    assert [col.name for col in lookup_idx.columns] == [
        "entity_type",
        "proposal_key",
        "decision",
        "source_version",
    ]
    assert "idx_pending_changes_decision" in indexes_by_name
    assert "idx_pending_changes_created_at" in indexes_by_name
    assert "idx_projects_status" in {idx.name for idx in Project.__table__.indexes}
    assert "idx_timeline_events_date" in {idx.name for idx in TimelineEvent.__table__.indexes}
    assert "idx_updates_published_at" in {idx.name for idx in Update.__table__.indexes}


def test_orm_postgres_column_types() -> None:
    """Verifies ORM column mappings match PostgreSQL schema types."""
    assert isinstance(Project.__table__.c.tech_stack.type, ARRAY)
    assert isinstance(Certificate.__table__.c.related_skill_ids.type, ARRAY)
    assert isinstance(Certificate.__table__.c.related_skill_ids.type.item_type, PG_UUID)
    for model_cls, col_name in (
        (PendingChange, "diff"),
        (ResumeVersion, "content_json"),
        (Connector, "config"),
        (LeetCodeSnapshot, "raw"),
    ):
        assert isinstance(model_cls.__table__.c[col_name].type, JSONB)

    rating_type = LeetCodeSnapshot.__table__.c.contest_rating.type
    assert isinstance(rating_type, Numeric)
    assert rating_type.precision is None
    assert rating_type.scale is None
    assert rating_type.asdecimal is False


def test_ensure_pgvector_available_enforces_non_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-development environments fail fast when pgvector package is unavailable."""
    monkeypatch.setattr(db_models, "HAS_PGVECTOR", False)

    # Local dev/test modes allow fallback for offline unit tests
    db_models.ensure_pgvector_available("development")
    db_models.ensure_pgvector_available("test")

    with pytest.raises(RuntimeError, match="pgvector Python package is required"):
        db_models.ensure_pgvector_available("production")

    with pytest.raises(RuntimeError, match="pgvector Python package is required"):
        db_models.ensure_pgvector_available("staging")


def test_project_response_normalizes_null_tech_stack() -> None:
    """ProjectResponse normalizes database NULL tech_stack to an empty list."""
    resp = ProjectResponse(
        id=uuid.uuid4(),
        slug="null-stack",
        title="Null Stack",
        tech_stack=None,
        status="published",
        updated_at=datetime.now(UTC),
    )
    assert resp.tech_stack == []


def test_sql_migrations_match_orm_tables_and_columns() -> None:
    """Phase 3 / C2-E.5-D: Verifies 001 + 002 + 003 + 004 SQL migrations match ORM table/column names."""
    repo_root = Path(__file__).resolve().parents[2]
    sql_001 = (repo_root / "database" / "migrations" / "001_initial_schema.sql").read_text(encoding="utf-8")
    sql_002 = (repo_root / "database" / "migrations" / "002_pending_changes_dedup.sql").read_text(encoding="utf-8")
    sql_003 = (
        repo_root / "database" / "migrations" / "003_github_webhook_replay_protection.sql"
    ).read_text(encoding="utf-8")
    sql_004 = (
        repo_root / "database" / "migrations" / "004_admin_auth_security.sql"
    ).read_text(encoding="utf-8")

    table_blocks = re.findall(
        r"create table if not exists\s+([a-z_]+)\s*\((.*?)\n\);",
        f"{sql_001}\n{sql_003}\n{sql_004}",
        flags=re.IGNORECASE | re.DOTALL,
    )
    sql_columns: dict[str, set[str]] = {}
    for table_name, body in table_blocks:
        cols: set[str] = set()
        for raw_line in body.splitlines():
            line = raw_line.split("--", 1)[0].strip().rstrip(",")
            if not line or line.lower().startswith(("primary key", "foreign key", "unique", "constraint", "check")):
                continue
            col_name = line.split()[0].lower()
            cols.add(col_name)
        sql_columns[table_name.lower()] = cols

    # Migration 002 adds proposal_key and source_version to pending_changes
    assert "add column if not exists proposal_key text" in sql_002.lower()
    assert "add column if not exists source_version text" in sql_002.lower()
    sql_columns["pending_changes"].update({"proposal_key", "source_version"})

    assert set(sql_columns.keys()) == set(Base.metadata.tables.keys())
    for table_name, table in Base.metadata.tables.items():
        orm_cols = {c.name.lower() for c in table.columns}
        assert orm_cols == sql_columns[table_name], f"Column mismatch in {table_name}: ORM={orm_cols} vs SQL={sql_columns[table_name]}"


def test_github_webhook_replay_table_metadata() -> None:
    """Verifies ORM constraints and indexes for webhook replay protection tables."""
    payload_constraints = {
        c.name for c in GitHubWebhookPayload.__table__.constraints if getattr(c, "name", None)
    }
    assert {
        "chk_github_webhook_payloads_sha256_hex",
        "chk_github_webhook_payloads_event_type_nonempty",
        "chk_github_webhook_payloads_status",
        "chk_github_webhook_payloads_attempt_count",
        "chk_github_webhook_payloads_lease_consistency",
    }.issubset(payload_constraints)

    payload_indexes = {idx.name for idx in GitHubWebhookPayload.__table__.indexes}
    assert {
        "idx_github_webhook_payloads_status_lease",
        "idx_github_webhook_payloads_active_lease_expires",
    }.issubset(payload_indexes)

    delivery_indexes = {idx.name for idx in GitHubWebhookDelivery.__table__.indexes}
    assert {
        "idx_github_webhook_deliveries_payload_sha256",
        "idx_github_webhook_deliveries_received_at",
    }.issubset(delivery_indexes)


def test_admin_auth_security_table_metadata() -> None:
    """Verifies ORM constraints and indexes for migration 004 admin auth tables."""
    revoked_constraints = {
        c.name for c in AdminRevokedSession.__table__.constraints if getattr(c, "name", None)
    }
    assert {
        "chk_admin_revoked_sessions_subject_nonempty",
        "chk_admin_revoked_sessions_reason_nonempty",
    }.issubset(revoked_constraints)
    assert "idx_admin_revoked_sessions_expires_at" in {
        idx.name for idx in AdminRevokedSession.__table__.indexes
    }

    rate_constraints = {
        c.name for c in AdminAuthRateLimit.__table__.constraints if getattr(c, "name", None)
    }
    assert {
        "chk_admin_auth_rate_limits_bucket_hex",
        "chk_admin_auth_rate_limits_attempt_count",
    }.issubset(rate_constraints)
    assert "idx_admin_auth_rate_limits_locked_until" in {
        idx.name for idx in AdminAuthRateLimit.__table__.indexes
    }
