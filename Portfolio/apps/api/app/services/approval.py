"""
Approval Service Layer & Invariant Enforcement.
Sourced from NOVA_01 §4 and NOVA_06 §15, §22.
"""

import re
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger
from app.models.db_models import PendingChange, Project
from app.schemas.models import PendingChangeCreate, ReviewChangeRequest
from app.services.github_identity import (
    acquire_proposal_lock,
    extract_rows,
    matches_pending_target,
    normalize_repo_url,
)
from app.services.knowledge_graph import knowledge_graph_service


class PendingChangeNotFoundError(LookupError):
    """Raised when a pending change record does not exist."""


class TargetEntityNotFoundError(LookupError):
    """Raised when the target live entity referenced by a pending change does not exist."""


class DuplicateReviewError(ValueError):
    """Raised when attempting to review an already-reviewed pending change."""


class UnsupportedEntityTypeError(ValueError):
    """Raised when a pending change targets an unsupported entity type."""


SUPPORTED_ENTITY_TYPES = frozenset({"project"})
VALID_REVIEW_DECISIONS = frozenset({"approved", "rejected", "edited_then_approved"})

def _is_expected_open_proposal_unique_violation(exc: IntegrityError) -> bool:
    """
    Returns True only when IntegrityError specifically reports a unique-constraint
    violation on uq_pending_changes_open_proposal_key (PostgreSQL SQLSTATE 23505).
    """
    orig = getattr(exc, "orig", None)
    driver_exc = (
        getattr(orig, "driver_exception", None)
        or getattr(orig, "orig", None)
        or getattr(orig, "__cause__", None)
    )
    sqlstate = (
        getattr(orig, "sqlstate", None)
        or getattr(orig, "pgcode", None)
        or getattr(driver_exc, "sqlstate", None)
    )
    diag = getattr(orig, "diag", None)
    constraint_name = (
        getattr(orig, "constraint_name", None)
        or getattr(driver_exc, "constraint_name", None)
        or getattr(diag, "constraint_name", None)
    )

    if constraint_name is not None:
        return sqlstate in (None, "23505") and constraint_name == "uq_pending_changes_open_proposal_key"

    if sqlstate is not None and sqlstate != "23505":
        return False

    detail_text = f"{orig or ''} {exc}".lower()
    return "uq_pending_changes_open_proposal_key" in detail_text
# Explicit allowlist of user/AI-editable columns on Project.
# Excludes primary keys (id), system-managed status/timestamps/vectors (status, updated_at, embedding),
# and ORM relationships (skills).
WRITABLE_PROJECT_FIELDS = frozenset({
    "slug",
    "title",
    "short_description",
    "long_description",
    "source",
    "github_repo_url",
    "live_demo_url",
    "drive_fallback_url",
    "linkedin_post_url",
    "youtube_video_url",
    "cover_image_url",
    "tech_stack",
    "started_at",
})


def _sanitize_project_fields(diff: dict[str, Any]) -> dict[str, Any]:
    """Filters diff/patch keys strictly to WRITABLE_PROJECT_FIELDS."""
    sanitized: dict[str, Any] = {}
    for key in WRITABLE_PROJECT_FIELDS:
        if key in diff:
            value = diff[key]
            if key == "started_at" and isinstance(value, str):
                value = date.fromisoformat(value) if value.strip() else None
            sanitized[key] = value
    return sanitized


class ApprovalService:
    @staticmethod
    def validate_proposal(proposal: PendingChangeCreate) -> None:
        if not proposal.ai_rationale or not proposal.ai_rationale.strip():
            raise ValueError("All proposed changes must include a non-empty 'ai_rationale'.")
        if not proposal.diff:
            raise ValueError("Proposed change 'diff' cannot be empty.")

    @staticmethod
    async def propose_change(
        proposal: PendingChangeCreate,
        db: AsyncSession | None = None,
        *,
        commit: bool = True,
    ) -> dict[str, Any]:
        ApprovalService.validate_proposal(proposal)
        logger.info(
            "Agent '%s' proposed change for entity '%s' (id: %s)",
            proposal.agent,
            proposal.entity_type,
            proposal.entity_id
        )
        if db is not None:
            entity_id_val: UUID | None = None
            if proposal.entity_id:
                if isinstance(proposal.entity_id, UUID):
                    entity_id_val = proposal.entity_id
                else:
                    try:
                        entity_id_val = UUID(str(proposal.entity_id))
                    except (ValueError, TypeError):
                        entity_id_val = None

            pending_obj = PendingChange(
                agent=proposal.agent,
                entity_type=proposal.entity_type,
                entity_id=entity_id_val,
                proposal_key=proposal.proposal_key,
                source_version=proposal.source_version,
                diff=proposal.diff,
                ai_rationale=proposal.ai_rationale,
            )

            def _to_response(record: PendingChange, *, duplicate_skipped: bool = False, skip_reason: str | None = None) -> dict[str, Any]:
                res: dict[str, Any] = {
                    "id": record.id,
                    "agent": record.agent,
                    "entity_type": record.entity_type,
                    "entity_id": record.entity_id,
                    "proposal_key": getattr(record, "proposal_key", None),
                    "source_version": getattr(record, "source_version", None),
                    "diff": record.diff,
                    "ai_rationale": record.ai_rationale,
                    "decision": record.decision,
                    "created_at": record.created_at,
                }
                if duplicate_skipped:
                    res["duplicate_skipped"] = True
                    if skip_reason:
                        res["skip_reason"] = skip_reason
                return res

            diff_url = normalize_repo_url(proposal.diff.get("github_repo_url"))
            diff_slug = str(proposal.diff.get("slug") or "").strip().lower()
            should_dedup = bool(proposal.proposal_key or entity_id_val or diff_url or diff_slug)

            async def _find_existing_conflict(*, open_only: bool = False) -> tuple[PendingChange, str] | None:
                if not should_dedup:
                    return None
                if proposal.proposal_key:
                    stmt = select(PendingChange).where(
                        PendingChange.entity_type == proposal.entity_type,
                        or_(
                            PendingChange.proposal_key == proposal.proposal_key,
                            PendingChange.decision.is_(None),
                        ),
                    )
                else:
                    stmt = select(PendingChange).where(
                        PendingChange.entity_type == proposal.entity_type,
                        PendingChange.decision.is_(None),
                    )

                existing_res = await db.execute(stmt)
                candidates = [
                    row
                    for row in extract_rows(existing_res)
                    if getattr(row, "entity_type", None) == proposal.entity_type
                    and matches_pending_target(
                        row,
                        proposal_key=proposal.proposal_key,
                        existing_project_id=entity_id_val,
                        normalized_url=diff_url,
                        candidate_slug=diff_slug,
                    )
                ]
                for row in candidates:
                    if row.decision is None:
                        return row, "open_duplicate"
                if open_only:
                    return None
                if proposal.source_version and proposal.proposal_key:
                    for row in candidates:
                        if (
                            row.decision == "rejected"
                            and getattr(row, "proposal_key", None) == proposal.proposal_key
                            and getattr(row, "source_version", None) == proposal.source_version
                        ):
                            return row, "rejected_unchanged"
                    for row in candidates:
                        if (
                            row.decision in ("approved", "edited_then_approved")
                            and getattr(row, "proposal_key", None) == proposal.proposal_key
                            and getattr(row, "source_version", None) == proposal.source_version
                        ):
                            return row, "reviewed_unchanged"
                return None

            async def _persist_pending() -> dict[str, Any]:
                existing = await _find_existing_conflict(open_only=False)
                if existing is not None:
                    row, reason = existing
                    return _to_response(row, duplicate_skipped=True, skip_reason=reason)

                try:
                    if commit:
                        db.add(pending_obj)
                        await db.commit()
                        await db.refresh(pending_obj)
                    elif hasattr(db, "begin_nested"):
                        async with db.begin_nested():
                            db.add(pending_obj)
                            await db.flush()
                    else:
                        db.add(pending_obj)
                        await db.flush()
                except IntegrityError as exc:
                    if commit:
                        await db.rollback()
                    if _is_expected_open_proposal_unique_violation(exc):
                        conflict = await _find_existing_conflict(open_only=True)
                        if conflict is not None:
                            row, reason = conflict
                            return _to_response(row, duplicate_skipped=True, skip_reason=reason)
                    raise
                except Exception:
                    if commit:
                        await db.rollback()
                    raise

                return _to_response(pending_obj)

            lock_key = proposal.proposal_key or (f"entity:{entity_id_val}" if entity_id_val else None)
            if lock_key:
                async with acquire_proposal_lock(db, proposal.entity_type, lock_key):
                    return await _persist_pending()

            return await _persist_pending()

        return {
            "agent": proposal.agent,
            "entity_type": proposal.entity_type,
            "entity_id": proposal.entity_id,
            "proposal_key": proposal.proposal_key,
            "source_version": proposal.source_version,
            "diff": proposal.diff,
            "ai_rationale": proposal.ai_rationale,
            "decision": None,
            "created_at": datetime.now(UTC)
        }

    @staticmethod
    async def review_change(
        change_id: UUID,
        review: ReviewChangeRequest,
        existing_diff: dict[str, Any] | None = None,
        db: AsyncSession | None = None,
    ) -> dict[str, Any]:
        if db is None:
            raise ValueError("Database session is required to review a pending change.")

        if review.decision not in VALID_REVIEW_DECISIONS:
            raise ValueError(f"Invalid review decision: '{review.decision}'.")

        logger.info("Change %s reviewed with decision: %s", change_id, review.decision)

        # Acquire a row-level exclusive lock on the pending proposal so concurrent reviews serialize
        stmt = (
            select(PendingChange)
            .where(PendingChange.id == change_id)
            .with_for_update()
        )
        result = await db.execute(stmt)
        pending_record = result.scalar_one_or_none()

        if pending_record is None:
            raise PendingChangeNotFoundError(f"Pending change '{change_id}' not found.")

        if pending_record.decision is not None:
            raise DuplicateReviewError(
                f"Pending change '{change_id}' has already been reviewed with decision '{pending_record.decision}'."
            )

        entity_type = (pending_record.entity_type or "").strip().lower()
        if entity_type not in SUPPORTED_ENTITY_TYPES:
            raise UnsupportedEntityTypeError(
                f"Unsupported entity_type '{pending_record.entity_type}'. Only 'project' is supported."
            )

        reviewed_at = datetime.now(UTC)
        original_decision = pending_record.decision
        original_reviewed_at = pending_record.reviewed_at

        if review.decision == "rejected":
            try:
                pending_record.decision = "rejected"
                pending_record.reviewed_at = reviewed_at
                await db.commit()
            except Exception:
                pending_record.decision = original_decision
                pending_record.reviewed_at = original_reviewed_at
                await db.rollback()
                raise

            return {
                "id": change_id,
                "decision": "rejected",
                "reviewed_at": reviewed_at,
                "live_tables_mutated": False
            }

        base_diff = existing_diff if existing_diff is not None else (pending_record.diff or {})
        final_diff = dict(base_diff)
        if review.patch:
            final_diff.update(review.patch)

        sanitized_diff = _sanitize_project_fields(final_diff)
        live_mutated = False
        revalidation_slug: str | None = None

        try:
            if pending_record.entity_id:
                project = await db.get(Project, pending_record.entity_id)
                if project is None:
                    raise TargetEntityNotFoundError(
                        f"Target project '{pending_record.entity_id}' not found."
                    )
                for field, value in sanitized_diff.items():
                    setattr(project, field, value)
                project.status = "published"
                revalidation_slug = project.slug
                live_mutated = True
            else:
                raw_slug = sanitized_diff.get("slug")
                if not raw_slug and sanitized_diff.get("title"):
                    raw_slug = re.sub(r"[^a-z0-9]+", "-", str(sanitized_diff["title"]).lower()).strip("-")
                slug_value = str(raw_slug or f"project-{str(change_id)[:8]}")

                new_project = Project(
                    slug=slug_value,
                    title=sanitized_diff.get("title", "Untitled Project"),
                    short_description=sanitized_diff.get("short_description"),
                    long_description=sanitized_diff.get("long_description"),
                    source=sanitized_diff.get("source", "github"),
                    github_repo_url=sanitized_diff.get("github_repo_url"),
                    live_demo_url=sanitized_diff.get("live_demo_url"),
                    drive_fallback_url=sanitized_diff.get("drive_fallback_url"),
                    linkedin_post_url=sanitized_diff.get("linkedin_post_url"),
                    youtube_video_url=sanitized_diff.get("youtube_video_url"),
                    cover_image_url=sanitized_diff.get("cover_image_url"),
                    tech_stack=sanitized_diff.get("tech_stack") or [],
                    started_at=sanitized_diff.get("started_at"),
                    status="published",
                )
                db.add(new_project)
                revalidation_slug = slug_value
                live_mutated = True

            if not live_mutated:
                raise RuntimeError("Approval did not mutate any live entity.")

            pending_record.decision = review.decision
            pending_record.reviewed_at = reviewed_at
            await db.flush()
            await db.commit()
        except Exception:
            await db.rollback()
            if not isinstance(db, AsyncSession):
                pending_record.decision = original_decision
                pending_record.reviewed_at = original_reviewed_at
            raise

        revalidation_paths = ["/", "/projects"]
        if revalidation_slug:
            revalidation_paths.append(f"/projects/{revalidation_slug}")

        revalidation_status = await knowledge_graph_service.trigger_frontend_revalidation(revalidation_paths)

        return {
            "id": change_id,
            "decision": review.decision,
            "reviewed_at": reviewed_at,
            "live_tables_mutated": live_mutated,
            "final_diff": sanitized_diff,
            "revalidation": revalidation_status
        }
