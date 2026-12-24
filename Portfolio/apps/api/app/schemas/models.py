"""
Pydantic v2 Schemas for API Requests, Responses, and Entities.
"""

from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


# Health Check Schema
class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "nova-api"
    version: str = "0.1.0"
    environment: str = "development"


# Skill Schemas
class SkillBase(BaseModel):
    name: str
    category: str | None = None
    proficiency: int | None = Field(None, ge=1, le=5)
    first_seen: date | None = None


class SkillResponse(SkillBase):
    model_config = ConfigDict(from_attributes=True)
    id: UUID


# Project Schemas
class ProjectBase(BaseModel):
    slug: str
    title: str
    short_description: str | None = None
    long_description: str | None = None
    source: str = "github"
    github_repo_url: str | None = None
    live_demo_url: str | None = None
    drive_fallback_url: str | None = None
    linkedin_post_url: str | None = None
    youtube_video_url: str | None = None
    cover_image_url: str | None = None
    tech_stack: list[str] = Field(default_factory=list)
    status: str = "draft"

    @field_validator("tech_stack", mode="before")
    @classmethod
    def _normalize_tech_stack(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, (list, tuple, set)):
            return list(v)
        return v


class ProjectResponse(ProjectBase):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    updated_at: datetime
    started_at: date | None = None


# Pending Changes & Approval Queue
class PendingChangeBase(BaseModel):
    agent: str
    entity_type: str
    entity_id: UUID | None = None
    proposal_key: str | None = None
    source_version: str | None = None
    diff: dict[str, Any]
    ai_rationale: str


class PendingChangeCreate(PendingChangeBase):
    pass


class PendingChangeResponse(PendingChangeBase):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    created_at: datetime
    reviewed_at: datetime | None = None
    decision: str | None = None


class ReviewChangeRequest(BaseModel):
    decision: Literal["approved", "rejected", "edited_then_approved"]
    patch: dict[str, Any] | None = None


# Connector Schemas
class ConnectorResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    platform: str
    enabled: bool
    last_synced_at: datetime | None = None
    config: dict[str, Any] | None = None


# Internal Polling Schemas
class GitHubRepoPollResult(BaseModel):
    repository: str
    status: Literal["queued", "skipped_duplicate", "skipped_unchanged", "skipped_rejected", "failed"]
    proposal_id: str | None = None
    error: str | None = None


class GitHubPollSummaryResponse(BaseModel):
    status: Literal["success", "partial_failure", "failed", "skipped"]
    message: str
    repositories_attempted: int
    repositories_succeeded: int
    repositories_failed: int
    proposals_queued: int
    proposals_skipped_duplicate: int = 0
    results: list[GitHubRepoPollResult] = Field(default_factory=list)


# Admin Authentication Lifecycle Schemas (C2-E.5-D)
class AdminAuthLoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=256)
    client_ip: str = Field(default="unknown", max_length=128)


class AdminAuthUserResponse(BaseModel):
    id: str
    email: str
    role: Literal["admin"] = "admin"


class AdminAuthLoginResponse(BaseModel):
    authenticated: Literal[True] = True
    user: AdminAuthUserResponse


class AdminSessionRevokeRequest(BaseModel):
    jti: UUID
    subject: str = Field(min_length=1, max_length=200)
    expires_at: datetime
    reason: str = Field(default="logout", min_length=1, max_length=64)


class AdminSessionRevocationStatusResponse(BaseModel):
    jti: UUID
    revoked: bool
