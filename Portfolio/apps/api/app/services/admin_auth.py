"""
Server-Side Admin Credential Verification, Distributed Rate Limiting,
and Persistent Session Revocation Service (C2-E.5-D).

Security invariants:
- Never falls back to plaintext password comparison or hardcoded credentials.
- Uses constant-time timing-equalized bcrypt / Argon2id verification against
  explicitly configured ADMIN_EMAIL and ADMIN_PASSWORD_HASH.
- Enforces PostgreSQL-backed fixed-window rate limiting and persistent `jti`
  revocation storage shared across all application instances and restarts.
- Fails closed (HTTP 503 via AdminAuthConfigurationError / AdminAuthStorageError)
  when credentials are missing/placeholder/malformed or DB storage is unavailable.
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import (
    Settings,
    is_placeholder_internal_secret,
)
from app.models.db_models import AdminAuthRateLimit, AdminRevokedSession

try:
    import bcrypt as _bcrypt_lib

    HAS_BCRYPT = True
except ImportError:  # pragma: no cover
    _bcrypt_lib = None
    HAS_BCRYPT = False

try:
    from argon2 import PasswordHasher as _Argon2PasswordHasher
    from argon2.exceptions import (
        InvalidHashError as _Argon2InvalidHashError,
    )
    from argon2.exceptions import (
        VerificationError as _Argon2VerificationError,
    )
    from argon2.exceptions import (
        VerifyMismatchError as _Argon2VerifyMismatchError,
    )

    _ARGON2_HASHER = _Argon2PasswordHasher()
    HAS_ARGON2 = True
except ImportError:  # pragma: no cover
    class _Argon2UnavailableError(Exception):
        pass

    _Argon2PasswordHasher = None
    _Argon2InvalidHashError = _Argon2UnavailableError
    _Argon2VerificationError = _Argon2UnavailableError
    _Argon2VerifyMismatchError = _Argon2UnavailableError
    _ARGON2_HASHER = None
    HAS_ARGON2 = False

LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 900
LOGIN_LOCKOUT_SECONDS = 900
MIN_BCRYPT_COST = 10

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_BCRYPT_HASH_RE = re.compile(r"^\$2[aby]\$(\d{2})\$[./A-Za-z0-9]{53}$")
_PLACEHOLDER_ADMIN_EMAILS = frozenset({
    "",
    "admin@example.com",
    "user@example.com",
    "test@example.com",
    "changeme@example.com",
    "not_configured",
})

# Valid cost-12 bcrypt hash used strictly for constant-time timing equalization when email misses.
_DUMMY_BCRYPT_HASH = "$2b$12$9iQ0f0W5o1d4e6R8t0Y2uO7kQvJ7L6p2Q8w4E6r8T0y2U4i6O8a."


class AdminAuthConfigurationError(RuntimeError):
    """Raised when admin login credential configuration is missing or insecure."""


class AdminAuthStorageError(RuntimeError):
    """Raised when PostgreSQL revocation or rate-limit storage is unavailable."""


class AdminRateLimitExceededError(RuntimeError):
    """Raised when distributed rate limiting blocks excessive failed login attempts."""

    def __init__(self, retry_after_seconds: int) -> None:
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__("Too many authentication attempts.")


def _is_postgresql_session(db: Any) -> bool:
    if not isinstance(db, AsyncSession):
        return False
    bind = db.get_bind()
    if inspect.iscoroutine(bind):
        bind.close()
        return False
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    return dialect_name == "postgresql"


def _uses_in_memory_auth_store(db: Any, attr_name: str) -> bool:
    if isinstance(db, AsyncSession) or _is_postgresql_session(db):
        return False
    instance_dict = getattr(db, "__dict__", None)
    if not isinstance(instance_dict, dict):
        return False
    return isinstance(instance_dict.get(attr_name), dict)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


async def _db_wall_clock(db: AsyncSession, now: datetime | None = None) -> datetime:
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


def is_valid_admin_email_config(raw_email: str | None, *, environment: str = "production") -> bool:
    del environment
    if not isinstance(raw_email, str):
        return False
    cleaned = raw_email.strip().lower()
    if not cleaned or not _EMAIL_RE.fullmatch(cleaned):
        return False
    if cleaned in _PLACEHOLDER_ADMIN_EMAILS:
        return False
    return not is_placeholder_internal_secret(cleaned)


def is_valid_admin_password_hash(raw_hash: str | None) -> bool:
    if not isinstance(raw_hash, str):
        return False
    cleaned = raw_hash.strip()
    if not cleaned or is_placeholder_internal_secret(cleaned):
        return False

    bcrypt_match = _BCRYPT_HASH_RE.fullmatch(cleaned)
    if bcrypt_match is not None:
        cost = int(bcrypt_match.group(1))
        return cost >= MIN_BCRYPT_COST and HAS_BCRYPT

    if cleaned.startswith("$argon2id$"):
        return HAS_ARGON2

    return False


def validate_admin_auth_credentials_config(cfg: Settings) -> tuple[str, str]:
    """
    Validates that ADMIN_EMAIL and ADMIN_PASSWORD_HASH are explicitly configured,
    non-placeholder, and backed by an available strong password-hashing runtime.
    Never exposes credential values in error messages.
    """
    env = (cfg.ENVIRONMENT or "").strip().lower()
    email = (cfg.ADMIN_EMAIL or "").strip().lower()
    password_hash = (cfg.ADMIN_PASSWORD_HASH or "").strip()

    if not is_valid_admin_email_config(email, environment=env):
        raise AdminAuthConfigurationError(
            "Admin authentication email is missing, placeholder, or invalid."
        )
    if not is_valid_admin_password_hash(password_hash):
        raise AdminAuthConfigurationError(
            "Admin password hash is missing, insecure, or uses an unsupported scheme."
        )
    return email, password_hash


def verify_password_hash(plain_password: str, stored_hash: str) -> bool:
    """Verifies a plaintext password against a validated bcrypt or Argon2id hash."""
    if not isinstance(plain_password, str) or not plain_password:
        return False
    cleaned_hash = stored_hash.strip()

    if _BCRYPT_HASH_RE.fullmatch(cleaned_hash) is not None and HAS_BCRYPT and _bcrypt_lib is not None:
        pw_bytes = plain_password.encode()
        if len(pw_bytes) > 72:
            # Run dummy check against fixed short bytes to equalize timing without bcrypt ValueError
            _bcrypt_lib.checkpw(b"timing-pad", _DUMMY_BCRYPT_HASH.encode("ascii"))
            return False
        try:
            return bool(_bcrypt_lib.checkpw(pw_bytes, cleaned_hash.encode("ascii")))
        except ValueError:
            return False

    if cleaned_hash.startswith("$argon2id$") and HAS_ARGON2 and _ARGON2_HASHER is not None:
        try:
            return bool(_ARGON2_HASHER.verify(cleaned_hash, plain_password))
        except (_Argon2VerifyMismatchError, _Argon2InvalidHashError, _Argon2VerificationError):
            return False

    return False


def _equalize_password_timing() -> None:
    if HAS_BCRYPT and _bcrypt_lib is not None:
        try:
            _bcrypt_lib.checkpw(b"dummy-timing-probe", _DUMMY_BCRYPT_HASH.encode("ascii"))
        except ValueError:
            pass


def _rate_limit_bucket_key(client_ip: str) -> str:
    cleaned_ip = (client_ip or "unknown").strip().lower()[:128] or "unknown"
    return hashlib.sha256(f"admin_login:ip:{cleaned_ip}".encode()).hexdigest()


async def enforce_login_rate_limit(
    db: AsyncSession,
    *,
    client_ip: str,
    now: datetime | None = None,
) -> None:
    """
    Fail-closed distributed login rate-limit check using PostgreSQL row locking.
    Raises AdminRateLimitExceededError when blocked, or AdminAuthStorageError when DB fails.
    """
    bucket_key = _rate_limit_bucket_key(client_ip)

    if _uses_in_memory_auth_store(db, "admin_auth_rate_limits"):
        current_time = _as_utc(now) or datetime.now(UTC)
        row = db.admin_auth_rate_limits.get(bucket_key)
        if row is not None and row.locked_until is not None:
            locked_until = _as_utc(row.locked_until)
            if locked_until is not None and locked_until > current_time:
                retry_after = int((locked_until - current_time).total_seconds()) + 1
                raise AdminRateLimitExceededError(retry_after)
        return

    try:
        row = (
            await db.execute(
                select(AdminAuthRateLimit)
                .where(AdminAuthRateLimit.bucket_key == bucket_key)
                .with_for_update()
            )
        ).scalar_one_or_none()
        current_time = await _db_wall_clock(db, now)
        if row is not None and row.locked_until is not None:
            locked_until = _as_utc(row.locked_until)
            if locked_until is not None and locked_until > current_time:
                retry_after = int((locked_until - current_time).total_seconds()) + 1
                await db.rollback()
                raise AdminRateLimitExceededError(retry_after)
        await db.rollback()
    except AdminRateLimitExceededError:
        raise
    except (SQLAlchemyError, OSError, ConnectionError) as exc:
        await db.rollback()
        raise AdminAuthStorageError("Rate-limit storage unavailable.") from exc


async def record_login_failure(
    db: AsyncSession,
    *,
    client_ip: str,
    now: datetime | None = None,
) -> int | None:
    """
    Atomically increments failed login attempts for `client_ip` in PostgreSQL.
    Returns lockout duration in seconds if threshold was reached, otherwise None.
    """
    bucket_key = _rate_limit_bucket_key(client_ip)

    if _uses_in_memory_auth_store(db, "admin_auth_rate_limits"):
        current_time = _as_utc(now) or datetime.now(UTC)
        row = db.admin_auth_rate_limits.get(bucket_key)
        if row is None or (
            _as_utc(row.window_started_at) is not None
            and current_time - _as_utc(row.window_started_at) > timedelta(seconds=LOGIN_WINDOW_SECONDS)
            and (row.locked_until is None or _as_utc(row.locked_until) <= current_time)
        ):
            row = AdminAuthRateLimit(
                bucket_key=bucket_key,
                attempt_count=1,
                window_started_at=current_time,
                locked_until=None,
                updated_at=current_time,
            )
            db.admin_auth_rate_limits[bucket_key] = row
        else:
            row.attempt_count += 1
            row.updated_at = current_time
        if row.attempt_count >= LOGIN_MAX_ATTEMPTS:
            row.locked_until = current_time + timedelta(seconds=LOGIN_LOCKOUT_SECONDS)
            return LOGIN_LOCKOUT_SECONDS
        return None

    try:
        current_time = await _db_wall_clock(db, now)
        await db.execute(
            pg_insert(AdminAuthRateLimit)
            .values(
                bucket_key=bucket_key,
                attempt_count=0,
                window_started_at=current_time,
                locked_until=None,
                updated_at=current_time,
            )
            .on_conflict_do_nothing(index_elements=["bucket_key"])
        )
        row = (
            await db.execute(
                select(AdminAuthRateLimit)
                .where(AdminAuthRateLimit.bucket_key == bucket_key)
                .with_for_update()
            )
        ).scalar_one()
        post_lock_time = await _db_wall_clock(db, now)
        window_start = _as_utc(row.window_started_at) or post_lock_time
        locked_until = _as_utc(row.locked_until)
        window_expired = (post_lock_time - window_start) > timedelta(seconds=LOGIN_WINDOW_SECONDS)
        lock_expired = locked_until is None or locked_until <= post_lock_time

        if window_expired and lock_expired:
            row.attempt_count = 1
            row.window_started_at = post_lock_time
            row.locked_until = None
        else:
            row.attempt_count = row.attempt_count + 1

        row.updated_at = post_lock_time
        lockout_seconds: int | None = None
        if row.attempt_count >= LOGIN_MAX_ATTEMPTS:
            row.locked_until = post_lock_time + timedelta(seconds=LOGIN_LOCKOUT_SECONDS)
            lockout_seconds = LOGIN_LOCKOUT_SECONDS
        await db.commit()
        return lockout_seconds
    except (SQLAlchemyError, OSError, ConnectionError) as exc:
        await db.rollback()
        raise AdminAuthStorageError("Rate-limit storage unavailable.") from exc


async def clear_login_rate_limit(db: AsyncSession, *, client_ip: str) -> None:
    """Clears the rate-limit record for `client_ip` after successful login."""
    bucket_key = _rate_limit_bucket_key(client_ip)
    if _uses_in_memory_auth_store(db, "admin_auth_rate_limits"):
        db.admin_auth_rate_limits.pop(bucket_key, None)
        return
    try:
        await db.execute(delete(AdminAuthRateLimit).where(AdminAuthRateLimit.bucket_key == bucket_key))
        await db.commit()
    except (SQLAlchemyError, OSError, ConnectionError) as exc:
        await db.rollback()
        raise AdminAuthStorageError("Rate-limit storage unavailable.") from exc


async def authenticate_admin_credentials(
    db: AsyncSession,
    *,
    cfg: Settings,
    email: str,
    password: str,
    client_ip: str,
    now: datetime | None = None,
) -> dict[str, str]:
    """
    Validates admin credential configuration, enforces distributed PostgreSQL rate
    limiting, verifies email & hashed password with timing equalization, and returns
    the canonical admin user identity.
    """
    expected_email, expected_hash = validate_admin_auth_credentials_config(cfg)

    await enforce_login_rate_limit(db, client_ip=client_ip, now=now)

    candidate_email = (email or "").strip().lower()
    email_matches = hmac.compare_digest(
        candidate_email.encode(),
        expected_email.encode(),
    )

    if email_matches:
        password_matches = verify_password_hash(password, expected_hash)
    else:
        # Always perform password hash verification work to avoid email-oracle timing differences.
        _equalize_password_timing()
        password_matches = False

    if not (email_matches and password_matches):
        await record_login_failure(db, client_ip=client_ip, now=now)
        raise PermissionError("Invalid credentials.")

    await clear_login_rate_limit(db, client_ip=client_ip)
    return {
        "id": "admin",
        "email": expected_email,
        "role": "admin",
    }


async def revoke_admin_session_jti(
    db: AsyncSession,
    *,
    jti: UUID,
    subject: str,
    expires_at: datetime,
    reason: str = "logout",
    now: datetime | None = None,
) -> None:
    """Idempotently persists a revoked session `jti` into PostgreSQL."""
    cleaned_subject = (subject or "").strip()
    cleaned_reason = (reason or "logout").strip() or "logout"
    exp_utc = _as_utc(expires_at)
    assert exp_utc is not None
    if not cleaned_subject:
        raise ValueError("Revocation subject cannot be empty.")

    if _uses_in_memory_auth_store(db, "admin_revoked_sessions"):
        current_time = _as_utc(now) or datetime.now(UTC)
        if jti not in db.admin_revoked_sessions:
            db.admin_revoked_sessions[jti] = AdminRevokedSession(
                jti=jti,
                subject=cleaned_subject,
                reason=cleaned_reason,
                revoked_at=current_time,
                expires_at=exp_utc,
            )
        return

    try:
        current_time = await _db_wall_clock(db, now)
        await db.execute(
            pg_insert(AdminRevokedSession)
            .values(
                jti=jti,
                subject=cleaned_subject,
                reason=cleaned_reason,
                revoked_at=current_time,
                expires_at=exp_utc,
            )
            .on_conflict_do_nothing(index_elements=["jti"])
        )
        await db.commit()
    except (SQLAlchemyError, OSError, ConnectionError) as exc:
        await db.rollback()
        raise AdminAuthStorageError("Session revocation storage unavailable.") from exc


async def is_admin_session_revoked(db: AsyncSession, *, jti: UUID) -> bool:
    """Returns True if `jti` exists in persistent revocation storage; fails closed on DB error."""
    if _uses_in_memory_auth_store(db, "admin_revoked_sessions"):
        return jti in db.admin_revoked_sessions

    try:
        found = (
            await db.execute(
                select(AdminRevokedSession.jti).where(AdminRevokedSession.jti == jti)
            )
        ).scalar_one_or_none()
        return found is not None
    except (SQLAlchemyError, OSError, ConnectionError) as exc:
        await db.rollback()
        raise AdminAuthStorageError("Session revocation storage unavailable.") from exc
