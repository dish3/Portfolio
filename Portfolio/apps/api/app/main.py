"""
NOVA AI Portfolio OS — FastAPI Application Entrypoint.
"""

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

# Ensure app package and root are on sys.path
_current_dir = Path(__file__).resolve().parent       # app/
_api_dir = _current_dir.parent                       # apps/api/
_root_dir = _api_dir.parent.parent                   # Portfolio root

for _p in [str(_api_dir), str(_root_dir)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from app.api.v1.health import router as root_health_router
from app.api.v1.router import api_v1_router
from app.core.config import (
    is_production_like_environment,
    settings,
    validate_production_configuration,
)
from app.core.database import get_engine, verify_pgvector_server_support
from app.core.logging import logger
from app.models.db_models import ensure_pgvector_available


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Validates runtime/pgvector configuration on startup and logs lifecycle boundaries."""
    validate_production_configuration(settings)
    ensure_pgvector_available(settings.ENVIRONMENT)
    if is_production_like_environment(settings.ENVIRONMENT):
        await verify_pgvector_server_support(get_engine(), settings.ENVIRONMENT)
    logger.info(
        "Starting %s API in [%s] environment",
        settings.PROJECT_NAME,
        settings.ENVIRONMENT,
    )
    try:
        yield
    finally:
        logger.info("Shutting down %s API", settings.PROJECT_NAME)


def create_application() -> FastAPI:
    """Creates and configures the FastAPI application instance."""
    validate_production_configuration(settings)
    ensure_pgvector_available(settings.ENVIRONMENT)
    is_prod_like = is_production_like_environment(settings.ENVIRONMENT)
    expose_api_docs = not is_prod_like
    app = FastAPI(
        title=f"{settings.PROJECT_NAME} AI Portfolio OS API",
        description=(
            "Autonomous backend operating system for portfolio ingestion, AI agents, "
            "approval workflows, and knowledge graph embeddings."
        ),
        version="0.1.0",
        docs_url="/docs" if expose_api_docs else None,
        redoc_url="/redoc" if expose_api_docs else None,
        openapi_url="/openapi.json" if expose_api_docs else None,
        lifespan=lifespan,
    )

    # Configure CORS (explicit origins + optional narrowly constrained HTTPS preview regex)
    cors_origins = (
        list(settings.CORS_ORIGINS)
        if isinstance(settings.CORS_ORIGINS, list)
        else [settings.CORS_ORIGINS]
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_origin_regex=settings.CORS_ALLOW_ORIGIN_REGEX or None,
        allow_credentials=True,
        allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    # Enforce strict Host header allowlist in production-like environments (runs outermost over CORS)
    if is_prod_like:
        allowed_hosts = (
            list(settings.ALLOWED_HOSTS)
            if isinstance(settings.ALLOWED_HOSTS, list)
            else [settings.ALLOWED_HOSTS]
        )
        app.add_middleware(
            TrustedHostMiddleware,
            allowed_hosts=allowed_hosts,
        )

    # Mount Root health check (required: GET /health -> {"status": "ok"})
    app.include_router(root_health_router)

    # Mount API v1 router under /api/v1
    app.include_router(api_v1_router, prefix="/api/v1")

    return app


app = create_application()
