"""
GitHub Webhook Ingestion Router.
Sourced from NOVA_01 §2 and NOVA_07 §1.
"""

import json
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.github_agent import GitHubAgent
from app.connectors.github import github_connector, verify_github_signature
from app.core.config import (
    is_placeholder_internal_secret,
    is_production_like_environment,
    settings,
)
from app.core.database import get_db
from app.core.logging import logger
from app.models.db_models import PendingChange, Project
from app.services.github_identity import (
    classify_existing_github_proposal,
    compute_github_proposal_key,
    compute_github_source_version,
    extract_owner_repo_from_payload,
    extract_rows,
    find_matching_project_id,
    normalize_repo_url,
    slugify_repo_name,
    snapshot_pending_change,
    snapshot_project,
)

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


@router.post("/github")
async def handle_github_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(None, alias="X-Hub-Signature-256"),
    x_github_event: str = Header("push", alias="X-GitHub-Event"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    body_bytes = await request.body()
    webhook_secret = (settings.GITHUB_WEBHOOK_SECRET or "").strip()

    if is_production_like_environment(settings.ENVIRONMENT) and is_placeholder_internal_secret(
        webhook_secret
    ):
        logger.error("Rejected GitHub webhook: GITHUB_WEBHOOK_SECRET is not configured.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Webhook authentication is not configured.",
        )

    if (
        webhook_secret
        and not is_placeholder_internal_secret(webhook_secret)
        and not verify_github_signature(body_bytes, x_hub_signature_256, webhook_secret)
    ):
        logger.warning("Rejected GitHub webhook with invalid HMAC signature.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature.",
        )

    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from e

    repo_data = payload.get("repository", {})
    if not isinstance(repo_data, dict):
        return {"status": "ignored", "reason": "No repository payload found."}
    repo_name = repo_data.get("name")

    if not repo_name:
        return {"status": "ignored", "reason": "No repository payload found."}

    if x_github_event != "push":
        return {"status": "ignored", "reason": f"Unsupported GitHub event '{x_github_event}'."}

    ref = str(payload.get("ref") or "").strip()
    if ref and not ref.startswith("refs/heads/"):
        return {"status": "ignored", "reason": f"Non-branch ref ignored ({ref})."}

    raw_after = str(payload.get("after") or "").strip()
    if raw_after and set(raw_after) == {"0"}:
        return {"status": "ignored", "reason": "Branch deletion event ignored."}

    payload_default_branch = str(repo_data.get("default_branch") or "").strip()
    if ref and payload_default_branch and ref != f"refs/heads/{payload_default_branch}":
        return {"status": "ignored", "reason": f"Non-default branch push ignored ({ref})."}

    owner_repo = extract_owner_repo_from_payload(repo_data)
    if owner_repo is None:
        return {"status": "ignored", "reason": "Repository owner/name could not be resolved."}

    owner, repo = owner_repo
    logger.info("Received GitHub '%s' event for '%s/%s'", x_github_event, owner, repo)

    try:
        raw_item = await github_connector.fetch_repository(owner, repo)
    except Exception as exc:
        logger.warning(
            "Skipping webhook ingestion for '%s/%s': authoritative fetch failed (%s).",
            owner,
            repo,
            type(exc).__name__,
        )
        return {
            "status": "ignored",
            "reason": "Unable to fetch authoritative repository content.",
        }

    repo_payload = dict(raw_item.payload or {})
    repo_payload.setdefault("name", repo)
    repo_payload.setdefault("full_name", f"{owner}/{repo}")

    authoritative_default_branch = str(
        repo_payload.get("default_branch") or payload_default_branch or "main"
    ).strip()
    if ref and ref != f"refs/heads/{authoritative_default_branch}":
        return {
            "status": "ignored",
            "reason": f"Non-default branch push ignored ({ref}).",
        }

    commits = payload.get("commits") if isinstance(payload.get("commits"), list) else []
    head_commit = payload.get("head_commit") if isinstance(payload.get("head_commit"), dict) else {}
    last_commit_id = (
        commits[-1].get("id")
        if commits and isinstance(commits[-1], dict)
        else None
    )
    webhook_sha = raw_after or head_commit.get("id") or last_commit_id
    if isinstance(webhook_sha, str) and set(webhook_sha.strip()) == {"0"}:
        webhook_sha = None

    fetched_sha = repo_payload.get("latest_commit_sha")
    if not fetched_sha and not webhook_sha:
        return {
            "status": "ignored",
            "reason": "Missing commit SHA for repository snapshot.",
        }

    # Source identity must match the authoritative repository content actually processed
    if not fetched_sha and webhook_sha:
        repo_payload["latest_commit_sha"] = webhook_sha

    proposal_key = compute_github_proposal_key(repo_payload)
    source_version = compute_github_source_version(repo_payload)
    normalized_url = normalize_repo_url(str(repo_payload.get("html_url") or repo_data.get("html_url") or ""))
    candidate_slug = slugify_repo_name(str(repo_payload.get("name") or repo_name))

    project_res = await db.execute(select(Project))
    project_snapshots = [snapshot_project(r) for r in extract_rows(project_res)]
    existing_project_id = find_matching_project_id(
        project_snapshots,
        normalized_url=normalized_url,
        candidate_slug=candidate_slug,
    )

    pending_res = await db.execute(
        select(PendingChange).where(PendingChange.entity_type == "project")
    )
    pending_snapshots = [snapshot_pending_change(r) for r in extract_rows(pending_res)]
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
        skip_status = (
            "skipped_duplicate"
            if reason == "open_duplicate"
            else ("skipped_rejected" if reason == "rejected_unchanged" else "skipped_unchanged")
        )
        return {
            "status": skip_status,
            "event": x_github_event,
            "proposal_id": str(matched_row.id) if matched_row.id else None,
            "proposal_agent": matched_row.agent or "github_agent",
            "entity_type": matched_row.entity_type or "project",
        }

    proposal = await GitHubAgent.process_repository(
        repo_payload,
        db=db,
        existing_project_id=str(existing_project_id) if existing_project_id else None,
    )

    if proposal.get("duplicate_skipped"):
        skip_reason = proposal.get("skip_reason")
        skip_status = (
            "skipped_rejected"
            if skip_reason == "rejected_unchanged"
            else ("skipped_unchanged" if skip_reason == "reviewed_unchanged" else "skipped_duplicate")
        )
        return {
            "status": skip_status,
            "event": x_github_event,
            "proposal_id": str(proposal.get("id")) if proposal.get("id") else None,
            "proposal_agent": proposal.get("agent"),
            "entity_type": proposal.get("entity_type"),
        }

    return {
        "status": "queued_for_approval",
        "event": x_github_event,
        "proposal_id": str(proposal.get("id")) if proposal.get("id") else None,
        "proposal_agent": proposal.get("agent"),
        "entity_type": proposal.get("entity_type"),
    }
