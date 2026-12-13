"""
Tests for GeminiClient header-based authentication and secret redaction.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from app.core.config import settings
from app.core.gemini_client import GeminiClient


@pytest.mark.asyncio
async def test_gemini_generate_json_uses_header_not_url_query_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_requests: list[httpx.Request] = []
    fake_api_key = "AIzaTestFakeGeminiKey000111222"

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "title": "Demo",
                                            "short_description": "Summary",
                                            "long_description": "Details",
                                            "tech_stack": ["Python"],
                                            "ai_rationale": "Valid response",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.core.gemini_client.httpx.AsyncClient", mock_async_client)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")

    client = GeminiClient(api_key=fake_api_key)
    result = await client.generate_json(prompt="Analyze demo repo")

    assert result["title"] == "Demo"
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert "key=" not in str(req.url)
    assert fake_api_key not in str(req.url)
    assert req.headers.get("x-goog-api-key") == fake_api_key


@pytest.mark.asyncio
async def test_gemini_get_embedding_uses_header_not_url_query_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_requests: list[httpx.Request] = []
    fake_api_key = "AIzaTestFakeEmbeddingKey999"

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, json={"embedding": {"values": [0.1, 0.2, 0.3]}})

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.core.gemini_client.httpx.AsyncClient", mock_async_client)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")

    client = GeminiClient(api_key=fake_api_key)
    vec = await client.get_embedding("portfolio vector")

    assert vec == [0.1, 0.2, 0.3]
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert "key=" not in str(req.url)
    assert fake_api_key not in str(req.url)
    assert req.headers.get("x-goog-api-key") == fake_api_key


@pytest.mark.asyncio
async def test_gemini_transport_error_never_leaks_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_api_key = "AIzaSecretLeakCheckKey777"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timeout reaching {request.url}?key={fake_api_key}", request=request)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.core.gemini_client.httpx.AsyncClient", mock_async_client)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")

    client = GeminiClient(api_key=fake_api_key)
    with pytest.raises(RuntimeError) as exc_info:
        await client.generate_json(prompt="Analyze repo")

    assert fake_api_key not in str(exc_info.value)
    assert "ReadTimeout" in str(exc_info.value)
