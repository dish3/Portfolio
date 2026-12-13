"""
Test Suite for Backend Configuration Management.
"""

import secrets

import pytest
from pydantic import ValidationError

from apps.api.app.core.config import Settings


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
