"""
NOVA Backend Configuration Management.
Built with Pydantic Settings v2.
"""

import json
import os
import re
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_current_file = Path(__file__).resolve()
_root_env = _current_file.parents[4] / ".env"
_api_env = _current_file.parents[2] / ".env"

_PLACEHOLDER_INTERNAL_SECRETS = frozenset({
    "",
    "development_internal_secret_key",
    "generate_a_secure_random_string_here_32_chars_min",
    "not_configured",
    "changeme",
    "change_me",
    "secret",
    "placeholder",
})
_PLACEHOLDER_SECRET_PREFIXES = ("your_", "generate_", "replace_", "placeholder")
_NON_PRODUCTION_ENVS = frozenset({"development", "dev", "local", "test", "testing"})
_HOSTED_RUNTIME_ENV_MARKERS = (
    "RENDER",
    "RAILWAY_ENVIRONMENT",
    "FLY_APP_NAME",
    "K_SERVICE",
    "CLOUD_RUN_JOB",
    "HEROKU_APP_NAME",
)
_DEV_DEFAULT_SECRETS = {
    "INTERNAL_POLL_SECRET": frozenset({"development_internal_secret_key", "test_poll_secret"}),
    "ADMIN_API_KEY": frozenset({"development_admin_api_key"}),
    "JWT_SECRET": frozenset({"development_jwt_secret_key_32_characters_minimum"}),
    "REVALIDATION_SECRET": frozenset({"development_revalidation_secret"}),
}
_GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def is_production_like_environment(environment: str | None) -> bool:
    """Returns True for non-development, non-test environments (e.g. production, staging, preview)."""
    normalized = (environment or "").strip().lower()
    return normalized not in _NON_PRODUCTION_ENVS


def _has_hosted_production_runtime_marker() -> bool:
    for marker in _HOSTED_RUNTIME_ENV_MARKERS:
        if os.environ.get(marker, "").strip():
            return True
    return os.environ.get("VERCEL_ENV", "").strip().lower() == "production"


def is_placeholder_internal_secret(value: str | None) -> bool:
    """Returns True if an internal scheduler secret is empty or a known placeholder."""
    normalized = (value or "").strip()
    if not normalized:
        return True
    lowered = normalized.lower()
    if lowered in _PLACEHOLDER_INTERNAL_SECRETS:
        return True
    return lowered.startswith(_PLACEHOLDER_SECRET_PREFIXES)


def _is_placeholder_or_default_secret(field_name: str, value: str | None) -> bool:
    if is_placeholder_internal_secret(value):
        return True
    lowered = (value or "").strip().lower()
    return lowered in _DEV_DEFAULT_SECRETS.get(field_name, frozenset())


def validate_production_configuration(
    cfg: "Settings",
    *,
    require_explicit_environment: bool = False,
) -> None:
    """
    Validates that non-development deployments have explicit environment and required
    secrets/DB configuration without revealing secret values in exceptions or logs.
    """
    env = (cfg.ENVIRONMENT or "").strip().lower()
    explicit_env = "ENVIRONMENT" in cfg.model_fields_set

    if not env:
        raise RuntimeError(
            "ENVIRONMENT must be explicitly configured; empty ENVIRONMENT is not allowed."
        )

    if require_explicit_environment and not explicit_env:
        raise RuntimeError(
            "ENVIRONMENT must be explicitly configured; silent default 'development' mode is disabled."
        )

    if _has_hosted_production_runtime_marker() and (
        not explicit_env or env in {"development", "dev", "local"}
    ):
        raise RuntimeError(
            "Hosted production runtime detected while ENVIRONMENT is unset or set to development. "
            "Explicitly configure ENVIRONMENT (e.g. 'production' or 'preview')."
        )

    if not is_production_like_environment(env):
        return

    missing_or_default: list[str] = []
    db_url = (cfg.DATABASE_URL or "").strip()
    if not db_url or db_url.upper() == "NOT_CONFIGURED":
        missing_or_default.append("DATABASE_URL")

    for field_name in ("INTERNAL_POLL_SECRET", "ADMIN_API_KEY", "JWT_SECRET", "REVALIDATION_SECRET"):
        if _is_placeholder_or_default_secret(field_name, getattr(cfg, field_name, "")):
            missing_or_default.append(field_name)

    if missing_or_default:
        raise RuntimeError(
            "Invalid configuration for non-development environment "
            f"'{env}': missing or placeholder value(s) for {', '.join(missing_or_default)}."
        )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(_root_env, _api_env, ".env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )

    # Core Environment
    ENVIRONMENT: str = "development"
    LOG_LEVEL: str = "INFO"
    PROJECT_NAME: str = "NOVA"
    OWNER_NAME: str = "Disha"

    # Database — strictly loaded from environment/.env, no localhost fallback
    DATABASE_URL: str = ""
    DATABASE_DIRECT_URL: str = ""

    # GitHub sources monitored by webhook fallback polling
    GITHUB_USERNAME: str = "dish3"
    GITHUB_TOKEN: str = ""
    GITHUB_WEBHOOK_SECRET: str = ""
    GITHUB_APP_ID: str = ""
    GITHUB_APP_PRIVATE_KEY: str = ""
    GITHUB_INSTALLATION_ID: str = ""
    GITHUB_REPOSITORIES: list[str] = Field(default_factory=list)

    # Supabase Secrets
    SUPABASE_URL: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""

    # AI API Keys & Configuration (Gemini)
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-2.5-flash"
    GEMINI_FAST_MODEL: str = "gemini-2.5-flash-lite"
    GEMINI_EMBEDDING_MODEL: str = "text-embedding-004"
    EMBEDDING_DIMENSION: int = 768

    # Authentication & Security
    # In ENVIRONMENT=development, INTERNAL_POLL_SECRET may remain unset (internal poll routes fail closed with 403)
    # or be set explicitly in a local .env. Non-development environments require a non-placeholder secret.
    INTERNAL_POLL_SECRET: str = ""
    ADMIN_API_KEY: str = "development_admin_api_key"
    JWT_SECRET: str = "development_jwt_secret_key_32_characters_minimum"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24 hours
    REVALIDATION_SECRET: str = "development_revalidation_secret"
    FRONTEND_URL: str = "http://localhost:3000"

    # CORS
    CORS_ORIGINS: list[str] | str = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://*.vercel.app"
    ]

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def validate_environment_name(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError(
                "ENVIRONMENT cannot be empty; configure 'development', 'test', 'staging', 'preview', or 'production'."
            )
        return v.strip().lower()

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str) and not v.startswith("["):
            return [i.strip() for i in v.split(",") if i.strip()]
        return v

    @field_validator("GITHUB_REPOSITORIES", mode="before")
    @classmethod
    def assemble_github_repositories(cls, v: Any) -> list[str]:
        if v is None or v == "":
            return []
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError("GITHUB_REPOSITORIES JSON string must be a valid list.") from exc
                if not isinstance(parsed, list):
                    raise ValueError("GITHUB_REPOSITORIES JSON value must be a list.")
                raw_items = parsed
            else:
                raw_items = stripped.split(",")
        elif isinstance(v, (list, tuple, set)):
            raw_items = list(v)
        else:
            raise ValueError("GITHUB_REPOSITORIES must be a list or comma-separated string of 'owner/repo' entries.")

        repos: list[str] = []
        seen = set()
        for item in raw_items:
            if not isinstance(item, str):
                raise ValueError("Each GITHUB_REPOSITORIES entry must be a string in 'owner/repo' format.")
            repo = item.strip()
            if not repo:
                continue
            if not _GITHUB_REPO_PATTERN.match(repo):
                raise ValueError(f"Invalid GitHub repository format '{repo}'; expected 'owner/repo'.")
            if repo not in seen:
                seen.add(repo)
                repos.append(repo)
        return repos

    @model_validator(mode="after")
    def validate_internal_poll_secret(self) -> "Settings":
        env = (self.ENVIRONMENT or "").strip().lower()
        secret = (self.INTERNAL_POLL_SECRET or "").strip()

        if env == "development":
            return self

        if is_placeholder_internal_secret(secret) or (env != "test" and secret.lower() == "test_poll_secret"):
            raise ValueError(
                "INTERNAL_POLL_SECRET must be set to a secure non-placeholder value in non-development environments."
            )
        return self

    @field_validator("GITHUB_APP_PRIVATE_KEY", mode="before")
    @classmethod
    def assemble_private_key(cls, v: Any) -> str:
        if not v or not isinstance(v, str):
            return ""
        val = v.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1].strip()
        val = val.replace("\\n", "\n")
        return val

    @field_validator("GITHUB_APP_ID", "GITHUB_INSTALLATION_ID", mode="before")
    @classmethod
    def assemble_github_id(cls, v: Any) -> str:
        if v is None:
            return ""
        return str(v).strip()


settings = Settings()
