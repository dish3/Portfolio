"""
GitHub Platform Connector.
Sourced from NOVA_01 §2, §7 and NOVA_07 §1.
"""

import hashlib
import hmac
import logging

import httpx

from app.connectors.base import DraftChange, RawItem
from app.connectors.github_auth import GitHubAppAuth, github_app_auth
from app.core.config import settings

logger = logging.getLogger("nova.connectors.github")


def verify_github_signature(payload_bytes: bytes, signature_header: str | None, secret: str) -> bool:
    if not signature_header or not secret:
        return False

    if not signature_header.startswith("sha256="):
        return False

    expected_sig = "sha256=" + hmac.new(
        key=secret.encode("utf-8"),
        msg=payload_bytes,
        digestmod=hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(expected_sig, signature_header)


class GitHubConnector:
    name: str = "github"

    def __init__(
        self,
        username: str | None = None,
        token: str | None = None,
        app_auth: GitHubAppAuth | None = None,
    ):
        self.username = username or settings.GITHUB_USERNAME
        self.token = token or settings.GITHUB_TOKEN or getattr(settings, "GITHUB_CLIENT_SECRET", "")
        self.base_url = "https://api.github.com"
        self.app_auth = app_auth or github_app_auth

    async def get_headers(self) -> dict[str, str]:
        """
        Asynchronously builds GitHub API request headers.
        Prioritizes GitHub App installation token (refreshing automatically if needed).
        Falls back to PAT / static token if App credentials are not configured.
        """
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "NOVA-Portfolio-OS",
        }
        token: str | None = None

        if self.app_auth and self.app_auth.is_configured():
            try:
                token = await self.app_auth.get_installation_token()
            except Exception as e:
                logger.error("Failed to acquire GitHub App installation token: %s", type(e).__name__)
                raise
        elif self.token:
            token = self.token

        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _get_headers(self) -> dict[str, str]:
        """
        Synchronous headers fallback (uses cached App token if available, else static token).
        """
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "NOVA-Portfolio-OS",
        }
        token = self.token
        if self.app_auth and self.app_auth.is_token_valid():
            token = self.app_auth._cached_token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def fetch_repository(self, owner: str, repo: str) -> RawItem:
        headers = await self.get_headers()
        async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
            repo_res = await client.get(f"{self.base_url}/repos/{owner}/{repo}")
            if repo_res.status_code != 200:
                logger.error("Failed to fetch GitHub repo %s/%s: %d", owner, repo, repo_res.status_code)
                raise RuntimeError(f"GitHub API error: {repo_res.status_code}")

            repo_data = repo_res.json()

            readme_text = ""
            readme_res = await client.get(
                f"{self.base_url}/repos/{owner}/{repo}/readme",
                headers={"Accept": "application/vnd.github.raw+json"}
            )
            if readme_res.status_code == 200:
                readme_text = readme_res.text[:5000]

            languages = {}
            lang_res = await client.get(f"{self.base_url}/repos/{owner}/{repo}/languages")
            if lang_res.status_code == 200:
                languages = lang_res.json()

            commits = []
            latest_commit_sha = None
            commits_res = await client.get(f"{self.base_url}/repos/{owner}/{repo}/commits?per_page=5")
            if commits_res.status_code == 200:
                commits_json = commits_res.json()
                commits = [c.get("commit", {}).get("message", "") for c in commits_json]
                if commits_json and isinstance(commits_json[0], dict):
                    latest_commit_sha = commits_json[0].get("sha")

            payload = {
                "name": repo_data.get("name"),
                "full_name": repo_data.get("full_name"),
                "description": repo_data.get("description"),
                "html_url": repo_data.get("html_url"),
                "topics": repo_data.get("topics", []),
                "languages": list(languages.keys()),
                "readme": readme_text,
                "recent_commits": commits,
                "latest_commit_sha": latest_commit_sha,
                "default_branch": repo_data.get("default_branch", "main"),
                "pushed_at": repo_data.get("pushed_at"),
            }

            return RawItem(
                external_id=str(repo_data.get("id")),
                platform="github",
                payload=payload
            )

    def to_draft(self, item: RawItem) -> DraftChange:
        payload = item.payload
        name = payload.get("name", "Unnamed Project")
        slug = name.lower().replace(" ", "-").replace("_", "-")

        diff = {
            "title": name.replace("-", " ").title(),
            "slug": slug,
            "short_description": payload.get("description") or f"A software project built with {', '.join(payload.get('languages', [])[:3])}.",
            "long_description": payload.get("readme")[:500] if payload.get("readme") else None,
            "source": "github",
            "github_repo_url": payload.get("html_url"),
            "tech_stack": payload.get("languages", []) + payload.get("topics", []),
            "status": "draft"
        }

        return DraftChange(
            entity_type="project",
            entity_id=None,
            diff=diff,
            ai_rationale=f"Ingested GitHub repository '{name}' with languages: {', '.join(payload.get('languages', []))}."
        )


github_connector = GitHubConnector()
