"""
GitHub Agent Implementation.
Sourced strictly from NOVA_04_AI_Agents_Specification.md §1 and NOVA_06 §13.
"""

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.gemini_client import gemini_client
from app.schemas.models import PendingChangeCreate
from app.services.approval import ApprovalService
from app.services.github_identity import (
    compute_github_proposal_key,
    compute_github_source_version,
    slugify_repo_name,
)

logger = logging.getLogger("nova.agents.github")

GITHUB_AGENT_SYSTEM_PROMPT = """
You are the GitHub Agent for {project_name}. Given a repository's README, file tree summary, languages, and recent commits, write a professional 2-4 sentence project description in third person, identify the tech stack as a list of canonical names (e.g. "React" not "react.js"), and state in one sentence why this looks like a new project vs. an incremental update. Never invent features not evidenced in the README or commits. If information is insufficient, say so in ai_rationale rather than guessing.

Output strictly as a valid JSON object matching:
{{
  "title": "Clean Project Title",
  "short_description": "2-3 sentences summary",
  "long_description": "Professional 1-2 paragraph description based strictly on the README",
  "tech_stack": ["CanonicalTechnologyName"],
  "ai_rationale": "Why this looks like a new project or update, and evidence from README/commits"
}}
""".strip()


class GitHubAgent:
    @staticmethod
    async def build_proposal(
        repo_payload: dict[str, Any],
        existing_project_id: str | None = None,
    ) -> PendingChangeCreate:
        """Runs Gemini synthesis on authoritative repo metadata with no database transaction held."""
        repo_name = repo_payload.get("name", "Unknown Repo")
        logger.info("GitHub Agent analyzing repository: %s", repo_name)

        prompt = f"""
Repository Metadata:
- Name: {repo_payload.get('name')}
- Description: {repo_payload.get('description')}
- URL: {repo_payload.get('html_url')}
- Primary Languages: {', '.join(repo_payload.get('languages', []))}
- Topics: {', '.join(repo_payload.get('topics', []))}

README Excerpt:
{repo_payload.get('readme', 'No README content provided.')[:3000]}

Recent Commits:
{chr(10).join(f"- {c}" for c in repo_payload.get('recent_commits', []))}
"""

        system_instruction = GITHUB_AGENT_SYSTEM_PROMPT.format(
            project_name=settings.PROJECT_NAME
        )

        analysis = await gemini_client.generate_json(
            prompt=prompt,
            system_instruction=system_instruction,
            model=settings.GEMINI_MODEL
        )

        title = analysis.get("title") or repo_name.replace("-", " ").title()
        slug = slugify_repo_name(repo_name)
        proposal_key = compute_github_proposal_key(repo_payload)
        source_version = compute_github_source_version(repo_payload)

        diff = {
            "slug": slug,
            "title": title,
            "short_description": analysis.get("short_description") or repo_payload.get("description"),
            "long_description": analysis.get("long_description"),
            "source": "github",
            "github_repo_url": repo_payload.get("html_url"),
            "tech_stack": analysis.get("tech_stack", repo_payload.get("languages", [])),
            "status": "draft",
        }

        ai_rationale = analysis.get("ai_rationale") or f"Analyzed repository {repo_name} commits and README."

        return PendingChangeCreate(
            agent="github_agent",
            entity_type="project",
            entity_id=existing_project_id,
            proposal_key=proposal_key,
            source_version=source_version,
            diff=diff,
            ai_rationale=ai_rationale,
        )

    @staticmethod
    async def process_repository(
        repo_payload: dict[str, Any],
        db: AsyncSession | None = None,
        existing_project_id: str | None = None
    ) -> dict[str, Any]:
        proposal = await GitHubAgent.build_proposal(
            repo_payload,
            existing_project_id=existing_project_id,
        )
        return await ApprovalService.propose_change(proposal, db=db)
