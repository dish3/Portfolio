"""
Test Suite for Public Projects and Skills Read API.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from app.core.database import get_db
from app.models.db_models import Project, Skill
from fastapi.testclient import TestClient


class _ScalarsWrapper:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class _QueryResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _ScalarsWrapper:
        return _ScalarsWrapper(self._rows)


class _IsolatedPublicReadSession:
    """In-memory read-only session seeded with fixture Project and Skill rows."""

    def __init__(self) -> None:
        self.projects: list[Project] = [
            Project(
                id=uuid4(),
                slug="nova-ai-portfolio-os",
                title="NOVA AI Portfolio OS",
                short_description="Autonomous AI-managed personal portfolio operating system.",
                long_description="Full-stack portfolio OS powered by FastAPI, Next.js, and pgvector.",
                source="github",
                github_repo_url="https://github.com/dish3/ai-portfolio-os",
                tech_stack=["Python", "FastAPI", "Next.js", "TypeScript"],
                status="published",
                updated_at=datetime.now(UTC),
            )
        ]
        self.skills: list[Skill] = [
            Skill(
                id=uuid4(),
                name="Python",
                category="language",
                proficiency=5,
            ),
            Skill(
                id=uuid4(),
                name="FastAPI",
                category="framework",
                proficiency=5,
            ),
        ]

    async def execute(self, stmt: Any) -> _QueryResult:
        descs = getattr(stmt, "column_descriptions", [])
        entity = descs[0].get("entity") if descs else None
        table = getattr(entity, "__tablename__", "")

        if table == "projects":
            slug_filter: str | None = None
            for criterion in getattr(stmt, "_where_criteria", ()):
                left = getattr(criterion, "left", None)
                right = getattr(criterion, "right", None)
                if getattr(left, "name", None) == "slug" and hasattr(right, "value"):
                    slug_filter = right.value
                    break
            matched = [p for p in self.projects if p.status == "published"]
            if slug_filter is not None:
                matched = [p for p in matched if p.slug == slug_filter]
            return _QueryResult(matched)

        if table == "skills":
            return _QueryResult(self.skills)

        return _QueryResult([])


@pytest.fixture
def isolated_public_db(client: TestClient) -> Iterator[_IsolatedPublicReadSession]:
    session = _IsolatedPublicReadSession()

    async def override_get_db():
        yield session

    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    try:
        yield session
    finally:
        target_app.dependency_overrides.pop(get_db, None)


def test_list_published_projects(client: TestClient, isolated_public_db: _IsolatedPublicReadSession) -> None:
    """Asserts that GET /api/v1/projects returns a list of published projects."""
    response = client.get("/api/v1/projects")
    assert response.status_code == 200
    projects = response.json()
    assert isinstance(projects, list)
    assert len(projects) > 0
    assert "slug" in projects[0]
    assert "tech_stack" in projects[0]


def test_get_project_by_slug_success(client: TestClient, isolated_public_db: _IsolatedPublicReadSession) -> None:
    """Asserts that GET /api/v1/projects/nova-ai-portfolio-os returns project details."""
    response = client.get("/api/v1/projects/nova-ai-portfolio-os")
    assert response.status_code == 200
    project = response.json()
    assert project["slug"] == "nova-ai-portfolio-os"
    assert project["source"] == "github"
    assert "tech_stack" in project


def test_get_project_by_slug_not_found(client: TestClient, isolated_public_db: _IsolatedPublicReadSession) -> None:
    """Asserts that GET /api/v1/projects/nonexistent returns 404."""
    response = client.get("/api/v1/projects/nonexistent-slug-xyz")
    assert response.status_code == 404


def test_list_skills_endpoint(client: TestClient, isolated_public_db: _IsolatedPublicReadSession) -> None:
    """Asserts that GET /api/v1/skills returns skills with proficiency."""
    response = client.get("/api/v1/skills")
    assert response.status_code == 200
    skills = response.json()
    assert isinstance(skills, list)
    assert any(s["name"] == "Python" for s in skills)
