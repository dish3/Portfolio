"""
Persistent GitHub Webhook Replay Protection & Lease Lifecycle Service.

Implements PostgreSQL-backed (cross-instance, restart-safe):
1. Raw-body SHA-256 fingerprint persistence in `github_webhook_payloads`.
2. X-GitHub-Delivery UUID mapping in `github_webhook_deliveries`.
3. First-seen `event_type` immutability (rejects event-header tampering with HTTP 409).
4. Bounded processing leases with unique `lease_token` fencing and atomic state transitions.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Interval, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db_models import GitHubWebhookDelivery, GitHubWebhookPayload
from app.schemas.models import PendingChangeCreate
from app.services.approval import ApprovalService

# Bounded processing window: GitHub App token exchange (15s) + up to 4 GitHub GET calls (4x15s)
# + Gemini generate_json (30s) + DB persistence overhead.
DEFAULT_WEBHOOK_LEASE_SECONDS = 120

_HYPHENATED_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_GITHUB_EVENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_ERROR_TOKEN_RE = re.compile(r"[^A-Za-z0-9_]+")


class WebhookClaimDecision(str, Enum):
    CLAIMED = "claimed"
    DUPLICATE_DELIVERY = "duplicate_delivery"
    DUPLICATE_PAYLOAD = "duplicate_payload"
    ALREADY_PROCESSING = "already_processing"
    IGNORED_NON_PUSH = "ignored_non_push"
    CONFLICT_DELIVERY_MISMATCH = "conflict_delivery_mismatch"
    CONFLICT_EVENT_TYPE_MISMATCH = "conflict_event_type_mismatch"


class WebhookLeaseLostError(RuntimeError):
    """Raised when a webhook worker loses active lease ownership before side effects."""


@dataclass(frozen=True, slots=True)
class WebhookClaimResult:
    decision: WebhookClaimDecision
    payload_sha256: str
    delivery_id: UUID
    event_type: str
    lease_token: UUID | None = None
    attempt_count: int = 0


def parse_github_delivery_id(raw_value: str | None) -> UUID:
    """Validates and normalizes X-GitHub-Delivery as a standard hyphenated UUID."""
    if raw_value is None:
        raise ValueError("Missing or malformed X-GitHub-Delivery header.")
    candidate = raw_value.strip()
    if not _HYPHENATED_UUID_RE.fullmatch(candidate):
        raise ValueError("Missing or malformed X-GitHub-Delivery header.")
    return UUID(candidate.lower())


def normalize_github_event(raw_value: str | None) -> str:
    """Validates and normalizes X-GitHub-Event header."""
    if raw_value is None:
        raise ValueError("Missing or invalid X-GitHub-Event header.")
    normalized = raw_value.strip().lower()
    if not _GITHUB_EVENT_RE.fullmatch(normalized):
        raise ValueError("Missing or invalid X-GitHub-Event header.")
    return normalized


def compute_raw_payload_sha256(raw_body: bytes) -> str:
    """Computes lowercase hex SHA-256 over the exact unnormalized raw request bytes."""
    return hashlib.sha256(raw_body).hexdigest()


def sanitize_webhook_error_code(stage: str, exc: Exception) -> str:
    """Returns a short, secret-free error classification suitable for persistence."""
    clean_stage = _SAFE_ERROR_TOKEN_RE.sub("_", stage.strip().lower()).strip("_") or "webhook"
    clean_type = _SAFE_ERROR_TOKEN_RE.sub("_", type(exc).__name__).strip("_") or "Error"
    return f"{clean_stage}:{clean_type}"[:64]


def _is_postgresql_session(db: Any) -> bool:
    bind = db.get_bind() if hasattr(db, "get_bind") else None
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    return dialect_name == "postgresql"


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def _resolve_pg_wall_clock(db: AsyncSession, now: datetime | None) -> datetime:
    """
    Returns an explicit test-injected UTC timestamp when provided, or queries PostgreSQL
    clock_timestamp() on the active transaction/connection for true post-lock wall clock.
    """
    if now is not None:
        resolved = _as_utc(now)
        assert resolved is not None
        return resolved
    pg_now = (
        await db.execute(select(func.clock_timestamp(type_=DateTime(timezone=True))))
    ).scalar_one()
    resolved = _as_utc(pg_now)
    assert resolved is not None
    return resolved


def _get_memory_lock(db: Any) -> asyncio.Lock:
    lock = getattr(db, "_replay_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        db._replay_lock = lock
    return lock


async def _claim_in_memory(
    db: Any,
    *,
    delivery_id: UUID,
    payload_sha256: str,
    event_type: str,
    lease_seconds: int,
    current_time: datetime,
) -> WebhookClaimResult:
    async with _get_memory_lock(db):
        payloads: dict[str, GitHubWebhookPayload] = db.webhook_payloads
        deliveries: dict[UUID, GitHubWebhookDelivery] = db.webhook_deliveries

        existing_delivery = deliveries.get(delivery_id)
        if existing_delivery is not None:
            if existing_delivery.payload_sha256 != payload_sha256:
                return WebhookClaimResult(
                    decision=WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH,
                    payload_sha256=payload_sha256,
                    delivery_id=delivery_id,
                    event_type=event_type,
                )
            existing_payload = payloads.get(payload_sha256)
            if existing_payload is None or existing_payload.event_type != event_type:
                return WebhookClaimResult(
                    decision=WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH,
                    payload_sha256=payload_sha256,
                    delivery_id=delivery_id,
                    event_type=event_type,
                )
            delivery_matched = True
        else:
            existing_payload = payloads.get(payload_sha256)
            if existing_payload is not None and existing_payload.event_type != event_type:
                return WebhookClaimResult(
                    decision=WebhookClaimDecision.CONFLICT_EVENT_TYPE_MISMATCH,
                    payload_sha256=payload_sha256,
                    delivery_id=delivery_id,
                    event_type=event_type,
                )
            delivery_matched = False

        expires_at = current_time + timedelta(seconds=lease_seconds)
        new_lease = uuid4()

        if existing_payload is None:
            if event_type != "push":
                return WebhookClaimResult(
                    decision=WebhookClaimDecision.IGNORED_NON_PUSH,
                    payload_sha256=payload_sha256,
                    delivery_id=delivery_id,
                    event_type=event_type,
                )
            payload_row = GitHubWebhookPayload(
                payload_sha256=payload_sha256,
                event_type=event_type,
                status="processing",
                attempt_count=1,
                lease_token=new_lease,
                lease_expires_at=expires_at,
                created_at=current_time,
                updated_at=current_time,
                completed_at=None,
                last_error_code=None,
            )
            payloads[payload_sha256] = payload_row
            deliveries[delivery_id] = GitHubWebhookDelivery(
                delivery_id=delivery_id,
                payload_sha256=payload_sha256,
                received_at=current_time,
            )
            return WebhookClaimResult(
                decision=WebhookClaimDecision.CLAIMED,
                payload_sha256=payload_sha256,
                delivery_id=delivery_id,
                event_type=event_type,
                lease_token=new_lease,
                attempt_count=1,
            )

        if not delivery_matched:
            deliveries[delivery_id] = GitHubWebhookDelivery(
                delivery_id=delivery_id,
                payload_sha256=payload_sha256,
                received_at=current_time,
            )

        if existing_payload.status in {"processed", "ignored"}:
            return WebhookClaimResult(
                decision=(
                    WebhookClaimDecision.DUPLICATE_DELIVERY
                    if delivery_matched
                    else WebhookClaimDecision.DUPLICATE_PAYLOAD
                ),
                payload_sha256=payload_sha256,
                delivery_id=delivery_id,
                event_type=event_type,
                attempt_count=existing_payload.attempt_count,
            )

        lease_exp = _as_utc(existing_payload.lease_expires_at)
        if existing_payload.status == "processing" and lease_exp is not None and lease_exp > current_time:
            return WebhookClaimResult(
                decision=WebhookClaimDecision.ALREADY_PROCESSING,
                payload_sha256=payload_sha256,
                delivery_id=delivery_id,
                event_type=event_type,
                attempt_count=existing_payload.attempt_count,
            )

        existing_payload.status = "processing"
        existing_payload.attempt_count += 1
        existing_payload.lease_token = new_lease
        existing_payload.lease_expires_at = expires_at
        existing_payload.updated_at = current_time
        existing_payload.completed_at = None
        existing_payload.last_error_code = None
        return WebhookClaimResult(
            decision=WebhookClaimDecision.CLAIMED,
            payload_sha256=payload_sha256,
            delivery_id=delivery_id,
            event_type=event_type,
            lease_token=new_lease,
            attempt_count=existing_payload.attempt_count,
        )


async def claim_webhook_delivery(
    db: AsyncSession,
    *,
    delivery_id: UUID,
    payload_sha256: str,
    event_type: str,
    lease_seconds: int = DEFAULT_WEBHOOK_LEASE_SECONDS,
    now: datetime | None = None,
) -> WebhookClaimResult:
    """
    Atomically validates delivery-ID and payload-fingerprint replay/conflict rules,
    persists delivery -> fingerprint mapping, and acquires a bounded processing lease
    before committing.
    """
    if not _SHA256_HEX_RE.fullmatch(payload_sha256):
        raise ValueError("Invalid payload SHA-256 fingerprint format.")
    if lease_seconds <= 0:
        raise ValueError("Webhook processing lease duration must be positive.")

    if not _is_postgresql_session(db) and hasattr(db, "webhook_payloads"):
        return await _claim_in_memory(
            db,
            delivery_id=delivery_id,
            payload_sha256=payload_sha256,
            event_type=event_type,
            lease_seconds=lease_seconds,
            current_time=_as_utc(now) or datetime.now(UTC),
        )

    if event_type != "push":
        existing_delivery = (
            await db.execute(
                select(GitHubWebhookDelivery).where(GitHubWebhookDelivery.delivery_id == delivery_id)
            )
        ).scalar_one_or_none()
        if existing_delivery is not None:
            if existing_delivery.payload_sha256 != payload_sha256:
                await db.rollback()
                return WebhookClaimResult(
                    decision=WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH,
                    payload_sha256=payload_sha256,
                    delivery_id=delivery_id,
                    event_type=event_type,
                )
            existing_payload = (
                await db.execute(
                    select(GitHubWebhookPayload).where(
                        GitHubWebhookPayload.payload_sha256 == existing_delivery.payload_sha256
                    )
                )
            ).scalar_one_or_none()
            if existing_payload is None or existing_payload.event_type != event_type:
                await db.rollback()
                return WebhookClaimResult(
                    decision=WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH,
                    payload_sha256=payload_sha256,
                    delivery_id=delivery_id,
                    event_type=event_type,
                )

        existing_payload = (
            await db.execute(
                select(GitHubWebhookPayload).where(
                    GitHubWebhookPayload.payload_sha256 == payload_sha256
                )
            )
        ).scalar_one_or_none()
        if existing_payload is not None and existing_payload.event_type != event_type:
            await db.rollback()
            return WebhookClaimResult(
                decision=WebhookClaimDecision.CONFLICT_EVENT_TYPE_MISMATCH,
                payload_sha256=payload_sha256,
                delivery_id=delivery_id,
                event_type=event_type,
            )

        await db.rollback()
        return WebhookClaimResult(
            decision=WebhookClaimDecision.IGNORED_NON_PUSH,
            payload_sha256=payload_sha256,
            delivery_id=delivery_id,
            event_type=event_type,
        )

    new_lease_token = uuid4()
    initial_time = await _resolve_pg_wall_clock(db, now)
    expires_at = initial_time + timedelta(seconds=lease_seconds)

    insert_payload_stmt = (
        pg_insert(GitHubWebhookPayload)
        .values(
            payload_sha256=payload_sha256,
            event_type=event_type,
            status="processing",
            attempt_count=1,
            lease_token=new_lease_token,
            lease_expires_at=expires_at,
            created_at=initial_time,
            updated_at=initial_time,
            completed_at=None,
            last_error_code=None,
        )
        .on_conflict_do_nothing(index_elements=["payload_sha256"])
        .returning(GitHubWebhookPayload.payload_sha256)
    )
    created_payload = (await db.execute(insert_payload_stmt)).scalar_one_or_none() is not None

    if created_payload:
        insert_delivery_stmt = (
            pg_insert(GitHubWebhookDelivery)
            .values(
                delivery_id=delivery_id,
                payload_sha256=payload_sha256,
                received_at=initial_time,
            )
            .on_conflict_do_nothing(index_elements=["delivery_id"])
            .returning(GitHubWebhookDelivery.delivery_id)
        )
        created_delivery = (await db.execute(insert_delivery_stmt)).scalar_one_or_none() is not None
        if created_delivery:
            await db.commit()
            return WebhookClaimResult(
                decision=WebhookClaimDecision.CLAIMED,
                payload_sha256=payload_sha256,
                delivery_id=delivery_id,
                event_type=event_type,
                lease_token=new_lease_token,
                attempt_count=1,
            )

        # Delivery ID already existed referencing another payload; discard uncommitted new payload row.
        await db.rollback()
        return WebhookClaimResult(
            decision=WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH,
            payload_sha256=payload_sha256,
            delivery_id=delivery_id,
            event_type=event_type,
        )

    # Existing payload row: acquire row lock before wall-clock evaluation, delivery inspection, or state update.
    payload_row = (
        await db.execute(
            select(GitHubWebhookPayload)
            .where(GitHubWebhookPayload.payload_sha256 == payload_sha256)
            .with_for_update()
        )
    ).scalar_one()
    post_lock_time = await _resolve_pg_wall_clock(db, now)

    delivery_row = (
        await db.execute(
            select(GitHubWebhookDelivery).where(GitHubWebhookDelivery.delivery_id == delivery_id)
        )
    ).scalar_one_or_none()

    if delivery_row is not None:
        if delivery_row.payload_sha256 != payload_sha256 or payload_row.event_type != event_type:
            await db.rollback()
            return WebhookClaimResult(
                decision=WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH,
                payload_sha256=payload_sha256,
                delivery_id=delivery_id,
                event_type=event_type,
            )
        delivery_matched = True
    else:
        if payload_row.event_type != event_type:
            await db.rollback()
            return WebhookClaimResult(
                decision=WebhookClaimDecision.CONFLICT_EVENT_TYPE_MISMATCH,
                payload_sha256=payload_sha256,
                delivery_id=delivery_id,
                event_type=event_type,
            )

        insert_delivery_stmt = (
            pg_insert(GitHubWebhookDelivery)
            .values(
                delivery_id=delivery_id,
                payload_sha256=payload_sha256,
                received_at=post_lock_time,
            )
            .on_conflict_do_nothing(index_elements=["delivery_id"])
            .returning(GitHubWebhookDelivery.delivery_id)
        )
        inserted_delivery = (await db.execute(insert_delivery_stmt)).scalar_one_or_none() is not None
        if not inserted_delivery:
            raced_delivery = (
                await db.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == delivery_id
                    )
                )
            ).scalar_one_or_none()
            if raced_delivery is None or raced_delivery.payload_sha256 != payload_sha256:
                await db.rollback()
                return WebhookClaimResult(
                    decision=WebhookClaimDecision.CONFLICT_DELIVERY_MISMATCH,
                    payload_sha256=payload_sha256,
                    delivery_id=delivery_id,
                    event_type=event_type,
                )
            delivery_matched = True
        else:
            delivery_matched = False

    if payload_row.status in {"processed", "ignored"}:
        await db.commit()
        return WebhookClaimResult(
            decision=(
                WebhookClaimDecision.DUPLICATE_DELIVERY
                if delivery_matched
                else WebhookClaimDecision.DUPLICATE_PAYLOAD
            ),
            payload_sha256=payload_sha256,
            delivery_id=delivery_id,
            event_type=event_type,
            attempt_count=payload_row.attempt_count,
        )

    lease_exp = _as_utc(payload_row.lease_expires_at)
    if payload_row.status == "processing" and lease_exp is not None and lease_exp > post_lock_time:
        await db.commit()
        return WebhookClaimResult(
            decision=WebhookClaimDecision.ALREADY_PROCESSING,
            payload_sha256=payload_sha256,
            delivery_id=delivery_id,
            event_type=event_type,
            attempt_count=payload_row.attempt_count,
        )

    # Failed delivery or expired processing lease: atomically claim retry/recovery.
    payload_row.status = "processing"
    payload_row.attempt_count = payload_row.attempt_count + 1
    payload_row.lease_token = new_lease_token
    payload_row.lease_expires_at = post_lock_time + timedelta(seconds=lease_seconds)
    payload_row.updated_at = post_lock_time
    payload_row.completed_at = None
    payload_row.last_error_code = None
    await db.commit()
    return WebhookClaimResult(
        decision=WebhookClaimDecision.CLAIMED,
        payload_sha256=payload_sha256,
        delivery_id=delivery_id,
        event_type=event_type,
        lease_token=new_lease_token,
        attempt_count=payload_row.attempt_count,
    )


async def renew_webhook_lease(
    db: AsyncSession,
    *,
    payload_sha256: str,
    lease_token: UUID,
    lease_seconds: int = DEFAULT_WEBHOOK_LEASE_SECONDS,
    now: datetime | None = None,
) -> bool:
    """Extends lease_expires_at only if the caller still owns an active processing lease."""
    if not _is_postgresql_session(db) and hasattr(db, "webhook_payloads"):
        current_time = _as_utc(now) or datetime.now(UTC)
        new_expires_at = current_time + timedelta(seconds=lease_seconds)
        async with _get_memory_lock(db):
            row = db.webhook_payloads.get(payload_sha256)
            if (
                row is None
                or row.status != "processing"
                or row.lease_token != lease_token
            ):
                return False
            lease_exp = _as_utc(row.lease_expires_at)
            if lease_exp is None or lease_exp <= current_time:
                return False
            row.lease_expires_at = new_expires_at
            row.updated_at = current_time
            return True

    if now is not None:
        current_time = _as_utc(now)
        assert current_time is not None
        stmt = (
            update(GitHubWebhookPayload)
            .where(
                GitHubWebhookPayload.payload_sha256 == payload_sha256,
                GitHubWebhookPayload.status == "processing",
                GitHubWebhookPayload.lease_token == lease_token,
                GitHubWebhookPayload.lease_expires_at > current_time,
            )
            .values(
                lease_expires_at=current_time + timedelta(seconds=lease_seconds),
                updated_at=current_time,
            )
        )
    else:
        pg_clock = func.clock_timestamp(type_=DateTime(timezone=True))
        stmt = (
            update(GitHubWebhookPayload)
            .where(
                GitHubWebhookPayload.payload_sha256 == payload_sha256,
                GitHubWebhookPayload.status == "processing",
                GitHubWebhookPayload.lease_token == lease_token,
                GitHubWebhookPayload.lease_expires_at > pg_clock,
            )
            .values(
                lease_expires_at=pg_clock + literal(timedelta(seconds=lease_seconds), type_=Interval()),
                updated_at=pg_clock,
            )
        )
    res = await db.execute(stmt)
    await db.commit()
    return bool(getattr(res, "rowcount", 0) == 1)


async def _transition_fenced_state(
    db: AsyncSession,
    *,
    payload_sha256: str,
    lease_token: UUID,
    target_status: str,
    last_error_code: str | None = None,
    now: datetime | None = None,
) -> bool:
    if not _is_postgresql_session(db) and hasattr(db, "webhook_payloads"):
        current_time = _as_utc(now) or datetime.now(UTC)
        completed_at = current_time if target_status in {"processed", "ignored"} else None
        async with _get_memory_lock(db):
            row = db.webhook_payloads.get(payload_sha256)
            if row is None or row.status != "processing" or row.lease_token != lease_token:
                return False
            row.status = target_status
            row.lease_token = None
            row.lease_expires_at = None
            row.updated_at = current_time
            row.completed_at = completed_at
            row.last_error_code = last_error_code
            return True

    if now is not None:
        current_time = _as_utc(now)
        assert current_time is not None
        ts_expr: Any = current_time
        completed_expr: Any = current_time if target_status in {"processed", "ignored"} else None
    else:
        pg_clock = func.clock_timestamp(type_=DateTime(timezone=True))
        ts_expr = pg_clock
        completed_expr = pg_clock if target_status in {"processed", "ignored"} else None

    stmt = (
        update(GitHubWebhookPayload)
        .where(
            GitHubWebhookPayload.payload_sha256 == payload_sha256,
            GitHubWebhookPayload.status == "processing",
            GitHubWebhookPayload.lease_token == lease_token,
        )
        .values(
            status=target_status,
            lease_token=None,
            lease_expires_at=None,
            updated_at=ts_expr,
            completed_at=completed_expr,
            last_error_code=last_error_code,
        )
    )
    res = await db.execute(stmt)
    await db.commit()
    return bool(getattr(res, "rowcount", 0) == 1)


async def mark_webhook_processed(
    db: AsyncSession,
    *,
    payload_sha256: str,
    lease_token: UUID,
    now: datetime | None = None,
) -> bool:
    """Marks a claimed payload fingerprint as processed if lease_token is still current."""
    return await _transition_fenced_state(
        db,
        payload_sha256=payload_sha256,
        lease_token=lease_token,
        target_status="processed",
        last_error_code=None,
        now=now,
    )


async def mark_webhook_ignored(
    db: AsyncSession,
    *,
    payload_sha256: str,
    lease_token: UUID,
    now: datetime | None = None,
) -> bool:
    """Marks a claimed payload fingerprint as ignored if lease_token is still current."""
    return await _transition_fenced_state(
        db,
        payload_sha256=payload_sha256,
        lease_token=lease_token,
        target_status="ignored",
        last_error_code=None,
        now=now,
    )


async def mark_webhook_failed(
    db: AsyncSession,
    *,
    payload_sha256: str,
    lease_token: UUID,
    error_code: str,
    now: datetime | None = None,
) -> bool:
    """Releases lease and transitions payload to failed with a sanitized error classification."""
    return await _transition_fenced_state(
        db,
        payload_sha256=payload_sha256,
        lease_token=lease_token,
        target_status="failed",
        last_error_code=error_code[:64],
        now=now,
    )


async def persist_fenced_proposal(
    db: AsyncSession,
    *,
    payload_sha256: str,
    lease_token: UUID,
    proposal: PendingChangeCreate,
    now: datetime | None = None,
) -> dict[str, Any]:
    """
    Atomically verifies active lease ownership (status='processing', matching lease_token,
    and unexpired lease_expires_at against post-lock PostgreSQL clock_timestamp()) under a
    row lock, persists the proposal via ApprovalService without holding a lock during AI
    inference, marks the payload processed, and commits both changes in a single transaction.
    """
    if not _is_postgresql_session(db) and hasattr(db, "webhook_payloads"):
        current_time = _as_utc(now) or datetime.now(UTC)
        async with _get_memory_lock(db):
            row = db.webhook_payloads.get(payload_sha256)
            lease_exp = _as_utc(row.lease_expires_at) if row is not None else None
            if (
                row is None
                or row.status != "processing"
                or row.lease_token != lease_token
                or lease_exp is None
                or lease_exp <= current_time
            ):
                raise WebhookLeaseLostError(
                    "Webhook processing lease lost before proposal persistence."
                )
            result = await ApprovalService.propose_change(proposal, db=db, commit=False)
            row.status = "processed"
            row.lease_token = None
            row.lease_expires_at = None
            row.updated_at = current_time
            row.completed_at = current_time
            row.last_error_code = None
            await db.commit()
            return result

    payload_row = (
        await db.execute(
            select(GitHubWebhookPayload)
            .where(GitHubWebhookPayload.payload_sha256 == payload_sha256)
            .with_for_update()
        )
    ).scalar_one_or_none()
    post_lock_time = await _resolve_pg_wall_clock(db, now)

    lease_exp = _as_utc(payload_row.lease_expires_at) if payload_row is not None else None
    if (
        payload_row is None
        or payload_row.status != "processing"
        or payload_row.lease_token != lease_token
        or lease_exp is None
        or lease_exp <= post_lock_time
    ):
        await db.rollback()
        raise WebhookLeaseLostError("Webhook processing lease lost before proposal persistence.")

    try:
        result = await ApprovalService.propose_change(proposal, db=db, commit=False)
        completion_time = await _resolve_pg_wall_clock(db, now)
        payload_row.status = "processed"
        payload_row.lease_token = None
        payload_row.lease_expires_at = None
        payload_row.updated_at = completion_time
        payload_row.completed_at = completion_time
        payload_row.last_error_code = None
        await db.commit()
        return result
    except Exception:
        await db.rollback()
        raise
