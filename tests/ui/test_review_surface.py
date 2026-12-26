"""HTML contract tests for the minimal Review surface."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from tests.knowledge_nodes import add_knowledge_nodes

from lms.auth.models import utc_now
from lms.scheduling.models import ReviewQueueItem


def test_review_queue_displays_reason_codes(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        session.add_all(
            [
                ReviewQueueItem(
                    learner_id="learner-1",
                    knowledge_node_id="node-1",
                    reason_code="due-review",
                    reason_explanation="Re-check this concept today.",
                    due_at=utc_now(),
                    priority=0.4,
                    decision_log={"rule": "test"},
                ),
                ReviewQueueItem(
                    learner_id="learner-1",
                    knowledge_node_id="node-2",
                    reason_code="remediation",
                    reason_explanation="Repair a missed retrieval.",
                    due_at=utc_now(),
                    priority=0.9,
                    decision_log={"rule": "test"},
                ),
            ]
        )
        add_knowledge_nodes(session, "node-1", "node-2")
        session.commit()

    response = client.get("/review?learner_id=learner-1&daily_cap=10")

    assert response.status_code == 200
    html = response.text
    assert "due-review" in html
    assert "remediation" in html
    assert "Daily cap" in html
    assert 'data-action="pause-review"' in html
    assert 'data-action="mark-stale"' in html
    assert 'name="viewport"' in html


def test_canonical_review_route_displays_review_shell(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, _session_factory = api_client

    response = client.get("/app/learner/review?learner_id=learner-1&daily_cap=10")

    assert response.status_code == 200
    html = response.text
    assert "<h1>Review</h1>" in html
    assert "Due review queue" in html
    assert "Review controls" in html
    assert 'href="/app/learner" aria-current="page"' in html


def _seed_mixed_scope_items(session_factory: sessionmaker[Session]) -> dict[str, str]:
    """One learner with a pending item in each scope; institutional is due first."""
    now = utc_now()
    with session_factory() as session:
        add_knowledge_nodes(session, "inst-node", scope="institutional")
        add_knowledge_nodes(session, "pers-node", scope="personal")
        items = {
            "institutional": ReviewQueueItem(
                learner_id="learner-1",
                knowledge_node_id="inst-node",
                reason_code="due-review",
                reason_explanation="Institutional review item.",
                due_at=now - timedelta(hours=2),
                priority=0.5,
                decision_log={"rule": "test"},
            ),
            "personal": ReviewQueueItem(
                learner_id="learner-1",
                knowledge_node_id="pers-node",
                reason_code="due-review",
                reason_explanation="Personal review item.",
                due_at=now - timedelta(hours=1),
                priority=0.5,
                decision_log={"rule": "test"},
            ),
        }
        session.add_all(items.values())
        session.commit()
        return {scope: item.id for scope, item in items.items()}


@pytest.mark.parametrize("path", ["/review", "/app/learner/review", "/app/learner/reviews"])
@pytest.mark.parametrize(
    ("scope", "other"), [("personal", "institutional"), ("institutional", "personal")]
)
def test_review_routes_forward_selected_scope(
    api_client: tuple[TestClient, sessionmaker[Session]],
    path: str,
    scope: str,
    other: str,
) -> None:
    client, session_factory = api_client
    _seed_mixed_scope_items(session_factory)

    response = client.get(f"{path}?learner_id=learner-1&daily_cap=1&ownership_scope={scope}")

    assert response.status_code == 200
    html = response.text
    assert f"{scope.capitalize()} review item." in html
    assert f"{other.capitalize()} review item." not in html
    assert "Backlog: <strong>1</strong>" in html


@pytest.mark.parametrize("path", ["/review", "/app/learner/review", "/app/learner/reviews"])
def test_review_routes_reject_invalid_scope(
    api_client: tuple[TestClient, sessionmaker[Session]], path: str
) -> None:
    client, _session_factory = api_client

    response = client.get(f"{path}?learner_id=learner-1&ownership_scope=firm")

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("scope", "expected_suffix"),
    [("institutional", "&ownership_scope=institutional"), ("personal", "")],
)
def test_completing_review_returns_to_items_scope(
    api_client: tuple[TestClient, sessionmaker[Session]],
    scope: str,
    expected_suffix: str,
) -> None:
    client, session_factory = api_client
    item_ids = _seed_mixed_scope_items(session_factory)

    response = client.post(
        f"/app/learner/reviews/{item_ids[scope]}/complete",
        data={"learner_id": "learner-1"},
        follow_redirects=False,
    )

    assert response.status_code == 303, response.text
    assert response.headers["location"] == (
        f"/app/learner/reviews?learner_id=learner-1{expected_suffix}"
    )


def test_review_surface_uses_learner_daily_item_cap(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """The review surface uses the learner's daily_item_cap when no query param is given."""
    client, session_factory = api_client
    # Create a learner with a custom daily_item_cap
    with session_factory() as session:
        from lms.auth.repository import get_or_create_local_dev_user
        from lms.learners.repository import create_learner_for_user

        user = get_or_create_local_dev_user(session)
        learner = create_learner_for_user(session, user_id=user.id, display_name="Test Learner")
        learner.daily_item_cap = 3
        session.commit()
        learner_id = learner.id

    # Open the review surface without a daily_cap query param
    response = client.get(f"/app/learner/reviews?learner_id={learner_id}")

    assert response.status_code == 200
    html = response.text
    # Assert the HTML shows Daily cap: 3
    assert "Daily cap: <strong>3</strong>" in html
    # Assert the returned count is shown (may be 0 if no items)
    assert "Returned: <strong>" in html
