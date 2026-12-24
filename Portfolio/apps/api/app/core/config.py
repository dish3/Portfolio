"""
NOVA Backend Configuration Management.
Built with Pydantic Settings v2.
"""

import json
import os
import re
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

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
_DEV_DEFAULT_CORS_ORIGINS: tuple[str, ...] = (
    "http://localhost:3000",
    "http://127.0.0.1:3000",
)
_DEV_DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = (
    "localhost",
    "127.0.0.1",
    "testserver",
)
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_LOCALHOST_CORS_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})
_UNTRUSTED_CORS_REGEX_CANARIES: tuple[str, ...] = (
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "https://evil.example.com",
    "https://evil-attacker.vercel.app",
    "https://vercel.app",
    "https://nova.vercel.app.evil.com",
)
_SHARED_PAAS_CORS_DOMAINS: tuple[str, ...] = (
    "vercel.app",
    "onrender.com",
    "herokuapp.com",
    "netlify.app",
    "pages.dev",
    "github.io",
    "fly.dev",
    "web.app",
    "firebaseapp.com",
)
_CORS_REGEX_FORBIDDEN_ESCAPES = frozenset({"S", "D", "W", "s", "w", "b", "B", "A", "Z", "?", "/", "@", "#", ":"})
_CORS_REGEX_FORBIDDEN_CHARCLASS_CHARS = frozenset({".", "/", "@", ":", "?", "#"})
_CORS_REGEX_FORBIDDEN_BODY_CHARS = frozenset({"^", "$", "/", "@", "#"})


def _has_unescaped_end_anchor(pattern: str) -> bool:
    if not pattern.endswith("$"):
        return False
    trailing_backslashes = 0
    for ch in reversed(pattern[:-1]):
        if ch == "\\":
            trailing_backslashes += 1
        else:
            break
    return trailing_backslashes % 2 == 0


def _validate_cors_regex_structure(pattern: str) -> re.Pattern[str]:
    if not pattern.startswith("^https://"):
        raise ValueError(
            "CORS_ALLOW_ORIGIN_REGEX must be anchored at start with '^https://'."
        )
    if not _has_unescaped_end_anchor(pattern):
        raise ValueError(
            "CORS_ALLOW_ORIGIN_REGEX must end with an unescaped '$' anchor."
        )

    body = pattern[len("^https://") : -1]
    if not body:
        raise ValueError("CORS_ALLOW_ORIGIN_REGEX cannot have an empty host pattern.")

    paren_depth = 0
    in_char_class = False
    char_class_start = False
    escaped = False
    last_kind = "start"
    port_colon_idx: int | None = None
    idx = 0

    while idx < len(body):
        ch = body[idx]
        if escaped:
            if not in_char_class and ch in _CORS_REGEX_FORBIDDEN_ESCAPES:
                raise ValueError(
                    f"Disallowed or overly broad regex escape '\\{ch}' in CORS_ALLOW_ORIGIN_REGEX."
                )
            if in_char_class and (ch in _CORS_REGEX_FORBIDDEN_ESCAPES or ch == "."):
                raise ValueError(
                    "Broad escapes and dots inside character classes are not allowed in CORS_ALLOW_ORIGIN_REGEX."
                )
            escaped = False
            char_class_start = False
            if not in_char_class:
                last_kind = "atom"
            idx += 1
            continue

        if ch == "\\":
            escaped = True
            char_class_start = False
            idx += 1
            continue

        if in_char_class:
            if char_class_start and ch == "^":
                raise ValueError(
                    "Negated character classes '[^...]' are not allowed in CORS_ALLOW_ORIGIN_REGEX."
                )
            if ch == "]" and not char_class_start:
                in_char_class = False
                last_kind = "atom"
            else:
                if ch in _CORS_REGEX_FORBIDDEN_CHARCLASS_CHARS:
                    raise ValueError(
                        f"Character '{ch}' inside '[...]' is not allowed in CORS_ALLOW_ORIGIN_REGEX."
                    )
                char_class_start = False
            idx += 1
            continue

        if ch == "[":
            in_char_class = True
            char_class_start = True
            idx += 1
        elif ch == "(":
            paren_depth += 1
            if idx + 1 < len(body) and body[idx + 1] == "?":
                if body[idx + 1 : idx + 3] != "?:":
                    raise ValueError(
                        "Unsupported group extension '(?...' in CORS_ALLOW_ORIGIN_REGEX; "
                        "only '(...)' and non-capturing '(?:...)' groups are allowed."
                    )
                last_kind = "open"
                idx += 3
                continue
            last_kind = "open"
            idx += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                raise ValueError("CORS_ALLOW_ORIGIN_REGEX has unbalanced parentheses.")
            last_kind = "atom"
            idx += 1
        elif ch == "|":
            if paren_depth == 0:
                raise ValueError(
                    "Ungrouped top-level alternation '|' is not allowed in CORS_ALLOW_ORIGIN_REGEX."
                )
            last_kind = "bar"
            idx += 1
        elif ch == "?":
            if last_kind in {"start", "open", "bar", "quantifier"}:
                raise ValueError(
                    "Disallowed '?' quantifier or query syntax in CORS_ALLOW_ORIGIN_REGEX."
                )
            last_kind = "quantifier"
            idx += 1
        elif ch == ":":
            if paren_depth != 0 or r"\." not in body[:idx]:
                raise ValueError("Unexpected ':' inside CORS_ALLOW_ORIGIN_REGEX host pattern.")
            raw_port = body[idx + 1 :]
            if not raw_port or not raw_port.isdigit() or raw_port.startswith("0"):
                raise ValueError(f"Invalid port ':{raw_port}' in CORS_ALLOW_ORIGIN_REGEX.")
            port_num = int(raw_port)
            if port_num < 1 or port_num > 65535:
                raise ValueError(f"Port number out of range in CORS_ALLOW_ORIGIN_REGEX: {port_num}.")
            port_colon_idx = idx
            last_kind = "atom"
            idx += 1
        elif ch in {"*", "+", "}"}:
            last_kind = "quantifier"
            idx += 1
        elif ch == ".":
            raise ValueError(
                "Unescaped wildcard '.' is not allowed in CORS_ALLOW_ORIGIN_REGEX; "
                "use escaped '\\.' for domain separators and explicit DNS character classes."
            )
        elif ch in _CORS_REGEX_FORBIDDEN_BODY_CHARS:
            raise ValueError(
                f"Disallowed character '{ch}' inside CORS_ALLOW_ORIGIN_REGEX host pattern."
            )
        else:
            last_kind = "atom"
            idx += 1

    if escaped or in_char_class or paren_depth != 0:
        raise ValueError("CORS_ALLOW_ORIGIN_REGEX has malformed syntax or unbalanced groups.")

    if r"\." not in body:
        raise ValueError(
            "CORS_ALLOW_ORIGIN_REGEX must end with an explicit escaped domain and TLD (e.g. '\\.vercel\\.app$')."
        )

    if port_colon_idx is not None:
        port_suffix = body[port_colon_idx:]
        normalized_host_body = body[:port_colon_idx]
    else:
        port_suffix = ""
        normalized_host_body = body

    tld = normalized_host_body.rsplit(r"\.", 1)[-1]
    if not re.fullmatch(r"[a-z]{2,24}", tld):
        raise ValueError(
            "CORS_ALLOW_ORIGIN_REGEX must end with a fixed literal lowercase TLD (and optional valid numeric port)."
        )

    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"CORS_ALLOW_ORIGIN_REGEX is not a valid regex: {exc}") from exc

    for paas_domain in _SHARED_PAAS_CORS_DOMAINS:
        escaped_suffix = r"\." + paas_domain.replace(".", r"\.")
        if normalized_host_body.endswith(escaped_suffix):
            prefix_expr = normalized_host_body[: -len(escaped_suffix)]
            if not re.match(r"^(?:[A-Za-z0-9-](?![?*{])){3,}", prefix_expr) or not re.match(
                r"^[A-Za-z0-9]", prefix_expr
            ):
                raise ValueError(
                    f"CORS_ALLOW_ORIGIN_REGEX for shared domain '{paas_domain}' requires a fixed literal project prefix."
                )
            tenant_probes = [
                f"https://unrelated-tenant-12345.{paas_domain}",
                f"https://evil.{paas_domain}",
            ]
            if port_suffix:
                tenant_probes.extend([
                    f"https://unrelated-tenant-12345.{paas_domain}{port_suffix}",
                    f"https://evil.{paas_domain}{port_suffix}",
                ])
            for tenant_probe in tenant_probes:
                if compiled.match(tenant_probe) or compiled.fullmatch(tenant_probe):
                    raise ValueError(
                        "CORS_ALLOW_ORIGIN_REGEX matches arbitrary third-party subdomains on a shared hosting domain."
                    )

    adversarial_probes = list(_UNTRUSTED_CORS_REGEX_CANARIES)
    unescaped_hints = re.findall(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", body.replace(r"\.", "."))
    for hint in unescaped_hints:
        adversarial_probes.extend([
            f"https://{hint}.evil.com",
            f"https://attacker-{hint}",
            f"https://{hint}/admin",
            f"http://{hint}",
        ])

    for probe in adversarial_probes:
        if compiled.match(probe) or compiled.fullmatch(probe):
            raise ValueError(
                "CORS_ALLOW_ORIGIN_REGEX is overly permissive; restrict it to project-owned HTTPS preview origins."
            )

    return compiled


def is_localhost_cors_origin(origin: str) -> bool:
    """Returns True if a CORS origin targets localhost or loopback."""
    hostname = (urlparse(origin).hostname or "").strip().lower()
    return hostname in _LOCALHOST_CORS_HOSTS or hostname.endswith(".localhost")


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
        not explicit_env or env in _NON_PRODUCTION_ENVS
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

    for field_name in (
        "INTERNAL_POLL_SECRET",
        "ADMIN_API_KEY",
        "JWT_SECRET",
        "REVALIDATION_SECRET",
        "GITHUB_WEBHOOK_SECRET",
    ):
        if _is_placeholder_or_default_secret(field_name, getattr(cfg, field_name, "")):
            missing_or_default.append(field_name)

    if missing_or_default:
        raise RuntimeError(
            "Invalid configuration for non-development environment "
            f"'{env}': missing or invalid value(s) for {', '.join(missing_or_default)}."
        )

    cors_origins = list(cfg.CORS_ORIGINS) if isinstance(cfg.CORS_ORIGINS, list) else [cfg.CORS_ORIGINS]
    using_default_cors = (
        "CORS_ORIGINS" not in cfg.model_fields_set
        and cors_origins == list(_DEV_DEFAULT_CORS_ORIGINS)
    )
    if using_default_cors or not cors_origins:
        raise RuntimeError(
            f"Invalid configuration for non-development environment '{env}': "
            "CORS_ORIGINS must be explicitly configured without localhost defaults."
        )

    for origin in cors_origins:
        if "*" in origin:
            raise RuntimeError(
                f"Invalid CORS_ORIGINS for '{env}': wildcard origin '{origin}' is not permitted."
            )
        if is_localhost_cors_origin(origin):
            raise RuntimeError(
                f"Invalid CORS_ORIGINS for '{env}': localhost origin '{origin}' is not permitted."
            )
        if env == "production" and urlparse(origin).scheme.lower() != "https":
            raise RuntimeError(
                f"Invalid CORS_ORIGINS for '{env}': production origins must use https:// (got '{origin}')."
            )

    regex_pattern = (getattr(cfg, "CORS_ALLOW_ORIGIN_REGEX", "") or "").strip()
    if regex_pattern:
        try:
            _validate_cors_regex_structure(regex_pattern)
        except ValueError as exc:
            raise RuntimeError(f"Invalid CORS_ALLOW_ORIGIN_REGEX for '{env}': {exc}") from exc

    allowed_hosts = (
        list(cfg.ALLOWED_HOSTS)
        if isinstance(cfg.ALLOWED_HOSTS, list)
        else [cfg.ALLOWED_HOSTS]
    )
    using_default_hosts = (
        "ALLOWED_HOSTS" not in cfg.model_fields_set
        and allowed_hosts == list(_DEV_DEFAULT_ALLOWED_HOSTS)
    )
    if using_default_hosts or not allowed_hosts:
        raise RuntimeError(
            f"Invalid configuration for non-development environment '{env}': "
            "ALLOWED_HOSTS must be explicitly configured without local defaults."
        )

    for host in allowed_hosts:
        if "*" in host:
            raise RuntimeError(
                f"Invalid ALLOWED_HOSTS for '{env}': wildcard host '{host}' is not permitted."
            )
        host_only = host.rsplit(":", 1)[0] if ":" in host and not host.startswith("[") else host
        if host_only in _LOCALHOST_CORS_HOSTS or host_only.endswith(".localhost") or host_only == "testserver":
            raise RuntimeError(
                f"Invalid ALLOWED_HOSTS for '{env}': local/test host '{host}' is not permitted."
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
    GITHUB_WEBHOOK_MAX_BYTES: int = Field(default=1_048_576, ge=1024, le=26_214_400)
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
    ADMIN_EMAIL: str = ""
    ADMIN_PASSWORD_HASH: str = ""
    JWT_SECRET: str = "development_jwt_secret_key_32_characters_minimum"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24 hours
    REVALIDATION_SECRET: str = "development_revalidation_secret"
    FRONTEND_URL: str = "http://localhost:3000"

    # CORS (development defaults only; non-development deployments must set explicit CORS_ORIGINS)
    CORS_ORIGINS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(_DEV_DEFAULT_CORS_ORIGINS)
    )
    CORS_ALLOW_ORIGIN_REGEX: str = ""
    ALLOWED_HOSTS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(_DEV_DEFAULT_ALLOWED_HOSTS)
    )

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def validate_environment_name(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError(
                "ENVIRONMENT cannot be empty; configure 'development', 'test', 'staging', 'preview', or 'production'."
            )
        return v.strip().lower()

    @field_validator("ALLOWED_HOSTS", mode="before")
    @classmethod
    def assemble_allowed_hosts(cls, v: Any) -> list[str]:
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
                    raise ValueError("ALLOWED_HOSTS JSON string must be a valid list.") from exc
                if not isinstance(parsed, list):
                    raise ValueError("ALLOWED_HOSTS JSON value must be a list.")
                raw_items = parsed
            else:
                raw_items = stripped.split(",")
        elif isinstance(v, (list, tuple, set)):
            raw_items = list(v)
        else:
            # Pydantic v2 wraps ValueError (not TypeError) into ValidationError.
            raise ValueError("ALLOWED_HOSTS must be a list or comma-separated string of hostnames.")  # noqa: TRY004

        hosts: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            if not isinstance(item, str):
                # Pydantic v2 wraps ValueError (not TypeError) into ValidationError.
                raise ValueError("Each ALLOWED_HOSTS entry must be a hostname string.")  # noqa: TRY004
            host = item.strip().lower()
            if not host:
                continue
            if "*" in host:
                raise ValueError(
                    "Wildcard hosts are not allowed in ALLOWED_HOSTS; specify explicit hostnames."
                )
            if any(ch in host for ch in ("/", "?", "#", "@", ":", " ", "\t", "\n")):
                raise ValueError(
                    f"Malformed ALLOWED_HOSTS entry '{host}'; expected bare hostname without scheme, port, or path."
                )
            if not _HOST_LABEL_RE.fullmatch(host):
                raise ValueError(
                    f"Invalid hostname '{host}' in ALLOWED_HOSTS."
                )
            if host not in seen:
                seen.add(host)
                hosts.append(host)
        return hosts

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Any) -> list[str]:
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
                    raise ValueError("CORS_ORIGINS JSON string must be a valid list.") from exc
                if not isinstance(parsed, list):
                    raise ValueError("CORS_ORIGINS JSON value must be a list.")
                raw_items = parsed
            else:
                raw_items = stripped.split(",")
        elif isinstance(v, (list, tuple, set)):
            raw_items = list(v)
        else:
            # Pydantic v2 wraps ValueError (not TypeError) into ValidationError.
            raise ValueError("CORS_ORIGINS must be a list or comma-separated string of origins.")  # noqa: TRY004

        origins: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            if not isinstance(item, str):
                # Pydantic v2 wraps ValueError (not TypeError) into ValidationError.
                raise ValueError("Each CORS_ORIGINS entry must be a string URL origin.")  # noqa: TRY004
            origin = item.strip().rstrip("/")
            if not origin:
                continue
            if "*" in origin:
                raise ValueError(
                    "Wildcard strings are not allowed in CORS_ORIGINS; "
                    "use explicit origins or a narrowly constrained CORS_ALLOW_ORIGIN_REGEX."
                )
            parsed_url = urlparse(origin)
            scheme = parsed_url.scheme.lower()
            if (
                scheme not in {"http", "https"}
                or not parsed_url.netloc
                or not parsed_url.hostname
                or parsed_url.path not in {"", "/"}
                or parsed_url.params
                or parsed_url.query
                or parsed_url.fragment
                or parsed_url.username is not None
                or parsed_url.password is not None
            ):
                raise ValueError(
                    f"Invalid CORS origin '{origin}'; expected scheme://host[:port] without path or query."
                )
            if origin not in seen:
                seen.add(origin)
                origins.append(origin)
        return origins

    @field_validator("CORS_ALLOW_ORIGIN_REGEX", mode="before")
    @classmethod
    def validate_cors_origin_regex(cls, v: Any) -> str:
        if v is None:
            return ""
        if not isinstance(v, str):
            # Pydantic v2 wraps ValueError (not TypeError) into ValidationError.
            raise ValueError("CORS_ALLOW_ORIGIN_REGEX must be a regex string.")  # noqa: TRY004
        pattern = v.strip()
        if not pattern:
            return ""
        _validate_cors_regex_structure(pattern)
        return pattern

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
            # Pydantic v2 wraps ValueError (not TypeError) into ValidationError.
            raise ValueError("GITHUB_REPOSITORIES must be a list or comma-separated string of 'owner/repo' entries.")  # noqa: TRY004

        repos: list[str] = []
        seen = set()
        for item in raw_items:
            if not isinstance(item, str):
                # Pydantic v2 wraps ValueError (not TypeError) into ValidationError.
                raise ValueError("Each GITHUB_REPOSITORIES entry must be a string in 'owner/repo' format.")  # noqa: TRY004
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
