"""
Shared GitHub Proposal Identity, Concurrency Locking, Deduplication, and Error Sanitization.
Used across GitHub polling, GitHub webhooks, GitHubAgent, and ApprovalService.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redaction import redact_sensitive_text, sanitize_error_message
from app.models.db_models import PendingChange, Project

_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

_LOOP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


@dataclass(frozen=True, slots=True)
class PendingProposalSnapshot:
    """Detached, immutable snapshot of a PendingChange row safe across session rollbacks."""

    id: UUID | None
    agent: str
    entity_type: str
    entity_id: UUID | None
    proposal_key: str | None
    source_version: str | None
    diff: dict[str, Any]
    decision: str | None


@dataclass(frozen=True, slots=True)
class ProjectSnapshot:
    """Detached, immutable snapshot of a Project row safe across session rollbacks."""

    id: UUID
    slug: str
    github_repo_url: str | None


def snapshot_pending_change(row: PendingChange) -> PendingProposalSnapshot:
    return PendingProposalSnapshot(
        id=getattr(row, "id", None),
        agent=str(getattr(row, "agent", "") or ""),
        entity_type=str(getattr(row, "entity_type", "") or ""),
        entity_id=getattr(row, "entity_id", None),
        proposal_key=getattr(row, "proposal_key", None),
        source_version=getattr(row, "source_version", None),
        diff=dict(row.diff) if isinstance(getattr(row, "diff", None), dict) else {},
        decision=getattr(row, "decision", None),
    )


def snapshot_project(row: Project) -> ProjectSnapshot:
    return ProjectSnapshot(
        id=row.id,
        slug=str(getattr(row, "slug", "") or ""),
        github_repo_url=getattr(row, "github_repo_url", None),
    )


__all__ = [
    "PendingProposalSnapshot",
    "ProjectSnapshot",
    "acquire_proposal_lock",
    "advisory_lock_id",
    "classify_existing_github_proposal",
    "compute_github_proposal_key",
    "compute_github_source_version",
    "extract_owner_repo_from_payload",
    "extract_rows",
    "find_matching_project_id",
    "matches_pending_target",
    "normalize_repo_url",
    "redact_sensitive_text",
    "sanitize_error_message",
    "slugify_repo_name",
    "snapshot_pending_change",
    "snapshot_project",
]


def normalize_repo_url(url: str | None) -> str:
    """Normalizes a repository URL for stable comparisons."""
    normalized = (url or "").strip().rstrip("/").lower()
    return normalized.removesuffix(".git")


def slugify_repo_name(name: str) -> str:
    return name.strip().lower().replace(" ", "-").replace("_", "-")


def extract_owner_repo_from_payload(repo_data: dict[str, Any]) -> tuple[str, str] | None:
    """Extracts (owner, repo) from full_name or a github.com html_url."""
    full_name = str(repo_data.get("full_name") or "").strip()
    if _REPO_PATTERN.match(full_name):
        owner, _, repo = full_name.partition("/")
        return owner, repo

    raw_url = str(repo_data.get("html_url") or "").strip()
    if raw_url:
        parsed = urlparse(raw_url)
        if (parsed.hostname or "").lower() in {"github.com", "www.github.com"}:
            parts = [p for p in parsed.path.strip("/").split("/") if p]
            if len(parts) >= 2:
                owner = parts[0]
                repo = parts[1].removesuffix(".git")
                candidate = f"{owner}/{repo}"
                if _REPO_PATTERN.match(candidate):
                    return owner, repo

    return None


def compute_github_proposal_key(repo_payload: dict[str, Any]) -> str:
    """
    Computes a stable, cross-channel target identity for a GitHub repository
    shared identically by scheduled polling and webhook ingestion.
    """
    full_name = str(repo_payload.get("full_name") or "").strip().lower()
    if _REPO_PATTERN.match(full_name):
        return f"github:{full_name}"

    raw_url = str(repo_payload.get("html_url") or "").strip()
    if raw_url:
        parsed = urlparse(raw_url)
        if (parsed.hostname or "").lower() in {"github.com", "www.github.com"}:
            parts = [p for p in parsed.path.strip("/").split("/") if p]
            if len(parts) >= 2:
                owner = parts[0].lower()
                repo = parts[1].lower().removesuffix(".git")
                candidate = f"{owner}/{repo}"
                if _REPO_PATTERN.match(candidate):
                    return f"github:{candidate}"
        normalized = normalize_repo_url(raw_url)
        if normalized:
            return f"url:{normalized}"

    name = str(repo_payload.get("name") or "").strip()
    if name:
        return f"project:{slugify_repo_name(name)}"

    return "project:unknown"


def compute_github_source_version(repo_payload: dict[str, Any]) -> str:
    """
    Computes a deterministic source snapshot identifier from commit SHA when available,
    or from canonical repository metadata/commits otherwise.
    """
    raw_sha = str(
        repo_payload.get("latest_commit_sha")
        or repo_payload.get("head_commit_sha")
        or repo_payload.get("after")
        or ""
    ).strip().lower()
    if raw_sha and set(raw_sha) != {"0"}:
        return f"sha:{raw_sha}"

    canonical = {
        "name": str(repo_payload.get("name") or "").strip().lower(),
        "full_name": str(repo_payload.get("full_name") or "").strip().lower(),
        "description": str(repo_payload.get("description") or "").strip(),
        "html_url": normalize_repo_url(repo_payload.get("html_url")),
        "pushed_at": str(repo_payload.get("pushed_at") or "").strip(),
        "topics": sorted(str(t).strip().lower() for t in (repo_payload.get("topics") or []) if t),
        "languages": sorted(str(lang).strip().lower() for lang in (repo_payload.get("languages") or []) if lang),
        "readme": str(repo_payload.get("readme") or "")[:3000],
        "recent_commits": [str(c).strip() for c in (repo_payload.get("recent_commits") or []) if c],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return f"hash:{digest}"


def extract_rows(result: Any) -> list[Any]:
    """Safely extracts rows from SQLAlchemy Result objects and lightweight test stubs."""
    if hasattr(result, "scalars"):
        return list(result.scalars().all())
    if hasattr(result, "scalar_one_or_none"):
        item = result.scalar_one_or_none()
        return [item] if item is not None else []
    return []


def advisory_lock_id(entity_type: str, proposal_key: str) -> int:
    """Generates a deterministic signed 64-bit integer key for pg_advisory_xact_lock."""
    digest = hashlib.sha256(f"nova:{entity_type}:{proposal_key}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@asynccontextmanager
async def acquire_proposal_lock(
    db: AsyncSession,
    entity_type: str,
    proposal_key: str,
) -> AsyncIterator[None]:
    """
    Serializes concurrent proposal checks/inserts for the same (entity_type, proposal_key).
    Acquires an event-loop-scoped asyncio.Lock and, on PostgreSQL, a transaction-level
    advisory lock (pg_advisory_xact_lock) released automatically on commit/rollback.
    """
    loop = asyncio.get_running_loop()
    locks_for_loop = _LOOP_LOCKS.setdefault(loop, {})
    lock_name = f"{entity_type}:{proposal_key}"
    lock = locks_for_loop.get(lock_name)
    if lock is None:
        lock = asyncio.Lock()
        locks_for_loop[lock_name] = lock

    async with lock:
        bind = db.get_bind() if hasattr(db, "get_bind") else None
        dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
        if dialect_name == "postgresql":
            await db.execute(
                text("SELECT pg_advisory_xact_lock(:lock_id)"),
                {"lock_id": advisory_lock_id(entity_type, proposal_key)},
            )
        yield


def find_matching_project_id(
    projects: list[ProjectSnapshot] | list[Project],
    *,
    normalized_url: str,
    candidate_slug: str,
) -> UUID | None:
    """Finds an existing live Project matching the repository URL or slug."""
    for project in projects:
        proj_url = normalize_repo_url(project.github_repo_url)
        if normalized_url and proj_url == normalized_url:
            return project.id
    for project in projects:
        proj_slug = str(project.slug or "").strip().lower()
        if candidate_slug and proj_slug == candidate_slug:
            return project.id
    return None


def matches_pending_target(
    row: PendingProposalSnapshot | PendingChange,
    *,
    proposal_key: str | None,
    existing_project_id: UUID | None,
    normalized_url: str,
    candidate_slug: str,
) -> bool:
    """
    Matches either modern rows (via proposal_key) or legacy pre-migration rows
    (proposal_key IS NULL) via reliable entity_id or diff github_repo_url/slug fields.
    Ambiguous legacy rows missing all identifiers safely return False.
    """
    row_key = getattr(row, "proposal_key", None)
    if row_key and proposal_key and row_key == proposal_key:
        return True

    row_entity_id = getattr(row, "entity_id", None)
    if existing_project_id is not None and row_entity_id == existing_project_id:
        return True

    diff = getattr(row, "diff", None)
    if isinstance(diff, dict):
        diff_url = normalize_repo_url(diff.get("github_repo_url"))
        if normalized_url and diff_url == normalized_url:
            return True
        if diff_url and proposal_key:
            derived_key = compute_github_proposal_key({"html_url": diff_url})
            if derived_key == proposal_key:
                return True
        diff_slug = str(diff.get("slug") or "").strip().lower()
        if candidate_slug and diff_slug == candidate_slug:
            return True

    return False


def classify_existing_github_proposal(
    pending_rows: list[PendingProposalSnapshot] | list[PendingChange],
    *,
    proposal_key: str,
    source_version: str,
    existing_project_id: UUID | None,
    normalized_url: str,
    candidate_slug: str,
) -> tuple[str, PendingProposalSnapshot | PendingChange] | None:
    """
    Determines whether a repository payload should be skipped based on existing PendingChange rows.

    Priority:
    1. Any open (decision is None) proposal for the same target -> ("open_duplicate", row).
    2. Any rejected proposal matching the exact source_version -> ("rejected_unchanged", row).
    3. Any approved proposal matching the exact source_version -> ("reviewed_unchanged", row).
    """
    matching_rows = [
        row
        for row in pending_rows
        if (row.entity_type or "").strip().lower() == "project"
        and matches_pending_target(
            row,
            proposal_key=proposal_key,
            existing_project_id=existing_project_id,
            normalized_url=normalized_url,
            candidate_slug=candidate_slug,
        )
    ]

    for row in matching_rows:
        if row.decision is None:
            return ("open_duplicate", row)

    if source_version:
        for row in matching_rows:
            if row.decision == "rejected" and row.source_version == source_version:
                return ("rejected_unchanged", row)
        for row in matching_rows:
            if row.decision in ("approved", "edited_then_approved") and row.source_version == source_version:
                return ("reviewed_unchanged", row)

    return None
