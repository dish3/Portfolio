"""
GitHub Webhook Ingestion Router.
Sourced from NOVA_01 §2, NOVA_07 §1, and C2-E.5-B Replay Protection.
"""

import json
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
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
from app.services.webhook_replay import (
    WebhookClaimDecision,
    WebhookLeaseLostError,
    claim_webhook_delivery,
    compute_raw_payload_sha256,
    mark_webhook_failed,
    mark_webhook_ignored,
    mark_webhook_processed,
    normalize_github_event,
    parse_github_delivery_id,
    persist_fenced_proposal,
    renew_webhook_lease,
    sanitize_webhook_error_code,
)

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


async def _read_bounded_webhook_body(request: Request, max_bytes: int) -> bytes:
    """
    Streams the incoming webhook request body up to max_bytes, rejecting oversized payloads
    with HTTP 413 without trusting Content-Length alone or buffering unbounded data.
    """
    raw_content_length = request.headers.get("content-length")
    if raw_content_length is not None:
        try:
            declared_length = int(raw_content_length.strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Content-Length header.",
            ) from exc
        if declared_length < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Content-Length header.",
            )
        if declared_length > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Webhook payload exceeds maximum allowed size of {max_bytes} bytes.",
            )

    chunks: list[bytes] = []
    total_bytes = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Webhook payload exceeds maximum allowed size of {max_bytes} bytes.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/github")
async def handle_github_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(None, alias="X-Hub-Signature-256"),
    x_github_event: str | None = Header(None, alias="X-GitHub-Event"),
    x_github_delivery: str | None = Header(None, alias="X-GitHub-Delivery"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    # 1. Stream exact raw bytes with strict byte limit before HMAC or JSON parsing
    body_bytes = await _read_bounded_webhook_body(request, settings.GITHUB_WEBHOOK_MAX_BYTES)
    webhook_secret = (settings.GITHUB_WEBHOOK_SECRET or "").strip()

    # 2. Validate configured webhook-secret requirements
    if is_production_like_environment(settings.ENVIRONMENT) and is_placeholder_internal_secret(
        webhook_secret
    ):
        logger.error("Rejected GitHub webhook: GITHUB_WEBHOOK_SECRET is not configured.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Webhook authentication is not configured.",
        )

    # 3. Verify X-Hub-Signature-256 against the raw bytes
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

    # 4. Validate and normalize X-GitHub-Delivery as hyphenated UUID
    try:
        delivery_id = parse_github_delivery_id(x_github_delivery)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    # 5. Validate and normalize X-GitHub-Event
    try:
        event_type = normalize_github_event(x_github_event)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    # 6. Compute raw-body SHA-256 digest
    payload_sha256 = compute_raw_payload_sha256(body_bytes)

    # 7 & 8. Atomically claim/classify delivery and commit claim before outbound calls
    claim = await claim_webhook_delivery(
        db,
        delivery_id=delivery_id,
        payload_sha256=payload_sha256,
        event_type=event_type,
    )

    if claim.decision == WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="X-GitHub-Delivery was previously used with a different payload or event type.",
        )
    if claim.decision == WebhookClaimDecision.CONFLICT_EVENT_TYPE_MISMATCH:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Webhook payload was previously received with a different event type.",
        )
    if claim.decision == WebhookClaimDecision.DUPLICATE_DELIVERY:
        return {"status": "ignored", "reason": "Duplicate webhook delivery."}
    if claim.decision == WebhookClaimDecision.DUPLICATE_PAYLOAD:
        return {"status": "ignored", "reason": "Duplicate webhook payload."}
    if claim.decision == WebhookClaimDecision.ALREADY_PROCESSING:
        return {"status": "ignored", "reason": "Webhook payload is already being processed."}
    if claim.decision == WebhookClaimDecision.IGNORED_NON_PUSH:
        return {"status": "ignored", "reason": f"Unsupported GitHub event '{event_type}'."}

    assert claim.lease_token is not None
    lease_token = claim.lease_token

    async def _finalize_ignored(reason: str) -> dict[str, Any]:
        finalized = await mark_webhook_ignored(
            db,
            payload_sha256=payload_sha256,
            lease_token=lease_token,
        )
        if not finalized:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Webhook processing failed; retry the delivery.",
            )
        return {"status": "ignored", "reason": reason}

    # 9. Continue push validation, authoritative fetch, proposal classification, and ingestion
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        ignored_ok = await mark_webhook_ignored(
            db,
            payload_sha256=payload_sha256,
            lease_token=lease_token,
        )
        if not ignored_ok:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Webhook processing failed; retry the delivery.",
            ) from exc
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    if not isinstance(payload, dict):
        return await _finalize_ignored("No repository payload found.")

    repo_data = payload.get("repository", {})
    if not isinstance(repo_data, dict):
        return await _finalize_ignored("No repository payload found.")
    repo_name = repo_data.get("name")

    if not repo_name:
        return await _finalize_ignored("No repository payload found.")

    if event_type != "push":
        return await _finalize_ignored(f"Unsupported GitHub event '{event_type}'.")

    raw_ref = payload.get("ref")
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        return await _finalize_ignored("Missing or empty git ref ignored.")
    ref = raw_ref.strip()
    if not ref.startswith("refs/heads/") or len(ref) <= len("refs/heads/"):
        return await _finalize_ignored(f"Non-branch ref ignored ({ref}).")

    raw_after = str(payload.get("after") or "").strip()
    if raw_after and set(raw_after) == {"0"}:
        return await _finalize_ignored("Branch deletion event ignored.")

    payload_default_branch = str(repo_data.get("default_branch") or "").strip()
    if payload_default_branch and ref != f"refs/heads/{payload_default_branch}":
        return await _finalize_ignored(f"Non-default branch push ignored ({ref}).")

    owner_repo = extract_owner_repo_from_payload(repo_data)
    if owner_repo is None:
        return await _finalize_ignored("Repository owner/name could not be resolved.")

    owner, repo = owner_repo
    logger.info("Received GitHub '%s' event for '%s/%s'", event_type, owner, repo)

    try:
        raw_item = await github_connector.fetch_repository(owner, repo)
    except Exception as exc:
        await db.rollback()
        err_code = sanitize_webhook_error_code("github_fetch", exc)
        await mark_webhook_failed(
            db,
            payload_sha256=payload_sha256,
            lease_token=lease_token,
            error_code=err_code,
        )
        logger.warning(
            "Webhook GitHub fetch failed for '%s/%s' (%s).",
            owner,
            repo,
            err_code,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook processing failed; retry the delivery.",
        ) from exc

    # Verify/renew lease ownership before downstream DB reads, Gemini call, or proposal writes
    if not await renew_webhook_lease(
        db,
        payload_sha256=payload_sha256,
        lease_token=lease_token,
    ):
        logger.warning("Webhook worker lost processing lease before side effects.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook processing failed; retry the delivery.",
        )

    repo_payload = dict(raw_item.payload or {})
    repo_payload.setdefault("name", repo)
    repo_payload.setdefault("full_name", f"{owner}/{repo}")

    authoritative_default_branch = str(
        repo_payload.get("default_branch") or payload_default_branch or "main"
    ).strip()
    if ref != f"refs/heads/{authoritative_default_branch}":
        return await _finalize_ignored(f"Non-default branch push ignored ({ref}).")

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
        return await _finalize_ignored("Missing commit SHA for repository snapshot.")

    # Source identity must match the authoritative repository content actually processed
    if not fetched_sha and webhook_sha:
        repo_payload["latest_commit_sha"] = webhook_sha

    proposal_key = compute_github_proposal_key(repo_payload)
    source_version = compute_github_source_version(repo_payload)
    normalized_url = normalize_repo_url(str(repo_payload.get("html_url") or repo_data.get("html_url") or ""))
    candidate_slug = slugify_repo_name(str(repo_payload.get("name") or repo_name))

    try:
        project_res = await db.execute(select(Project))
        project_snapshots = [snapshot_project(r) for r in extract_rows(project_res)]

        pending_res = await db.execute(
            select(PendingChange).where(PendingChange.entity_type == "project")
        )
        pending_snapshots = [snapshot_pending_change(r) for r in extract_rows(pending_res)]
        # Close the read-only snapshot transaction before classification / Gemini HTTP calls.
        await db.rollback()
    except (SQLAlchemyError, OSError, ConnectionError) as exc:
        await db.rollback()
        err_code = sanitize_webhook_error_code("database", exc)
        await mark_webhook_failed(
            db,
            payload_sha256=payload_sha256,
            lease_token=lease_token,
            error_code=err_code,
        )
        logger.error("Webhook database failure for '%s/%s' (%s).", owner, repo, err_code)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook processing failed; retry the delivery.",
        ) from exc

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
        skip_status = (
            "skipped_duplicate"
            if reason == "open_duplicate"
            else ("skipped_rejected" if reason == "rejected_unchanged" else "skipped_unchanged")
        )
        finalized = await mark_webhook_processed(
            db,
            payload_sha256=payload_sha256,
            lease_token=lease_token,
        )
        if not finalized:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Webhook processing failed; retry the delivery.",
            )
        return {
            "status": skip_status,
            "event": event_type,
            "proposal_id": str(matched_row.id) if matched_row.id else None,
            "proposal_agent": matched_row.agent or "github_agent",
            "entity_type": matched_row.entity_type or "project",
        }

    try:
        built_proposal = await GitHubAgent.build_proposal(
            repo_payload,
            existing_project_id=str(existing_project_id) if existing_project_id else None,
        )
    except Exception as exc:
        err_code = sanitize_webhook_error_code("agent_processing", exc)
        await mark_webhook_failed(
            db,
            payload_sha256=payload_sha256,
            lease_token=lease_token,
            error_code=err_code,
        )
        logger.error("Webhook agent processing failure for '%s/%s' (%s).", owner, repo, err_code)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook processing failed; retry the delivery.",
        ) from exc

    try:
        proposal = await persist_fenced_proposal(
            db,
            payload_sha256=payload_sha256,
            lease_token=lease_token,
            proposal=built_proposal,
        )
    except WebhookLeaseLostError as exc:
        logger.warning("Webhook worker lost processing lease before proposal persistence.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook processing failed; retry the delivery.",
        ) from exc
    except (SQLAlchemyError, OSError, ConnectionError) as exc:
        await db.rollback()
        err_code = sanitize_webhook_error_code("database", exc)
        await mark_webhook_failed(
            db,
            payload_sha256=payload_sha256,
            lease_token=lease_token,
            error_code=err_code,
        )
        logger.error("Webhook database failure for '%s/%s' (%s).", owner, repo, err_code)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook processing failed; retry the delivery.",
        ) from exc
    except Exception as exc:
        await db.rollback()
        err_code = sanitize_webhook_error_code("agent_processing", exc)
        await mark_webhook_failed(
            db,
            payload_sha256=payload_sha256,
            lease_token=lease_token,
            error_code=err_code,
        )
        logger.error("Webhook proposal persistence failure for '%s/%s' (%s).", owner, repo, err_code)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook processing failed; retry the delivery.",
        ) from exc

    if proposal.get("duplicate_skipped"):
        skip_reason = proposal.get("skip_reason")
        skip_status = (
            "skipped_rejected"
            if skip_reason == "rejected_unchanged"
            else ("skipped_unchanged" if skip_reason == "reviewed_unchanged" else "skipped_duplicate")
        )
        return {
            "status": skip_status,
            "event": event_type,
            "proposal_id": str(proposal.get("id")) if proposal.get("id") else None,
            "proposal_agent": proposal.get("agent"),
            "entity_type": proposal.get("entity_type"),
        }

    return {
        "status": "queued_for_approval",
        "event": event_type,
        "proposal_id": str(proposal.get("id")) if proposal.get("id") else None,
        "proposal_agent": proposal.get("agent"),
        "entity_type": proposal.get("entity_type"),
    }
