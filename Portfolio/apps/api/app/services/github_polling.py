"""
GitHub Scheduled Polling Service.
Reuses GitHubConnector (and GitHubAppAuth) + GitHubAgent + ApprovalService
to queue draft proposals into pending_changes without mutating live tables.
"""

import re
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.github_agent import GitHubAgent
from app.connectors.github import github_connector
from app.core.config import settings
from app.core.logging import logger
from app.models.db_models import Connector, PendingChange, Project
from app.schemas.models import GitHubPollSummaryResponse, GitHubRepoPollResult
from app.services.github_identity import (
    PendingProposalSnapshot,
    ProjectSnapshot,
    classify_existing_github_proposal,
    compute_github_proposal_key,
    compute_github_source_version,
    extract_rows,
    find_matching_project_id,
    normalize_repo_url,
    sanitize_error_message,
    slugify_repo_name,
    snapshot_pending_change,
    snapshot_project,
)

_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class DatabasePollingError(RuntimeError):
    """Raised when the database fails during internal GitHub polling."""


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _parse_owner_repo(repo_entry: str) -> tuple[str, str] | None:
    cleaned = (repo_entry or "").strip()
    if not _REPO_PATTERN.match(cleaned):
        return None
    owner, _, repo = cleaned.partition("/")
    return owner, repo


async def poll_configured_github_repositories(
    db: AsyncSession,
    repositories: list[str] | None = None,
) -> GitHubPollSummaryResponse:
    """
    Polls configured GitHub repositories and queues draft proposals into pending_changes.

    Transaction & concurrency safety:
    - Materializes PendingChange, Project, and Connector state into detached snapshots before
      entering the repository loop so a rollback on IntegrityError never causes MissingGreenlet.
    - Updates Connector.last_synced_at via an explicit SQL UPDATE using poll_started_at captured
      before the first repository fetch, preventing concurrent commits from being skipped.
    """
    configured_repos = list(repositories if repositories is not None else settings.GITHUB_REPOSITORIES)
    if not configured_repos:
        logger.info("GitHub poll skipped: no repositories configured in GITHUB_REPOSITORIES.")
        return GitHubPollSummaryResponse(
            status="skipped",
            message="No GitHub repositories configured for polling.",
            repositories_attempted=0,
            repositories_succeeded=0,
            repositories_failed=0,
            proposals_queued=0,
            proposals_skipped_duplicate=0,
            results=[],
        )

    pending_snapshots: list[PendingProposalSnapshot] = []
    project_snapshots: list[ProjectSnapshot] = []
    has_github_connector = False
    last_synced_at: datetime | None = None

    try:
        pending_res = await db.execute(
            select(PendingChange).where(PendingChange.entity_type == "project")
        )
        pending_snapshots = [snapshot_pending_change(r) for r in extract_rows(pending_res)]

        project_res = await db.execute(select(Project))
        project_snapshots = [snapshot_project(r) for r in extract_rows(project_res)]

        connector_res = await db.execute(
            select(Connector).where(Connector.platform == "github")
        )
        github_connector_row = connector_res.scalar_one_or_none()
        if github_connector_row is not None:
            has_github_connector = True
            if github_connector_row.last_synced_at is not None:
                last_synced_at = github_connector_row.last_synced_at
                if last_synced_at.tzinfo is None:
                    last_synced_at = last_synced_at.replace(tzinfo=UTC)
    except Exception as exc:
        await db.rollback()
        logger.error("Database query failed during GitHub polling initialization: %s", type(exc).__name__)
        raise DatabasePollingError("Database unavailable during GitHub polling.") from exc

    poll_started_at = datetime.now(UTC)

    results: list[GitHubRepoPollResult] = []
    attempted = len(configured_repos)
    succeeded = 0
    failed = 0
    proposals_queued = 0
    proposals_skipped_duplicate = 0

    for repo_entry in configured_repos:
        parsed = _parse_owner_repo(repo_entry)
        if parsed is None:
            failed += 1
            results.append(
                GitHubRepoPollResult(
                    repository=repo_entry,
                    status="failed",
                    error="Invalid repository format; expected 'owner/repo'.",
                )
            )
            continue

        owner, repo = parsed

        try:
            raw_item = await github_connector.fetch_repository(owner, repo)
        except Exception as exc:  # noqa: BLE001
            # Isolate per-repo GitHub/auth failures; BaseException/CancelledError propagate.
            failed += 1
            logger.warning("GitHub fetch failed for '%s': %s", repo_entry, type(exc).__name__)
            results.append(
                GitHubRepoPollResult(
                    repository=repo_entry,
                    status="failed",
                    error=sanitize_error_message(exc),
                )
            )
            continue

        payload = dict(raw_item.payload or {})
        payload.setdefault("full_name", f"{owner}/{repo}")
        repo_name = str(payload.get("name") or repo)
        candidate_slug = slugify_repo_name(repo_name)
        html_url = str(payload.get("html_url") or f"https://github.com/{owner}/{repo}").strip()
        normalized_url = normalize_repo_url(html_url)
        proposal_key = compute_github_proposal_key(payload)
        source_version = compute_github_source_version(payload)

        pushed_dt = _parse_iso_datetime(payload.get("pushed_at"))
        if last_synced_at is not None and pushed_dt is not None and pushed_dt <= last_synced_at:
            succeeded += 1
            results.append(
                GitHubRepoPollResult(
                    repository=repo_entry,
                    status="skipped_unchanged",
                )
            )
            continue

        existing_project_id = find_matching_project_id(
            project_snapshots,
            normalized_url=normalized_url,
            candidate_slug=candidate_slug,
        )

        existing_match = classify_existing_github_proposal(
            pending_snapshots,
            proposal_key=proposal_key,
            source_version=source_version,
            existing_project_id=existing_project_id,
            normalized_url=normalized_url,
            candidate_slug=candidate_slug,
        )
        if existing_match is not None:
            reason, matched_row = existing_match
            succeeded += 1
            if reason == "open_duplicate":
                proposals_skipped_duplicate += 1
                result_status = "skipped_duplicate"
            elif reason == "rejected_unchanged":
                result_status = "skipped_rejected"
            else:
                result_status = "skipped_unchanged"
            results.append(
                GitHubRepoPollResult(
                    repository=repo_entry,
                    status=result_status,
                    proposal_id=str(matched_row.id) if matched_row.id else None,
                )
            )
            continue

        try:
            queued = await GitHubAgent.process_repository(
                payload,
                db=db,
                existing_project_id=str(existing_project_id) if existing_project_id else None,
            )
        except (SQLAlchemyError, OSError, ConnectionError) as exc:
            await db.rollback()
            logger.error("Database persistence failed for '%s': %s", repo_entry, type(exc).__name__)
            raise DatabasePollingError("Database persistence failure during GitHub polling.") from exc
        except Exception as exc:  # noqa: BLE001
            # Isolate non-DB agent/Gemini failures after DB errors re-raise; BaseException/CancelledError propagate.
            failed += 1
            logger.warning("GitHub agent processing failed for '%s': %s", repo_entry, type(exc).__name__)
            results.append(
                GitHubRepoPollResult(
                    repository=repo_entry,
                    status="failed",
                    error=sanitize_error_message(exc),
                )
            )
            continue

        proposal_uuid = queued.get("id")
        if queued.get("duplicate_skipped"):
            skip_reason = queued.get("skip_reason")
            succeeded += 1
            if skip_reason == "rejected_unchanged":
                result_status = "skipped_rejected"
            elif skip_reason == "reviewed_unchanged":
                result_status = "skipped_unchanged"
            else:
                proposals_skipped_duplicate += 1
                result_status = "skipped_duplicate"
            pending_snapshots.append(
                PendingProposalSnapshot(
                    id=proposal_uuid,
                    agent=str(queued.get("agent") or "github_agent"),
                    entity_type="project",
                    entity_id=existing_project_id,
                    proposal_key=queued.get("proposal_key") or proposal_key,
                    source_version=queued.get("source_version") or source_version,
                    diff=dict(queued.get("diff") or {}),
                    decision=queued.get("decision"),
                )
            )
            results.append(
                GitHubRepoPollResult(
                    repository=repo_entry,
                    status=result_status,
                    proposal_id=str(proposal_uuid) if proposal_uuid is not None else None,
                )
            )
            continue

        pending_snapshots.append(
            PendingProposalSnapshot(
                id=proposal_uuid,
                agent=str(queued.get("agent") or "github_agent"),
                entity_type="project",
                entity_id=existing_project_id,
                proposal_key=proposal_key,
                source_version=source_version,
                diff=dict(queued.get("diff") or {}),
                decision=None,
            )
        )

        succeeded += 1
        proposals_queued += 1
        results.append(
            GitHubRepoPollResult(
                repository=repo_entry,
                status="queued",
                proposal_id=str(proposal_uuid) if proposal_uuid is not None else None,
            )
        )

    if has_github_connector and failed == 0 and attempted > 0:
        try:
            await db.execute(
                update(Connector)
                .where(Connector.platform == "github")
                .values(last_synced_at=poll_started_at)
            )
            await db.commit()
        except (SQLAlchemyError, OSError, ConnectionError) as exc:
            await db.rollback()
            logger.error("Failed to update GitHub connector sync timestamp: %s", type(exc).__name__)
            raise DatabasePollingError("Failed to update connector sync state.") from exc

    if failed == 0:
        overall_status = "success"
        message = (
            f"GitHub poll completed: {proposals_queued} proposal(s) queued "
            f"across {attempted} repository(ies)."
        )
    elif succeeded > 0:
        overall_status = "partial_failure"
        message = (
            f"GitHub poll completed with {failed} failure(s) "
            f"out of {attempted} repository(ies)."
        )
    else:
        overall_status = "failed"
        message = f"GitHub poll failed for all {attempted} repository(ies)."

    return GitHubPollSummaryResponse(
        status=overall_status,
        message=message,
        repositories_attempted=attempted,
        repositories_succeeded=succeeded,
        repositories_failed=failed,
        proposals_queued=proposals_queued,
        proposals_skipped_duplicate=proposals_skipped_duplicate,
        results=results,
    )
