"""
Test Suite for GitHub App Authentication & Installation Token Management.
Covers:
- RS256 JWT generation with valid claims (iss, iat, exp).
- Installation token exchange via POST /access_tokens.
- In-memory token caching.
- Automatic token refresh when nearing expiration.
- Authorization headers in GitHubConnector.
- HMAC webhook verification with valid and invalid signatures.
"""

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.connectors.github import GitHubConnector, verify_github_signature
from app.connectors.github_auth import (
    GitHubAppAuth,
    clean_private_key,
    exchange_jwt_for_token,
    generate_app_jwt,
)


@pytest.fixture(scope="session")
def test_rsa_key_pem() -> str:
    """Generates an ephemeral 2048-bit RSA private key for hermetic test execution."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def test_clean_private_key(test_rsa_key_pem: str) -> None:
    """Asserts that private keys with quotes or escaped newlines are properly normalized."""
    escaped = test_rsa_key_pem.replace("\n", "\\n")
    quoted_escaped = f'"{escaped}"'
    cleaned = clean_private_key(quoted_escaped)
    assert cleaned.startswith("-----BEGIN PRIVATE KEY-----")
    assert cleaned.endswith("-----END PRIVATE KEY-----")
    assert "\n" in cleaned
    assert "\\n" not in cleaned


def test_jwt_generation(test_rsa_key_pem: str) -> None:
    """Asserts that generate_app_jwt creates a valid RS256 JWT with proper claims."""
    fixed_epoch = 1700000000
    app_id = "123456"
    jwt_str = generate_app_jwt(
        app_id=app_id,
        private_key_pem=test_rsa_key_pem,
        now_epoch=fixed_epoch,
        validity_seconds=540,
    )

    parts = jwt_str.split(".")
    assert len(parts) == 3, "JWT must contain header, payload, and signature components."

    # Decode payload
    payload_b64 = parts[1]
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    payload_bytes = base64.urlsafe_b64decode(padded)
    payload = json.loads(payload_bytes.decode("utf-8"))

    assert payload["iss"] == app_id
    assert payload["iat"] == fixed_epoch - 60  # 60s in the past for clock drift
    assert payload["exp"] == fixed_epoch + 540


@pytest.mark.asyncio
async def test_installation_token_exchange() -> None:
    """Asserts that exchange_jwt_for_token makes the correct HTTP request and parses response."""
    captured_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_headers
        captured_headers = dict(request.headers)
        if "/app/installations/998877/access_tokens" in str(request.url):
            return httpx.Response(
                201,
                json={
                    "token": "ghs_mocked_installation_token_123",
                    "expires_at": "2026-11-02T22:52:34Z",
                    "permissions": {"contents": "read", "metadata": "read"},
                    "repository_selection": "all",
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        token, expires_at = await exchange_jwt_for_token(
            jwt_token="mock_app_jwt",
            installation_id="998877",
            base_url="https://api.github.com",
            client=client,
        )

    assert token == "ghs_mocked_installation_token_123"
    assert expires_at.year == 2026
    assert captured_headers.get("authorization") == "Bearer mock_app_jwt"
    assert captured_headers.get("accept") == "application/vnd.github.v3+json"


@pytest.mark.asyncio
async def test_token_caching(test_rsa_key_pem: str) -> None:
    """Asserts that subsequent token requests within validity return cached token without extra HTTP calls."""
    request_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        future_exp = (datetime.now(UTC) + timedelta(minutes=50)).isoformat().replace("+00:00", "Z")
        return httpx.Response(
            201,
            json={
                "token": "ghs_cached_token_xyz",
                "expires_at": future_exp,
            },
        )

    transport = httpx.MockTransport(handler)
    app_auth = GitHubAppAuth(
        app_id="123456",
        private_key=test_rsa_key_pem,
        installation_id="998877",
    )

    async with httpx.AsyncClient(transport=transport) as client:
        # First call: triggers exchange
        token1 = await app_auth.get_installation_token(client=client)
        assert token1 == "ghs_cached_token_xyz"
        assert request_count == 1

        # Second call: uses cache
        token2 = await app_auth.get_installation_token(client=client)
        assert token2 == "ghs_cached_token_xyz"
        assert request_count == 1  # No additional HTTP request made


@pytest.mark.asyncio
async def test_automatic_refresh_near_expiry(test_rsa_key_pem: str) -> None:
    """Asserts that when a token approaches expiry (< buffer_seconds), it automatically refreshes."""
    tokens = ["ghs_first_token", "ghs_second_refreshed_token"]
    call_index = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_index
        tok = tokens[call_index]
        call_index += 1
        future_exp = (datetime.now(UTC) + timedelta(minutes=60)).isoformat().replace("+00:00", "Z")
        return httpx.Response(201, json={"token": tok, "expires_at": future_exp})

    transport = httpx.MockTransport(handler)
    app_auth = GitHubAppAuth(
        app_id="123456",
        private_key=test_rsa_key_pem,
        installation_id="998877",
        buffer_seconds=300,  # 5 min
    )

    async with httpx.AsyncClient(transport=transport) as client:
        # Fetch initial token
        token1 = await app_auth.get_installation_token(client=client)
        assert token1 == "ghs_first_token"

        # Artificially set cached token expiration to 2 minutes in the future (within 5 min buffer)
        app_auth._token_expires_at = datetime.now(UTC) + timedelta(minutes=2)
        assert not app_auth.is_token_valid()

        # Next call should trigger automatic refresh
        token2 = await app_auth.get_installation_token(client=client)
        assert token2 == "ghs_second_refreshed_token"
        assert call_index == 2


@pytest.mark.asyncio
async def test_connector_headers_use_app_auth(test_rsa_key_pem: str) -> None:
    """Asserts that GitHubConnector uses GitHubAppAuth to generate Authorization: Bearer headers."""
    def handler(request: httpx.Request) -> httpx.Response:
        future_exp = (datetime.now(UTC) + timedelta(minutes=60)).isoformat().replace("+00:00", "Z")
        return httpx.Response(201, json={"token": "ghs_connector_token", "expires_at": future_exp})

    transport = httpx.MockTransport(handler)
    app_auth = GitHubAppAuth(
        app_id="123456",
        private_key=test_rsa_key_pem,
        installation_id="998877",
    )

    async with httpx.AsyncClient(transport=transport) as client:
        await app_auth.get_installation_token(client=client)

    connector = GitHubConnector(app_auth=app_auth)
    headers = await connector.get_headers()

    assert headers.get("Authorization") == "Bearer ghs_connector_token"
    assert headers.get("Accept") == "application/vnd.github.v3+json"
    assert headers.get("User-Agent") == "NOVA-Portfolio-OS"


def test_hmac_webhook_verification() -> None:
    """Asserts that verify_github_signature correctly validates or rejects signatures."""
    secret = "test_webhook_secret_123"
    body = b'{"action": "push", "repository": {"name": "test-repo"}}'

    # Compute valid signature
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    assert verify_github_signature(body, sig, secret) is True
    assert verify_github_signature(body, "sha256=invalid_hex_digest", secret) is False
    assert verify_github_signature(body, None, secret) is False
    assert verify_github_signature(body, sig, "") is False
