"""Tests for revalidation secret header delivery and log redaction."""

from __future__ import annotations

import logging
import secrets

import httpx
import pytest
from app.core.config import settings
from app.core.redaction import redact_sensitive_text
from app.services.knowledge_graph import KnowledgeGraphService


@pytest.mark.asyncio
async def test_revalidation_uses_header_and_redacts_secret_on_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Task 4: Secret is sent in X-Revalidation-Secret header, omitted from URL, and never logged."""
    secret_val = f"reval_{secrets.token_hex(12)}"
    monkeypatch.setattr(settings, "REVALIDATION_SECRET", secret_val)
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://portfolio.example.test")

    captured_requests: list[tuple[str, dict[str, str], dict[str, str]]] = []

    async def fake_post(self, url, *, headers=None, params=None, **kwargs):
        captured_requests.append((str(url), dict(headers or {}), dict(params or {})))
        request = httpx.Request("POST", url, headers=headers, params=params)
        raise httpx.ConnectError(f"failed calling {url}?secret={secret_val}", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    with caplog.at_level(logging.WARNING, logger="nova.knowledge_graph"):
        result = await KnowledgeGraphService.trigger_frontend_revalidation(["/projects"])

    assert result == {"/projects": False}
    assert len(captured_requests) == 1
    req_url, req_headers, req_params = captured_requests[0]
    assert req_url == "https://portfolio.example.test/api/revalidate"
    assert req_headers.get("X-Revalidation-Secret") == secret_val
    assert req_params == {"path": "/projects"}
    assert "secret" not in req_params

    assert secret_val not in caplog.text
    assert "ConnectError" in caplog.text


def test_redact_sensitive_text_scrubs_revalidation_header_and_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redaction helper scrubs both explicit revalidation headers and configured secret."""
    secret_val = f"rev_secret_{secrets.token_hex(10)}"
    monkeypatch.setattr(settings, "REVALIDATION_SECRET", secret_val)

    raw = f"x-revalidation-secret: abc123header and raw={secret_val}"
    redacted = redact_sensitive_text(raw)
    assert "abc123header" not in redacted
    assert secret_val not in redacted
    assert "[REDACTED]" in redacted
