"""
Test Suite for Health Endpoint.
Required: GET /health returns {"status": "ok"}
"""

from unittest.mock import AsyncMock

from app.core.database import get_db
from fastapi.testclient import TestClient


def test_root_health_endpoint(client: TestClient) -> None:
    """Asserts that GET /health returns status 200 and {'status': 'ok'}."""
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data.get("status") == "ok"


def test_api_v1_health_endpoint(client: TestClient) -> None:
    """Asserts that GET /api/v1/health returns status 200 and {'status': 'ok'}."""
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    data = response.json()
    assert data.get("status") == "ok"


def test_health_db_redacts_secrets_in_errors(client: TestClient) -> None:
    """Phase 4: /api/v1/health/db sanitizes credentials and query tokens from errors."""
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
        response = client.get("/api/v1/health/db")
    finally:
        target_app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "error"
    assert "supersecret" not in body["error_message"]
    assert "AIzaFakeKey123" not in body["error_message"]
    assert "[REDACTED]" in body["error_message"]


def test_health_db_redacts_postgres_driver_credentials_in_errors(client: TestClient) -> None:
    """PostgreSQL driver URLs with embedded passwords are redacted even when transformed."""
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
        response = client.get("/api/v1/health/db")
    finally:
        target_app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "error"
    assert "dbpass999" not in body["error_message"]
    assert "[REDACTED]" in body["error_message"]
