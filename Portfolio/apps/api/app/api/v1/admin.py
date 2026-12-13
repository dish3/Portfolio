"""
Admin API Endpoints (Protected by Authentication Skeleton).
Sourced from NOVA_01 §6, NOVA_02 §2, and NOVA_06 §17.
"""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import verify_admin_access
from app.models.db_models import Connector, PendingChange
from app.schemas.models import (
    ConnectorResponse,
    PendingChangeResponse,
    ReviewChangeRequest,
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
