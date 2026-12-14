"""
Test Suite for Backend Configuration Management.
"""

import secrets

import pytest
from pydantic import ValidationError

from apps.api.app.core.config import Settings, validate_production_configuration


def test_configuration_defaults() -> None:
    """Tests that default settings initialize without error and match project spec."""
    cfg = Settings(_env_file=None)
    assert cfg.PROJECT_NAME == "NOVA"
    assert cfg.EMBEDDING_DIMENSION == 768
    assert cfg.GEMINI_MODEL == "gemini-2.5-flash"
    assert cfg.GEMINI_FAST_MODEL == "gemini-2.5-flash-lite"
    assert cfg.INTERNAL_POLL_SECRET == ""
    assert cfg.GITHUB_REPOSITORIES == []


def test_cors_origins_parsing() -> None:
    """Tests CORS origin string-to-list parsing."""
    cfg = Settings(_env_file=None, CORS_ORIGINS="http://localhost:3000, https://portfolio.vercel.app")
    assert "http://localhost:3000" in cfg.CORS_ORIGINS
    assert "https://portfolio.vercel.app" in cfg.CORS_ORIGINS


def test_free_tier_constraints() -> None:
    """Verifies that default Gemini model selection complies with free-tier rules."""
    cfg = Settings(_env_file=None)
    # Spec forbids assuming Pro models are free tier
    assert "pro" not in cfg.GEMINI_MODEL.lower()
    assert "pro" not in cfg.GEMINI_FAST_MODEL.lower()


@pytest.mark.parametrize("env_name", ["production", "preview", "staging"])
@pytest.mark.parametrize(
    "bad_secret",
    [
        "",
        "   ",
        "development_internal_secret_key",
        "generate_a_secure_random_string_here_32_chars_min",
        "test_poll_secret",
        "NOT_CONFIGURED",
        "your_secret_here",
    ],
)
def test_non_development_rejects_missing_or_placeholder_internal_secret(
    env_name: str,
    bad_secret: str,
) -> None:
    """Production and other non-development environments must reject missing or placeholder secrets."""
    with pytest.raises(ValidationError, match="INTERNAL_POLL_SECRET"):
        Settings(_env_file=None, ENVIRONMENT=env_name, INTERNAL_POLL_SECRET=bad_secret)


def test_production_accepts_secure_internal_secret() -> None:
    """Non-development environments initialize cleanly with a real non-placeholder secret."""
    ephemeral = secrets.token_hex(24)
    cfg = Settings(_env_file=None, ENVIRONMENT="production", INTERNAL_POLL_SECRET=ephemeral)
    assert cfg.INTERNAL_POLL_SECRET == ephemeral


def test_github_repositories_parsing_and_validation() -> None:
    """Validates owner/repo parsing, deduplication, and invalid format rejection."""
    cfg = Settings(
        _env_file=None,
        GITHUB_REPOSITORIES="octocat/hello-world, octocat/spoon-knife, octocat/hello-world",
    )
    assert cfg.GITHUB_REPOSITORIES == ["octocat/hello-world", "octocat/spoon-knife"]

    with pytest.raises(ValidationError, match="Invalid GitHub repository format"):
        Settings(_env_file=None, GITHUB_REPOSITORIES="invalid_repo_without_slash")


def test_empty_environment_rejected() -> None:
    """Rejects explicit empty/whitespace ENVIRONMENT values."""
    with pytest.raises(ValidationError, match="ENVIRONMENT cannot be empty"):
        Settings(_env_file=None, ENVIRONMENT="   ")


def test_production_validation_rejects_silent_default_in_hosted_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 3: Production/hosted runtimes fail closed if ENVIRONMENT silently defaults to development or test."""
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    cfg = Settings(_env_file=None)
    with pytest.raises(RuntimeError, match="Hosted production runtime detected"):
        validate_production_configuration(cfg)

    monkeypatch.setenv("ENVIRONMENT", "test")
    test_cfg = Settings(_env_file=None, INTERNAL_POLL_SECRET="test_poll_secret")
    with pytest.raises(RuntimeError, match="Hosted production runtime detected"):
        validate_production_configuration(test_cfg)


def test_production_validation_rejects_missing_or_placeholder_secrets_without_leaking_values() -> None:
    """Task 3: Production startup rejects default secrets/missing DB URL without exposing secret values."""
    poll_secret = f"prod-poll-{secrets.token_hex(12)}"
    cfg = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        INTERNAL_POLL_SECRET=poll_secret,
    )
    with pytest.raises(RuntimeError) as exc_info:
        validate_production_configuration(cfg, require_explicit_environment=True)

    msg = str(exc_info.value)
    assert "DATABASE_URL" in msg
    assert "ADMIN_API_KEY" in msg
    assert "JWT_SECRET" in msg
    assert "REVALIDATION_SECRET" in msg
    assert poll_secret not in msg
    assert "development_admin_api_key" not in msg


def test_production_validation_succeeds_with_explicit_complete_config() -> None:
    """Complete production configuration passes validate_production_configuration cleanly."""
    cfg = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        DATABASE_URL="postgresql://user:pass@localhost:5432/nova",
        INTERNAL_POLL_SECRET=secrets.token_hex(16),
        ADMIN_API_KEY=secrets.token_hex(16),
        JWT_SECRET=secrets.token_hex(24),
        REVALIDATION_SECRET=secrets.token_hex(16),
    )
    validate_production_configuration(cfg, require_explicit_environment=True)


def test_create_application_and_get_engine_fail_closed_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 3: App factory and DB engine reject misconfigured production / missing pgvector."""
    from app import main as main_mod
    from app.core import database as db_mod
    from app.models import db_models

    # Missing production config fails closed even without ASGI startup lifespan
    monkeypatch.setattr(main_mod.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(main_mod.settings, "DATABASE_URL", "")
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        main_mod.create_application()

    # Missing pgvector fails closed when get_engine runs in production
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/nova")
    monkeypatch.setenv("INTERNAL_POLL_SECRET", secrets.token_hex(16))
    monkeypatch.setenv("ADMIN_API_KEY", secrets.token_hex(16))
    monkeypatch.setenv("JWT_SECRET", secrets.token_hex(24))
    monkeypatch.setenv("REVALIDATION_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(db_mod, "_engine", None)
    monkeypatch.setattr(db_mod, "_last_url", None)
    monkeypatch.setattr(db_models, "HAS_PGVECTOR", False)
    with pytest.raises(RuntimeError, match="pgvector Python package is required"):
        db_mod.get_engine()
