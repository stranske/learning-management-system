"""TestClient coverage for the /review-schedules route."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from lms.db.base import Base
from lms.db.session import get_session
from lms.graphs.repository import create_knowledge_node
from lms.main import create_app
from lms.scheduling.service import seed_new_learning_item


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


def test_review_schedules_endpoint_returns_filtered_records() -> None:
    """GET /review-schedules serializes durable schedule rows and honors filters."""
    client, session_factory, engine, app = _memory_client()

    with session_factory() as session:
        node_a = create_knowledge_node(
            session,
            title="Node A",
            knowledge_type="conceptual",
            scope="personal",
            actor_id="user:test",
        )
        node_b = create_knowledge_node(
            session,
            title="Node B",
            knowledge_type="conceptual",
            scope="personal",
            actor_id="user:test",
        )
        node_a_id = node_a.id
        seed_new_learning_item(
            session,
            learner_id="learner-A",
            knowledge_node_id=node_a_id,
        )
        seed_new_learning_item(
            session,
            learner_id="learner-A",
            knowledge_node_id=node_b.id,
        )
        seed_new_learning_item(
            session,
            learner_id="learner-B",
            knowledge_node_id=node_a_id,
        )
        session.commit()

    try:
        all_schedules = client.get("/review-schedules")
        assert all_schedules.status_code == 200
        all_payload = all_schedules.json()
        assert len(all_payload) == 3
        for row in all_payload:
            for required in (
                "id",
                "learner_id",
                "knowledge_node_id",
                "reason_code",
                "schedule_state",
                "due_at",
                "policy_version",
            ):
                assert required in row
            assert row["schedule_state"] == "scheduled"
            assert row["reason_code"] == "new-learning"
            assert row["ownership_scope"] == "personal"

        by_learner = client.get("/review-schedules", params={"learner_id": "learner-A"})
        assert by_learner.status_code == 200
        learner_payload = by_learner.json()
        assert len(learner_payload) == 2
        assert {row["learner_id"] for row in learner_payload} == {"learner-A"}

        by_node = client.get("/review-schedules", params={"knowledge_node_id": node_a_id})
        assert by_node.status_code == 200
        node_payload = by_node.json()
        assert {row["knowledge_node_id"] for row in node_payload} == {node_a_id}
        assert len(node_payload) == 2

        scheduled_state = client.get(
            "/review-schedules",
            params={"schedule_state": "scheduled"},
        )
        assert scheduled_state.status_code == 200
        assert len(scheduled_state.json()) == 3

        no_match = client.get(
            "/review-schedules",
            params={"schedule_state": "completed"},
        )
        assert no_match.status_code == 200
        assert no_match.json() == []
    finally:
        client.close()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_review_schedules_endpoint_filters_by_ownership_scope() -> None:
    """Each ownership_scope returns only schedules for nodes in that scope."""
    client, session_factory, engine, app = _memory_client()

    base = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    node_ids: dict[str, str] = {}

    with session_factory() as session:
        for scope in ("personal", "institutional"):
            node = create_knowledge_node(
                session,
                title=f"{scope} schedule node",
                knowledge_type="conceptual",
                scope=scope,
                actor_id="user:scope",
            )
            node_ids[scope] = node.id
            due_offset = timedelta(hours=0 if scope == "institutional" else 1)
            seed_new_learning_item(
                session,
                learner_id="learner-scoped",
                knowledge_node_id=node.id,
                now=base + due_offset,
            )
        session.commit()

    try:
        for scope in ("personal", "institutional"):
            response = client.get(
                "/review-schedules",
                params={"learner_id": "learner-scoped", "ownership_scope": scope},
            )
            assert response.status_code == 200
            payload = response.json()
            assert len(payload) == 1
            assert payload[0]["knowledge_node_id"] == node_ids[scope]
            assert payload[0]["ownership_scope"] == scope
            other = "institutional" if scope == "personal" else "personal"
            assert node_ids[other] not in response.text

        default = client.get("/review-schedules", params={"learner_id": "learner-scoped"})
        assert default.status_code == 200
        assert len(default.json()) == 1
        assert default.json()[0]["ownership_scope"] == "personal"

        conflict = client.get(
            "/review-schedules",
            params={
                "learner_id": "learner-scoped",
                "ownership_scope": "personal",
                "knowledge_node_id": node_ids["institutional"],
            },
        )
        assert conflict.status_code == 200
        assert conflict.json() == []

        limited = client.get(
            "/review-schedules",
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
            "/review-schedules",
            params={"ownership_scope": "firm"},
        )
        assert invalid.status_code == 422
    finally:
        client.close()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()
