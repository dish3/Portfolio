"""
Authentication Skeleton and Security Dependencies.
Sourced from NOVA_01_System_Architecture.md §6 and NOVA_06_Backend_Development_Prompt.md §17.
"""

import hmac

from fastapi import HTTPException, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import is_placeholder_internal_secret, settings
from app.core.logging import logger

# Headers and bearer schemes
api_key_header = APIKeyHeader(name="X-Admin-API-Key", auto_error=False)
bearer_auth = HTTPBearer(auto_error=False)
internal_secret_header = APIKeyHeader(name="X-Internal-Secret", auto_error=False)


async def verify_admin_access(
    api_key: str | None = Security(api_key_header),
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_auth),
) -> dict:
    """
    Validates admin identity via either API Key or JWT Bearer Token.
    Returns the authenticated admin payload.
    """
    if api_key and api_key == settings.ADMIN_API_KEY:
        return {"sub": "admin", "role": "admin", "auth_method": "api_key"}

    if credentials:
        token = credentials.credentials
        if token == settings.ADMIN_API_KEY or token == settings.JWT_SECRET:
            return {"sub": "admin", "role": "admin", "auth_method": "bearer"}

    logger.warning("Unauthorized admin access attempt.")
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing administrative credentials.",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def verify_internal_poll_secret(
    secret: str | None = Security(internal_secret_header),
) -> bool:
    """
    Validates shared secret header for GitHub Actions cron workflows
    using constant-time comparison and fail-closed checks.
    """
    env = (settings.ENVIRONMENT or "").strip().lower()
    configured_secret = (settings.INTERNAL_POLL_SECRET or "").strip()

    if not configured_secret:
        logger.error("Rejected internal poll trigger: INTERNAL_POLL_SECRET is not configured.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Internal scheduler authentication is not configured.",
        )

    if env != "development" and (
        is_placeholder_internal_secret(configured_secret)
        or (env != "test" and configured_secret.lower() == "test_poll_secret")
    ):
        logger.error(
            "Rejected internal poll trigger: invalid placeholder INTERNAL_POLL_SECRET for environment '%s'.",
            env or "unknown",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Internal scheduler authentication is misconfigured.",
        )

    if not secret:
        logger.warning("Rejected internal poll trigger with missing or empty secret header.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Invalid internal scheduler secret.",
        )

    if not hmac.compare_digest(secret.encode("utf-8"), configured_secret.encode("utf-8")):
        logger.warning("Rejected unauthorized internal poll trigger.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Invalid internal scheduler secret.",
        )

    return True
