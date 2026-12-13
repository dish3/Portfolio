"""
Centralized Gemini AI Client.
Sourced from NOVA_01 §1, NOVA_04 §1, and NOVA_06 §9.
"""

import json
import logging
from typing import Any

import httpx

from app.core.config import settings
from app.core.redaction import redact_sensitive_text

logger = logging.getLogger("nova.gemini")

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models"


class GeminiClient:
    """
    Client for Google Gemini API (Flash, Flash-Lite, and text-embedding-004).
    Supports production HTTP calls and simulated fallback for offline/test environments.
    """

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or settings.GEMINI_API_KEY
        self.default_model = settings.GEMINI_MODEL
        self.fast_model = settings.GEMINI_FAST_MODEL
        self.embedding_model = settings.GEMINI_EMBEDDING_MODEL

    def _build_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }

    async def generate_json(
        self,
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        chosen_model = model or self.default_model

        if not self.api_key or self.api_key.startswith("your_") or self.api_key == "NOT_CONFIGURED" or settings.ENVIRONMENT == "test":
            logger.info("Using simulated Gemini response for development/test mode.")
            return self._mock_generation_response(prompt)

        url = f"{GEMINI_API_URL}/{chosen_model}:generateContent"

        payload: dict[str, Any] = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.2,
            },
        }

        if system_instruction:
            payload["systemInstruction"] = {
                "parts": [{"text": system_instruction}]
            }

        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                response = await client.post(url, headers=self._build_headers(), json=payload)
            except httpx.HTTPError as exc:
                logger.error("Gemini API transport error: %s", type(exc).__name__)
                raise RuntimeError(f"Gemini API request failed ({type(exc).__name__}).") from None

            if response.status_code != 200:
                safe_detail = redact_sensitive_text(response.text)[:300]
                logger.error("Gemini API error %d: %s", response.status_code, safe_detail)
                raise RuntimeError(f"Gemini API returned HTTP {response.status_code}: {safe_detail}")

            result = response.json()
            try:
                candidate = result["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(candidate)
            except (KeyError, IndexError, json.JSONDecodeError) as exc:
                logger.error("Failed to parse Gemini JSON output: %s", type(exc).__name__)
                raise RuntimeError("Invalid JSON response from Gemini model.") from None

    async def get_embedding(self, text: str) -> list[float]:
        if not self.api_key or self.api_key.startswith("your_") or self.api_key == "NOT_CONFIGURED" or settings.ENVIRONMENT == "test":
            return [0.01 * (i % 50) for i in range(settings.EMBEDDING_DIMENSION)]

        url = f"{GEMINI_API_URL}/{self.embedding_model}:embedContent"
        payload = {
            "model": f"models/{self.embedding_model}",
            "content": {"parts": [{"text": text[:2000]}]},
        }

        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                response = await client.post(url, headers=self._build_headers(), json=payload)
            except httpx.HTTPError as exc:
                logger.error("Gemini Embedding API transport error: %s", type(exc).__name__)
                raise RuntimeError(f"Embedding API request failed ({type(exc).__name__}).") from None

            if response.status_code != 200:
                safe_detail = redact_sensitive_text(response.text)[:300]
                logger.error("Gemini Embedding API error %d: %s", response.status_code, safe_detail)
                raise RuntimeError(f"Embedding API returned HTTP {response.status_code}: {safe_detail}")

            result = response.json()
            embedding_values = result.get("embedding", {}).get("values", [])
            return embedding_values

    def _mock_generation_response(self, prompt: str) -> dict[str, Any]:
        return {
            "title": "NOVA AI Portfolio OS",
            "short_description": "Autonomous AI portfolio operating system with story-driven presentation.",
            "long_description": (
                "NOVA continuously ingests developer activity from GitHub, LeetCode, and LinkedIn, "
                "orchestrates multi-agent summaries via Gemini, and maintains a pgvector knowledge graph."
            ),
            "tech_stack": ["FastAPI", "Next.js", "Python", "TypeScript", "PostgreSQL", "pgvector", "Tailwind CSS"],
            "github_repo_url": "https://github.com/dish3/ai-portfolio-os",
            "status": "draft",
            "ai_rationale": "Generated via simulated Gemini client in development environment.",
        }


gemini_client = GeminiClient()
