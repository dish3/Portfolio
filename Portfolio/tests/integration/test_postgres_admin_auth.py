"""
PostgreSQL Integration Tests for Admin Authentication Security (Migration 004).

Verifies against a real disposable PostgreSQL 16 database:
- Schema constraints and indexes in admin_revoked_sessions and admin_auth_rate_limits
- Persistent session `jti` revocation and idempotency across independent sessions
- Real database-backed distributed login rate limiting, lockout, and window resets
- Concurrent failed-login updates using SELECT ... FOR UPDATE without lost updates
"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import bcrypt
import pytest
from app.core.config import Settings
from app.services.admin_auth import (
    LOGIN_MAX_ATTEMPTS,
    LOGIN_WINDOW_SECONDS,
    AdminRateLimitExceededError,
    authenticate_admin_credentials,
    enforce_login_rate_limit,
    is_admin_session_revoked,
    record_login_failure,
    revoke_admin_session_jti,
)
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


@pytest.mark.asyncio
async def test_pg_migration_004_schema_constraints_and_indexes(pg_engine: AsyncEngine, pg_session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Confirms admin_revoked_sessions and admin_auth_rate_limits tables, constraints, and indexes exist."""
    del pg_session_factory
    async with pg_engine.connect() as conn:
        tables = (
            await conn.execute(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' "
                    "AND tablename IN ('admin_revoked_sessions', 'admin_auth_rate_limits') "
                    "ORDER BY tablename"
                )
            )
        ).scalars().all()
        assert list(tables) == ["admin_auth_rate_limits", "admin_revoked_sessions"]

        indexes = (
            await conn.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' "
                    "AND tablename IN ('admin_revoked_sessions', 'admin_auth_rate_limits') "
                    "ORDER BY indexname"
                )
            )
        ).scalars().all()
        assert "idx_admin_revoked_sessions_expires_at" in indexes
        assert "idx_admin_auth_rate_limits_locked_until" in indexes

    # Enforce bucket_key 64-char hex CHECK constraint and attempt_count >= 0
    async with pg_engine.begin() as conn:
        with pytest.raises(IntegrityError):
            await conn.execute(
                text(
                    "INSERT INTO admin_auth_rate_limits "
                    "(bucket_key, attempt_count, window_started_at, updated_at) "
                    "VALUES ('not_64_hex', 1, now(), now())"
                )
            )

    async with pg_engine.begin() as conn:
        with pytest.raises(IntegrityError):
            await conn.execute(
                text(
                    "INSERT INTO admin_revoked_sessions "
                    "(jti, subject, reason, expires_at) "
                    "VALUES (:jti, '', 'logout', now())"
                ),
                {"jti": str(uuid4())},
            )


@pytest.mark.asyncio
async def test_pg_admin_session_revocation_persists_across_sessions_and_is_idempotent(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Revoked `jti` persists across independent DB sessions and supports idempotent re-revocation."""
    jti = uuid4()
    expires_at = datetime.now(UTC) + timedelta(hours=8)

    async with pg_session_factory() as session_check_1:
        assert await is_admin_session_revoked(session_check_1, jti=jti) is False

    async with pg_session_factory() as session_revoke_1:
        await revoke_admin_session_jti(
            session_revoke_1,
            jti=jti,
            subject="admin-owner",
            expires_at=expires_at,
            reason="logout",
        )

    async with pg_session_factory() as session_revoke_2:
        await revoke_admin_session_jti(
            session_revoke_2,
            jti=jti,
            subject="admin-owner",
            expires_at=expires_at,
            reason="logout",
        )

    async with pg_session_factory() as session_check_2:
        assert await is_admin_session_revoked(session_check_2, jti=jti) is True


@pytest.mark.asyncio
async def test_pg_distributed_rate_limit_lockout_and_clear_on_success(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verifies real PostgreSQL row-locked rate limiting across separate sessions."""
    password = "Integration!StrongPassword123"
    pw_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("utf-8")
    cfg = Settings(
        ENVIRONMENT="development",
        ADMIN_EMAIL="owner@nova-portfolio.test",
        ADMIN_PASSWORD_HASH=pw_hash,
    )
    ip = "198.51.100.42"

    for _ in range(LOGIN_MAX_ATTEMPTS):
        async with pg_session_factory() as db:
            with pytest.raises(PermissionError):
                await authenticate_admin_credentials(
                    db,
                    cfg=cfg,
                    email="owner@nova-portfolio.test",
                    password="WrongPassword!",
                    client_ip=ip,
                )

    async with pg_session_factory() as db:
        with pytest.raises(AdminRateLimitExceededError) as exc_info:
            await authenticate_admin_credentials(
                db,
                cfg=cfg,
                email="owner@nova-portfolio.test",
                password=password,
                client_ip=ip,
            )
        assert exc_info.value.retry_after_seconds >= 1

    # Different IP in an independent session still authenticates and clears its counter cleanly
    other_ip = "198.51.100.99"
    async with pg_session_factory() as db:
        await record_login_failure(db, client_ip=other_ip)
    async with pg_session_factory() as db:
        user = await authenticate_admin_credentials(
            db,
            cfg=cfg,
            email="owner@nova-portfolio.test",
            password=password,
            client_ip=other_ip,
        )
        assert user["email"] == "owner@nova-portfolio.test"

    # Window reset clears expired non-locked attempts cleanly
    base_time = datetime.now(UTC)
    expired_ip = "198.51.100.77"
    async with pg_session_factory() as db:
        await record_login_failure(db, client_ip=expired_ip, now=base_time)
    async with pg_session_factory() as db:
        await enforce_login_rate_limit(
            db,
            client_ip=expired_ip,
            now=base_time + timedelta(seconds=LOGIN_WINDOW_SECONDS + 5),
        )
        lockout = await record_login_failure(
            db,
            client_ip=expired_ip,
            now=base_time + timedelta(seconds=LOGIN_WINDOW_SECONDS + 5),
        )
        assert lockout is None


@pytest.mark.asyncio
async def test_pg_concurrent_login_failures_do_not_lose_increments(
    pg_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Fires concurrent login failures across separate PostgreSQL connections to verify FOR UPDATE locking."""
    target_ip = "198.51.100.123"

    async def fail_once() -> None:
        async with pg_session_factory() as db:
            await record_login_failure(db, client_ip=target_ip)

    await asyncio.gather(*(fail_once() for _ in range(LOGIN_MAX_ATTEMPTS)))

    async with pg_session_factory() as verify_db:
        with pytest.raises(AdminRateLimitExceededError):
            await enforce_login_rate_limit(verify_db, client_ip=target_ip)
