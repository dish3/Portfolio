"""
Secret redaction and error message sanitization helpers.
Lives in app.core to avoid circular imports between core clients and service modules.
"""

from __future__ import annotations

import re

import httpx

from app.core.config import settings

_URL_CREDENTIALS_RE = re.compile(
    r"((?:https?|postgres(?:ql)?(?:\+[a-z0-9_]+)?)://)[^/@\s]+:[^/@\s]+@",
    re.IGNORECASE,
)
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:key|api_key|token|access_token|secret|password)=)[^&\s'\"]+",
    re.IGNORECASE,
)
_AUTH_HEADER_RE = re.compile(
    r"((?:Bearer|Basic)\s+|(?:x-goog-api-key|x-revalidation-secret|x-internal-secret|x-admin-api-key):\s*)[A-Za-z0-9._\-+/=]+",
    re.IGNORECASE,
)
_TOKEN_PREFIX_RE = re.compile(
    r"\b(AIza|ghp_|ghs_|gho_|ghu_|github_pat_)[A-Za-z0-9_\-]+",
)
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
)


def redact_sensitive_text(value: str) -> str:
    """Redacts API keys, tokens, URL credentials, query secrets, and configured secret values."""
    if not value:
        return ""

    sanitized = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", value)
    sanitized = _URL_CREDENTIALS_RE.sub(r"\1[REDACTED]@", sanitized)
    sanitized = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", sanitized)
    sanitized = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", sanitized)
    sanitized = _TOKEN_PREFIX_RE.sub(r"\1[REDACTED]", sanitized)

    secret_candidates = (
        settings.GEMINI_API_KEY,
        settings.GITHUB_TOKEN,
        settings.GITHUB_WEBHOOK_SECRET,
        settings.GITHUB_APP_PRIVATE_KEY,
        settings.INTERNAL_POLL_SECRET,
        settings.ADMIN_API_KEY,
        settings.ADMIN_PASSWORD_HASH,
        settings.JWT_SECRET,
        settings.REVALIDATION_SECRET,
        settings.SUPABASE_SERVICE_ROLE_KEY,
        settings.DATABASE_URL,
        settings.DATABASE_DIRECT_URL,
    )
    for secret in secret_candidates:
        if secret and len(secret) >= 6 and not secret.startswith("your_") and secret != "NOT_CONFIGURED":
            sanitized = sanitized.replace(secret, "[REDACTED]")

    return sanitized


def sanitize_error_message(exc: Exception, *, max_length: int = 240) -> str:
    """Returns a safe diagnostic string without exposing URLs with credentials, headers, or keys."""
    exc_type = type(exc).__name__

    if isinstance(exc, httpx.HTTPStatusError):
        return f"{exc_type}: HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return f"{exc_type}: HTTP request failed"

    cleaned = redact_sensitive_text(str(exc)).strip()
    if len(cleaned) > max_length:
        cleaned = f"{cleaned[:max_length]}..."
    return f"{exc_type}: {cleaned}" if cleaned else exc_type
