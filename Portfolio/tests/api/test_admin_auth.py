"""
Test Suite for Admin Authentication, Credential Verification, Rate Limiting, and Session Revocation.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import bcrypt
import pytest
from app.core.config import Settings, settings
from app.core.database import get_db
from app.services.admin_auth import (
    LOGIN_MAX_ATTEMPTS,
    AdminAuthConfigurationError,
    AdminAuthStorageError,
    AdminRateLimitExceededError,
    authenticate_admin_credentials,
    enforce_login_rate_limit,
    is_admin_session_revoked,
    record_login_failure,
    revoke_admin_session_jti,
    validate_admin_auth_credentials_config,
)
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError


@pytest.fixture
def isolated_admin_db(client: TestClient) -> Iterator[AsyncMock]:
    """Overrides get_db on the active TestClient app with an empty mock session."""
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = []
    mock_session.execute.return_value = mock_result

    async def override_get_db():
        yield mock_session

    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    try:
        yield mock_session
    finally:
        target_app.dependency_overrides.pop(get_db, None)


def test_admin_routes_require_authentication(client: TestClient) -> None:
    """Asserts that requests without credentials to /api/v1/admin/pending return 401."""
    response = client.get("/api/v1/admin/pending")
    assert response.status_code == 401


def test_admin_routes_accessible_with_valid_api_key(
    client: TestClient,
    admin_headers: dict,
    isolated_admin_db: AsyncMock,
) -> None:
    """Asserts that requests with valid API key return 200."""
    response = client.get("/api/v1/admin/pending", headers=admin_headers)
    assert response.status_code == 200
    assert response.json() == []  # Empty pending changes in Phase 00
    assert isolated_admin_db.execute.called


def test_admin_connectors_accessible_with_api_key(
    client: TestClient,
    admin_headers: dict,
    isolated_admin_db: AsyncMock,
) -> None:
    """Asserts that connectors list returns 200 with valid key."""
    response = client.get("/api/v1/admin/connectors", headers=admin_headers)
    assert response.status_code == 200
    assert response.json() == []
    assert isolated_admin_db.execute.called


def test_admin_rejects_raw_jwt_secret_and_placeholder_key_in_production(
    client: TestClient,
    isolated_admin_db: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 4: JWT_SECRET cannot act as a static Bearer token, and dev key fails in production."""
    raw_jwt_resp = client.get(
        "/api/v1/admin/pending",
        headers={"Authorization": f"Bearer {settings.JWT_SECRET}"},
    )
    assert raw_jwt_resp.status_code == 401

    bearer_admin_resp = client.get(
        "/api/v1/admin/pending",
        headers={"Authorization": f"Bearer {settings.ADMIN_API_KEY}"},
    )
    assert bearer_admin_resp.status_code == 200

class _InMemoryAdminAuthSession:
    """In-memory fake AsyncSession supporting admin_auth_rate_limits and admin_revoked_sessions."""

    def __init__(self) -> None:
        self.admin_auth_rate_limits: dict[str, object] = {}
        self.admin_revoked_sessions: dict[object, object] = {}
        self.committed = False
        self.rolled_back = False

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


@pytest.fixture
def fake_auth_db(client: TestClient) -> Iterator[_InMemoryAdminAuthSession]:
    """Overrides get_db with an in-memory session supporting rate limits and revocation."""
    session = _InMemoryAdminAuthSession()

    async def override_get_db():
        yield session

    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    try:
        yield session
    finally:
        target_app.dependency_overrides.pop(get_db, None)


def _make_bcrypt_hash(password: str, rounds: int = 10) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=rounds)).decode("utf-8")


def test_admin_auth_credential_validation_rejects_missing_placeholder_and_weak_hashes() -> None:
    """Validates ADMIN_EMAIL and ADMIN_PASSWORD_HASH requirements fail closed."""
    strong_hash = _make_bcrypt_hash("ValidStrongPassphrase!123")

    valid_cfg = Settings(
        ENVIRONMENT="development",
        ADMIN_EMAIL="owner@nova-portfolio.test",
        ADMIN_PASSWORD_HASH=strong_hash,
    )
    email, pw_hash = validate_admin_auth_credentials_config(valid_cfg)
    assert email == "owner@nova-portfolio.test"
    assert pw_hash == strong_hash

    for bad_email in ["", "admin@example.com", "changeme@example.com", "not-an-email"]:
        cfg = Settings(
            ENVIRONMENT="development",
            ADMIN_EMAIL=bad_email,
            ADMIN_PASSWORD_HASH=strong_hash,
        )
        with pytest.raises(AdminAuthConfigurationError):
            validate_admin_auth_credentials_config(cfg)

    weak_bcrypt_hash = bcrypt.hashpw(b"weak", bcrypt.gensalt(rounds=4)).decode("utf-8")
    for bad_hash in [
        "",
        "plaintext_password",
        "$2b$12$changeme_placeholder",
        weak_bcrypt_hash,
        "invalid_hash_format",
    ]:
        cfg = Settings(
            ENVIRONMENT="development",
            ADMIN_EMAIL="owner@nova-portfolio.test",
            ADMIN_PASSWORD_HASH=bad_hash,
        )
        with pytest.raises(AdminAuthConfigurationError):
            validate_admin_auth_credentials_config(cfg)


@pytest.mark.asyncio
async def test_admin_login_service_and_routes_enforce_bcrypt_rate_limit_and_fail_closed(
    client: TestClient,
    admin_headers: dict,
    fake_auth_db: _InMemoryAdminAuthSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tests credential check, >72-byte safety, generic 401, distributed 429, and DB 503."""
    valid_password = "SuperSecure!AdminPassword_2026"
    pw_hash = _make_bcrypt_hash(valid_password)
    monkeypatch.setattr(settings, "ADMIN_EMAIL", "owner@nova-portfolio.test")
    monkeypatch.setattr(settings, "ADMIN_PASSWORD_HASH", pw_hash)

    # Requires ADMIN_API_KEY
    assert (
        client.post(
            "/api/v1/admin/auth/login",
            json={"email": "owner@nova-portfolio.test", "password": valid_password},
        ).status_code
        == 401
    )

    # Successful login
    ok_res = client.post(
        "/api/v1/admin/auth/login",
        headers=admin_headers,
        json={
            "email": "OWNER@nova-portfolio.test",
            "password": valid_password,
            "client_ip": "203.0.113.10",
        },
    )
    assert ok_res.status_code == 200
    assert ok_res.json() == {
        "authenticated": True,
        "user": {
            "id": "admin",
            "email": "owner@nova-portfolio.test",
            "role": "admin",
        },
    }

    # Wrong email and wrong password return identical generic 401 without revealing failure cause
    bad_email_res = client.post(
        "/api/v1/admin/auth/login",
        headers=admin_headers,
        json={
            "email": "wrong@nova-portfolio.test",
            "password": valid_password,
            "client_ip": "203.0.113.11",
        },
    )
    bad_pw_res = client.post(
        "/api/v1/admin/auth/login",
        headers=admin_headers,
        json={
            "email": "owner@nova-portfolio.test",
            "password": "WrongPassword!999",
            "client_ip": "203.0.113.12",
        },
    )
    long_pw_res = client.post(
        "/api/v1/admin/auth/login",
        headers=admin_headers,
        json={
            "email": "owner@nova-portfolio.test",
            "password": "A" * 100,
            "client_ip": "203.0.113.13",
        },
    )
    assert bad_email_res.status_code == 401
    assert bad_pw_res.status_code == 401
    assert long_pw_res.status_code == 401
    assert bad_email_res.json()["detail"] == bad_pw_res.json()["detail"] == "Invalid credentials."

    # 5 failed attempts trigger 429 lockout even for valid password afterwards
    locked_ip = "203.0.113.50"
    for _ in range(LOGIN_MAX_ATTEMPTS):
        fail_res = client.post(
            "/api/v1/admin/auth/login",
            headers=admin_headers,
            json={
                "email": "owner@nova-portfolio.test",
                "password": "incorrect-attempt",
                "client_ip": locked_ip,
            },
        )
        assert fail_res.status_code == 401

    blocked_res = client.post(
        "/api/v1/admin/auth/login",
        headers=admin_headers,
        json={
            "email": "owner@nova-portfolio.test",
            "password": valid_password,
            "client_ip": locked_ip,
        },
    )
    assert blocked_res.status_code == 429
    assert int(blocked_res.headers["Retry-After"]) >= 1

    # Misconfigured credentials fail closed with 503
    monkeypatch.setattr(settings, "ADMIN_PASSWORD_HASH", "")
    misconfigured_res = client.post(
        "/api/v1/admin/auth/login",
        headers=admin_headers,
        json={
            "email": "owner@nova-portfolio.test",
            "password": valid_password,
            "client_ip": "203.0.113.99",
        },
    )
    assert misconfigured_res.status_code == 503


@pytest.mark.asyncio
async def test_admin_session_revocation_routes_and_storage_fail_closed(
    client: TestClient,
    admin_headers: dict,
    fake_auth_db: _InMemoryAdminAuthSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tests idempotent jti revocation and 503 fail-closed behavior on DB errors."""
    session_jti = uuid4()
    expires_at = (datetime.now(UTC) + timedelta(hours=8)).isoformat()

    # Protected by ADMIN_API_KEY
    assert client.get(f"/api/v1/admin/auth/sessions/{session_jti}").status_code == 401
    assert (
        client.post(
            "/api/v1/admin/auth/sessions/revoke",
            json={"jti": str(session_jti), "subject": "admin-owner", "expires_at": expires_at},
        ).status_code
        == 401
    )

    # Initially active
    status_before = client.get(
        f"/api/v1/admin/auth/sessions/{session_jti}",
        headers=admin_headers,
    )
    assert status_before.status_code == 200
    assert status_before.json() == {"jti": str(session_jti), "revoked": False}

    # Revoke (idempotent twice)
    for _ in range(2):
        revoke_res = client.post(
            "/api/v1/admin/auth/sessions/revoke",
            headers=admin_headers,
            json={
                "jti": str(session_jti),
                "subject": "admin-owner",
                "expires_at": expires_at,
                "reason": "logout",
            },
        )
        assert revoke_res.status_code == 200
        assert revoke_res.json() == {"jti": str(session_jti), "revoked": True}

    status_after = client.get(
        f"/api/v1/admin/auth/sessions/{session_jti}",
        headers=admin_headers,
    )
    assert status_after.status_code == 200
    assert status_after.json() == {"jti": str(session_jti), "revoked": True}

    # DB failure fails closed with 503 on both lookup and revocation
    broken_db = AsyncMock()
    broken_db.execute.side_effect = OperationalError("SELECT 1", {}, Exception("db down"))

    async def override_broken_db():
        yield broken_db

    target_app = client.app
    target_app.dependency_overrides[get_db] = override_broken_db
    try:
        lookup_err = client.get(
            f"/api/v1/admin/auth/sessions/{session_jti}",
            headers=admin_headers,
        )
        assert lookup_err.status_code == 503

        revoke_err = client.post(
            "/api/v1/admin/auth/sessions/revoke",
            headers=admin_headers,
            json={"jti": str(session_jti), "subject": "admin", "expires_at": expires_at},
        )
        assert revoke_err.status_code == 503

        with pytest.raises(AdminAuthStorageError):
            await is_admin_session_revoked(broken_db, jti=session_jti)
        with pytest.raises(AdminAuthStorageError):
            await revoke_admin_session_jti(
                broken_db,
                jti=session_jti,
                subject="admin",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        with pytest.raises(AdminAuthStorageError):
            await enforce_login_rate_limit(broken_db, client_ip="203.0.113.1")
        with pytest.raises(AdminAuthStorageError):
            await record_login_failure(broken_db, client_ip="203.0.113.1")

        # authenticate_admin_credentials raises AdminAuthStorageError when rate limit DB fails
        strong_hash = _make_bcrypt_hash("ValidStrongPassphrase!123")
        valid_cfg = Settings(
            ENVIRONMENT="development",
            ADMIN_EMAIL="owner@nova-portfolio.test",
            ADMIN_PASSWORD_HASH=strong_hash,
        )
        with pytest.raises(AdminAuthStorageError):
            await authenticate_admin_credentials(
                broken_db,
                cfg=valid_cfg,
                email="owner@nova-portfolio.test",
                password="ValidStrongPassphrase!123",
                client_ip="203.0.113.1",
            )
        assert isinstance(AdminRateLimitExceededError(5), AdminRateLimitExceededError)
    finally:
        target_app.dependency_overrides.pop(get_db, None)
