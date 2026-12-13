"""
Database Engine & Async Session Management.
Uses SQLAlchemy 2.0 and asyncpg for PostgreSQL/Supabase connections.
Sourced from NOVA_01 §2 and NOVA_06 §15.
"""

from typing import AsyncGenerator, Optional
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.logging import logger


def build_async_database_url(raw_url: str) -> str:
    """
    Transforms standard PostgreSQL URL to postgresql+asyncpg:// format,
    stripping conflicting driver parameters (like sslmode) for asyncpg compatibility.
    """
    if not raw_url or raw_url.strip() in ("", "NOT_CONFIGURED"):
        raise ValueError(
            "DATABASE_URL is not configured. Please define a valid PostgreSQL "
            "connection string in .env (e.g. Supabase connection pooler)."
        )

    url = raw_url.strip()

    # Ensure scheme is postgresql+asyncpg
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://") and not url.startswith("postgresql+asyncpg://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)

    # Parse and strip any sslmode query param which asyncpg handles in connect_args
    parsed = urlparse(url)
    if parsed.query:
        query_params = parse_qs(parsed.query)
        query_params.pop("sslmode", None)
        new_query = urlencode(query_params, doseq=True)
        url = urlunparse(parsed._replace(query=new_query))

    return url


_engine: Optional[AsyncEngine] = None
_last_url: Optional[str] = None
_pgvector_verified_url: str | None = None


async def verify_pgvector_server_support(
    target: AsyncEngine | AsyncConnection,
    environment: str,
) -> None:
    """
    Verifies both Python pgvector package availability and that the target PostgreSQL
    server has the 'vector' extension installed for non-development/non-test environments.
    """
    from app.core.config import is_production_like_environment
    from app.models.db_models import ensure_pgvector_available

    ensure_pgvector_available(environment)
    if not is_production_like_environment(environment):
        return

    async def _check_conn(conn: AsyncConnection) -> bool:
        result = await conn.execute(
            text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
        )
        return bool(result.scalar())

    try:
        if isinstance(target, AsyncConnection):
            enabled = await _check_conn(target)
        else:
            async with target.connect() as conn:
                enabled = await _check_conn(conn)
    except (SQLAlchemyError, OSError) as exc:
        raise RuntimeError(
            f"Unable to verify PostgreSQL pgvector extension in '{environment}' ({type(exc).__name__})."
        ) from None

    if not enabled:
        raise RuntimeError(
            f"PostgreSQL server does not have the required 'vector' (pgvector) extension enabled for '{environment}'."
        )


def get_engine() -> AsyncEngine:
    """
    Lazily creates and returns the singleton AsyncEngine instance.
    Configured for high resilience with Supabase connection pooler.
    Automatically re-initializes if settings.DATABASE_URL is updated.
    """
    global _engine, _session_factory, _last_url, _pgvector_verified_url
    from app.core.config import Settings, validate_production_configuration
    from app.models.db_models import ensure_pgvector_available

    current_settings = Settings()
    validate_production_configuration(current_settings)
    ensure_pgvector_available(current_settings.ENVIRONMENT)
    current_url = current_settings.DATABASE_URL
    if _engine is None or _last_url != current_url:
        _last_url = current_url
        _pgvector_verified_url = None
        async_url = build_async_database_url(current_url)
        connect_args = {
            "ssl": "require",
            "server_settings": {
                "statement_cache_size": "0",  # Disables prepared statements for PgBouncer/Supavisor
            },
        }
        _engine = create_async_engine(
            async_url,
            echo=(current_settings.LOG_LEVEL.upper() == "DEBUG"),
            pool_pre_ping=True,
            connect_args=connect_args,
        )
        _session_factory = async_sessionmaker(
            bind=_engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )
        logger.info("SQLAlchemy 2.x asyncpg engine initialized successfully.")
    return _engine



def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Returns the async session factory."""
    get_engine()
    assert _session_factory is not None
    return _session_factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency that yields an active async SQLAlchemy session per request.
    Rolls back automatically on unhandled exception and closes cleanly.
    """
    global _pgvector_verified_url
    from app.core.config import Settings, is_production_like_environment

    current_settings = Settings()
    factory = get_session_factory()
    if is_production_like_environment(current_settings.ENVIRONMENT) and _pgvector_verified_url != _last_url:
        engine = get_engine()
        await verify_pgvector_server_support(engine, current_settings.ENVIRONMENT)
        _pgvector_verified_url = _last_url

    async with factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
