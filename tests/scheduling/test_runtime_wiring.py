"""Runtime scheduler wiring tests for rubric-scored attempts."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import lms.feedback.scoring as scoring_module
from lms.auth.login import require_authenticated_user
from lms.auth.models import User, utc_now
from lms.db.base import Base
from lms.db.session import get_session
from lms.evidence.models import EvidenceRecord
from lms.evidence.repository import create_attempt
from lms.feedback.models import RubricScore
from lms.feedback.repository import create_rubric
from lms.feedback.scoring import score_attempt_with_rubric
from lms.graphs.repository import create_knowledge_node
from lms.learners.models import Learner
from lms.main import create_app
from lms.scheduling import service as scheduling_service
from lms.scheduling.card_state import advance_card_state
from lms.scheduling.models import (
    ReviewCardState,
    ReviewQueueItem,
    ReviewSchedule,
    SchedulerDecision,
)
from lms.scheduling.repository import (
    complete_review_queue_item,
    create_review_queue_item,
    list_review_schedules,
    list_scheduler_decisions,
)
from lms.scheduling.service import schedule_from_attempt, seed_new_learning_item
from lms.settings import Settings, get_settings
from tests.scheduling.test_review_queue import _make_attempt


def _aware(value: datetime) -> datetime:
    """SQLite hands back naive datetimes; normalize to UTC for arithmetic."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _seed_authenticated_rubric_attempt(
    session_factory: sessionmaker[Session],
    user: User,
    *,
    tag: str,
    confidence_rating: int = 5,
    support_level: str = "none",
) -> tuple[str, str, str, str, str]:
    """Create a learner-owned attempt and hundred-point rubric for HTTP scoring."""
    with session_factory() as session:
        if session.get(User, user.id) is None:
            session.add(user)
        learner_id = f"learner-band-{tag}"
        session.add(Learner(id=learner_id, user_id=user.id, display_name=learner_id))
        node = create_knowledge_node(
            session,
            title=f"Band test node {tag}",
            knowledge_type="conceptual",
            scope="personal",
            actor_id=user.id,
            status="published",
        )
        rubric = create_rubric(
            session,
            title=f"Band rubric {tag}",
            ownership_scope="personal",
            authoring_actor=user.id,
            knowledge_node_id=node.id,
            criteria=[
                {
                    "criterion_order": 1,
                    "description": "Unassisted retrieval quality.",
                    "max_points": 100,
                }
            ],
        )
        attempt = create_attempt(
            session,
            learner_id=learner_id,
            prompt_id=f"prompt-band-{tag}",
            response_text="Unassisted rubric response.",
            feedback={
                "goal": "Demonstrate mastery.",
                "observed_evidence": "Attempt submitted.",
                "next_action": "Await rubric score.",
            },
            confidence_rating=confidence_rating,
            support_level=support_level,
        )
        session.commit()
        return (
            learner_id,
            attempt.id,
            rubric.id,
            rubric.criteria[0].id,
            node.id,
        )


def test_seed_new_learning_item_persists_scope_for_repository_list_filters(
    db_session: Session,
) -> None:
    """Write path in service records ownership_scope; list queries filter via KnowledgeNode."""
    learner_id = "learner-scope-list"
    node_ids: dict[str, str] = {}
    for scope in ("personal", "institutional"):
        node = create_knowledge_node(
            db_session,
            title=f"{scope} seed node",
            knowledge_type="conceptual",
            scope=scope,
            actor_id="user:scope",
            status="published",
        )
        node_ids[scope] = node.id
        seed_new_learning_item(
            db_session,
            learner_id=learner_id,
            knowledge_node_id=node.id,
        )
    db_session.commit()

    for scope in ("personal", "institutional"):
        schedules = list_review_schedules(db_session, scope=scope, learner_id=learner_id, limit=10)
        assert len(schedules) == 1
        assert schedules[0].knowledge_node_id == node_ids[scope]
        assert schedules[0].ownership_scope == scope
        decisions = list_scheduler_decisions(
            db_session, scope=scope, learner_id=learner_id, limit=10
        )
        assert len(decisions) == 1
        assert decisions[0].knowledge_node_id == node_ids[scope]
        assert decisions[0].ownership_scope == scope

    cross_scope = list_review_schedules(
        db_session,
        scope="personal",
        learner_id=learner_id,
        knowledge_node_id=node_ids["institutional"],
        limit=10,
    )
    assert cross_scope == []


@pytest.mark.parametrize(
    ("normalized_score", "support_level", "expected_rating", "rule_id"),
    [
        (0.85, "none", 3, "partial-at-mastery"),
        (0.85, "coach", 2, "supported-or-low-confidence-correct"),
    ],
)
def test_rubric_scores_retain_condition_caps_with_null_correctness(
    deployed_scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
    normalized_score: float,
    support_level: str,
    expected_rating: int,
    rule_id: str,
) -> None:
    """Null-correctness rubric evidence must still run FSRS condition-cap controls."""
    client, session_factory, current_user = deployed_scheduling_api_client
    tag = f"cap-{normalized_score:.2f}-{support_level}".replace(".", "-")
    _learner_id, attempt_id, rubric_id, criterion_id, _node_id = _seed_authenticated_rubric_attempt(
        session_factory,
        current_user,
        tag=tag,
        support_level=support_level,
    )
    points = int(round(normalized_score * 100))
    response = client.post(
        "/rubric-scores",
        json={
            "rubric_id": rubric_id,
            "attempt_id": attempt_id,
            "scorer_type": "human",
            "criterion_scores": [{"criterion_id": criterion_id, "points": points}],
        },
    )
    assert response.status_code == 201, response.text
    evidence_id = response.json()["evidence_record_id"]

    with session_factory() as session:
        evidence = session.get(EvidenceRecord, evidence_id)
        assert evidence is not None
        assert evidence.correctness is None
        assert evidence.support_level == support_level
        item = session.scalar(
            select(ReviewQueueItem).where(ReviewQueueItem.source_evidence_record_id == evidence_id)
        )
        assert item is not None
        assert item.decision_log["fsrs_rating"]["value"] == expected_rating
        assert item.decision_log["fsrs_rating"]["rule_id"] == rule_id


@pytest.mark.parametrize(
    ("normalized_score", "expected_rating", "rule_id"),
    [
        (0.49, 1, "partial-under-half"),
        (0.50, 2, "partial-under-mastery"),
        (0.84, 2, "partial-under-mastery"),
        (0.85, 3, "partial-at-mastery"),
    ],
)
def test_rubric_scores_map_to_fsrs_bands(
    deployed_scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
    monkeypatch: pytest.MonkeyPatch,
    normalized_score: float,
    expected_rating: int,
    rule_id: str,
) -> None:
    """Authenticated rubric HTTP scores feed FSRS from normalized_score, not correctness."""
    client, session_factory, current_user = deployed_scheduling_api_client
    tag = f"{normalized_score:.2f}".replace(".", "-")
    learner_id, attempt_id, rubric_id, criterion_id, node_id = _seed_authenticated_rubric_attempt(
        session_factory,
        current_user,
        tag=tag,
    )
    points = int(round(normalized_score * 100))
    advance = Mock(wraps=advance_card_state)
    monkeypatch.setattr(scheduling_service, "advance_card_state", advance)

    response = client.post(
        "/rubric-scores",
        json={
            "rubric_id": rubric_id,
            "attempt_id": attempt_id,
            "scorer_type": "human",
            "scorer_id": "teacher-band",
            "scorer_version": "band-v1",
            "criterion_scores": [{"criterion_id": criterion_id, "points": points}],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    evidence_id = body["evidence_record_id"]
    rubric_score_id = body["id"]
    assert body["scorer_type"] == "human"
    assert body["scorer_id"] == "teacher-band"
    assert body["scorer_version"] == "band-v1"
    assert body["normalized_score"] == pytest.approx(normalized_score)
    assert body["raw_score"] == pytest.approx(points)
    advance.assert_called_once()
    assert advance.call_args.kwargs["rating_value"] == expected_rating

    with session_factory() as session:
        rubric_score = session.get(RubricScore, rubric_score_id)
        assert rubric_score is not None
        assert rubric_score.attempt_id == attempt_id
        assert rubric_score.rubric_id == rubric_id
        assert rubric_score.scorer_type == "human"
        assert rubric_score.scorer_id == "teacher-band"
        assert rubric_score.scorer_version == "band-v1"
        assert rubric_score.normalized_score == pytest.approx(normalized_score)
        assert rubric_score.evidence_record_id == evidence_id
        evidence = session.get(EvidenceRecord, evidence_id)
        assert evidence is not None
        assert evidence.correctness is None
        assert evidence.normalized_score == pytest.approx(normalized_score)
        assert evidence.scoring_method == "rubric-scored"
        assert evidence.scorer_type == "human"
        assert evidence.scorer_id == "teacher-band"
        assert evidence.scorer_version == "band-v1"
        assert evidence.knowledge_node_id == node_id
        item = session.scalar(
            select(ReviewQueueItem).where(ReviewQueueItem.source_evidence_record_id == evidence_id)
        )
        assert item is not None
        assert item.learner_id == learner_id
        assert item.decision_log["fsrs_rating"]["value"] == expected_rating
        assert item.decision_log["fsrs_rating"]["rule_id"] == rule_id
        card = session.scalar(
            select(ReviewCardState).where(
                ReviewCardState.learner_id == learner_id,
                ReviewCardState.subject_id == node_id,
            )
        )
        assert card is not None
        decision = session.scalar(
            select(SchedulerDecision).where(SchedulerDecision.learner_id == learner_id)
        )
        assert decision is not None
        assert decision.decision_log["fsrs_rating"]["value"] == expected_rating


def test_rubric_scoring_runtime_advances_success_ramp(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production scoring plus completion grows the review interval each round.

    FSRS derives stability from time actually elapsed, so this walks a clock
    forward to each item's due date rather than scoring three times in the
    same instant (which correctly would NOT extend the interval).
    """
    rubric_id, criterion_id, node_id = _rubric(db_session)
    due_gaps: list[float] = []
    rules: list[str] = []
    clock = {"now": datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)}
    monkeypatch.setattr(scheduling_service, "utc_now", lambda: clock["now"])

    for index in range(3):
        attempt = create_attempt(
            db_session,
            learner_id="learner-runtime",
            prompt_id=f"prompt-runtime-{index}",
            response_text="Correct and well-supported answer.",
            feedback={
                "goal": "Use spaced repetition.",
                "observed_evidence": "Learner answered successfully.",
                "next_action": "Schedule the next review.",
            },
            confidence_rating=5,
        )
        score = score_attempt_with_rubric(
            db_session,
            rubric_id=rubric_id,
            attempt_id=attempt.id,
            scorer_type="human",
            criterion_scores=[
                {
                    "criterion_id": criterion_id,
                    "points": 5,
                    "rationale": "Complete response.",
                }
            ],
        )
        item = db_session.scalar(
            select(ReviewQueueItem).where(
                ReviewQueueItem.source_evidence_record_id == score.evidence_record_id
            )
        )

        assert item is not None
        assert item.knowledge_node_id == node_id
        due_gaps.append((_aware(item.due_at) - clock["now"]).total_seconds() / 86400)
        rules.append(item.decision_log["rule"])
        if index < 2:
            complete_review_queue_item(
                db_session,
                review_queue_item_id=item.id,
                actor_id="test:runtime-wiring",
            )
            db_session.flush()
            # Study again when the item actually comes due.
            clock["now"] = _aware(item.due_at)

    assert all(gap > 0 for gap in due_gaps), f"every review must schedule forward: {due_gaps}"
    assert due_gaps[1] > due_gaps[0], f"interval must grow after an on-time success: {due_gaps}"
    assert due_gaps[2] > due_gaps[1], f"interval must keep growing: {due_gaps}"
    assert rules == ["fsrs-warm-review"] * 3


def test_rubric_scoring_aborts_transaction_when_scheduler_fails(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller must receive a failure and roll back scoring evidence."""
    rubric_id, criterion_id, _node_id = _rubric(db_session)
    attempt = create_attempt(
        db_session,
        learner_id="learner-runtime",
        prompt_id="prompt-runtime-safe",
        response_text="Correct answer.",
        feedback={"goal": "Use spaced repetition."},
        confidence_rating=5,
    )
    attempt_id = attempt.id
    db_session.commit()

    def fail_schedule(*_args: object, **_kwargs: object) -> None:
        raise ValueError("scheduler unavailable")

    monkeypatch.setattr(scoring_module, "schedule_for_evidence", fail_schedule)

    # Contexts exit right-to-left: rollback must precede exception suppression.
    with (
        pytest.raises(scoring_module.RubricScoringError, match="scheduling failed") as error,
        db_session.begin(),
    ):
        score_attempt_with_rubric(
            db_session,
            rubric_id=rubric_id,
            attempt_id=attempt_id,
            scorer_type="human",
            criterion_scores=[{"criterion_id": criterion_id, "points": 5}],
        )

    assert error.value.http_status == 500
    assert isinstance(error.value.__cause__, ValueError)
    assert db_session.scalar(select(RubricScore)) is None
    assert db_session.scalar(select(EvidenceRecord)) is None


def test_complete_review_queue_route_is_authorized_and_idempotent(
    scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
) -> None:
    """The HTTP completion route records the real user and avoids duplicate events."""
    client, session_factory, current_user = scheduling_api_client
    item_id = _queue_item_for_user(
        session_factory,
        current_user,
        learner_id="learner-owned",
        reason_code="due-review",
    )

    response = client.post(f"/review-queue/{item_id}/complete")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"

    repeat = client.post(f"/review-queue/{item_id}/complete")
    assert repeat.status_code == 200, repeat.text

    with session_factory() as session:
        item = session.get(ReviewQueueItem, item_id)
        assert item is not None
        assert item.status == "completed"
        assert item.decision_log["events"] == [
            {
                "rule": "review-queue-complete",
                "at": item.decision_log["events"][0]["at"],
                "actor_id": current_user.id,
                "previous_status": "pending",
            }
        ]
        schedule = session.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item_id)
        )
        assert schedule is not None
        assert schedule.schedule_state == "completed"


def test_complete_review_queue_route_clears_remediation(
    scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
) -> None:
    """The completion route clears remediation items and their schedules."""
    client, session_factory, current_user = scheduling_api_client
    item_id = _queue_item_for_user(
        session_factory,
        current_user,
        learner_id="learner-remediation",
        reason_code="remediation",
    )

    response = client.post(f"/review-queue/{item_id}/complete")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"

    with session_factory() as session:
        item = session.get(ReviewQueueItem, item_id)
        assert item is not None
        assert item.status == "completed"
        assert item.decision_log["events"][-1]["rule"] == "remediation-cleared"
        schedule = session.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item_id)
        )
        assert schedule is not None
        assert schedule.schedule_state == "completed"


def test_complete_review_queue_route_rejects_other_learners_item(
    deployed_scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
) -> None:
    """A caller cannot complete a queue item for a learner they do not own."""
    client, session_factory, _current_user = deployed_scheduling_api_client
    other_user = User(id="user-other", username="other", display_name="Other")
    item_id = _queue_item_for_user(
        session_factory,
        other_user,
        learner_id="learner-other",
        reason_code="due-review",
    )

    response = client.post(f"/review-queue/{item_id}/complete")

    assert response.status_code == 404


def test_complete_review_queue_route_returns_404_for_missing_item(
    scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
) -> None:
    """Missing queue items return 404 from the HTTP route."""
    client, _session_factory, _current_user = scheduling_api_client

    response = client.post("/review-queue/missing-item/complete")

    assert response.status_code == 404


def _rubric(db_session: Session) -> tuple[str, str, str]:
    node = create_knowledge_node(
        db_session,
        title="Runtime spaced repetition",
        knowledge_type="procedural",
        scope="personal",
        actor_id="user:teacher",
        status="published",
    )
    rubric = create_rubric(
        db_session,
        title="Runtime scheduler rubric",
        ownership_scope="personal",
        authoring_actor="user:teacher",
        knowledge_node_id=node.id,
        criteria=[
            {
                "criterion_order": 1,
                "description": "Successful retrieval.",
                "max_points": 5,
            }
        ],
    )
    return rubric.id, rubric.criteria[0].id, node.id


def _scheduling_api_client(
    *, auth_required: bool
) -> Generator[tuple[TestClient, sessionmaker[Session], User]]:
    """Provide a FastAPI client with a stable authenticated test user."""
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    current_user = User(id="user-current", username="current", display_name="Current")
    with session_factory() as session:
        session.add(current_user)
        session.commit()

    def override_get_session() -> Generator[Session]:
        request_session = session_factory()
        try:
            yield request_session
        finally:
            request_session.close()

    def override_current_user() -> User:
        return current_user

    app = create_app()
    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[require_authenticated_user] = override_current_user
    app.dependency_overrides[get_settings] = lambda: Settings(auth_required=auth_required)
    try:
        with TestClient(app) as client:
            yield client, session_factory, current_user
    finally:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _queue_item_for_user(
    session_factory: sessionmaker[Session],
    user: User,
    *,
    learner_id: str,
    reason_code: str,
) -> str:
    with session_factory() as session:
        if session.get(User, user.id) is None:
            session.add(user)
        learner = Learner(id=learner_id, user_id=user.id, display_name=learner_id)
        session.add(learner)
        node = create_knowledge_node(
            session,
            title=f"Node for {learner_id}",
            knowledge_type="conceptual",
            scope="personal",
            actor_id=user.id,
            status="published",
        )
        item = create_review_queue_item(
            session,
            learner_id=learner.id,
            knowledge_node_id=node.id,
            reason_code=reason_code,
            reason_explanation="Complete the scheduled review.",
            due_at=node.created_at,
            decision_log={"rule": "test"},
        )
        session.add(
            ReviewSchedule(
                learner_id=learner.id,
                knowledge_node_id=node.id,
                review_queue_item_id=item.id,
                reason_code=reason_code,
                due_at=item.due_at,
                policy_version="test",
            )
        )
        session.commit()
        return item.id


@pytest.fixture
def scheduling_api_client() -> Generator[tuple[TestClient, sessionmaker[Session], User]]:
    """Provide the local development client using the shared request lifecycle."""
    yield from _scheduling_api_client(auth_required=False)


@pytest.fixture
def deployed_scheduling_api_client() -> Generator[tuple[TestClient, sessionmaker[Session], User]]:
    """Provide a deployed-mode client that enforces learner ownership."""
    yield from _scheduling_api_client(auth_required=True)


def test_deployed_review_queue_allows_owner_and_rejects_foreign_learner(
    deployed_scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
) -> None:
    """Deployed mode scopes review-queue reads to the signed-in user's learners."""
    client, session_factory, current_user = deployed_scheduling_api_client
    owned_item_id = _queue_item_for_user(
        session_factory,
        current_user,
        learner_id="learner-owned",
        reason_code="due-review",
    )
    other_user = User(id="user-other", username="other", display_name="Other")
    _queue_item_for_user(
        session_factory,
        other_user,
        learner_id="learner-other",
        reason_code="due-review",
    )

    owned = client.get("/learners/learner-owned/review-queue")
    assert owned.status_code == 200
    assert owned.json()["items"][0]["id"] == owned_item_id

    foreign = client.get("/learners/learner-other/review-queue")
    assert foreign.status_code in {403, 404}


def test_review_queue_route_returns_disjoint_items_per_ownership_scope(
    deployed_scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
) -> None:
    """Each ownership_scope returns only its own nodes and its own backlog_total."""
    client, session_factory, current_user = deployed_scheduling_api_client
    expected: dict[str, set[str]] = {"personal": set(), "institutional": set()}
    with session_factory() as session:
        session.add(current_user)
        session.add(Learner(id="learner-scoped", user_id=current_user.id, display_name="Scoped"))
        for scope, count in (("personal", 2), ("institutional", 1)):
            for index in range(count):
                node = create_knowledge_node(
                    session,
                    title=f"{scope} node {index}",
                    knowledge_type="conceptual",
                    scope=scope,
                    actor_id=current_user.id,
                    status="published",
                )
                item = create_review_queue_item(
                    session,
                    learner_id="learner-scoped",
                    knowledge_node_id=node.id,
                    reason_code="due-review",
                    reason_explanation=f"{scope} review",
                    due_at=node.created_at,
                    decision_log={"rule": "test-scope"},
                )
                expected[scope].add(item.id)
        session.commit()

    responses = {
        scope: client.get(
            "/learners/learner-scoped/review-queue",
            params={"ownership_scope": scope, "daily_cap": 1},
        )
        for scope in ("personal", "institutional")
    }
    default = client.get("/learners/learner-scoped/review-queue")

    for scope, response in responses.items():
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["ownership_scope"] == scope
        assert payload["backlog_total"] == len(expected[scope])
        assert payload["returned_count"] == 1
        assert {item["id"] for item in payload["items"]} <= expected[scope]
        assert {item["ownership_scope"] for item in payload["items"]} == {scope}
    institutional_ids = {item["id"] for item in responses["institutional"].json()["items"]}
    assert institutional_ids.isdisjoint(expected["personal"])
    assert default.json()["ownership_scope"] == "personal"
    assert default.json()["backlog_total"] == 2
    assert (
        client.get(
            "/learners/learner-scoped/review-queue", params={"ownership_scope": "firm"}
        ).status_code
        == 422
    )


def test_deployed_review_schedules_resolve_owner_and_reject_foreign_learner(
    deployed_scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
) -> None:
    """Deployed mode scopes review-schedule reads to the signed-in user's learners."""
    client, session_factory, current_user = deployed_scheduling_api_client
    _queue_item_for_user(
        session_factory,
        current_user,
        learner_id="learner-owned",
        reason_code="due-review",
    )
    other_user = User(id="user-other", username="other", display_name="Other")
    _queue_item_for_user(
        session_factory,
        other_user,
        learner_id="learner-other",
        reason_code="due-review",
    )

    owned = client.get("/review-schedules", params={"learner_id": "learner-owned"})
    assert owned.status_code == 200
    assert {row["learner_id"] for row in owned.json()} == {"learner-owned"}

    foreign = client.get("/review-schedules", params={"learner_id": "learner-other"})
    assert foreign.status_code in {403, 404}


def test_deployed_scheduler_decisions_resolve_owner_and_reject_foreign_learner(
    deployed_scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
) -> None:
    """Deployed mode scopes scheduler-decision reads to the signed-in user's learners."""
    client, session_factory, current_user = deployed_scheduling_api_client
    other_user = User(id="user-other", username="other", display_name="Other")
    with session_factory() as session:
        session.add(other_user)
        session.add(Learner(id="learner-owned", user_id=current_user.id, display_name="Owned"))
        session.add(Learner(id="learner-other", user_id=other_user.id, display_name="Other"))
        owned_node = create_knowledge_node(
            session,
            title="Owned scheduler node",
            knowledge_type="conceptual",
            scope="personal",
            actor_id=current_user.id,
            status="published",
        )
        other_node = create_knowledge_node(
            session,
            title="Other scheduler node",
            knowledge_type="conceptual",
            scope="personal",
            actor_id=other_user.id,
            status="published",
        )
        session.commit()
        owned_attempt, owned_evidence = _make_attempt(
            session,
            learner_id="learner-owned",
            knowledge_node_id=owned_node.id,
            correctness=False,
            normalized_score=0.1,
        )
        schedule_from_attempt(session, attempt=owned_attempt, evidence_record=owned_evidence)
        other_attempt, other_evidence = _make_attempt(
            session,
            learner_id="learner-other",
            knowledge_node_id=other_node.id,
            correctness=False,
            normalized_score=0.1,
        )
        schedule_from_attempt(session, attempt=other_attempt, evidence_record=other_evidence)
        session.commit()
        owned_decision = session.scalar(
            select(SchedulerDecision).where(SchedulerDecision.learner_id == "learner-owned")
        )
        assert owned_decision is not None
        owned_decision_id = owned_decision.id

    owned = client.get("/scheduler-decisions", params={"learner_id": "learner-owned"})
    assert owned.status_code == 200
    assert {row["id"] for row in owned.json()} == {owned_decision_id}

    foreign = client.get("/scheduler-decisions", params={"learner_id": "learner-other"})
    assert foreign.status_code in {403, 404}


def test_review_pause_route_persists_window_and_freezes_items(
    scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST review-pause stores the window and defers due queue items."""
    client, session_factory, current_user = scheduling_api_client
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    with session_factory() as session:
        session.add(
            Learner(id="learner-pause-api", user_id=current_user.id, display_name="Pause API")
        )
        node = create_knowledge_node(
            session,
            title="Pause API node",
            knowledge_type="conceptual",
            scope="personal",
            actor_id=current_user.id,
            status="published",
        )
        item = create_review_queue_item(
            session,
            learner_id="learner-pause-api",
            knowledge_node_id=node.id,
            reason_code="due-review",
            reason_explanation="Due before vacation.",
            due_at=fixed_now - timedelta(hours=1),
            decision_log={"rule": "test"},
        )
        session.commit()
        item_id = item.id

    monkeypatch.setattr(scheduling_service, "utc_now", lambda: fixed_now)
    response = client.post(
        "/learners/learner-pause-api/review-pause",
        json={"pause_until": pause_until.isoformat()},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["learner_id"] == "learner-pause-api"
    assert payload["queue_items_affected"] == 1
    assert _aware(datetime.fromisoformat(payload["review_pause_until"])) == pause_until

    with session_factory() as session:
        learner = session.get(Learner, "learner-pause-api")
        assert learner is not None
        assert learner.review_pause_started_at is not None
        assert _aware(learner.review_pause_until) == pause_until
        refreshed = session.get(ReviewQueueItem, item_id)
        assert refreshed is not None
        assert _aware(refreshed.due_at) == pause_until


def test_deployed_review_pause_rejects_foreign_learner(
    deployed_scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deployed mode refuses pause/resume for another user's learner without side effects."""
    client, session_factory, current_user = deployed_scheduling_api_client
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    victim_pause_until = fixed_now + timedelta(days=7)
    attacker_pause_until = fixed_now + timedelta(days=14)
    other_user = User(id="user-foreign-pause", username="foreign", display_name="Foreign")
    with session_factory() as session:
        session.add(other_user)
        session.add(
            Learner(
                id="learner-foreign-pause",
                user_id=other_user.id,
                display_name="Foreign",
                review_pause_started_at=fixed_now,
                review_pause_until=victim_pause_until,
            )
        )
        victim_node = create_knowledge_node(
            session,
            title="Victim paused node",
            knowledge_type="conceptual",
            scope="personal",
            actor_id=other_user.id,
            status="published",
        )
        create_review_queue_item(
            session,
            learner_id="learner-foreign-pause",
            knowledge_node_id=victim_node.id,
            reason_code="due-review",
            reason_explanation="Frozen while victim is away.",
            due_at=victim_pause_until,
            decision_log={"rule": "test"},
        )
        session.commit()

    with session_factory() as session:
        session.add(
            Learner(id="learner-owned-pause", user_id=current_user.id, display_name="Owned pause")
        )
        owned_node = create_knowledge_node(
            session,
            title="Owned due node",
            knowledge_type="conceptual",
            scope="personal",
            actor_id=current_user.id,
            status="published",
        )
        owned_item = create_review_queue_item(
            session,
            learner_id="learner-owned-pause",
            knowledge_node_id=owned_node.id,
            reason_code="due-review",
            reason_explanation="Due while neighbor is paused.",
            due_at=fixed_now - timedelta(hours=1),
            decision_log={"rule": "test"},
        )
        session.commit()
        owned_item_id = owned_item.id

    monkeypatch.setattr(scheduling_service, "utc_now", lambda: fixed_now)
    pause = client.post(
        "/learners/learner-foreign-pause/review-pause",
        json={"pause_until": attacker_pause_until.isoformat()},
    )
    assert pause.status_code == 404

    resume = client.post("/learners/learner-foreign-pause/review-resume")
    assert resume.status_code == 404

    with session_factory() as session:
        victim = session.get(Learner, "learner-foreign-pause")
        assert victim is not None
        assert _aware(victim.review_pause_started_at) == fixed_now
        assert _aware(victim.review_pause_until) == victim_pause_until

    owned = client.get("/learners/learner-owned-pause/review-queue", params={"daily_cap": 5})
    assert owned.status_code == 200, owned.text
    owned_payload = owned.json()
    assert owned_payload["items"][0]["id"] == owned_item_id
    assert owned_payload["backlog_total"] >= 1
    assert "review pause is active" not in owned_payload["backlog_note"]


def test_review_resume_route_clears_window_and_ramps_backlog(
    scheduling_api_client: tuple[TestClient, sessionmaker[Session], User],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST review-resume clears pause fields and spreads items due at resume time."""
    client, session_factory, current_user = scheduling_api_client
    fixed_now = datetime(2026, 6, 8, 12, 0, 0, tzinfo=UTC)
    pause_until = datetime(2026, 6, 7, 12, 0, 0, tzinfo=UTC)
    with session_factory() as session:
        session.add(
            Learner(
                id="learner-resume-api",
                user_id=current_user.id,
                display_name="Resume API",
                review_pause_started_at=datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
                review_pause_until=pause_until,
            )
        )
        for index in range(4):
            node = create_knowledge_node(
                session,
                title=f"Resume node {index}",
                knowledge_type="conceptual",
                scope="personal",
                actor_id=current_user.id,
                status="published",
            )
            create_review_queue_item(
                session,
                learner_id="learner-resume-api",
                knowledge_node_id=node.id,
                reason_code="due-review",
                reason_explanation="Frozen for vacation.",
                due_at=pause_until,
                decision_log={"rule": "test"},
            )
        session.commit()

    monkeypatch.setattr(scheduling_service, "utc_now", lambda: fixed_now)
    response = client.post(
        "/learners/learner-resume-api/review-resume",
        params={"resume_daily_cap": 2},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["review_pause_started_at"] is None
    assert payload["review_pause_until"] is None
    assert payload["queue_items_affected"] == 4

    with session_factory() as session:
        items = list(
            session.scalars(
                select(ReviewQueueItem).where(ReviewQueueItem.learner_id == "learner-resume-api")
            )
        )
        due_dates = [_aware(item.due_at) for item in items]
        assert due_dates.count(fixed_now) == 2
        assert due_dates.count(fixed_now + timedelta(days=1)) == 2
