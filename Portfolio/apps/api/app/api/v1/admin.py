"""
Admin API Endpoints (Protected by Authentication Skeleton).
Sourced from NOVA_01 §6, NOVA_02 §2, and NOVA_06 §17.
"""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import verify_admin_access
from app.models.db_models import Connector, PendingChange
from app.schemas.models import (
    AdminAuthLoginRequest,
    AdminAuthLoginResponse,
    AdminAuthUserResponse,
    AdminSessionRevocationStatusResponse,
    AdminSessionRevokeRequest,
    ConnectorResponse,
    PendingChangeResponse,
    ReviewChangeRequest,
)
from app.services.admin_auth import (
    AdminAuthConfigurationError,
    AdminAuthStorageError,
    AdminRateLimitExceededError,
    authenticate_admin_credentials,
    is_admin_session_revoked,
    revoke_admin_session_jti,
)
from app.services.approval import (
    ApprovalService,
    DuplicateReviewError,
    PendingChangeNotFoundError,
    TargetEntityNotFoundError,
    UnsupportedEntityTypeError,
)

router = APIRouter(
    prefix="/admin",
    tags=["Admin"],
    dependencies=[Depends(verify_admin_access)],
)


@router.get("/pending", response_model=list[PendingChangeResponse])
async def list_pending_changes(db: AsyncSession = Depends(get_db)) -> list[PendingChange]:
    query = select(PendingChange).where(PendingChange.decision.is_(None)).order_by(PendingChange.created_at.desc())
    result = await db.execute(query)
    return list(result.scalars().all())


@router.post("/pending/{change_id}/review")
async def review_pending_change(
    change_id: UUID,
    review: ReviewChangeRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        return await ApprovalService.review_change(change_id, review, db=db)
    except (PendingChangeNotFoundError, TargetEntityNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DuplicateReviewError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (UnsupportedEntityTypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/connectors", response_model=list[ConnectorResponse])
async def list_connectors(db: AsyncSession = Depends(get_db)) -> list[Connector]:
    query = select(Connector).order_by(Connector.platform.asc())
    result = await db.execute(query)
    return list(result.scalars().all())


@router.post("/auth/login", response_model=AdminAuthLoginResponse)
async def verify_admin_login(
    payload: AdminAuthLoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> AdminAuthLoginResponse:
    """Server-to-server admin credential verification + distributed rate limiting."""
    try:
        user = await authenticate_admin_credentials(
            db,
            cfg=settings,
            email=payload.email,
            password=payload.password,
            client_ip=payload.client_ip,
        )
    except (AdminAuthConfigurationError, AdminAuthStorageError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except AdminRateLimitExceededError as exc:
        response.headers["Retry-After"] = str(exc.retry_after_seconds)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many authentication attempts. Please try again later.",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
        ) from exc

    return AdminAuthLoginResponse(
        authenticated=True,
        user=AdminAuthUserResponse(id=user["id"], email=user["email"], role="admin"),
    )


@router.get("/auth/sessions/{jti}", response_model=AdminSessionRevocationStatusResponse)
async def get_admin_session_revocation_status(
    jti: UUID,
    db: AsyncSession = Depends(get_db),
) -> AdminSessionRevocationStatusResponse:
    """Checks whether an admin session `jti` has been revoked in PostgreSQL."""
    try:
        revoked = await is_admin_session_revoked(db, jti=jti)
    except AdminAuthStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    return AdminSessionRevocationStatusResponse(jti=jti, revoked=revoked)


@router.post("/auth/sessions/revoke", response_model=AdminSessionRevocationStatusResponse)
async def revoke_admin_session(
    payload: AdminSessionRevokeRequest,
    db: AsyncSession = Depends(get_db),
) -> AdminSessionRevocationStatusResponse:
    """Idempotently records a session `jti` revocation in PostgreSQL."""
    try:
        await revoke_admin_session_jti(
            db,
            jti=payload.jti,
            subject=payload.subject,
            expires_at=payload.expires_at,
            reason=payload.reason,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except AdminAuthStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    return AdminSessionRevocationStatusResponse(jti=payload.jti, revoked=True)
