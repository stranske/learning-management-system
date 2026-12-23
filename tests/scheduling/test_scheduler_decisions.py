"""Tests for scheduler decision audit records."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from lms.db.base import Base
from lms.db.session import get_session
from lms.graphs.repository import create_knowledge_node
from lms.main import create_app
from lms.scheduling.models import SchedulerDecision
from lms.scheduling.service import schedule_from_attempt
from tests.scheduling.test_review_queue import _make_attempt


def _memory_client() -> tuple[TestClient, sessionmaker[Session], object, object]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_session() -> Generator[Session]:
        request_session = session_factory()
        try:
            yield request_session
        finally:
            request_session.close()

    app = create_app(enable_local_identity_routes=False)
    app.dependency_overrides[get_session] = override_session
    client = TestClient(app)
    return client, session_factory, engine, app


def test_scheduler_decision_explains_remediation_reason(db_session: Session) -> None:
    """A failed retrieval writes a durable decision with rationale and source evidence."""
    attempt, evidence = _make_attempt(
        db_session,
        learner_id="learner-decision",
        knowledge_node_id="node-decision",
        correctness=False,
        normalized_score=0.1,
        confidence_rating=2,
        support_level="hint",
    )

    item = schedule_from_attempt(db_session, attempt=attempt, evidence_record=evidence)
    db_session.commit()

    decision = db_session.scalar(
        select(SchedulerDecision).where(SchedulerDecision.review_queue_item_id == item.id)
    )

    assert decision is not None
    assert decision.reason_code == "remediation"
    assert "remediation" in decision.decision_rationale.lower()
    assert decision.source_evidence_record_id == evidence.id
    assert decision.support_level == "hint"
    assert decision.decision_log["inputs"]["evidence_record_id"] == evidence.id


def test_scheduler_decisions_endpoint_returns_rationale_and_sources() -> None:
    """GET /scheduler-decisions exposes rationale and source evidence ids."""
    client, session_factory, engine, app = _memory_client()

    with session_factory() as session:
        node = create_knowledge_node(
            session,
            title="API decision node",
            knowledge_type="conceptual",
            scope="personal",
            actor_id="user:test",
        )
        attempt, evidence = _make_attempt(
            session,
            learner_id="learner-api-decision",
            knowledge_node_id=node.id,
            correctness=False,
            normalized_score=0.1,
        )
        schedule_from_attempt(session, attempt=attempt, evidence_record=evidence)
        session.commit()
        evidence_id = evidence.id

    try:
        response = client.get(
            "/scheduler-decisions",
            params={"learner_id": "learner-api-decision"},
        )
        assert response.status_code == 200
        payload = response.json()
        assert len(payload) == 1
        assert payload[0]["reason_code"] == "remediation"
        assert "remediation" in payload[0]["decision_rationale"].lower()
        assert payload[0]["source_evidence_record_id"] == evidence_id
    finally:
        client.close()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_scheduler_decisions_endpoint_filters_by_ownership_scope() -> None:
    """Each ownership_scope returns only decisions for nodes in that scope."""
    client, session_factory, engine, app = _memory_client()

    base = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    markers = {
        "personal": "PERSONAL-DECISION-MARKER",
        "institutional": "INSTITUTIONAL-DECISION-MARKER",
    }
    evidence_ids: dict[str, str] = {}
    node_ids: dict[str, str] = {}

    with session_factory() as session:
        for index, scope in enumerate(("institutional", "personal")):
            node = create_knowledge_node(
                session,
                title=f"{scope} decision node",
                knowledge_type="conceptual",
                scope=scope,
                actor_id="user:scope",
            )
            node_ids[scope] = node.id
            attempt, evidence = _make_attempt(
                session,
                learner_id="learner-scoped",
                knowledge_node_id=node.id,
                correctness=False,
                normalized_score=0.1,
            )
            item = schedule_from_attempt(session, attempt=attempt, evidence_record=evidence)
            item.reason_explanation = markers[scope]
            decision = session.scalar(
                select(SchedulerDecision).where(SchedulerDecision.review_queue_item_id == item.id)
            )
            assert decision is not None
            decision.decision_rationale = markers[scope]
            decision.created_at = base + timedelta(minutes=index)
            evidence_ids[scope] = evidence.id
        session.commit()

    try:
        for scope in ("personal", "institutional"):
            response = client.get(
                "/scheduler-decisions",
                params={"learner_id": "learner-scoped", "ownership_scope": scope},
            )
            assert response.status_code == 200
            payload = response.json()
            assert len(payload) == 1
            assert payload[0]["knowledge_node_id"] == node_ids[scope]
            assert markers[scope] in payload[0]["decision_rationale"]
            assert payload[0]["source_evidence_record_id"] == evidence_ids[scope]
            other = "institutional" if scope == "personal" else "personal"
            assert markers[other] not in response.text
            assert evidence_ids[other] not in response.text

        default = client.get("/scheduler-decisions", params={"learner_id": "learner-scoped"})
        assert default.status_code == 200
        assert len(default.json()) == 1
        assert default.json()[0]["ownership_scope"] == "personal"

        conflict = client.get(
            "/scheduler-decisions",
            params={
                "learner_id": "learner-scoped",
                "ownership_scope": "personal",
                "knowledge_node_id": node_ids["institutional"],
            },
        )
        assert conflict.status_code == 200
        assert conflict.json() == []

        limited = client.get(
            "/scheduler-decisions",
            params={
                "learner_id": "learner-scoped",
                "ownership_scope": "personal",
                "limit": 1,
            },
        )
        assert limited.status_code == 200
        assert len(limited.json()) == 1
        assert limited.json()[0]["knowledge_node_id"] == node_ids["personal"]

        invalid = client.get(
            "/scheduler-decisions",
            params={"ownership_scope": "firm"},
        )
        assert invalid.status_code == 422
    finally:
        client.close()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()
