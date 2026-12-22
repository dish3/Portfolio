from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redaction import sanitize_error_message
from app.core.security import verify_admin_access
from app.schemas.models import HealthResponse

router = APIRouter(tags=["Health"])


@router.get("/health", response_model=HealthResponse)
async def get_health() -> dict:
    return {"status": "ok"}


@router.get("/health/db", dependencies=[Depends(verify_admin_access)])
async def get_db_health(db: AsyncSession = Depends(get_db)) -> dict:
    """
    Diagnostic database connectivity check.
    Executes SELECT current_database(), current_user against PostgreSQL.
    Credentials and connection strings are strictly never printed.
    """
    try:
        result = await db.execute(text("SELECT current_database(), current_user;"))
        row = result.fetchone()
        current_db = row[0] if row else "unknown"
        current_user = row[1] if row else "unknown"

        # Check pgvector extension
        vec_res = await db.execute(text("SELECT extname FROM pg_extension WHERE extname = 'vector';"))
        vector_enabled = vec_res.fetchone() is not None

        # Check counts
        p_res = await db.execute(text("SELECT COUNT(*) FROM projects;"))
        projects_count = p_res.scalar() or 0

        s_res = await db.execute(text("SELECT COUNT(*) FROM skills;"))
        skills_count = s_res.scalar() or 0

        pc_res = await db.execute(text("SELECT COUNT(*) FROM pending_changes;"))
        pending_changes_count = pc_res.scalar() or 0

        return {
            "status": "connected",
            "database": current_db,
            "user": current_user,
            "pgvector": "enabled" if vector_enabled else "disabled",
            "projects_count": projects_count,
            "skills_count": skills_count,
            "pending_changes_count": pending_changes_count,
        }
    except Exception as e:  # noqa: BLE001
        # Admin diagnostic boundary returns redacted error; BaseException/CancelledError propagate.
        return {
            "status": "error",
            "error_type": type(e).__name__,
            "error_message": sanitize_error_message(e),
        }




