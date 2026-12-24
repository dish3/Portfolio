"""
Disposable PostgreSQL integration test fixtures.

Strictly refuses any Supabase / production database URL and skips cleanly when
no local or CI disposable PostgreSQL database is configured via TEST_POSTGRES_URL.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlparse

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_DIR = _REPO_ROOT / "apps" / "api"
for _p in (str(_API_DIR), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _normalize_disposable_pg_url(raw_url: str) -> str:
    url = raw_url.strip()
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://") and not url.startswith("postgresql+asyncpg://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return url


def _assert_disposable_postgres_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    host = (parsed.hostname or "").lower()
    if "supabase" in host or "supabase.co" in raw_url.lower() or "supabase.com" in raw_url.lower():
        raise RuntimeError(
            "Refusing to run integration tests against a Supabase/production URL. "
            "Set TEST_POSTGRES_URL to a disposable local or CI PostgreSQL database."
        )
    if host not in ("localhost", "127.0.0.1", "postgres", "db"):
        raise RuntimeError(
            f"Refusing to run destructive integration test setup against non-local host '{host}'."
        )
    return _normalize_disposable_pg_url(raw_url)


@pytest_asyncio.fixture
async def pg_engine() -> AsyncIterator[AsyncEngine]:
    require_pg = os.environ.get("NOVA_REQUIRE_POSTGRES_INTEGRATION", "").strip() == "1"
    raw_url = os.environ.get("TEST_POSTGRES_URL", "").strip()
    if not raw_url:
        msg = "TEST_POSTGRES_URL is not set; cannot run PostgreSQL integration tests."
        if require_pg:
            pytest.fail(msg)
        pytest.skip(msg)

    async_url = _assert_disposable_postgres_url(raw_url)
    engine = create_async_engine(async_url, echo=False, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except (OSError, SQLAlchemyError) as exc:
        await engine.dispose()
        msg = f"Disposable PostgreSQL service unreachable ({type(exc).__name__})."
        if require_pg:
            pytest.fail(msg)
        pytest.skip(f"{msg} Skipping.")

    try:
        yield engine
    finally:
        await engine.dispose()


async def _has_pgvector_extension(conn: AsyncConnection) -> bool:
    result = await conn.execute(
        text("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector')")
    )
    return bool(result.scalar())


async def drop_integration_schema(conn: AsyncConnection) -> None:
    """Drops disposable integration tables in reverse dependency order."""
    for table_name in (
        "admin_auth_rate_limits",
        "admin_revoked_sessions",
        "github_webhook_deliveries",
        "github_webhook_payloads",
        "project_skills",
        "timeline_events",
        "updates",
        "certificates",
        "resume_versions",
        "leetcode_snapshots",
        "pending_changes",
        "visits",
        "chat_messages",
        "projects",
        "skills",
        "connectors",
    ):
        await conn.exec_driver_sql(f"drop table if exists {table_name} cascade;")


async def create_pre_002_schema(conn: AsyncConnection) -> None:
    """Creates clean pre-migration-002 tables with production PostgreSQL types."""
    await conn.exec_driver_sql('create extension if not exists "pgcrypto";')
    await conn.exec_driver_sql('create extension if not exists "uuid-ossp";')
    has_vector = await _has_pgvector_extension(conn)
    if has_vector:
        await conn.exec_driver_sql("create extension if not exists vector;")
    embedding_type = "vector(768)" if has_vector else "jsonb"

    await drop_integration_schema(conn)

    await conn.exec_driver_sql(
        f"""
        create table skills (
          id uuid primary key default gen_random_uuid(),
          name text unique not null,
          category text,
          proficiency smallint,
          first_seen date,
          embedding {embedding_type}
        );
        """
    )
    await conn.exec_driver_sql(
        f"""
        create table projects (
          id uuid primary key default gen_random_uuid(),
          slug text unique not null,
          title text not null,
          short_description text,
          long_description text,
          source text not null default 'github',
          github_repo_url text,
          live_demo_url text,
          drive_fallback_url text,
          linkedin_post_url text,
          youtube_video_url text,
          cover_image_url text,
          tech_stack text[],
          status text default 'draft',
          started_at date,
          updated_at timestamptz default now(),
          embedding {embedding_type}
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table project_skills (
          project_id uuid references projects(id) on delete cascade,
          skill_id uuid references skills(id) on delete cascade,
          primary key (project_id, skill_id)
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table certificates (
          id uuid primary key default gen_random_uuid(),
          title text not null,
          issuer text,
          issue_date date,
          credential_url text,
          source_post_url text,
          related_skill_ids uuid[],
          status text default 'draft'
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table timeline_events (
          id uuid primary key default gen_random_uuid(),
          type text,
          title text,
          description text,
          date date,
          related_project_id uuid references projects(id) on delete set null,
          status text default 'draft'
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table updates (
          id uuid primary key default gen_random_uuid(),
          source text,
          raw_content text,
          ai_summary text,
          media_url text,
          related_project_id uuid references projects(id) on delete set null,
          published_at timestamptz,
          status text default 'draft'
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table pending_changes (
          id uuid primary key default gen_random_uuid(),
          agent text not null,
          entity_type text not null,
          entity_id uuid,
          diff jsonb not null,
          ai_rationale text not null,
          created_at timestamptz default now(),
          reviewed_at timestamptz,
          decision text
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table resume_versions (
          id uuid primary key default gen_random_uuid(),
          role_target text not null,
          content_json jsonb not null,
          pdf_url text,
          generated_at timestamptz default now(),
          is_current boolean default false
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table connectors (
          id uuid primary key default gen_random_uuid(),
          platform text unique not null,
          enabled boolean default false,
          last_synced_at timestamptz,
          config jsonb
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table leetcode_snapshots (
          id uuid primary key default gen_random_uuid(),
          captured_at timestamptz default now(),
          total_solved int,
          easy int,
          medium int,
          hard int,
          contest_rating numeric,
          raw jsonb
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table visits (
          id uuid primary key default gen_random_uuid(),
          visited_at timestamptz default now(),
          path text,
          country text,
          referrer text,
          is_recruiter_mode boolean default false,
          session_id text
        );
        """
    )
    await conn.exec_driver_sql(
        """
        create table chat_messages (
          id uuid primary key default gen_random_uuid(),
          session_id text,
          role text,
          content text,
          created_at timestamptz default now()
        );
        """
    )
    await conn.exec_driver_sql(
        "create index if not exists idx_projects_status on projects (status);"
    )
    await conn.exec_driver_sql(
        "create index if not exists idx_pending_changes_decision on pending_changes (decision);"
    )
    await conn.exec_driver_sql(
        "create index if not exists idx_pending_changes_created_at on pending_changes (created_at desc);"
    )
    await conn.exec_driver_sql(
        "create index if not exists idx_timeline_events_date on timeline_events (date desc);"
    )
    await conn.exec_driver_sql(
        "create index if not exists idx_updates_published_at on updates (published_at desc);"
    )
    if has_vector:
        await conn.exec_driver_sql(
            "create index if not exists idx_projects_embedding on projects using ivfflat (embedding vector_cosine_ops) with (lists = 10);"
        )
        await conn.exec_driver_sql(
            "create index if not exists idx_skills_embedding on skills using ivfflat (embedding vector_cosine_ops) with (lists = 10);"
        )


_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def split_sql_statements(sql: str) -> list[str]:
    """
    Splits a PostgreSQL SQL script into executable statements without breaking on
    semicolons inside line comments (--), nested block comments (/* ... */),
    quoted strings/identifiers ('...', E'...', "..."), or dollar-quoted blocks ($$...$$).
    """
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)

    while i < n:
        ch = sql[i]

        # Line comment: -- ... \n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            newline_idx = sql.find("\n", i + 2)
            if newline_idx == -1:
                i = n
            else:
                buf.append("\n")
                i = newline_idx + 1
            continue

        # Block comment (PostgreSQL supports nested /* ... */)
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql[i] == "/" and i + 1 < n and sql[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth > 0:
                raise ValueError("Unterminated SQL block comment in migration script.")
            buf.append(" ")
            continue

        # Single-quoted string literal ('...' or E'...')
        if ch == "'":
            prev_char = sql[i - 1] if i > 0 else ""
            before_prev = sql[i - 2] if i > 1 else ""
            allow_backslash = prev_char in ("e", "E") and (
                i == 1 or not (before_prev.isalnum() or before_prev == "_")
            )
            start = i
            i += 1
            closed = False
            while i < n:
                if allow_backslash and sql[i] == "\\":
                    i += 2
                    continue
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValueError("Unterminated SQL string literal in migration script.")
            buf.append(sql[start:i])
            continue

        # Double-quoted identifier ("...")
        if ch == '"':
            start = i
            i += 1
            closed = False
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValueError("Unterminated SQL quoted identifier in migration script.")
            buf.append(sql[start:i])
            continue

        # Dollar-quoted string literal ($$...$$ or $tag$...$tag$)
        if ch == "$":
            tag_match = _DOLLAR_TAG_RE.match(sql, i)
            if tag_match is not None:
                tag = tag_match.group(0)
                end_idx = sql.find(tag, i + len(tag))
                if end_idx == -1:
                    raise ValueError(f"Unterminated dollar-quoted SQL block {tag} in migration script.")
                end_pos = end_idx + len(tag)
                buf.append(sql[i:end_pos])
                i = end_pos
                continue

        # Statement terminator outside comments and literals
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf.clear()
            i += 1
            continue

        buf.append(ch)
        i += 1

    trailing = "".join(buf).strip()
    if trailing:
        statements.append(trailing)
    return statements


async def execute_sql_script(conn: AsyncConnection, sql_text: str) -> None:
    """Executes all SQL statements parsed from a migration script in order."""
    for statement in split_sql_statements(sql_text):
        await conn.exec_driver_sql(statement)


async def apply_migration_002(conn: AsyncConnection, *, run_twice: bool = True) -> None:
    """
    Executes database/migrations/002_pending_changes_dedup.sql via raw driver SQL
    so PostgreSQL regex syntax like (?:www\\.) is never parsed as SQLAlchemy :bind params.
    """
    migration_002_path = _REPO_ROOT / "database" / "migrations" / "002_pending_changes_dedup.sql"
    migration_sql = migration_002_path.read_text(encoding="utf-8")
    iterations = 2 if run_twice else 1
    for _ in range(iterations):
        await execute_sql_script(conn, migration_sql)


async def apply_migration_003(conn: AsyncConnection, *, run_twice: bool = True) -> None:
    """Executes database/migrations/003_github_webhook_replay_protection.sql via raw driver SQL."""
    migration_003_path = (
        _REPO_ROOT / "database" / "migrations" / "003_github_webhook_replay_protection.sql"
    )
    migration_sql = migration_003_path.read_text(encoding="utf-8")
    iterations = 2 if run_twice else 1
    for _ in range(iterations):
        await execute_sql_script(conn, migration_sql)


async def apply_migration_004(conn: AsyncConnection, *, run_twice: bool = True) -> None:
    """Executes database/migrations/004_admin_auth_security.sql via raw driver SQL."""
    migration_004_path = _REPO_ROOT / "database" / "migrations" / "004_admin_auth_security.sql"
    migration_sql = migration_004_path.read_text(encoding="utf-8")
    iterations = 2 if run_twice else 1
    for _ in range(iterations):
        await execute_sql_script(conn, migration_sql)


@pytest_asyncio.fixture
async def has_pgvector_extension(pg_engine: AsyncEngine) -> bool:
    """Reports whether the connected PostgreSQL server provides the pgvector extension."""
    async with pg_engine.connect() as conn:
        return await _has_pgvector_extension(conn)


@pytest_asyncio.fixture
async def pg_session_factory(pg_engine: AsyncEngine) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Creates isolated tables for the integration test run and applies migrations 002, 003, and 004."""
    async with pg_engine.begin() as conn:
        await create_pre_002_schema(conn)
        await apply_migration_002(conn, run_twice=True)
        await apply_migration_003(conn, run_twice=True)
        await apply_migration_004(conn, run_twice=True)

    factory = async_sessionmaker(
        bind=pg_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    try:
        yield factory
    finally:
        async with pg_engine.begin() as conn:
            await drop_integration_schema(conn)
