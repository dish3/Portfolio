"""
Knowledge Graph Sync & Embedding Pipeline.
Sourced from NOVA_01 §5 and NOVA_06 §15.
"""

import logging
from typing import Any

import httpx

from app.core.config import settings
from app.core.gemini_client import gemini_client
from app.core.redaction import sanitize_error_message

logger = logging.getLogger("nova.knowledge_graph")


class KnowledgeGraphService:
    @staticmethod
    async def embed_entity(entity_type: str, title: str, description: str, tech_stack: list[str]) -> list[float]:
        text_content = f"{title}. {description}. Technologies: {', '.join(tech_stack)}"
        embedding = await gemini_client.get_embedding(text_content)
        return embedding

    @staticmethod
    async def trigger_frontend_revalidation(paths: list[str]) -> dict[str, Any]:
        results = {}
        async with httpx.AsyncClient(timeout=10.0) as client:
            for path in paths:
                url = f"{settings.FRONTEND_URL}/api/revalidate"
                headers = {"X-Revalidation-Secret": settings.REVALIDATION_SECRET}
                params = {"path": path}
                try:
                    response = await client.post(url, headers=headers, params=params)
                    results[path] = response.status_code == 200
                    logger.info("ISR revalidation for '%s': status %d", path, response.status_code)
                except Exception as exc:  # noqa: BLE001
                    # Best-effort post-commit ISR revalidation; BaseException/CancelledError propagate.
                    logger.warning(
                        "Failed to trigger revalidation for '%s': %s",
                        path,
                        sanitize_error_message(exc),
                    )
                    results[path] = False
        return results


knowledge_graph_service = KnowledgeGraphService()
