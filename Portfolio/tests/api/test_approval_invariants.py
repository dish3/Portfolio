"""
Test Suite for Approval Queue & System Invariants.
Sourced from NOVA_01 §4 and NOVA_09 §2.
"""

import asyncio
import copy
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from app.models.db_models import PendingChange, Project, ProjectSkill
from app.schemas.models import PendingChangeCreate, ReviewChangeRequest
from app.services.approval import (
    ApprovalService,
    DuplicateReviewError,
    PendingChangeNotFoundError,
    TargetEntityNotFoundError,
    UnsupportedEntityTypeError,
)
from app.services.knowledge_graph import knowledge_graph_service


class _ScalarResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _SharedStore:
    """In-memory transactional store simulating PostgreSQL row locking and rollback."""

    def __init__(self) -> None:
        self.pending: dict[uuid.UUID, PendingChange] = {}
        self.projects: dict[uuid.UUID, Project] = {}
        self.row_locks: dict[uuid.UUID, asyncio.Lock] = {}

    def lock_for(self, row_id: uuid.UUID) -> asyncio.Lock:
        if row_id not in self.row_locks:
            self.row_locks[row_id] = asyncio.Lock()
        return self.row_locks[row_id]


class _TransactionalSession:
    """Isolated AsyncSession supporting FOR UPDATE row locks, flush failures, and rollback."""

    def __init__(self, store: _SharedStore | None = None, fail_on_flush: Exception | None = None) -> None:
        self.store = store or _SharedStore()
        self.fail_on_flush = fail_on_flush
        self.held_locks: list[asyncio.Lock] = []
        self.staged_adds: list[Any] = []
        self.snapshots: dict[Any, dict[str, Any]] = {}
        self.saw_for_update = False
        self.rollback_calls = 0
        self.commit_calls = 0

    def _snapshot(self, obj: Any) -> None:
        if obj in self.snapshots:
            return
        if isinstance(obj, PendingChange):
            self.snapshots[obj] = {
                "decision": obj.decision,
                "reviewed_at": obj.reviewed_at,
            }
        elif isinstance(obj, Project):
            self.snapshots[obj] = {
                "slug": obj.slug,
                "title": obj.title,
                "short_description": obj.short_description,
                "long_description": obj.long_description,
                "source": obj.source,
                "status": obj.status,
                "tech_stack": copy.deepcopy(obj.tech_stack),
                "updated_at": obj.updated_at,
                "embedding": copy.deepcopy(obj.embedding),
            }

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.staged_adds.append(obj)

    async def execute(self, stmt: Any) -> _ScalarResult:
        self.saw_for_update = getattr(stmt, "_for_update_arg", None) is not None
        target_id: uuid.UUID | None = None
        for criterion in getattr(stmt, "_where_criteria", ()):
            right = getattr(criterion, "right", None)
            if right is not None and hasattr(right, "value"):
                target_id = right.value
                break

        if target_id is not None and self.saw_for_update:
            lock = self.store.lock_for(target_id)
            if lock not in self.held_locks:
                await lock.acquire()
                self.held_locks.append(lock)

        row = self.store.pending.get(target_id) if target_id is not None else None
        if row is not None:
            self._snapshot(row)
        return _ScalarResult(row)

    async def get(self, model_cls: Any, ident: uuid.UUID) -> Any:
        table = getattr(model_cls, "__tablename__", "")
        if table == "pending_changes":
            row = self.store.pending.get(ident)
        elif table == "projects":
            row = self.store.projects.get(ident)
        else:
            row = None
        if row is not None:
            self._snapshot(row)
        return row

    async def flush(self) -> None:
        # Yield briefly so concurrent tasks contend on the row lock realistically
        await asyncio.sleep(0)
        if self.fail_on_flush is not None:
            raise self.fail_on_flush

    async def commit(self) -> None:
        self.commit_calls += 1
        for obj in self.staged_adds:
            if isinstance(obj, PendingChange):
                self.store.pending[obj.id] = obj
            elif isinstance(obj, Project):
                self.store.projects[obj.id] = obj
        self.staged_adds.clear()
        self.snapshots.clear()
        self._release_locks()

    async def rollback(self) -> None:
        self.rollback_calls += 1
        self.staged_adds.clear()
        for obj, data in self.snapshots.items():
            for k, v in data.items():
                setattr(obj, k, v)
        self.snapshots.clear()
        self._release_locks()

    def _release_locks(self) -> None:
        while self.held_locks:
            lock = self.held_locks.pop()
            if lock.locked():
                lock.release()


def _seed_pending(
    store: _SharedStore,
    *,
    entity_type: str = "project",
    entity_id: uuid.UUID | None = None,
    diff: dict[str, Any] | None = None,
    decision: str | None = None,
) -> PendingChange:
    change_id = uuid.uuid4()
    record = PendingChange(
        id=change_id,
        agent="github_agent",
        entity_type=entity_type,
        entity_id=entity_id,
        diff=diff or {"slug": "nova-os", "title": "NOVA OS", "tech_stack": ["FastAPI", "Next.js"]},
        ai_rationale="Analyzed repository README and package dependencies.",
        decision=decision,
    )
    store.pending[change_id] = record
    return record


@pytest.mark.asyncio
async def test_ai_rationale_mandatory() -> None:
    """CRITICAL INVARIANT: Rejects any proposal missing an ai_rationale."""
    with pytest.raises(ValueError, match="ai_rationale"):
        await ApprovalService.propose_change(
            PendingChangeCreate(
                agent="github_agent",
                entity_type="project",
                diff={"title": "Test Project"},
                ai_rationale="",  # Empty rationale must fail
            )
        )


@pytest.mark.asyncio
async def test_diff_mandatory() -> None:
    """Rejects proposals with an empty diff."""
    with pytest.raises(ValueError, match="diff"):
        await ApprovalService.propose_change(
            PendingChangeCreate(
                agent="github_agent",
                entity_type="project",
                diff={},
                ai_rationale="Found new repository",
            )
        )


@pytest.mark.asyncio
async def test_valid_proposal_queued_without_live_mutation() -> None:
    """Verifies that propose_change queues the change with null decision."""
    proposal = PendingChangeCreate(
        agent="github_agent",
        entity_type="project",
        diff={"title": "NOVA OS", "tech_stack": ["FastAPI", "Next.js"]},
        ai_rationale="Analyzed repository README and package dependencies.",
    )
    result = await ApprovalService.propose_change(proposal)
    assert result["agent"] == "github_agent"
    assert result["decision"] is None


@pytest.mark.asyncio
async def test_rejected_change_never_mutates_live_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    """CRITICAL INVARIANT: Rejections never mutate live tables or trigger revalidation."""
    store = _SharedStore()
    pending = _seed_pending(store)
    session = _TransactionalSession(store)
    revalidated = False

    async def fake_revalidate(_paths):
        nonlocal revalidated
        revalidated = True
        return {}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    result = await ApprovalService.review_change(pending.id, ReviewChangeRequest(decision="rejected"), db=session)

    assert result["decision"] == "rejected"
    assert result["live_tables_mutated"] is False
    assert pending.decision == "rejected"
    assert len(store.projects) == 0
    assert revalidated is False


@pytest.mark.asyncio
async def test_approved_change_signals_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Approvals mutate the live Project table, mark decision approved, and trigger ISR."""
    store = _SharedStore()
    pending = _seed_pending(store)
    session = _TransactionalSession(store)
    revalidated_paths: list[str] = []

    async def fake_revalidate(paths):
        revalidated_paths.extend(paths)
        return {p: True for p in paths}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    result = await ApprovalService.review_change(pending.id, ReviewChangeRequest(decision="approved"), db=session)

    assert result["decision"] == "approved"
    assert result["live_tables_mutated"] is True
    assert pending.decision == "approved"
    assert len(store.projects) == 1
    proj = next(iter(store.projects.values()))
    assert proj.status == "published"
    assert proj.title == "NOVA OS"
    assert revalidated_paths == ["/", "/projects", "/projects/nova-os"]


@pytest.mark.asyncio
async def test_missing_proposal_raises_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nonexistent change_id must raise PendingChangeNotFoundError and never return success."""
    store = _SharedStore()
    session = _TransactionalSession(store)
    revalidated = False

    async def fake_revalidate(_paths):
        nonlocal revalidated
        revalidated = True
        return {}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    with pytest.raises(PendingChangeNotFoundError):
        await ApprovalService.review_change(uuid.uuid4(), ReviewChangeRequest(decision="approved"), db=session)

    assert session.commit_calls == 0
    assert len(store.projects) == 0
    assert revalidated is False


@pytest.mark.asyncio
async def test_missing_target_project_raises_not_found_and_preserves_pending() -> None:
    """Approving a proposal for a missing target Project must fail and keep pending decision=None."""
    store = _SharedStore()
    missing_project_id = uuid.uuid4()
    pending = _seed_pending(store, entity_id=missing_project_id)
    session = _TransactionalSession(store)

    with pytest.raises(TargetEntityNotFoundError):
        await ApprovalService.review_change(pending.id, ReviewChangeRequest(decision="approved"), db=session)

    assert pending.decision is None
    assert session.rollback_calls == 1
    assert session.commit_calls == 0


@pytest.mark.asyncio
async def test_duplicate_review_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Already approved or rejected proposals cannot be reviewed a second time."""
    store = _SharedStore()
    approved_pending = _seed_pending(store, decision="approved")
    rejected_pending = _seed_pending(store, decision="rejected")
    session = _TransactionalSession(store)

    async def fake_revalidate(_paths):
        return {}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    with pytest.raises(DuplicateReviewError):
        await ApprovalService.review_change(approved_pending.id, ReviewChangeRequest(decision="approved"), db=session)

    with pytest.raises(DuplicateReviewError):
        await ApprovalService.review_change(rejected_pending.id, ReviewChangeRequest(decision="rejected"), db=session)

    assert approved_pending.decision == "approved"
    assert rejected_pending.decision == "rejected"
    assert session.commit_calls == 0


@pytest.mark.asyncio
async def test_cannot_change_existing_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    """Approved proposals cannot be changed to rejected, and rejected cannot be changed to approved."""
    store = _SharedStore()
    approved_pending = _seed_pending(store, decision="approved")
    rejected_pending = _seed_pending(store, decision="rejected")
    session = _TransactionalSession(store)

    async def fake_revalidate(_paths):
        return {}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    with pytest.raises(DuplicateReviewError):
        await ApprovalService.review_change(approved_pending.id, ReviewChangeRequest(decision="rejected"), db=session)

    with pytest.raises(DuplicateReviewError):
        await ApprovalService.review_change(rejected_pending.id, ReviewChangeRequest(decision="approved"), db=session)

    assert approved_pending.decision == "approved"
    assert rejected_pending.decision == "rejected"
    assert len(store.projects) == 0


@pytest.mark.asyncio
async def test_unsupported_entity_type_rejected_without_changing_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unsupported entity types must be rejected without mutating decision or live tables."""
    store = _SharedStore()
    cert_pending = _seed_pending(store, entity_type="certificate", diff={"title": "AWS Certified"})
    session = _TransactionalSession(store)
    revalidated = False

    async def fake_revalidate(_paths):
        nonlocal revalidated
        revalidated = True
        return {}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    with pytest.raises(UnsupportedEntityTypeError):
        await ApprovalService.review_change(cert_pending.id, ReviewChangeRequest(decision="approved"), db=session)

    assert cert_pending.decision is None
    assert cert_pending.reviewed_at is None
    assert session.commit_calls == 0
    assert revalidated is False

    with pytest.raises(UnsupportedEntityTypeError):
        await ApprovalService.review_change(cert_pending.id, ReviewChangeRequest(decision="rejected"), db=session)

    assert cert_pending.decision is None


@pytest.mark.asyncio
async def test_protected_fields_cannot_be_modified_by_diff_or_patch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Primary keys, timestamps, embeddings, relationships, and status are protected from diff/patch."""
    store = _SharedStore()
    original_id = uuid.uuid4()
    original_updated_at = datetime(2025, 1, 1, tzinfo=UTC)
    existing_project = Project(
        id=original_id,
        slug="original-slug",
        title="Original Title",
        source="github",
        status="draft",
        updated_at=original_updated_at,
        embedding=[0.1, 0.2],
    )
    sentinel_skill = ProjectSkill(project_id=original_id, skill_id=uuid.uuid4())
    existing_project.skills = [sentinel_skill]
    store.projects[original_id] = existing_project

    pending = _seed_pending(
        store,
        entity_id=original_id,
        diff={
            "id": uuid.uuid4(),
            "title": "AI Updated Title",
            "status": "draft",
            "updated_at": datetime(1999, 1, 1, tzinfo=UTC),
            "embedding": [9.9],
            "skills": [],
            "nonexistent_attr": "ignored",
        },
    )
    session = _TransactionalSession(store)

    async def fake_revalidate(_paths):
        return {}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    result = await ApprovalService.review_change(
        pending.id,
        ReviewChangeRequest(
            decision="edited_then_approved",
            patch={
                "id": uuid.uuid4(),
                "status": "archived",
                "short_description": "Allowed patch field",
                "updated_at": datetime(2000, 1, 1, tzinfo=UTC),
            },
        ),
        db=session,
    )

    assert result["live_tables_mutated"] is True
    assert existing_project.id == original_id
    assert existing_project.updated_at == original_updated_at
    assert existing_project.embedding == [0.1, 0.2]
    assert existing_project.skills == [sentinel_skill]
    assert existing_project.status == "published"
    assert existing_project.title == "AI Updated Title"
    assert existing_project.short_description == "Allowed patch field"
    assert not hasattr(existing_project, "nonexistent_attr")
    assert set(result["final_diff"].keys()) == {"title", "short_description"}


@pytest.mark.asyncio
async def test_failed_project_mutation_rolls_back_and_keeps_proposal_unapproved(monkeypatch: pytest.MonkeyPatch) -> None:
    """If project mutation/flush fails, transaction rolls back, proposal remains unapproved, and ISR is skipped."""
    store = _SharedStore()
    pending = _seed_pending(store)
    session = _TransactionalSession(store, fail_on_flush=RuntimeError("unique violation on projects.slug"))
    revalidated = False

    async def fake_revalidate(_paths):
        nonlocal revalidated
        revalidated = True
        return {}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    with pytest.raises(RuntimeError, match="unique violation"):
        await ApprovalService.review_change(pending.id, ReviewChangeRequest(decision="approved"), db=session)

    assert pending.decision is None
    assert pending.reviewed_at is None
    assert session.rollback_calls == 1
    assert session.commit_calls == 0
    assert len(store.projects) == 0
    assert revalidated is False


@pytest.mark.asyncio
async def test_concurrent_reviews_use_row_lock_and_only_one_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent review requests lock the row; only one applies the change and the second raises DuplicateReviewError."""
    store = _SharedStore()
    pending = _seed_pending(store)
    session_a = _TransactionalSession(store)
    session_b = _TransactionalSession(store)

    async def fake_revalidate(_paths):
        return {}

    monkeypatch.setattr(knowledge_graph_service, "trigger_frontend_revalidation", fake_revalidate)

    outcomes = await asyncio.gather(
        ApprovalService.review_change(pending.id, ReviewChangeRequest(decision="approved"), db=session_a),
        ApprovalService.review_change(pending.id, ReviewChangeRequest(decision="approved"), db=session_b),
        return_exceptions=True,
    )

    successes = [o for o in outcomes if isinstance(o, dict)]
    errors = [o for o in outcomes if isinstance(o, Exception)]

    assert session_a.saw_for_update is True
    assert session_b.saw_for_update is True
    assert len(successes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], DuplicateReviewError)
    assert len(store.projects) == 1
    assert pending.decision == "approved"
