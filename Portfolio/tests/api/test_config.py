"""
Test Suite for Backend Configuration Management.
"""

import secrets

import pytest
from pydantic import ValidationError
from pydantic_settings import NoDecode

from apps.api.app.core.config import Settings, validate_production_configuration


def test_configuration_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests that default settings initialize without error and match project spec."""
    for env_key in (
        "ENVIRONMENT",
        "PROJECT_NAME",
        "EMBEDDING_DIMENSION",
        "GEMINI_MODEL",
        "GEMINI_FAST_MODEL",
        "INTERNAL_POLL_SECRET",
        "GITHUB_REPOSITORIES",
        "CORS_ORIGINS",
        "CORS_ALLOW_ORIGIN_REGEX",
        "ALLOWED_HOSTS",
        "GITHUB_WEBHOOK_MAX_BYTES",
    ):
        monkeypatch.delenv(env_key, raising=False)
    cfg = Settings(_env_file=None)
    assert cfg.PROJECT_NAME == "NOVA"
    assert cfg.EMBEDDING_DIMENSION == 768
    assert cfg.GEMINI_MODEL == "gemini-2.5-flash"
    assert cfg.GEMINI_FAST_MODEL == "gemini-2.5-flash-lite"
    assert cfg.INTERNAL_POLL_SECRET == ""
    assert cfg.GITHUB_REPOSITORIES == []
    assert cfg.CORS_ORIGINS == ["http://localhost:3000", "http://127.0.0.1:3000"]
    assert cfg.CORS_ALLOW_ORIGIN_REGEX == ""
    assert cfg.ALLOWED_HOSTS == ["localhost", "127.0.0.1", "testserver"]
    assert cfg.GITHUB_WEBHOOK_MAX_BYTES == 1_048_576


def test_cors_origins_parsing() -> None:
    """Tests CORS origin string-to-list parsing and trailing-slash normalization."""
    cfg = Settings(_env_file=None, CORS_ORIGINS="http://localhost:3000/, https://portfolio.vercel.app/")
    assert cfg.CORS_ORIGINS == ["http://localhost:3000", "https://portfolio.vercel.app"]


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


def test_production_validation_rejects_missing_or_placeholder_secrets_without_leaking_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 3: Production startup rejects default secrets/missing DB URL without exposing secret values."""
    for env_key in (
        "DATABASE_URL",
        "ADMIN_API_KEY",
        "JWT_SECRET",
        "REVALIDATION_SECRET",
        "GITHUB_WEBHOOK_SECRET",
        "CORS_ORIGINS",
        "ALLOWED_HOSTS",
    ):
        monkeypatch.delenv(env_key, raising=False)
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
    assert "GITHUB_WEBHOOK_SECRET" in msg
    assert poll_secret not in msg
    assert "development_admin_api_key" not in msg


@pytest.mark.parametrize("env_name", ["production", "staging", "preview"])
@pytest.mark.parametrize(
    "bad_webhook_secret",
    [
        "",
        "   ",
        "NOT_CONFIGURED",
        "your_github_webhook_hmac_secret",
        "placeholder",
    ],
)
def test_production_validation_rejects_missing_or_placeholder_webhook_secret(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
    bad_webhook_secret: str,
) -> None:
    """Task 6: Production-like environments fail startup validation if GITHUB_WEBHOOK_SECRET is missing or placeholder."""
    from app import main as main_mod

    cfg = Settings(
        _env_file=None,
        ENVIRONMENT=env_name,
        DATABASE_URL="postgresql://user:pass@localhost:5432/nova",
        INTERNAL_POLL_SECRET=secrets.token_hex(16),
        ADMIN_API_KEY=secrets.token_hex(16),
        JWT_SECRET=secrets.token_hex(24),
        REVALIDATION_SECRET=secrets.token_hex(16),
        GITHUB_WEBHOOK_SECRET=bad_webhook_secret,
        CORS_ORIGINS=["https://portfolio.os"],
        ALLOWED_HOSTS=["api.portfolio.os"],
    )
    with pytest.raises(RuntimeError, match="GITHUB_WEBHOOK_SECRET") as exc_info:
        validate_production_configuration(cfg, require_explicit_environment=True)
    if bad_webhook_secret.strip():
        assert bad_webhook_secret not in str(exc_info.value)

    monkeypatch.setattr(main_mod.settings, "ENVIRONMENT", env_name)
    monkeypatch.setattr(main_mod.settings, "DATABASE_URL", "postgresql://user:pass@db.internal:5432/nova")
    monkeypatch.setattr(main_mod.settings, "INTERNAL_POLL_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "ADMIN_API_KEY", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "JWT_SECRET", secrets.token_hex(24))
    monkeypatch.setattr(main_mod.settings, "REVALIDATION_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "GITHUB_WEBHOOK_SECRET", bad_webhook_secret)
    monkeypatch.setattr(main_mod.settings, "CORS_ORIGINS", ["https://portfolio.os"])
    monkeypatch.setattr(main_mod.settings, "ALLOWED_HOSTS", ["api.portfolio.os"])
    with pytest.raises(RuntimeError, match="GITHUB_WEBHOOK_SECRET"):
        main_mod.create_application()


def test_github_webhook_max_bytes_bounds_validation() -> None:
    """Task 5: GITHUB_WEBHOOK_MAX_BYTES rejects sub-kilobyte or oversized limits and accepts custom bounds."""
    custom_cfg = Settings(_env_file=None, GITHUB_WEBHOOK_MAX_BYTES=65536)
    assert custom_cfg.GITHUB_WEBHOOK_MAX_BYTES == 65536

    with pytest.raises(ValidationError):
        Settings(_env_file=None, GITHUB_WEBHOOK_MAX_BYTES=512)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, GITHUB_WEBHOOK_MAX_BYTES=50_000_000)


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
        GITHUB_WEBHOOK_SECRET=secrets.token_hex(16),
        CORS_ORIGINS=["https://portfolio.os"],
        ALLOWED_HOSTS=["api.portfolio.os"],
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
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", secrets.token_hex(16))
    monkeypatch.setenv("CORS_ORIGINS", "https://portfolio.os")
    monkeypatch.setenv("ALLOWED_HOSTS", "api.portfolio.os")
    monkeypatch.setattr(db_mod, "_engine", None)
    monkeypatch.setattr(db_mod, "_last_url", None)
    monkeypatch.setattr(db_models, "HAS_PGVECTOR", False)
    with pytest.raises(RuntimeError, match="pgvector Python package is required"):
        db_mod.get_engine()


@pytest.mark.parametrize(
    "bad_origins",
    [
        "*",
        "https://*.vercel.app",
        "https://portfolio.os/projects",
        "ftp://portfolio.os",
    ],
)
def test_cors_rejects_wildcards_and_malformed_origins(bad_origins: str) -> None:
    """CORS_ORIGINS rejects ineffective wildcards, paths, and non-HTTP schemes."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, CORS_ORIGINS=bad_origins)


def test_production_cors_requires_explicit_https_non_localhost_origins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production rejects implicit defaults, empty lists, localhost origins, and plain http origins."""
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    base_kwargs = {
        "_env_file": None,
        "ENVIRONMENT": "production",
        "DATABASE_URL": "postgresql://user:pass@db.internal:5432/nova",
        "INTERNAL_POLL_SECRET": secrets.token_hex(16),
        "ADMIN_API_KEY": secrets.token_hex(16),
        "JWT_SECRET": secrets.token_hex(24),
        "REVALIDATION_SECRET": secrets.token_hex(16),
        "GITHUB_WEBHOOK_SECRET": secrets.token_hex(16),
        "ALLOWED_HOSTS": ["api.portfolio.os"],
    }

    implicit_cfg = Settings(**base_kwargs)
    with pytest.raises(RuntimeError, match="CORS_ORIGINS must be explicitly configured"):
        validate_production_configuration(implicit_cfg)

    empty_cfg = Settings(**base_kwargs, CORS_ORIGINS=[])
    with pytest.raises(RuntimeError, match="CORS_ORIGINS must be explicitly configured"):
        validate_production_configuration(empty_cfg)

    localhost_cfg = Settings(**base_kwargs, CORS_ORIGINS="http://localhost:3000")
    with pytest.raises(RuntimeError, match="localhost origin"):
        validate_production_configuration(localhost_cfg)

    http_cfg = Settings(**base_kwargs, CORS_ORIGINS="http://portfolio.os")
    with pytest.raises(RuntimeError, match="must use https://"):
        validate_production_configuration(http_cfg)


@pytest.mark.parametrize(
    "bad_regex",
    [
        # Broad wildcards / unescaped dots
        r"^https://.*\.vercel\.app$",
        r"^https://nova-.*\.vercel\.app$",
        r"^https://nova-portfolio.vercel.app$",
        r"^https://nova-portfolio-.*$",
        # Bare multi-tenant PaaS wildcard without project prefix
        r"^https://[a-z0-9-]+\.vercel\.app$",
        # Missing start anchor
        r"https://nova-portfolio-[a-z0-9-]+\.vercel\.app$",
        r"nova-portfolio\.vercel\.app$",
        # Missing end anchor or escaped literal $
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app",
        r"^https://nova-portfolio\.vercel\.app\$",
        # Ungrouped top-level alternation
        r"^https://nova-portfolio\.vercel\.app|https://evil\.com$",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app|https://untrusted\.org$",
        # Attacker-controlled suffix / cross-label / negated classes
        r"^https://nova-portfolio\.vercel\.app(?:\.[a-z]+)?$",
        r"^https://nova-[a-z0-9.-]+\.vercel\.app$",
        r"^https://[^/]+\.vercel\.app$",
        # Untrusted grouped PaaS prefix without literal prefix
        r"^https://(?:nova-portfolio|evil-attacker)\.vercel\.app$",
        # Optionalized PaaS literal prefix
        r"^https://(?:nova-portfolio-)?[a-z0-9-]+\.vercel\.app$",
        r"^https://nov?[a-z0-9-]+\.vercel\.app$",
        # Unsafe grouped alternative attempting to broaden domain / host
        r"^https://(?:preview\.portfolio\.os|evil\.example\.com)$",
        r"^https://nova-portfolio\.(?:vercel\.app|evil\.com)$",
        r"^https://nova-portfolio(?:-[a-z0-9-]+|.*)\.vercel\.app$",
        # Escaped URL query delimiter / unsupported lookaround / stacked quantifier
        r"^https://nova-portfolio\.vercel\.app\?token=1$",
        r"^https://(?=nova)nova\.portfolio\.os$",
        r"^https://nova-portfolio(?:-[a-z0-9-]+)??\.vercel\.app$",
        # C2-E.5-A Task A: Port bypass on shared PaaS, {0,1} prefix optionalizing, malformed ports
        r"^https://[a-z0-9-]+\.vercel\.app:8443$",
        r"^https://nov{0,1}a-portfolio-[a-z0-9-]+\.vercel\.app$",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app:0$",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app:08443$",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app:65536$",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app:abc$",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app:$",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app\:8443$",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app:443:8443$",
        r"^https://(?:nova:8443)\.portfolio\.os$",
        r"^https://nova:8443\.portfolio\.os$",
        # Non-HTTPS scheme
        r"^http://localhost:3000$",
    ],
)
def test_cors_allow_origin_regex_rejects_broad_or_insecure_patterns(bad_regex: str) -> None:
    """P0-B / Task A: CORS_ALLOW_ORIGIN_REGEX rejects unanchored, ungrouped alternation, port-bypass, {0,1} prefix, and wildcard patterns."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, CORS_ALLOW_ORIGIN_REGEX=bad_regex)


@pytest.mark.parametrize(
    "valid_regex",
    [
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app$",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app:8443$",
        r"^https://nova-portfolio(?:-[a-z0-9-]+)*\.vercel\.app$",
        r"^https://(?:preview|staging)\.portfolio\.os$",
        r"^https://nova-portfolio(?:-(?:pr|feat)-[a-z0-9-]+)*\.vercel\.app$",
        r"^https://(?:app\.preview|docs\.staging)\.portfolio\.os$",
    ],
)
def test_cors_allow_origin_regex_accepts_narrowly_scoped_patterns(valid_regex: str) -> None:
    """P0-B: Narrowly scoped deployment preview regexes (including nested (?:...) groups) remain supported."""
    cfg = Settings(_env_file=None, CORS_ALLOW_ORIGIN_REGEX=valid_regex)
    assert cfg.CORS_ALLOW_ORIGIN_REGEX == valid_regex


def test_production_cors_middleware_enforces_explicit_origins_and_scoped_regex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CORSMiddleware allows explicit origins + scoped Vercel previews with credentials and rejects untrusted origins."""
    from app import main as main_mod
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main_mod.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(main_mod.settings, "DATABASE_URL", "postgresql://user:pass@db.internal:5432/nova")
    monkeypatch.setattr(main_mod.settings, "INTERNAL_POLL_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "ADMIN_API_KEY", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "JWT_SECRET", secrets.token_hex(24))
    monkeypatch.setattr(main_mod.settings, "REVALIDATION_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "GITHUB_WEBHOOK_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "CORS_ORIGINS", ["https://portfolio.os"])
    monkeypatch.setattr(main_mod.settings, "ALLOWED_HOSTS", ["api.portfolio.os"])
    monkeypatch.setattr(
        main_mod.settings,
        "CORS_ALLOW_ORIGIN_REGEX",
        r"^https://nova-portfolio-[a-z0-9-]+\.vercel\.app$",
    )

    prod_app = main_mod.create_application()
    prod_client = TestClient(prod_app, base_url="https://api.portfolio.os")

    allowed_preflight = prod_client.options(
        "/api/v1/projects",
        headers={
            "Origin": "https://portfolio.os",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert allowed_preflight.status_code == 200
    assert allowed_preflight.headers.get("access-control-allow-origin") == "https://portfolio.os"
    assert allowed_preflight.headers.get("access-control-allow-credentials") == "true"

    preview_preflight = prod_client.options(
        "/api/v1/projects",
        headers={
            "Origin": "https://nova-portfolio-pr-42.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert preview_preflight.status_code == 200
    assert (
        preview_preflight.headers.get("access-control-allow-origin")
        == "https://nova-portfolio-pr-42.vercel.app"
    )
    assert preview_preflight.headers.get("access-control-allow-credentials") == "true"

    for untrusted_origin in (
        "https://evil-attacker.vercel.app",
        "https://nova-portfolio-pr-42.vercel.app.evil.com",
        "http://nova-portfolio-pr-42.vercel.app",
        "http://localhost:3000",
        "https://evil.example.com",
        "https://untrusted-alternate.org",
    ):
        rejected = prod_client.options(
            "/api/v1/projects",
            headers={
                "Origin": untrusted_origin,
                "Access-Control-Request-Method": "GET",
            },
        )
        assert rejected.headers.get("access-control-allow-origin") is None

    simple_allowed = prod_client.get(
        "/api/v1/health",
        headers={"Origin": "https://nova-portfolio-pr-42.vercel.app"},
    )
    assert simple_allowed.status_code == 200
    assert (
        simple_allowed.headers.get("access-control-allow-origin")
        == "https://nova-portfolio-pr-42.vercel.app"
    )
    assert simple_allowed.headers.get("access-control-allow-credentials") == "true"

    simple_rejected = prod_client.get(
        "/api/v1/health",
        headers={"Origin": "https://nova-portfolio-pr-42.vercel.app.evil.com"},
    )
    assert simple_rejected.status_code == 200
    assert simple_rejected.headers.get("access-control-allow-origin") is None

    # Verify Starlette CORSMiddleware with non-capturing group (?:...) pattern
    monkeypatch.setattr(
        main_mod.settings,
        "CORS_ALLOW_ORIGIN_REGEX",
        r"^https://nova-portfolio(?:-[a-z0-9-]+)*\.vercel\.app$",
    )
    grouped_client = TestClient(main_mod.create_application(), base_url="https://api.portfolio.os")
    grouped_ok = grouped_client.options(
        "/api/v1/projects",
        headers={
            "Origin": "https://nova-portfolio.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert grouped_ok.status_code == 200
    assert grouped_ok.headers.get("access-control-allow-origin") == "https://nova-portfolio.vercel.app"
    assert grouped_ok.headers.get("access-control-allow-credentials") == "true"

    grouped_sub_ok = grouped_client.options(
        "/api/v1/projects",
        headers={
            "Origin": "https://nova-portfolio-feat-ai.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert grouped_sub_ok.status_code == 200
    assert (
        grouped_sub_ok.headers.get("access-control-allow-origin")
        == "https://nova-portfolio-feat-ai.vercel.app"
    )

    grouped_bad = grouped_client.options(
        "/api/v1/projects",
        headers={
            "Origin": "https://nova-portfolio.vercel.app.attacker.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert grouped_bad.headers.get("access-control-allow-origin") is None


def test_cors_origins_dotenv_comma_separated_and_other_complex_fields(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NoDecode lets comma-separated CORS_ORIGINS load from .env while other complex fields still use Pydantic Settings decoding."""
    for env_key in ("ENVIRONMENT", "INTERNAL_POLL_SECRET", "CORS_ORIGINS", "GITHUB_REPOSITORIES"):
        monkeypatch.delenv(env_key, raising=False)

    dotenv_file = tmp_path / ".env.comma"
    dotenv_file.write_text(
        "\n".join(
            [
                "ENVIRONMENT=development",
                "CORS_ORIGINS=http://localhost:3000, https://portfolio.vercel.app/",
                'GITHUB_REPOSITORIES=["octocat/hello-world", "octocat/spoon-knife"]',
            ]
        ),
        encoding="utf-8",
    )

    cfg = Settings(_env_file=dotenv_file)
    assert cfg.CORS_ORIGINS == ["http://localhost:3000", "https://portfolio.vercel.app"]
    assert cfg.GITHUB_REPOSITORIES == ["octocat/hello-world", "octocat/spoon-knife"]
    assert NoDecode in Settings.model_fields["CORS_ORIGINS"].metadata
    assert NoDecode not in Settings.model_fields["GITHUB_REPOSITORIES"].metadata


def test_cors_origins_dotenv_json_array_and_empty_values(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CORS_ORIGINS accepts JSON-array and empty values from dotenv files."""
    for env_key in ("ENVIRONMENT", "INTERNAL_POLL_SECRET", "CORS_ORIGINS"):
        monkeypatch.delenv(env_key, raising=False)

    json_env = tmp_path / ".env.json"
    json_env.write_text(
        'ENVIRONMENT=development\nCORS_ORIGINS=["http://localhost:3000", "https://portfolio.os/"]\n',
        encoding="utf-8",
    )
    json_cfg = Settings(_env_file=json_env)
    assert json_cfg.CORS_ORIGINS == ["http://localhost:3000", "https://portfolio.os"]

    empty_env = tmp_path / ".env.empty"
    empty_env.write_text("ENVIRONMENT=development\nCORS_ORIGINS=\n", encoding="utf-8")
    empty_cfg = Settings(_env_file=empty_env)
    assert empty_cfg.CORS_ORIGINS == []


@pytest.mark.parametrize(
    "dotenv_cors",
    [
        "CORS_ORIGINS=*",
        "CORS_ORIGINS=http://localhost:3000,https://*.vercel.app",
    ],
)
def test_cors_origins_dotenv_rejects_wildcards(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    dotenv_cors: str,
) -> None:
    """Wildcard origins loaded from dotenv files continue to fail validation."""
    for env_key in ("ENVIRONMENT", "INTERNAL_POLL_SECRET", "CORS_ORIGINS"):
        monkeypatch.delenv(env_key, raising=False)

    bad_env = tmp_path / ".env.wildcard"
    bad_env.write_text(f"ENVIRONMENT=development\n{dotenv_cors}\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="Wildcard strings are not allowed"):
        Settings(_env_file=bad_env)


@pytest.mark.parametrize("doc_path", ["/docs", "/redoc", "/openapi.json"])
@pytest.mark.parametrize(
    ("env_name", "expected_status"),
    [
        ("development", 200),
        ("test", 200),
        ("production", 404),
        ("staging", 404),
        ("preview", 404),
    ],
)
def test_api_docs_availability_by_environment(
    monkeypatch: pytest.MonkeyPatch,
    doc_path: str,
    env_name: str,
    expected_status: int,
) -> None:
    """Task B: OpenAPI/Swagger endpoints remain enabled in development/test and return 404 in production-like envs."""
    from app import main as main_mod
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main_mod.settings, "ENVIRONMENT", env_name)
    monkeypatch.setattr(main_mod.settings, "DATABASE_URL", "postgresql://user:pass@db.internal:5432/nova")
    monkeypatch.setattr(main_mod.settings, "INTERNAL_POLL_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "ADMIN_API_KEY", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "JWT_SECRET", secrets.token_hex(24))
    monkeypatch.setattr(main_mod.settings, "REVALIDATION_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "GITHUB_WEBHOOK_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "CORS_ORIGINS", ["https://portfolio.os"])
    monkeypatch.setattr(main_mod.settings, "ALLOWED_HOSTS", ["api.portfolio.os"])

    env_app = main_mod.create_application()
    base_url = "https://api.portfolio.os" if expected_status == 404 else "http://testserver"
    env_client = TestClient(env_app, base_url=base_url)

    doc_res = env_client.get(doc_path)
    assert doc_res.status_code == expected_status

    health_res = env_client.get("/health")
    assert health_res.status_code == 200
    health_body = health_res.json()
    assert health_body["status"] == "ok"
    assert health_body["service"] == "nova-api"
    assert "version" in health_body
    assert "environment" in health_body


def test_allowed_hosts_parsing_and_malformed_rejection() -> None:
    """Task C: ALLOWED_HOSTS parses comma-separated/JSON lists and rejects wildcards or malformed hosts."""
    csv_cfg = Settings(_env_file=None, ALLOWED_HOSTS="API.Portfolio.os, nova-api.onrender.com")
    assert csv_cfg.ALLOWED_HOSTS == ["api.portfolio.os", "nova-api.onrender.com"]

    json_cfg = Settings(_env_file=None, ALLOWED_HOSTS='["api.portfolio.os"]')
    assert json_cfg.ALLOWED_HOSTS == ["api.portfolio.os"]

    for bad_host in (
        "*",
        "*.portfolio.os",
        "https://api.portfolio.os",
        "api.portfolio.os/health",
        "api.portfolio.os:8000",
        "user@api.portfolio.os",
        "bad host",
        ".api.portfolio.os",
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ALLOWED_HOSTS=bad_host)


@pytest.mark.parametrize("env_name", ["production", "staging", "preview"])
def test_production_allowed_hosts_requires_explicit_non_local_hosts(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
) -> None:
    """Task C: Production-like environments reject missing, empty, or local/test ALLOWED_HOSTS."""
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    base_kwargs = {
        "_env_file": None,
        "ENVIRONMENT": env_name,
        "DATABASE_URL": "postgresql://user:pass@db.internal:5432/nova",
        "INTERNAL_POLL_SECRET": secrets.token_hex(16),
        "ADMIN_API_KEY": secrets.token_hex(16),
        "JWT_SECRET": secrets.token_hex(24),
        "REVALIDATION_SECRET": secrets.token_hex(16),
        "GITHUB_WEBHOOK_SECRET": secrets.token_hex(16),
        "CORS_ORIGINS": ["https://portfolio.os"],
    }

    with pytest.raises(RuntimeError, match="ALLOWED_HOSTS must be explicitly configured"):
        validate_production_configuration(Settings(**base_kwargs))

    with pytest.raises(RuntimeError, match="ALLOWED_HOSTS must be explicitly configured"):
        validate_production_configuration(Settings(**base_kwargs, ALLOWED_HOSTS=[]))

    for local_host in ("localhost", "127.0.0.1", "testserver", "api.localhost"):
        with pytest.raises(RuntimeError, match="local/test host"):
            validate_production_configuration(Settings(**base_kwargs, ALLOWED_HOSTS=[local_host]))


def test_trusted_host_middleware_enforces_hosts_and_cors_independence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task C: TrustedHostMiddleware rejects untrusted Host headers in production while preserving local dev and independent CORS."""
    from app import main as main_mod
    from fastapi.testclient import TestClient

    # Local development accepts localhost/127.0.0.1/testserver without TrustedHost blocking
    monkeypatch.setattr(main_mod.settings, "ENVIRONMENT", "development")
    dev_app = main_mod.create_application()
    dev_client = TestClient(dev_app)
    for dev_host in ("localhost", "localhost:8000", "127.0.0.1:8000", "testserver"):
        res = dev_client.get("/health", headers={"Host": dev_host})
        assert res.status_code == 200
        dev_health = res.json()
        assert dev_health["status"] == "ok"
        assert dev_health["service"] == "nova-api"
        assert "version" in dev_health
        assert "environment" in dev_health

    # Production enforces explicit ALLOWED_HOSTS independently of CORSMiddleware
    monkeypatch.setattr(main_mod.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(main_mod.settings, "DATABASE_URL", "postgresql://user:pass@db.internal:5432/nova")
    monkeypatch.setattr(main_mod.settings, "INTERNAL_POLL_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "ADMIN_API_KEY", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "JWT_SECRET", secrets.token_hex(24))
    monkeypatch.setattr(main_mod.settings, "REVALIDATION_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "GITHUB_WEBHOOK_SECRET", secrets.token_hex(16))
    monkeypatch.setattr(main_mod.settings, "CORS_ORIGINS", ["https://portfolio.os"])
    monkeypatch.setattr(main_mod.settings, "CORS_ALLOW_ORIGIN_REGEX", "")
    monkeypatch.setattr(main_mod.settings, "ALLOWED_HOSTS", ["api.portfolio.os"])

    prod_app = main_mod.create_application()
    prod_client = TestClient(prod_app, base_url="https://api.portfolio.os")

    for allowed_host in ("api.portfolio.os", "api.portfolio.os:443"):
        ok_health = prod_client.get("/api/v1/health", headers={"Host": allowed_host})
        assert ok_health.status_code == 200
        prod_health = ok_health.json()
        assert prod_health["status"] == "ok"
        assert prod_health["service"] == "nova-api"
        assert "version" in prod_health
        assert "environment" in prod_health

    for bad_host in ("evil.example.com", "testserver", "api.portfolio.os.evil.com"):
        rejected_host = prod_client.get("/health", headers={"Host": bad_host})
        assert rejected_host.status_code == 400

    # Allowed Host + allowed Origin -> CORS allows
    cors_ok = prod_client.options(
        "/api/v1/projects",
        headers={
            "Host": "api.portfolio.os",
            "Origin": "https://portfolio.os",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert cors_ok.status_code == 200
    assert cors_ok.headers.get("access-control-allow-origin") == "https://portfolio.os"

    # Allowed Host + untrusted Origin -> CORS withholds Access-Control-Allow-Origin
    cors_denied = prod_client.get(
        "/api/v1/health",
        headers={"Host": "api.portfolio.os", "Origin": "https://evil.example.com"},
    )
    assert cors_denied.status_code == 200
    assert cors_denied.headers.get("access-control-allow-origin") is None

    # Disallowed Host + allowed Origin -> TrustedHostMiddleware still blocks with 400
    host_blocked_with_valid_origin = prod_client.options(
        "/api/v1/projects",
        headers={
            "Host": "evil.example.com",
            "Origin": "https://portfolio.os",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert host_blocked_with_valid_origin.status_code == 400
