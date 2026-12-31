"""Tests for the v1 review queue scheduler."""

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import lms.audit.models  # noqa: F401  # register Base.metadata
import lms.evidence.models  # noqa: F401  # register Base.metadata
import lms.graphs.models  # noqa: F401  # register Base.metadata
import lms.learners.models  # noqa: F401  # register Base.metadata
import lms.llm.models  # noqa: F401  # register Base.metadata
import lms.prompts.models  # noqa: F401  # register Base.metadata
import lms.scheduling.models  # noqa: F401  # register Base.metadata
import lms.sources.models  # noqa: F401  # register Base.metadata
from lms.auth.login import require_authenticated_user
from lms.auth.models import User, utc_now
from lms.db.base import Base
from lms.db.session import get_session
from lms.evidence.models import Attempt, EvidenceRecord
from lms.evidence.repository import create_attempt, create_evidence_record
from lms.learners.models import Learner
from lms.main import create_app
from lms.scheduling import fsrs_engine
from lms.scheduling.models import QUEUE_STATUSES, REASON_CODES, ReviewQueueItem, ReviewSchedule
from lms.scheduling.repository import (
    complete_review_queue_item,
    count_review_queue_for_learner,
    create_review_queue_item,
    list_review_queue_for_learner,
)
from lms.scheduling.service import (
    SUCCESS_INTERVALS_DAYS,
    SchedulerSettings,
    _classify_signal,
    _conservative_signal,
    _success_interval_days,
    get_review_queue_overview,
    schedule_from_attempt,
    seed_new_learning_item,
)
from lms.settings import Settings, get_settings
from tests.knowledge_nodes import add_knowledge_nodes


def _make_attempt(
    session: Session,
    *,
    learner_id: str = "learner-1",
    prompt_id: str = "prompt-1",
    knowledge_node_id: str = "node-1",
    correctness: bool | None = True,
    normalized_score: float | None = None,
    confidence_rating: int | None = 4,
    support_level: str = "none",
    response_time_seconds: int | None = 30,
    response_metadata: dict[str, Any] | None = None,
) -> tuple[Attempt, EvidenceRecord]:
    """Create an Attempt with an EvidenceRecord matching the requested signal."""
    attempt = create_attempt(
        session,
        learner_id=learner_id,
        prompt_id=prompt_id,
        response_text="learner response",
        feedback={
            "goal": "goal",
            "observed_evidence": "obs",
            "next_action": "next",
        },
        response_metadata=response_metadata,
        confidence_rating=confidence_rating,
        support_level=support_level,
        evidence={
            "knowledge_node_id": knowledge_node_id,
            "evidence_kind": "observed",
            "correctness": correctness,
            "normalized_score": normalized_score,
            "response_time_seconds": response_time_seconds,
        },
    )
    evidence = attempt.evidence_records[0]
    return attempt, evidence


def test_successful_retrieval_schedules_future_review(db_session: Session) -> None:
    """A correct, confident retrieval schedules a future due-review item."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=True,
        normalized_score=0.95,
        confidence_rating=5,
        support_level="none",
    )
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)

    item = schedule_from_attempt(
        db_session,
        attempt=attempt,
        evidence_record=evidence,
        now=fixed_now,
    )
    db_session.commit()

    assert item.reason_code == "due-review"
    # FSRS sets the first interval from the warm tier's retention target
    # rather than a fixed ladder step; assert the behavior (a short, forward
    # first check inside the tier ceiling) instead of a literal day count.
    warm_cap = fsrs_engine.tier_policy(fsrs_engine.WARM).maximum_interval_days
    interval_days = (item.due_at - fixed_now).total_seconds() / 86400
    assert 0 < interval_days <= warm_cap
    assert interval_days < 14, "a first successful review should come back soon"
    assert item.priority == 0.4
    assert "Next check" in item.reason_explanation
    assert item.source_attempt_id == attempt.id
    assert item.source_evidence_record_id == evidence.id
    assert item.decision_log["rule"] == "fsrs-warm-review"
    assert item.decision_log["signal"] == "success"
    assert item.decision_log["inputs"]["correctness"] is True
    fsrs_state = item.decision_log["fsrs_state"]
    assert fsrs_state["retention_tier"] == fsrs_engine.WARM
    assert fsrs_state["stability"] is not None and fsrs_state["stability"] > 0
    assert fsrs_state["review_count"] == 1


def test_failed_retrieval_creates_remediation_item(db_session: Session) -> None:
    """A failed retrieval creates an immediate remediation queue item."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=False,
        normalized_score=0.1,
        confidence_rating=2,
    )
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)

    item = schedule_from_attempt(
        db_session,
        attempt=attempt,
        evidence_record=evidence,
        now=fixed_now,
    )
    db_session.commit()

    assert item.reason_code == "remediation"
    assert item.due_at == fixed_now
    assert item.priority == 0.9
    assert "remediation" in item.reason_explanation.lower()
    assert item.decision_log["rule"] == "failure-immediate-remediation"
    assert item.decision_log["signal"] == "fail"


def test_low_confidence_success_shortens_interval(db_session: Session) -> None:
    """A correct answer with low confidence schedules a short follow-up review."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=True,
        normalized_score=0.9,
        confidence_rating=2,
    )
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)

    item = schedule_from_attempt(
        db_session,
        attempt=attempt,
        evidence_record=evidence,
        now=fixed_now,
    )

    assert item.reason_code == "due-review"
    assert item.due_at == fixed_now + timedelta(days=1)
    assert item.priority == 0.7
    assert item.decision_log["signal"] == "low-confidence-success"
    assert "confidence=2/5" in item.reason_explanation


def test_support_use_treated_as_low_confidence(db_session: Session) -> None:
    """Using a hint or reference counts as a low-confidence signal."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=True,
        normalized_score=0.92,
        confidence_rating=5,
        support_level="hint",
    )

    item = schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence)

    assert item.reason_code == "due-review"
    assert item.decision_log["signal"] == "low-confidence-success"
    assert "support=hint" in item.reason_explanation


def test_success_ramp_extends_after_prior_completions(db_session: Session) -> None:
    """Each completed prior review steps the success interval up the v1 ramp."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=True,
        normalized_score=0.95,
        confidence_rating=5,
    )
    start = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    first = schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence, now=start)
    first.status = "completed"
    db_session.flush()
    first_interval = (first.due_at - start).total_seconds() / 86400

    attempt_two, evidence_two = _make_attempt(
        db_session,
        learner_id=attempt.learner_id,
        knowledge_node_id=evidence.knowledge_node_id,
        prompt_id="prompt-2",
        correctness=True,
        normalized_score=0.95,
        confidence_rating=5,
    )
    # FSRS grows stability from time actually elapsed, so the second review
    # happens when the first one came due. (Reviewing twice in the same
    # instant legitimately does NOT extend the interval — that is the model
    # refusing to reward cramming, and the v1 ladder could not express it.)
    second_now = first.due_at
    second = schedule_from_attempt(
        db_session,
        attempt=attempt_two,
        evidence_record=evidence_two,
        now=second_now,
    )
    second_interval = (second.due_at - second_now).total_seconds() / 86400
    assert second_interval > first_interval, "a second on-time success must extend the interval"
    assert second.decision_log["rule"] == "fsrs-warm-review"
    assert second.decision_log["fsrs_state"]["review_count"] == 2


def test_seed_new_learning_item_creates_pending_entry(db_session: Session) -> None:
    """The new-learning seed helper creates an immediately-due item."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    item = seed_new_learning_item(
        db_session,
        learner_id="learner-9",
        knowledge_node_id="node-9",
        now=fixed_now,
    )
    db_session.commit()

    assert item.reason_code == "new-learning"
    assert item.status == "pending"
    assert item.due_at == fixed_now
    assert item.decision_log["rule"] == "seed-new-learning"


def test_list_review_queue_orders_by_due_then_priority(db_session: Session) -> None:
    """Queue listing returns pending items sorted by due_at then priority."""
    attempt_a, evidence_a = _make_attempt(
        db_session,
        learner_id="learner-x",
        knowledge_node_id="node-a",
        prompt_id="prompt-a",
        correctness=False,
        normalized_score=0.0,
    )
    attempt_b, evidence_b = _make_attempt(
        db_session,
        learner_id="learner-x",
        knowledge_node_id="node-b",
        prompt_id="prompt-b",
        correctness=True,
        normalized_score=0.95,
        confidence_rating=5,
    )
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    schedule_from_attempt(db_session, attempt=attempt_a, evidence_record=evidence_a, now=fixed_now)
    schedule_from_attempt(db_session, attempt=attempt_b, evidence_record=evidence_b, now=fixed_now)
    add_knowledge_nodes(db_session, "node-a", "node-b")
    db_session.commit()

    items = list_review_queue_for_learner(db_session, learner_id="learner-x", scope="personal")
    assert [item.reason_code for item in items] == ["remediation", "due-review"]


def test_reason_explanations_are_plain_language(db_session: Session) -> None:
    """Every emitted reason carries a human-readable explanation string."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=True,
        normalized_score=0.95,
        confidence_rating=5,
    )
    item = schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence)
    assert isinstance(item.reason_explanation, str)
    assert len(item.reason_explanation.split()) >= 4
    assert item.reason_explanation == item.reason_explanation.strip()


def test_decision_log_captures_inputs_and_output(db_session: Session) -> None:
    """The decision log records inputs and outputs for Inspect display."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=True,
        normalized_score=0.95,
        confidence_rating=5,
    )
    item = schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence)
    log = item.decision_log
    assert set(log.keys()) >= {"rule", "signal", "inputs", "output"}
    assert log["inputs"]["evidence_record_id"] == evidence.id
    assert log["inputs"]["attempt_id"] == attempt.id
    assert log["output"]["reason_code"] == item.reason_code


@pytest.mark.parametrize(
    ("reason_code", "status", "constraint"),
    [
        ("not-a-real-code", "pending", "reason_code_valid"),
        ("due-review", "not-a-real-status", "status_valid"),
    ],
)
def test_queue_item_check_constraints_reject_invalid_state(
    db_session: Session, reason_code: str, status: str, constraint: str
) -> None:
    """The reason_code and status check constraints reject unknown values."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    with pytest.raises(IntegrityError, match=constraint):
        db_session.add(
            ReviewQueueItem(
                learner_id="learner-z",
                knowledge_node_id="node-z",
                reason_code=reason_code,
                status=status,
                reason_explanation="bad",
                due_at=fixed_now,
                decision_log={"rule": "test"},
            )
        )
        db_session.flush()


@pytest.mark.parametrize(
    ("invalid", "message"),
    [
        ({"reason_code": "invalid"}, "unknown reason_code"),
        ({"reason_code": ""}, "unknown reason_code"),
        ({"status": "invalid"}, "unknown status"),
        ({"status": ""}, "unknown status"),
        ({"priority": -0.1}, "priority must be a finite float"),
        ({"priority": 1.5}, "priority must be a finite float"),
        ({"priority": float("nan")}, "priority must be a finite float"),
        ({"priority": float("inf")}, "priority must be a finite float"),
        ({"priority": float("-inf")}, "priority must be a finite float"),
        ({"priority": None}, "priority must be a finite float"),
        ({"priority": "0.5"}, "priority must be a finite float"),
        ({"priority": "invalid"}, "priority must be a finite float"),
    ],
)
def test_queue_repository_rejects_invalid_values_without_rollback(
    db_session: Session, invalid: dict[str, Any], message: str
) -> None:
    """Bad input leaves existing work intact and the session usable."""
    arguments: dict[str, Any] = {
        "learner_id": "learner-validation",
        "knowledge_node_id": "node-validation",
        "reason_code": "due-review",
        "reason_explanation": "Review is due.",
        "due_at": utc_now(),
        "decision_log": {"rule": "test"},
    }
    add_knowledge_nodes(db_session, "node-validation")
    existing = create_review_queue_item(db_session, **arguments)
    with pytest.raises(ValueError, match=message):
        create_review_queue_item(db_session, **(arguments | invalid))

    assert db_session.is_active
    assert not db_session.new
    assert not db_session.dirty
    assert list_review_queue_for_learner(
        db_session, learner_id="learner-validation", scope="personal"
    ) == [existing]
    valid = create_review_queue_item(db_session, **arguments)
    db_session.commit()
    db_session.refresh(existing)
    db_session.refresh(valid)
    assert existing.decision_log == {"rule": "test"}
    assert (
        count_review_queue_for_learner(
            db_session, learner_id="learner-validation", scope="personal"
        )
        == 2
    )


@pytest.mark.parametrize("reason_code", REASON_CODES)
@pytest.mark.parametrize("status", QUEUE_STATUSES)
@pytest.mark.parametrize("priority", [0.0, 0.5, 1.0])
def test_queue_repository_accepts_supported_values(
    db_session: Session, reason_code: str, status: str, priority: float
) -> None:
    """Every supported enum and both priority endpoints remain persistable."""
    item = create_review_queue_item(
        db_session,
        learner_id="learner-valid",
        knowledge_node_id="node-valid",
        reason_code=reason_code,
        status=status,
        priority=priority,
        reason_explanation="Valid queue input.",
        due_at=utc_now(),
        decision_log={"rule": "test"},
    )
    db_session.commit()
    db_session.refresh(item)
    assert (item.reason_code, item.status, item.priority) == (reason_code, status, priority)


def test_alembic_upgrade_head_creates_review_queue_items_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgrading to head should materialize the review_queue_items table."""
    db_path = tmp_path / "migration.db"
    db_url = f"sqlite:///{db_path}"

    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    config = Config("alembic.ini")

    command.upgrade(config, "head")

    engine = create_engine(db_url, future=True)
    try:
        tables = set(inspect(engine).get_table_names())
        review_queue_columns = {
            column["name"] for column in inspect(engine).get_columns("review_queue_items")
        }
    finally:
        engine.dispose()

    assert "review_queue_items" in tables
    assert {
        "id",
        "learner_id",
        "knowledge_node_id",
        "reason_code",
        "reason_explanation",
        "due_at",
        "priority",
        "status",
        "source_attempt_id",
        "source_evidence_record_id",
        "decision_log",
        "created_at",
        "updated_at",
    } <= review_queue_columns


def test_review_queue_endpoint_returns_items_with_reasons() -> None:
    """The GET /learners/{id}/review-queue endpoint returns reason codes + explanations."""
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    session = session_factory()
    try:
        attempt, evidence = _make_attempt(
            session,
            learner_id="learner-api",
            knowledge_node_id="node-api",
            correctness=False,
            normalized_score=0.0,
        )
        schedule_from_attempt(session, attempt=attempt, evidence_record=evidence)
        for index in range(3):
            create_review_queue_item(
                session,
                learner_id="learner-api",
                knowledge_node_id=f"completed-node-{index}",
                reason_code="due-review",
                reason_explanation="completed review",
                due_at=utc_now() + timedelta(minutes=index),
                decision_log={"rule": "test-completed"},
                priority=0.5,
                status="completed",
            )
        add_knowledge_nodes(session, "node-api", *(f"completed-node-{i}" for i in range(3)))
        session.commit()
    finally:
        session.close()

    def override_session() -> Generator[Session]:
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    app = create_app(enable_local_identity_routes=False)
    app.dependency_overrides[get_session] = override_session
    client = TestClient(app)

    try:
        response = client.get("/learners/learner-api/review-queue")
        assert response.status_code == 200
        payload = response.json()
        assert payload["learner_id"] == "learner-api"
        assert payload["backlog_total"] == 1
        assert payload["returned_count"] == 1
        assert "obligation score" in payload["backlog_note"]
        assert len(payload["items"]) == 1
        entry = payload["items"][0]
        assert entry["reason_code"] == "remediation"
        assert isinstance(entry["reason_explanation"], str)
        assert entry["learner_id"] == "learner-api"
        assert entry["knowledge_node_id"] == "node-api"
        assert entry["status"] == "pending"

        entry_id = entry["id"]
        with session_factory() as verify_session:
            stored_entry = verify_session.get(ReviewQueueItem, entry_id)
            assert stored_entry is not None
            assert stored_entry.decision_log.get("events") is None

        empty = client.get("/learners/no-such-learner/review-queue")
        assert empty.status_code == 200
        assert empty.json()["items"] == []

        completed = client.get(
            "/learners/learner-api/review-queue",
            params={"status": "completed", "limit": 2},
        )
        assert completed.status_code == 200
        completed_payload = completed.json()
        assert completed_payload["backlog_total"] == 3
        assert completed_payload["returned_count"] == 2
        assert len(completed_payload["items"]) == 2
    finally:
        client.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.mark.parametrize("auth_required", [True, False])
@pytest.mark.parametrize("learner_kind", ["own", "foreign", "missing"])
def test_complete_review_queue_ownership(
    db_session: Session, auth_required: bool, learner_kind: str
) -> None:
    """Deployed denials hide existence and preserve state; dev fixtures still work."""
    user = User(id="completion-user", username="completion-user", display_name="Current")
    other = User(id="other-user", username="other-user", display_name="Other")
    db_session.add_all([user, other])
    if learner_kind != "missing":
        db_session.add(
            Learner(
                id="completion-learner",
                user_id=user.id if learner_kind == "own" else other.id,
                display_name="Completion learner",
            )
        )
    item = create_review_queue_item(
        db_session,
        learner_id="completion-learner",
        knowledge_node_id="completion-node",
        reason_code="due-review",
        reason_explanation="Complete this review.",
        due_at=utc_now(),
        decision_log={"rule": "test"},
    )
    schedule = ReviewSchedule(
        learner_id=item.learner_id,
        knowledge_node_id=item.knowledge_node_id,
        review_queue_item_id=item.id,
        reason_code=item.reason_code,
        due_at=item.due_at,
        policy_version="test",
    )
    db_session.add(schedule)
    db_session.commit()
    item_id = item.id

    request_session_factory = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)

    def override_session() -> Generator[Session]:
        with request_session_factory() as request_session:
            yield request_session

    app = create_app(enable_local_identity_routes=False)
    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_settings] = lambda: Settings(auth_required=auth_required)
    app.dependency_overrides[require_authenticated_user] = lambda: user
    with TestClient(app) as client:
        missing = client.post("/review-queue/missing-item/complete")
        assert missing.status_code == 404
        response = client.post(f"/review-queue/{item_id}/complete")
        denied = auth_required and learner_kind != "own"
        assert response.status_code == (404 if denied else 200), response.text
        db_session.refresh(item)
        db_session.refresh(schedule)
        if denied:
            assert response.json() == missing.json() == {"detail": "Learner resource not found."}
            assert item.status == "pending"
            assert item.decision_log == {"rule": "test"}
            assert schedule.schedule_state == "scheduled"
        else:
            assert response.json()["status"] == item.status == "completed"
            assert schedule.schedule_state == "completed"
            assert item.decision_log["events"][0]["actor_id"] == user.id
            repeat = client.post(f"/review-queue/{item_id}/complete")
            assert repeat.status_code == 200
            db_session.refresh(item)
            assert len(item.decision_log["events"]) == 1


def test_review_queue_item_table_constraints_block_bad_priority(db_session: Session) -> None:
    """Priority out of unit interval is rejected by the check constraint."""
    item = ReviewQueueItem(
        learner_id="learner-y",
        knowledge_node_id="node-y",
        reason_code="due-review",
        reason_explanation="ok",
        due_at=utc_now(),
        priority=1.5,
        decision_log={"rule": "test"},
    )
    db_session.add(item)
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_success_interval_clamps_negative_prior_successes() -> None:
    """Negative prior_successes is treated as zero."""
    assert _success_interval_days(-1) == _success_interval_days(0)


def test_success_interval_caps_at_max_ramp() -> None:
    """Prior successes beyond the ramp length returns the last interval."""
    beyond = len(SUCCESS_INTERVALS_DAYS) + 5
    assert _success_interval_days(beyond) == SUCCESS_INTERVALS_DAYS[-1]


def test_classify_signal_fail_via_normalized_score_only() -> None:
    """A low normalized score with no explicit correctness flag returns 'fail'."""
    signal = _classify_signal(
        correctness=None,
        normalized_score=0.2,
        confidence_rating=5,
        support_level="none",
    )
    assert signal == "fail"


def test_classify_signal_low_confidence_via_score_below_threshold() -> None:
    """A passing score below the success threshold triggers low-confidence-success."""
    signal = _classify_signal(
        correctness=None,
        normalized_score=0.7,
        confidence_rating=None,
        support_level="none",
    )
    assert signal == "low-confidence-success"


def test_classify_signal_fallback_low_confidence_no_score() -> None:
    """When correctness is unknown and no score, falls back to low-confidence-success."""
    signal = _classify_signal(
        correctness=None,
        normalized_score=None,
        confidence_rating=None,
        support_level="none",
    )
    assert signal == "low-confidence-success"


def test_low_confidence_decision_includes_score_in_reasons(db_session: Session) -> None:
    """Low score without explicit failure populates normalized_score reason."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=None,
        normalized_score=0.7,
        confidence_rating=None,
        support_level="none",
    )
    item = schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence)
    assert item.decision_log["signal"] == "low-confidence-success"
    assert "normalized_score=0.70" in item.reason_explanation


def test_low_confidence_decision_no_reason_details_uses_fallback(db_session: Session) -> None:
    """When signal is low-confidence but no specific reason is derivable, a fallback phrase is used."""
    attempt = create_attempt(
        db_session,
        learner_id="learner-fb",
        prompt_id="prompt-fb",
        response_text="answer",
        feedback={"goal": "g", "observed_evidence": "o", "next_action": "n"},
        confidence_rating=None,
        support_level="none",
    )
    evidence = create_evidence_record(
        db_session,
        learner_id="learner-fb",
        knowledge_node_id="node-fb",
        attempt_id=attempt.id,
        correctness=None,
        normalized_score=None,
        confidence_rating=None,
        support_level="none",
    )
    item = schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence)
    assert item.decision_log["signal"] == "low-confidence-success"
    assert "low-confidence signal" in item.reason_explanation


def test_schedule_from_attempt_rejects_mismatched_evidence(db_session: Session) -> None:
    """schedule_from_attempt raises ValueError when evidence belongs to a different attempt."""
    attempt_a, evidence_a = _make_attempt(db_session, learner_id="la", prompt_id="pa")
    attempt_b, _ = _make_attempt(
        db_session, learner_id="la", prompt_id="pb", knowledge_node_id="node-b"
    )
    with pytest.raises(ValueError, match="does not belong to attempt"):
        schedule_from_attempt(db_session, attempt=attempt_b, evidence_record=evidence_a)


def test_schedule_from_attempt_rejects_none_evidence_record(db_session: Session) -> None:
    """schedule_from_attempt raises ValueError when evidence_record is None."""
    attempt, _ = _make_attempt(db_session, learner_id="learner-none", prompt_id="prompt-none")
    with pytest.raises(ValueError, match="requires an evidence_record"):
        schedule_from_attempt(db_session, attempt=attempt, evidence_record=None)


def test_list_review_queue_returns_all_statuses_when_status_is_none(
    db_session: Session,
) -> None:
    """list_review_queue_for_learner with status=None returns items of any status."""
    attempt_a, evidence_a = _make_attempt(
        db_session,
        learner_id="learner-ns",
        knowledge_node_id="node-ns-a",
        prompt_id="prompt-ns-a",
        correctness=False,
        normalized_score=0.0,
    )
    attempt_b, evidence_b = _make_attempt(
        db_session,
        learner_id="learner-ns",
        knowledge_node_id="node-ns-b",
        prompt_id="prompt-ns-b",
        correctness=True,
        normalized_score=0.95,
        confidence_rating=5,
    )
    item_a = schedule_from_attempt(db_session, attempt=attempt_a, evidence_record=evidence_a)
    item_b = schedule_from_attempt(db_session, attempt=attempt_b, evidence_record=evidence_b)
    item_a.status = "completed"
    add_knowledge_nodes(db_session, "node-ns-a", "node-ns-b")
    db_session.flush()

    all_items = list_review_queue_for_learner(
        db_session, learner_id="learner-ns", scope="personal", status=None
    )
    pending_only = list_review_queue_for_learner(
        db_session, learner_id="learner-ns", scope="personal", status="pending"
    )

    assert len(all_items) == 2
    assert {i.id for i in all_items} == {item_a.id, item_b.id}
    assert len(pending_only) == 1
    assert pending_only[0].id == item_b.id


def test_filtered_review_queue_backlog_total_counts_beyond_limit(
    db_session: Session,
) -> None:
    """Filtered queue responses count all matching rows, not only the page returned."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    for index in range(3):
        seed_new_learning_item(
            db_session,
            learner_id="learner-completed",
            knowledge_node_id=f"node-{index}",
            now=fixed_now + timedelta(minutes=index),
        ).status = "completed"
    add_knowledge_nodes(db_session, *(f"node-{index}" for index in range(3)))
    db_session.commit()

    assert (
        count_review_queue_for_learner(
            db_session,
            learner_id="learner-completed",
            scope="personal",
            status="completed",
        )
        == 3
    )


def test_decision_log_includes_fsrs_rating_for_successful_retrieval(db_session: Session) -> None:
    """The decision log carries the FSRS adapter rating so Inspect can audit it."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=True,
        normalized_score=0.95,
        confidence_rating=5,
    )
    item = schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence)
    log = item.decision_log
    assert "fsrs_rating" in log
    fsrs = log["fsrs_rating"]
    assert set(fsrs.keys()) >= {"label", "value", "rule_id", "scheduling_included"}
    assert fsrs["label"] in ("again", "hard", "good", "easy", "excluded")
    assert fsrs["scheduling_included"] is True
    # High-confidence unsupported correct answer should be good or easy
    assert fsrs["label"] in ("good", "easy")


def test_fsrs_conservative_blend_keeps_low_confidence_signal(db_session: Session) -> None:
    """High score with low confidence: FSRS partial-at-mastery is overridden conservatively."""
    attempt, evidence = _make_attempt(
        db_session,
        correctness=True,
        normalized_score=0.92,
        confidence_rating=2,  # low confidence
        support_level="none",
    )
    item = schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence)
    # Even though score >= 0.85, low confidence must shorten the interval
    assert item.decision_log["signal"] == "low-confidence-success"
    assert item.decision_log["fsrs_rating"]["value"] == 2
    assert item.decision_log["fsrs_rating"]["rule_id"] == "supported-or-low-confidence-correct"
    assert item.due_at == item.created_at + timedelta(days=1) or item.priority == 0.7


def test_conservative_signal_helper() -> None:
    """_conservative_signal returns the lower-severity signal of the two."""
    assert _conservative_signal("fail", "success") == "fail"
    assert _conservative_signal("success", "low-confidence-success") == "low-confidence-success"
    assert _conservative_signal("low-confidence-success", "fail") == "fail"
    assert _conservative_signal("success", "success") == "success"


def test_schedule_from_attempt_rejects_unlinked_evidence(db_session: Session) -> None:
    """schedule_from_attempt requires evidence to be linked to the attempt."""
    attempt, _ = _make_attempt(db_session, learner_id="learner-linked", prompt_id="prompt-linked")
    evidence = create_evidence_record(
        db_session,
        learner_id=attempt.learner_id,
        knowledge_node_id="node-unlinked",
        attempt_id=None,
        correctness=True,
        normalized_score=0.95,
        confidence_rating=5,
        support_level="none",
    )

    with pytest.raises(ValueError, match="does not belong to attempt"):
        schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence)


def _seed_mixed_scope_queue(session: Session) -> dict[str, list[str]]:
    """One learner with pending and completed items in both ownership scopes."""
    learner_id = "learner-scope"
    add_knowledge_nodes(session, "personal-node-1", "personal-node-2", scope="personal")
    add_knowledge_nodes(
        session, "institutional-node-1", "institutional-node-2", scope="institutional"
    )
    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    pending: dict[str, list[str]] = {"personal": [], "institutional": []}
    # Institutional items are due first so a scope-blind daily_cap=1 slice would pick one.
    for index, (node_id, scope, status) in enumerate(
        [
            ("institutional-node-1", "institutional", "pending"),
            ("institutional-node-2", "institutional", "completed"),
            ("personal-node-1", "personal", "pending"),
            ("personal-node-2", "personal", "completed"),
        ]
    ):
        item = create_review_queue_item(
            session,
            learner_id=learner_id,
            knowledge_node_id=node_id,
            reason_code="due-review",
            reason_explanation=f"{scope} review",
            due_at=base + timedelta(minutes=index),
            decision_log={"rule": "test-scope"},
            status=status,
        )
        if status == "pending":
            pending[scope].append(item.id)
    session.commit()
    return pending


@pytest.mark.parametrize("scope", ["personal", "institutional"])
def test_list_and_count_review_queue_are_scope_pure(db_session: Session, scope: str) -> None:
    """List and count return only the requested scope's nodes, pending or not."""
    pending = _seed_mixed_scope_queue(db_session)

    items = list_review_queue_for_learner(db_session, learner_id="learner-scope", scope=scope)
    all_items = list_review_queue_for_learner(
        db_session, learner_id="learner-scope", scope=scope, status=None
    )

    assert [item.id for item in items] == pending[scope]
    assert {item.knowledge_node_id.split("-node-")[0] for item in all_items} == {scope}
    assert len(all_items) == 2
    assert count_review_queue_for_learner(db_session, learner_id="learner-scope", scope=scope) == 1
    assert (
        count_review_queue_for_learner(
            db_session, learner_id="learner-scope", scope=scope, status=None
        )
        == 2
    )


@pytest.mark.parametrize("scope", ["personal", "institutional"])
def test_review_queue_overview_backlog_and_cap_are_scope_pure(
    db_session: Session, scope: str
) -> None:
    """backlog_total and the daily_cap=1 slice never include the other scope."""
    pending = _seed_mixed_scope_queue(db_session)

    overview = get_review_queue_overview(
        db_session,
        learner_id="learner-scope",
        scope=scope,
        settings=SchedulerSettings(daily_cap=1),
    )

    assert overview.backlog_total == 1
    assert overview.ownership_scope == scope
    assert [item.id for item in overview.items] == pending[scope]


def test_review_queue_reads_require_scope(db_session: Session) -> None:
    """Omitting scope is a TypeError; an unknown scope is a ValueError, not an empty read."""
    _seed_mixed_scope_queue(db_session)

    with pytest.raises(TypeError):
        list_review_queue_for_learner(db_session, learner_id="learner-scope")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        count_review_queue_for_learner(db_session, learner_id="learner-scope")  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="unknown ownership scope"):
        list_review_queue_for_learner(
            db_session, learner_id="learner-scope", scope="firm"  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="unknown ownership scope"):
        count_review_queue_for_learner(
            db_session, learner_id="learner-scope", scope="firm"  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="unknown ownership scope"):
        get_review_queue_overview(
            db_session, learner_id="learner-scope", scope="firm"  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("scope", ["personal", "institutional"])
def test_review_queue_reads_exclude_items_without_a_node(db_session: Session, scope: str) -> None:
    """An item whose KnowledgeNode is missing belongs to no scope, so no scoped read sees it."""
    pending = _seed_mixed_scope_queue(db_session)
    orphan = create_review_queue_item(
        db_session,
        learner_id="learner-scope",
        knowledge_node_id="missing-node",
        reason_code="due-review",
        reason_explanation="orphan review",
        due_at=datetime(2026, 5, 1, 12, 0, 0, tzinfo=utc_now().tzinfo),
        decision_log={"rule": "test-scope"},
    )
    db_session.commit()

    items = list_review_queue_for_learner(db_session, learner_id="learner-scope", scope=scope)
    overview = get_review_queue_overview(
        db_session,
        learner_id="learner-scope",
        scope=scope,
        settings=SchedulerSettings(daily_cap=1),
    )

    assert [item.id for item in items] == pending[scope]
    assert orphan.id not in {item.id for item in items}
    assert count_review_queue_for_learner(db_session, learner_id="learner-scope", scope=scope) == 1
    assert overview.backlog_total == 1
    assert [item.id for item in overview.items] == pending[scope]


def _seed_due_review_items(
    session: Session,
    *,
    learner_id: str,
    count: int,
    fixed_now: datetime,
    scope: str = "personal",
    node_prefix: str = "cap-node",
) -> list[ReviewQueueItem]:
    """Seed ``count`` due-review items with distinct nodes."""
    node_ids = [f"{node_prefix}-{index}" for index in range(count)]
    add_knowledge_nodes(session, *node_ids, scope=scope)
    items = []
    for index, node_id in enumerate(node_ids):
        items.append(
            create_review_queue_item(
                session,
                learner_id=learner_id,
                knowledge_node_id=node_id,
                reason_code="due-review",
                reason_explanation=f"Review {index}",
                due_at=fixed_now - timedelta(minutes=count - index),
                decision_log={"rule": "test-cap"},
                priority=0.4,
            )
        )
    session.commit()
    return items


def test_review_queue_api_defaults_to_learner_daily_item_cap(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parameterless pending reads use the saved cap; limit is pagination only."""
    fixed_now = datetime(2026, 6, 1, 15, 0, 0, tzinfo=utc_now().tzinfo)
    learner = Learner(id="learner-cap-api", user_id="user-cap", display_name="Cap learner")
    learner.daily_item_cap = 3
    db_session.add(learner)
    _seed_due_review_items(db_session, learner_id=learner.id, count=5, fixed_now=fixed_now)
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: fixed_now)

    request_session_factory = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)

    def override_session() -> Generator[Session]:
        with request_session_factory() as request_session:
            yield request_session

    app = create_app(enable_local_identity_routes=False)
    app.dependency_overrides[get_session] = override_session
    with TestClient(app) as client:
        default_resp = client.get(f"/learners/{learner.id}/review-queue")
        assert default_resp.status_code == 200, default_resp.text
        default_payload = default_resp.json()
        assert default_payload["daily_cap"] == 3
        assert default_payload["returned_count"] == 3
        assert default_payload["backlog_total"] == 5
        assert len(default_payload["items"]) == 3

        paged_resp = client.get(f"/learners/{learner.id}/review-queue", params={"limit": 1})
        paged_payload = paged_resp.json()
        assert paged_payload["daily_cap"] == 3
        assert paged_payload["returned_count"] == 1
        assert len(paged_payload["items"]) == 1

        override_resp = client.get(f"/learners/{learner.id}/review-queue", params={"daily_cap": 2})
        override_payload = override_resp.json()
        assert override_payload["daily_cap"] == 2
        assert override_payload["returned_count"] == 2


def test_review_queue_api_respects_completions_and_next_local_day(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finishing today's allowance hides further due work until the next local day."""
    tz = utc_now().tzinfo
    day_one = datetime(2026, 6, 1, 18, 0, 0, tzinfo=tz)
    day_two = datetime(2026, 6, 2, 8, 0, 0, tzinfo=tz)
    learner = Learner(
        id="learner-cap-day",
        user_id="user-day",
        display_name="Day learner",
        daily_item_cap=3,
        timezone="UTC",
    )
    db_session.add(learner)
    items = _seed_due_review_items(db_session, learner_id=learner.id, count=5, fixed_now=day_one)
    monkeypatch.setattr("lms.auth.models.utc_now", lambda: day_one)
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: day_one)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: day_one)

    for item in items[:3]:
        complete_review_queue_item(db_session, review_queue_item_id=item.id, actor_id="user-day")
    db_session.commit()

    overview_same_day = get_review_queue_overview(
        db_session,
        learner_id=learner.id,
        scope="personal",
        settings=SchedulerSettings(daily_cap=3),
        now=day_one,
    )
    assert overview_same_day.daily_cap == 3
    assert overview_same_day.backlog_total == 2
    assert overview_same_day.items == []

    overview_next_day = get_review_queue_overview(
        db_session,
        learner_id=learner.id,
        scope="personal",
        settings=SchedulerSettings(daily_cap=3),
        now=day_two,
    )
    assert len(overview_next_day.items) == 2
    assert overview_next_day.backlog_total == 2


def test_review_queue_overview_includes_future_pending_in_backlog_only(
    db_session: Session,
) -> None:
    """Future-due pending rows count in backlog but do not use today's allowance."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    learner = Learner(
        id="learner-future", user_id="user-f", display_name="Future", daily_item_cap=2
    )
    db_session.add(learner)
    due = _seed_due_review_items(
        db_session, learner_id=learner.id, count=2, fixed_now=fixed_now, node_prefix="due"
    )
    future_node = "future-node"
    add_knowledge_nodes(db_session, future_node)
    create_review_queue_item(
        db_session,
        learner_id=learner.id,
        knowledge_node_id=future_node,
        reason_code="due-review",
        reason_explanation="Tomorrow",
        due_at=fixed_now + timedelta(days=1),
        decision_log={"rule": "test-cap"},
    )
    db_session.commit()

    overview = get_review_queue_overview(
        db_session,
        learner_id=learner.id,
        scope="personal",
        settings=SchedulerSettings(daily_cap=2),
        now=fixed_now,
    )
    assert overview.backlog_total == 3
    assert len(overview.items) == 2
    assert {item.id for item in overview.items} == {due[0].id, due[1].id}


def test_review_queue_cap_isolated_by_ownership_scope(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completions in one scope do not reduce the other scope's remaining allowance."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    learner = Learner(id="learner-scope-cap", user_id="user-sc", display_name="Scoped cap")
    learner.daily_item_cap = 1
    db_session.add(learner)
    personal = _seed_due_review_items(
        db_session,
        learner_id=learner.id,
        count=1,
        fixed_now=fixed_now,
        scope="personal",
        node_prefix="pers",
    )[0]
    institutional_nodes = ["inst-cap-node"]
    add_knowledge_nodes(db_session, *institutional_nodes, scope="institutional")
    institutional = create_review_queue_item(
        db_session,
        learner_id=learner.id,
        knowledge_node_id=institutional_nodes[0],
        reason_code="due-review",
        reason_explanation="Institutional",
        due_at=fixed_now,
        decision_log={"rule": "test-cap"},
    )
    db_session.commit()
    monkeypatch.setattr("lms.auth.models.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: fixed_now)

    complete_review_queue_item(db_session, review_queue_item_id=personal.id, actor_id="user-sc")
    db_session.commit()

    institutional_overview = get_review_queue_overview(
        db_session,
        learner_id=learner.id,
        scope="institutional",
        settings=SchedulerSettings(daily_cap=1),
        now=fixed_now,
    )
    assert len(institutional_overview.items) == 1
    assert institutional_overview.items[0].id == institutional.id
