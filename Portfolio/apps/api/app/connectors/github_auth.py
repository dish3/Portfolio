"""
GitHub App Authentication & Installation Token Manager.
Sourced strictly from NOVA_07 §1.

Provides:
- RS256 JWT generation with GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY.
- Exchange of JWT for short-lived installation access tokens.
- Thread/coroutine-safe caching and automatic renewal before token expiration.
- Zero credential leakage in logs or exceptions.
"""

import asyncio
import base64
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger("nova.connectors.github_auth")


def clean_private_key(raw_key: str) -> str:
    """
    Normalizes RSA private key PEM input.
    Safely unquotes and handles literal '\\n' sequences from single-line .env formats.
    """
    if not raw_key:
        return ""
    key = raw_key.strip()
    if (key.startswith('"') and key.endswith('"')) or (key.startswith("'") and key.endswith("'")):
        key = key[1:-1].strip()
    key = key.replace("\\n", "\n").strip()
    return key


def _sign_jwt_with_cryptography(payload: dict[str, Any], private_key_pem: str) -> str:
    """Fallback RS256 JWT signing directly with the cryptography library."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    def _b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    header = {"alg": "RS256", "typ": "JWT"}
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

    key_bytes = private_key_pem.encode("utf-8")
    loaded_key = serialization.load_pem_private_key(key_bytes, password=None)

    signature = loaded_key.sign(
        signing_input,
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    sig_b64 = _b64url(signature)
    return f"{header_b64}.{payload_b64}.{sig_b64}"


def generate_app_jwt(
    app_id: str,
    private_key_pem: str,
    now_epoch: int | None = None,
    validity_seconds: int = 540,
) -> str:
    """
    Generates an RS256 signed JWT for GitHub App authentication.
    iat: current_time - 60s (compensates for clock skew)
    exp: current_time + validity_seconds (max 10 minutes per GitHub spec)
    iss: GITHUB_APP_ID
    """
    if not app_id:
        raise ValueError("GITHUB_APP_ID is required to generate GitHub App JWT.")
    if not private_key_pem:
        raise ValueError("GITHUB_APP_PRIVATE_KEY is required to generate GitHub App JWT.")

    clean_key = clean_private_key(private_key_pem)
    current_time = int(time.time()) if now_epoch is None else int(now_epoch)

    payload = {
        "iat": current_time - 60,
        "exp": current_time + validity_seconds,
        "iss": str(app_id),
    }

    # Attempt PyJWT first, fall back to cryptography directly
    try:
        import jwt
        token = jwt.encode(payload, clean_key, algorithm="RS256")
        return token.decode("utf-8") if isinstance(token, bytes) else token
    except (ImportError, AttributeError, NotImplementedError):
        return _sign_jwt_with_cryptography(payload, clean_key)


async def exchange_jwt_for_token(
    jwt_token: str,
    installation_id: str,
    base_url: str = "https://api.github.com",
    client: httpx.AsyncClient | None = None,
) -> tuple[str, datetime]:
    """
    Exchanges a GitHub App JWT for a scoped installation access token.
    Calls POST /app/installations/{installation_id}/access_tokens
    """
    if not installation_id:
        raise ValueError("GITHUB_INSTALLATION_ID is required to exchange for an installation token.")

    url = f"{base_url}/app/installations/{installation_id}/access_tokens"
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "Authorization": f"Bearer {jwt_token}",
        "User-Agent": "NOVA-Portfolio-OS",
    }

    async def _perform_post(c: httpx.AsyncClient) -> httpx.Response:
        return await c.post(url, headers=headers)

    if client is not None:
        resp = await _perform_post(client)
    else:
        async with httpx.AsyncClient(timeout=15.0) as c:
            resp = await _perform_post(c)

    if resp.status_code not in (200, 201):
        logger.error("GitHub installation token exchange failed with HTTP %d", resp.status_code)
        raise RuntimeError(f"GitHub installation token exchange error: HTTP {resp.status_code}")

    data = resp.json()
    token = data.get("token")
    expires_at_str = data.get("expires_at")

    if not token or not expires_at_str:
        raise RuntimeError("GitHub installation token response missing required fields ('token', 'expires_at').")

    # Parse ISO 8601 UTC timestamp (e.g., '2026-11-02T21:52:34Z')
    expires_at = datetime.fromisoformat(expires_at_str)
    return token, expires_at


class GitHubAppAuth:
    """
    Manages GitHub App authentication lifecycle, installation token issuance,
    caching, and automatic refresh before expiration.
    """

    def __init__(
        self,
        app_id: str | None = None,
        private_key: str | None = None,
        installation_id: str | None = None,
        base_url: str = "https://api.github.com",
        buffer_seconds: int = 300,
    ):
        self._app_id = app_id
        self._private_key = private_key
        self._installation_id = installation_id
        self.base_url = base_url
        self.buffer_seconds = buffer_seconds
        self._cached_token: str | None = None
        self._token_expires_at: datetime | None = None
        self._lock = asyncio.Lock()

    @property
    def app_id(self) -> str:
        return self._app_id or settings.GITHUB_APP_ID

    @property
    def private_key(self) -> str:
        return self._private_key or settings.GITHUB_APP_PRIVATE_KEY

    @property
    def installation_id(self) -> str:
        return self._installation_id or settings.GITHUB_INSTALLATION_ID

    def is_configured(self) -> bool:
        """Returns True if all required GitHub App credentials are provided."""
        return bool(
            self.app_id
            and self.private_key
            and self.installation_id
            and self.app_id != "NOT_CONFIGURED"
            and not str(self.app_id).startswith("your_")
        )

    def is_token_valid(self, now: datetime | None = None) -> bool:
        """
        Checks whether the cached token is currently valid and outside the expiration buffer.
        """
        if not self._cached_token or not self._token_expires_at:
            return False
        current = now or datetime.now(UTC)
        return current < (self._token_expires_at - timedelta(seconds=self.buffer_seconds))

    def get_jwt(self, now_epoch: int | None = None) -> str:
        """Generates an RS256 App JWT."""
        if not self.is_configured():
            raise ValueError("GitHub App authentication is not configured.")
        return generate_app_jwt(
            app_id=self.app_id,
            private_key_pem=self.private_key,
            now_epoch=now_epoch,
        )

    async def get_installation_token(
        self,
        client: httpx.AsyncClient | None = None,
        force_refresh: bool = False,
    ) -> str:
        """
        Returns a valid GitHub App installation token.
        Uses in-memory cache if the token is valid.
        Refreshes automatically if the token is missing or near expiration (< 5 min).
        """
        if not self.is_configured():
            raise ValueError("GitHub App credentials (APP_ID, PRIVATE_KEY, INSTALLATION_ID) are not configured.")

        # Return cached token immediately if still valid
        if not force_refresh and self.is_token_valid():
            return self._cached_token

        # Acquire lock to prevent duplicate concurrent refreshes
        async with self._lock:
            # Double-check inside lock
            if not force_refresh and self.is_token_valid():
                return self._cached_token

            jwt_token = self.get_jwt()
            token, expires_at = await exchange_jwt_for_token(
                jwt_token=jwt_token,
                installation_id=self.installation_id,
                base_url=self.base_url,
                client=client,
            )
            self._cached_token = token
            self._token_expires_at = expires_at
            logger.info("Successfully refreshed GitHub App installation token (expires_at: %s)", expires_at.isoformat())
            return self._cached_token

    def reset_cache(self) -> None:
        """Resets the cached token and expiry."""
        self._cached_token = None
        self._token_expires_at = None

    def __repr__(self) -> str:
        """Masked representation to prevent credential leakage."""
        configured = self.is_configured()
        has_cached = self._cached_token is not None
        return f"<GitHubAppAuth configured={configured} cached_token={has_cached}>"


github_app_auth = GitHubAppAuth()
