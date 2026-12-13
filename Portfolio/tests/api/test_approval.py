"""
Test Suite for Approval Service Invariant Enforcement.
Verifies validation, state transitions, and isolated session behavior.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.models.db_models import PendingChange, Project
from app.schemas.models import PendingChangeCreate, ReviewChangeRequest
from app.services.approval import ApprovalService
from app.services.knowledge_graph import knowledge_graph_service


class _ScalarResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _IsolatedSession:
    """Minimal isolated async session for unit-testing ApprovalService without Postgres."""

    def __init__(self) -> None:
        self.pending: dict[UUID, PendingChange] = {}
        self.projects: dict[UUID, Project] = {}
        self.committed = False
        self.rolled_back = False
        self.saw_for_update = False

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        if isinstance(obj, PendingChange):
            self.pending[obj.id] = obj
        elif isinstance(obj, Project):
            self.projects[obj.id] = obj

    async def execute(self, stmt: Any) -> _ScalarResult:
        self.saw_for_update = getattr(stmt, "_for_update_arg", None) is not None
        target_id: UUID | None = None
        for criterion in getattr(stmt, "_where_criteria", ()):
            right = getattr(criterion, "right", None)
            if right is not None and hasattr(right, "value"):
                target_id = right.value
                break
        return _ScalarResult(self.pending.get(target_id) if target_id is not None else None)

    async def get(self, model_cls: Any, ident: UUID) -> Any:
        table = getattr(model_cls, "__tablename__", "")
        if table == "pending_changes":
            return self.pending.get(ident)
        if table == "projects":
            return self.projects.get(ident)
        return None

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True

    async def refresh(self, obj: Any) -> None:
        if getattr(obj, "created_at", None) is None and hasattr(obj, "created_at"):
            obj.created_at = datetime.now(UTC)


@pytest.mark.asyncio
async def test_propose_change_validation() -> None:
    # Must reject empty rationale
    with pytest.raises(ValueError, match="non-empty 'ai_rationale'"):
        ApprovalService.validate_proposal(
            PendingChangeCreate(agent="github_agent", entity_type="project", diff={"title": "Test"}, ai_rationale="")
        )

    # Must reject empty diff
    with pytest.raises(ValueError, match="'diff' cannot be empty"):
        ApprovalService.validate_proposal(
            PendingChangeCreate(agent="github_agent", entity_type="project", diff={}, ai_rationale="Adding test")
        )


@pytest.mark.asyncio
async def test_propose_and_review_change_rejection() -> None:
    session = _IsolatedSession()
    proposal = PendingChangeCreate(
        agent="github_agent",
        entity_type="project",
        diff={"slug": "rejected-proj", "title": "Rejected Project"},
        ai_rationale="Detected new repository",
    )
    created = await ApprovalService.propose_change(proposal, db=session)
    change_id = created["id"]

    review = ReviewChangeRequest(decision="rejected")
    result = await ApprovalService.review_change(change_id, review, db=session)

    assert result["decision"] == "rejected"
    assert result["live_tables_mutated"] is False
    assert session.saw_for_update is True
    assert session.pending[change_id].decision == "rejected"
    assert len(session.projects) == 0


@pytest.mark.asyncio
async def test_review_requires_db_session() -> None:
    with pytest.raises(ValueError, match="Database session is required"):
        await ApprovalService.review_change(uuid4(), ReviewChangeRequest(decision="approved"), db=None)


@pytest.mark.asyncio
async def test_review_edited_then_approved_applies_patch_and_revalidates(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _IsolatedSession()
    change_id = uuid4()
    session.add(
        PendingChange(
            id=change_id,
            agent="github_agent",
            entity_type="project",
            entity_id=None,
            diff={"slug": "nova-core", "title": "Draft Title", "source": "github"},
            ai_rationale="New repo discovered",
            decision=None,
        )
    )

    revalidated_paths = []

    async def fake_revalidate(paths):
        revalidated_paths.extend(paths)
        return {p: True for p in paths}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    review = ReviewChangeRequest(
        decision="edited_then_approved",
        patch={"title": "Edited Title", "short_description": "Refined summary"},
    )
    result = await ApprovalService.review_change(change_id, review, db=session)

    assert result["decision"] == "edited_then_approved"
    assert result["live_tables_mutated"] is True
    assert session.pending[change_id].decision == "edited_then_approved"
    assert len(session.projects) == 1
    created_project = next(iter(session.projects.values()))
    assert created_project.title == "Edited Title"
    assert created_project.short_description == "Refined summary"
    assert created_project.status == "published"
    assert "/projects/nova-core" in revalidated_paths


def test_admin_review_endpoint_maps_service_errors(client: Any, admin_headers: dict) -> None:
    from app.core.database import get_db

    session = _IsolatedSession()
    reviewed_id = uuid4()
    session.add(
        PendingChange(
            id=reviewed_id,
            agent="github_agent",
            entity_type="project",
            diff={"slug": "done", "title": "Done"},
            ai_rationale="Already reviewed",
            decision="approved",
        )
    )
    unsupported_id = uuid4()
    session.add(
        PendingChange(
            id=unsupported_id,
            agent="content_agent",
            entity_type="certificate",
            diff={"title": "Cert"},
            ai_rationale="Unsupported entity",
            decision=None,
        )
    )

    async def override_get_db():
        yield session

    target_app = client.app
    target_app.dependency_overrides[get_db] = override_get_db
    try:
        missing_resp = client.post(
            f"/api/v1/admin/pending/{uuid4()}/review",
            json={"decision": "approved"},
            headers=admin_headers,
        )
        assert missing_resp.status_code == 404

        dup_resp = client.post(
            f"/api/v1/admin/pending/{reviewed_id}/review",
            json={"decision": "rejected"},
            headers=admin_headers,
        )
        assert dup_resp.status_code == 409

        unsupported_resp = client.post(
            f"/api/v1/admin/pending/{unsupported_id}/review",
            json={"decision": "approved"},
            headers=admin_headers,
        )
        assert unsupported_resp.status_code == 400
    finally:
        target_app.dependency_overrides.pop(get_db, None)
