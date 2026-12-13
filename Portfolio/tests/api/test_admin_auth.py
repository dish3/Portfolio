"""
Test Suite for Admin Authentication Skeleton.
"""

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.database import get_db
from fastapi.testclient import TestClient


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
