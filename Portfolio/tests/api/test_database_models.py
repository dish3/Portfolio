"""
Test Suite for Database Models & Schema Structure.
Sourced from NOVA_02_Database_Design.md.
"""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import Numeric
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from apps.api.app.models import db_models
from apps.api.app.models.db_models import (
    Base,
    Certificate,
    Connector,
    LeetCodeSnapshot,
    PendingChange,
    Project,
    ResumeVersion,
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
