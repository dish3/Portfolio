"""
Internal Schedulers & Polling API.
Sourced from NOVA_01 §1 and NOVA_07 §7.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.logging import logger
from app.core.security import verify_internal_poll_secret
from app.schemas.models import GitHubPollSummaryResponse
from app.services.github_polling import (
    DatabasePollingError,
    poll_configured_github_repositories,
)

router = APIRouter(
    prefix="/internal",
    tags=["Internal Scheduler"],
    dependencies=[Depends(verify_internal_poll_secret)],
)


@router.post("/poll/github", response_model=GitHubPollSummaryResponse)
async def trigger_github_poll(
    db: AsyncSession = Depends(get_db),
) -> GitHubPollSummaryResponse:
    logger.info("Internal GitHub poll fallback triggered via scheduler.")
    try:
        return await poll_configured_github_repositories(db=db)
    except DatabasePollingError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post("/poll/leetcode")
async def trigger_leetcode_poll() -> dict[str, Any]:
    logger.info("Internal LeetCode stats poll triggered via scheduler.")
    return {
        "status": "standby",
        "message": "LeetCode connector scheduled for Phase 06.",
    }
