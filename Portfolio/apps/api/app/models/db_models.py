"""
SQLAlchemy 2.0 Database Models for NOVA.
Sourced strictly from NOVA_02_Database_Design.md.
"""

import datetime as dt
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

try:
    from pgvector.sqlalchemy import Vector
    HAS_PGVECTOR = True
except ImportError:
    HAS_PGVECTOR = False


def ensure_pgvector_available(environment: str) -> None:
    """Fail fast in non-development environments if pgvector is unavailable."""
    if HAS_PGVECTOR:
        return
    normalized_env = (environment or "").strip().lower()
    if normalized_env in {"development", "dev", "local", "test", "testing"}:
        return
    raise RuntimeError(
        "pgvector Python package is required in non-development environments "
        "to prevent silent JSON fallback for vector(768) columns."
    )


class Base(DeclarativeBase):
    pass


class Skill(Base):
    __tablename__ = "skills"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    category: Mapped[str | None] = mapped_column(String, nullable=True)
    proficiency: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    first_seen: Mapped[date | None] = mapped_column(Date, nullable=True)
    
    if HAS_PGVECTOR:
        embedding = mapped_column(Vector(768), nullable=True)
    else:
        embedding = mapped_column(JSON, nullable=True)

    projects: Mapped[list["ProjectSkill"]] = relationship(
        "ProjectSkill", back_populates="skill", cascade="all, delete-orphan"
    )


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (Index("idx_projects_status", "status"),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    slug: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    short_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    long_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String, nullable=False, default="github")
    github_repo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    live_demo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    drive_fallback_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    linkedin_post_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    youtube_video_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    
    # Denormalized for fast filtering
    tech_stack: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text), nullable=True, default=list
    )
    status: Mapped[str] = mapped_column(String, default="draft")
    started_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), onupdate=func.now()
    )

    if HAS_PGVECTOR:
        embedding = mapped_column(Vector(768), nullable=True)
    else:
        embedding = mapped_column(JSON, nullable=True)

    skills: Mapped[list["ProjectSkill"]] = relationship(
        "ProjectSkill", back_populates="project", cascade="all, delete-orphan"
    )


class ProjectSkill(Base):
    __tablename__ = "project_skills"

    project_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True
    )

    project: Mapped["Project"] = relationship("Project", back_populates="skills")
    skill: Mapped["Skill"] = relationship("Skill", back_populates="projects")


class Certificate(Base):
    __tablename__ = "certificates"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    issuer: Mapped[str | None] = mapped_column(String, nullable=True)
    issue_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    credential_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_post_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    related_skill_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), nullable=True, default=list
    )
    status: Mapped[str] = mapped_column(String, default="draft")


class TimelineEvent(Base):
    __tablename__ = "timeline_events"
    __table_args__ = (Index("idx_timeline_events_date", text("date DESC")),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    type: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    related_project_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String, default="draft")


class Update(Base):
    __tablename__ = "updates"
    __table_args__ = (Index("idx_updates_published_at", text("published_at DESC")),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    source: Mapped[str | None] = mapped_column(String, nullable=True)
    raw_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    related_project_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String, default="draft")


class PendingChange(Base):
    __tablename__ = "pending_changes"
    __table_args__ = (
        Index("idx_pending_changes_decision", "decision"),
        Index("idx_pending_changes_created_at", text("created_at DESC")),
        Index(
            "idx_pending_changes_proposal_lookup",
            "entity_type",
            "proposal_key",
            "decision",
            "source_version",
        ),
        Index(
            "uq_pending_changes_open_proposal_key",
            "entity_type",
            "proposal_key",
            unique=True,
            postgresql_where=text("decision IS NULL AND proposal_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    agent: Mapped[str] = mapped_column(String, nullable=False)
    entity_type: Mapped[str] = mapped_column(String, nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    proposal_key: Mapped[str | None] = mapped_column(String, nullable=True)
    source_version: Mapped[str | None] = mapped_column(String, nullable=True)
    diff: Mapped[Any] = mapped_column(JSONB, nullable=False)
    ai_rationale: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision: Mapped[str | None] = mapped_column(String, nullable=True)


class ResumeVersion(Base):
    __tablename__ = "resume_versions"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    role_target: Mapped[str] = mapped_column(String, nullable=False)
    content_json: Mapped[Any] = mapped_column(JSONB, nullable=False)
    pdf_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())
    is_current: Mapped[bool] = mapped_column(Boolean, default=False)


class Connector(Base):
    __tablename__ = "connectors"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    platform: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    config: Mapped[Any | None] = mapped_column(JSONB, nullable=True)


class LeetCodeSnapshot(Base):
    __tablename__ = "leetcode_snapshots"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())
    total_solved: Mapped[int | None] = mapped_column(Integer, nullable=True)
    easy: Mapped[int | None] = mapped_column(Integer, nullable=True)
    medium: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hard: Mapped[int | None] = mapped_column(Integer, nullable=True)
    contest_rating: Mapped[float | None] = mapped_column(
        Numeric(asdecimal=False), nullable=True
    )
    raw: Mapped[Any | None] = mapped_column(JSONB, nullable=True)


class Visit(Base):
    __tablename__ = "visits"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    visited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())
    path: Mapped[str | None] = mapped_column(String, nullable=True)
    country: Mapped[str | None] = mapped_column(String, nullable=True)
    referrer: Mapped[str | None] = mapped_column(String, nullable=True)
    is_recruiter_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    role: Mapped[str | None] = mapped_column(String, nullable=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=func.now())


class GitHubWebhookPayload(Base):
    __tablename__ = "github_webhook_payloads"
    __table_args__ = (
        CheckConstraint(
            "payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="chk_github_webhook_payloads_sha256_hex",
        ),
        CheckConstraint(
            "length(btrim(event_type)) > 0",
            name="chk_github_webhook_payloads_event_type_nonempty",
        ),
        CheckConstraint(
            "status in ('processing', 'processed', 'ignored', 'failed')",
            name="chk_github_webhook_payloads_status",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="chk_github_webhook_payloads_attempt_count",
        ),
        CheckConstraint(
            "(status = 'processing' and lease_token is not null and lease_expires_at is not null) "
            "or (status in ('processed', 'ignored', 'failed') and lease_token is null and lease_expires_at is null)",
            name="chk_github_webhook_payloads_lease_consistency",
        ),
        Index("idx_github_webhook_payloads_status_lease", "status", "lease_expires_at"),
        Index(
            "idx_github_webhook_payloads_active_lease_expires",
            "lease_expires_at",
            postgresql_where=text("status = 'processing'"),
        ),
    )

    payload_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=func.now(), onupdate=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(Text, nullable=True)


class GitHubWebhookDelivery(Base):
    __tablename__ = "github_webhook_deliveries"
    __table_args__ = (
        Index("idx_github_webhook_deliveries_payload_sha256", "payload_sha256"),
        Index("idx_github_webhook_deliveries_received_at", text("received_at DESC")),
    )

    delivery_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    payload_sha256: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("github_webhook_payloads.payload_sha256", ondelete="CASCADE"),
        nullable=False,
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=func.now()
    )


class AdminRevokedSession(Base):
    __tablename__ = "admin_revoked_sessions"
    __table_args__ = (
        CheckConstraint(
            "length(btrim(subject)) > 0",
            name="chk_admin_revoked_sessions_subject_nonempty",
        ),
        CheckConstraint(
            "length(btrim(reason)) > 0",
            name="chk_admin_revoked_sessions_reason_nonempty",
        ),
        Index("idx_admin_revoked_sessions_expires_at", "expires_at"),
    )

    jti: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="logout")
    revoked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AdminAuthRateLimit(Base):
    __tablename__ = "admin_auth_rate_limits"
    __table_args__ = (
        CheckConstraint(
            "bucket_key ~ '^[0-9a-f]{64}$'",
            name="chk_admin_auth_rate_limits_bucket_hex",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="chk_admin_auth_rate_limits_attempt_count",
        ),
        Index("idx_admin_auth_rate_limits_locked_until", "locked_until"),
    )

    bucket_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    window_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=func.now()
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=func.now(), onupdate=func.now()
    )
