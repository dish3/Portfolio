"""
Test Suite for Database Module and Session Layer.
Verifies driver URL transformation, error handling for missing URL,
and dependency overrides without requiring live Supabase credentials.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.database import build_async_database_url, verify_pgvector_server_support
from app.models import db_models
from sqlalchemy.ext.asyncio import AsyncConnection


def test_build_async_database_url_transformation() -> None:
    # Transforms postgresql:// to postgresql+asyncpg://
    raw = "postgresql://myuser:mypass@localhost:5432/mydb"
    async_url = build_async_database_url(raw)
    assert async_url.startswith("postgresql+asyncpg://myuser:mypass@localhost:5432/mydb")


def test_build_async_database_url_strips_sslmode() -> None:
    # Strips sslmode parameter which asyncpg handles via connect_args
    raw = "postgresql://myuser:mypass@db.host.com:5432/mydb?sslmode=require"
    async_url = build_async_database_url(raw)
    assert "sslmode" not in async_url
    assert async_url.startswith("postgresql+asyncpg://")


def test_build_async_database_url_fails_on_empty() -> None:
    # Fails clearly rather than silently falling back to localhost
    with pytest.raises(ValueError, match="DATABASE_URL is not configured"):
        build_async_database_url("")

    with pytest.raises(ValueError, match="DATABASE_URL is not configured"):
        build_async_database_url("NOT_CONFIGURED")


@pytest.mark.asyncio
async def test_verify_pgvector_server_support_fails_when_extension_missing_in_production() -> None:
    """Task 3: Production fails closed when PostgreSQL lacks the vector extension."""
    mock_result = MagicMock()
    mock_result.scalar.return_value = False
    mock_conn = AsyncMock(spec=AsyncConnection)
    mock_conn.execute = AsyncMock(return_value=mock_result)

    with pytest.raises(RuntimeError, match="missing the required 'vector'|does not have the required 'vector'"):
        await verify_pgvector_server_support(mock_conn, "production")

    # Local dev/test environments do not require live server extension
    await verify_pgvector_server_support(mock_conn, "development")
    await verify_pgvector_server_support(mock_conn, "test")


def test_ensure_pgvector_available_rejects_empty_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty environment name fails closed when pgvector Python package is missing."""
    monkeypatch.setattr(db_models, "HAS_PGVECTOR", False)
    with pytest.raises(RuntimeError, match="pgvector Python package is required"):
        db_models.ensure_pgvector_available("")


def test_integration_fixture_refuses_silent_skip_when_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 2: Integration fixture helper fails closed instead of skipping when required by CI."""
    import asyncio

    from tests.integration import conftest as integration_conftest

    monkeypatch.setenv("NOVA_REQUIRE_POSTGRES_INTEGRATION", "1")
    monkeypatch.delenv("TEST_POSTGRES_URL", raising=False)

    async def _consume() -> None:
        agen = integration_conftest.pg_engine.__wrapped__()
        await agen.__anext__()

    with pytest.raises(pytest.fail.Exception, match="TEST_POSTGRES_URL is not set"):
        asyncio.run(_consume())
