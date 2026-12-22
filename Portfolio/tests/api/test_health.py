"""
Test Suite for Health Endpoints.
Required: GET /health returns {"status": "ok"} while /health/db requires admin auth.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.config import settings
from app.core.database import get_db
from fastapi.testclient import TestClient


def test_root_health_endpoint(client: TestClient) -> None:
    """Asserts that GET /health returns status 200 and {'status': 'ok'} publicly."""
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data.get("status") == "ok"


def test_api_v1_health_endpoint(client: TestClient) -> None:
    """Asserts that GET /api/v1/health returns status 200 and {'status': 'ok'} publicly."""
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    data = response.json()
    assert data.get("status") == "ok"


@pytest.mark.parametrize("path", ["/health/db", "/api/v1/health/db"])
def test_health_db_requires_admin_authentication(client: TestClient, path: str) -> None:
    """P0-A: /health/db and /api/v1/health/db fail with 401 without hitting DB on missing/invalid auth."""
    mock_session = AsyncMock()

    async def override_get_db():
        yield mock_session

    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    try:
        for headers in (
            {},
            {"X-Admin-API-Key": "wrong-admin-key"},
            {"Authorization": "Bearer wrong-admin-token"},
        ):
            response = client.get(path, headers=headers)
            assert response.status_code == 401
            body_text = response.text
            assert "pending_changes_count" not in body_text
            assert "current_user" not in body_text
            assert "pgvector" not in body_text
    finally:
        target_app.dependency_overrides.pop(get_db, None)

    assert not mock_session.execute.called


@pytest.mark.parametrize("path", ["/health/db", "/api/v1/health/db"])
def test_health_db_accessible_with_valid_admin_credentials(
    client: TestClient,
    admin_headers: dict,
    path: str,
) -> None:
    """P0-A: Valid X-Admin-API-Key and Bearer ADMIN_API_KEY can query /health/db diagnostics."""
    db_info_res = MagicMock()
    db_info_res.fetchone.return_value = ("nova_test", "postgres")
    ext_res = MagicMock()
    ext_res.fetchone.return_value = ("vector",)
    count_res = MagicMock()
    count_res.scalar.return_value = 3

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(
        side_effect=[db_info_res, ext_res, count_res, count_res, count_res] * 2
    )

    async def override_get_db():
        yield mock_session

    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    try:
        for headers in (
            admin_headers,
            {"Authorization": f"Bearer {settings.ADMIN_API_KEY}"},
        ):
            response = client.get(path, headers=headers)
            assert response.status_code == 200
            body = response.json()
            assert body["status"] == "connected"
            assert body["database"] == "nova_test"
            assert body["pgvector"] == "enabled"
            assert body["pending_changes_count"] == 3
    finally:
        target_app.dependency_overrides.pop(get_db, None)


def test_health_db_redacts_secrets_in_errors(client: TestClient, admin_headers: dict) -> None:
    """Phase 4: Authenticated /api/v1/health/db sanitizes credentials and query tokens from errors."""
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(
        side_effect=RuntimeError(
            "connect failed to https://user:supersecret@db.internal/?api_key=AIzaFakeKey123"
        )
    )

    async def override_get_db():
        yield mock_session

    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    try:
        response = client.get("/api/v1/health/db", headers=admin_headers)
    finally:
        target_app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "error"
    assert "supersecret" not in body["error_message"]
    assert "AIzaFakeKey123" not in body["error_message"]
    assert "[REDACTED]" in body["error_message"]


def test_health_db_redacts_postgres_driver_credentials_in_errors(
    client: TestClient,
    admin_headers: dict,
) -> None:
    """PostgreSQL driver URLs with embedded passwords are redacted on authenticated /api/v1/health/db."""
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(
        side_effect=RuntimeError(
            "connection error for postgresql+asyncpg://postgres:dbpass999@db.internal:5432/nova"
        )
    )

    async def override_get_db():
        yield mock_session

    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    try:
        response = client.get("/api/v1/health/db", headers=admin_headers)
    finally:
        target_app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "error"
    assert "dbpass999" not in body["error_message"]
    assert "[REDACTED]" in body["error_message"]
