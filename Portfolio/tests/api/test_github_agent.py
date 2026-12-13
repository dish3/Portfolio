"""
Test Suite for GitHub Agent Ingestion & Contract Conformance.
Sourced from NOVA_04 §1 and NOVA_06 §13, §22.
"""

from typing import Any

import pytest
from app.agents.github_agent import GitHubAgent
from app.core.gemini_client import gemini_client


@pytest.fixture
def mock_gemini_json(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Mocks gemini_client.generate_json so GitHubAgent tests never perform network calls."""
    calls: list[dict[str, Any]] = []

    async def fake_generate_json(
        prompt: str,
        system_instruction: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        calls.append(
            {
                "prompt": prompt,
                "system_instruction": system_instruction,
                "model": model,
            }
        )
        repo_name = "unknown-repo"
        for line in prompt.splitlines():
            if line.startswith("- Name: "):
                repo_name = line.split("- Name: ", 1)[1].strip()
                break

        return {
            "title": repo_name.replace("-", " ").title(),
            "short_description": f"Automated portfolio summary for {repo_name}.",
            "long_description": f"Offline deterministic analysis of {repo_name} based on repository metadata.",
            "tech_stack": ["Python", "PyTorch"] if "vision" in repo_name else ["Python"],
            "ai_rationale": f"Evaluated {repo_name} README and recent commits for portfolio inclusion.",
        }

    monkeypatch.setattr(gemini_client, "generate_json", fake_generate_json)
    return calls


@pytest.mark.asyncio
async def test_github_agent_processes_repo_into_pending_change(
    mock_gemini_json: list[dict[str, Any]],
) -> None:
    """
    CRITICAL INVARIANT TEST:
    Asserts GitHub Agent outputs strictly to pending_changes with mandatory ai_rationale.
    """
    sample_repo = {
        "name": "vision-transformer-lab",
        "description": "PyTorch implementation of Vision Transformers from scratch",
        "html_url": "https://github.com/disha/vision-transformer-lab",
        "languages": ["Python"],
        "topics": ["pytorch", "deep-learning", "vision"],
        "readme": "A deep learning repository demonstrating multi-head self-attention.",
        "recent_commits": ["Initial release v1.0", "Add ViT patch tokenizer"],
    }

    proposal = await GitHubAgent.process_repository(sample_repo)

    assert len(mock_gemini_json) == 1
    assert proposal["agent"] == "github_agent"
    assert proposal["entity_type"] == "project"
    assert proposal["decision"] is None  # Must remain pending human review!
    assert proposal["diff"]["source"] == "github"
    assert "slug" in proposal["diff"]
    assert proposal["ai_rationale"] != ""
    assert len(proposal["diff"]["tech_stack"]) > 0


@pytest.mark.asyncio
async def test_github_agent_never_writes_directly_to_live_table(
    mock_gemini_json: list[dict[str, Any]],
) -> None:
    """
    Asserts that processing a repository returns a draft proposal without committing to live tables.
    """
    sample_repo = {
        "name": "ephemeral-sandbox",
        "html_url": "https://github.com/disha/ephemeral-sandbox",
    }

    proposal = await GitHubAgent.process_repository(sample_repo)
    assert len(mock_gemini_json) == 1
    assert proposal["diff"]["status"] == "draft"
