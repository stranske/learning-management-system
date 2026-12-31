"""HTML contract tests for the minimal Review surface."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from tests.knowledge_nodes import add_knowledge_nodes

from lms.auth.models import User, utc_now
from lms.graphs.repository import create_knowledge_node
from lms.learners.models import Learner
from lms.learners.repository import create_learning_goal
from lms.scheduling.models import ReviewQueueItem, ReviewSchedule
from lms.scheduling.repository import complete_review_queue_item
from lms.scheduling.service import (
    DEFAULT_DAILY_CAP,
    seed_new_learning_item,
    start_learner_review_pause,
)
from lms.ui.attempts import _next_review_block


def test_review_surface_shows_no_due_items_during_active_pause(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After pause and a fresh page load, the Review queue offers no completeable items."""
    client, session_factory = api_client
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    with session_factory() as session:
        session.add(User(id="user-pause-ui", username="pause-ui", display_name="Pause UI"))
        session.add(
            Learner(id="learner-pause-ui", user_id="user-pause-ui", display_name="Pause UI learner")
        )
        session.commit()
        seed_new_learning_item(
            session,
            learner_id="learner-pause-ui",
            knowledge_node_id="node-pause-ui",
            now=fixed_now - timedelta(days=1),
        )
        start_learner_review_pause(
            session,
            learner_id="learner-pause-ui",
            pause_until=pause_until,
            now=fixed_now,
        )
        seed_new_learning_item(
            session,
            learner_id="learner-pause-ui",
            knowledge_node_id="node-pause-ui-new",
            now=fixed_now + timedelta(hours=3),
        )
        add_knowledge_nodes(session, "node-pause-ui", "node-pause-ui-new")
        session.commit()

    monkeypatch.setattr("lms.auth.models.utc_now", lambda: fixed_now + timedelta(days=1))
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: fixed_now + timedelta(days=1))
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: fixed_now + timedelta(days=1))

    response = client.get("/app/learner/reviews?learner_id=learner-pause-ui&daily_cap=10")
    assert response.status_code == 200
    html = response.text
    assert "Returned: <strong>0</strong>" in html
    assert "review pause is active" in html
    primary_queue = html.split('<h2 id="queue-heading">', 1)[1].split("</ul>", 1)[0]
    assert "queue-item empty" in primary_queue
    assert 'class="complete-review"' not in primary_queue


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
    client, session_factory = api_client
    with session_factory() as session:
        # Seed >3 ReviewQueueItem rows for learner-1
        session.add_all(
            [
                ReviewQueueItem(
                    learner_id="learner-1",
                    knowledge_node_id="node-1",
                    reason_code="due-review",
                    reason_explanation="Review item 1",
                    due_at=utc_now(),
                    priority=0.4,
                    decision_log={"rule": "test"},
                ),
                ReviewQueueItem(
                    learner_id="learner-1",
                    knowledge_node_id="node-2",
                    reason_code="due-review",
                    reason_explanation="Review item 2",
                    due_at=utc_now(),
                    priority=0.5,
                    decision_log={"rule": "test"},
                ),
                ReviewQueueItem(
                    learner_id="learner-1",
                    knowledge_node_id="node-3",
                    reason_code="due-review",
                    reason_explanation="Review item 3",
                    due_at=utc_now(),
                    priority=0.6,
                    decision_log={"rule": "test"},
                ),
                ReviewQueueItem(
                    learner_id="learner-1",
                    knowledge_node_id="node-4",
                    reason_code="due-review",
                    reason_explanation="Review item 4",
                    due_at=utc_now(),
                    priority=0.7,
                    decision_log={"rule": "test"},
                ),
            ]
        )
        add_knowledge_nodes(session, "node-1", "node-2", "node-3", "node-4")
        # Start learner-1 above the seeded item count so only the budget POST can set 3.
        learner = session.get(Learner, "learner-1")
        if learner is None:
            learner = Learner(id="learner-1", user_id="user-1", display_name="Test Learner")
            session.add(learner)
        learner.daily_item_cap = 10
        session.commit()

    # POST to update budget with daily_item_cap=3
    budget_response = client.post(
        "/app/learner/maintenance/budget?learner_id=learner-1",
        data={"daily_item_cap": "3"},
        follow_redirects=False,
    )
    assert budget_response.status_code == 303, budget_response.text

    # GET /app/learner/reviews without daily_cap query param
    response = client.get("/app/learner/reviews?learner_id=learner-1")

    assert response.status_code == 200
    html = response.text
    primary_queue = html.split('<h2 id="queue-heading">', 1)[1].split("</ul>", 1)[0]
    assert primary_queue.count("<li class='queue-item'>") == 3
    assert "queue-item empty" not in primary_queue
    assert "Returned: <strong>3</strong>" in html
    # Assert Daily cap: <strong>3</strong> in HTML
    assert "Daily cap: <strong>3</strong>" in html


def test_next_review_block_uses_learner_daily_item_cap(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    _client, session_factory = api_client
    with session_factory() as session:
        learner = session.get(Learner, "learner-1")
        if learner is None:
            learner = Learner(id="learner-1", user_id="user-1", display_name="Test Learner")
            session.add(learner)
        learner.daily_item_cap = 3
        session.commit()

        block = _next_review_block(session, learner_id="learner-1", ownership_scope="personal")

    assert "next-review empty" in block
    assert "showing up to 3 today" in block


def test_next_review_block_falls_back_to_default_cap_for_missing_learner(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    _client, session_factory = api_client
    with session_factory() as session:
        assert session.get(Learner, "no-such-learner") is None

        block = _next_review_block(
            session, learner_id="no-such-learner", ownership_scope="personal"
        )

    assert f"showing up to {DEFAULT_DAILY_CAP} today" in block


def test_review_load_classifies_stale_items_without_calling_helper(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loading the Review surface marks overdue items stale and keeps fresh work first."""
    client, session_factory = api_client
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    with session_factory() as session:
        learner = Learner(id="learner-stale-load", user_id="user-1", display_name="Stale load")
        session.add(learner)
        stale_item = seed_new_learning_item(
            session,
            learner_id=learner.id,
            knowledge_node_id="node-stale-load",
            now=fixed_now - timedelta(days=60),
        )
        fresh_item = seed_new_learning_item(
            session,
            learner_id=learner.id,
            knowledge_node_id="node-fresh-load",
            now=fixed_now - timedelta(days=1),
        )
        fresh_item.reason_code = "due-review"
        add_knowledge_nodes(session, "node-stale-load", "node-fresh-load")
        session.commit()
        stale_id = stale_item.id
        fresh_id = fresh_item.id

    monkeypatch.setattr("lms.auth.models.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.ui.api.utc_now", lambda: fixed_now)

    response = client.get("/app/learner/reviews?learner_id=learner-stale-load")
    assert response.status_code == 200

    with session_factory() as session:
        stale_item = session.get(ReviewQueueItem, stale_id)
        fresh_item = session.get(ReviewQueueItem, fresh_id)
        assert stale_item is not None and stale_item.reason_code == "stale"
        assert fresh_item is not None and fresh_item.reason_code == "due-review"
        schedule = session.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == stale_id)
        )
        assert schedule is not None and schedule.schedule_state == "stale"

    primary_queue = response.text.split('<h2 id="queue-heading">', 1)[1].split("</ul>", 1)[0]
    assert primary_queue.index("Node node-fresh-load") < primary_queue.index("Node node-stale-load")


def test_stale_row_offers_resolution_actions_and_goal_link(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale rows expose re-engage, retire, and goal-adjust navigation when applicable."""
    client, session_factory = api_client
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    with session_factory() as session:
        learner = Learner(id="learner-stale-ui", user_id="user-1", display_name="Stale UI")
        session.add(learner)
        node = create_knowledge_node(
            session,
            title="Stale topic",
            knowledge_type="conceptual",
            scope="personal",
            actor_id="user-1",
            status="published",
        )
        create_learning_goal(
            session,
            learner_id=learner.id,
            title="Stale goal",
            knowledge_type="conceptual",
            target_node_ids=[node.id],
            ownership_scope="personal",
        )
        seed_new_learning_item(
            session,
            learner_id=learner.id,
            knowledge_node_id=node.id,
            now=fixed_now - timedelta(days=60),
        )
        session.commit()

    monkeypatch.setattr("lms.auth.models.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.ui.api.utc_now", lambda: fixed_now)

    html = client.get("/app/learner/reviews?learner_id=learner-stale-ui").text
    assert 'data-action="stale-re-engage"' in html
    assert 'data-action="stale-retire"' in html
    assert 'class="stale-adjust-goal"' in html
    assert "/app/author/goals?learner_id=learner-stale-ui" in html


def test_stale_re_engage_and_retire_persist_across_review_reload(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-engage and retire from the Review surface survive a follow-up page load."""
    client, session_factory = api_client
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    with session_factory() as session:
        learner = Learner(id="learner-stale-actions", user_id="user-1", display_name="Actions")
        session.add(learner)
        reengage = seed_new_learning_item(
            session,
            learner_id=learner.id,
            knowledge_node_id="node-reengage-ui",
            now=fixed_now - timedelta(days=60),
        )
        retire = seed_new_learning_item(
            session,
            learner_id=learner.id,
            knowledge_node_id="node-retire-ui",
            now=fixed_now - timedelta(days=60),
        )
        add_knowledge_nodes(session, "node-reengage-ui", "node-retire-ui")
        session.commit()
        reengage_id = reengage.id
        retire_id = retire.id

    monkeypatch.setattr("lms.auth.models.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.ui.api.utc_now", lambda: fixed_now)

    client.get("/app/learner/reviews?learner_id=learner-stale-actions")

    reengage_response = client.post(
        f"/app/learner/reviews/{reengage_id}/re-engage",
        data={"learner_id": "learner-stale-actions"},
        follow_redirects=False,
    )
    retire_response = client.post(
        f"/app/learner/reviews/{retire_id}/retire",
        data={"learner_id": "learner-stale-actions"},
        follow_redirects=False,
    )
    assert reengage_response.status_code == 303
    assert retire_response.status_code == 303

    repeat_reengage = client.post(
        f"/app/learner/reviews/{reengage_id}/re-engage",
        data={"learner_id": "learner-stale-actions"},
        follow_redirects=False,
    )
    repeat_retire = client.post(
        f"/app/learner/reviews/{retire_id}/retire",
        data={"learner_id": "learner-stale-actions"},
        follow_redirects=False,
    )
    assert repeat_reengage.status_code == 303
    assert repeat_retire.status_code == 303

    client.get("/app/learner/reviews?learner_id=learner-stale-actions")

    with session_factory() as session:
        reengage_item = session.get(ReviewQueueItem, reengage_id)
        retire_item = session.get(ReviewQueueItem, retire_id)
        assert reengage_item is not None and reengage_item.reason_code == "new-learning"
        assert retire_item is not None and retire_item.status == "skipped"
        reengage_schedule = session.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == reengage_id)
        )
        retire_schedule = session.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == retire_id)
        )
        assert reengage_schedule is not None and reengage_schedule.schedule_state == "scheduled"
        assert retire_schedule is not None and retire_schedule.schedule_state == "skipped"


def test_review_surface_stops_offering_items_after_daily_completions(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review and learner home show no further due items after the saved cap is met."""
    client, session_factory = api_client
    fixed_now = datetime(2026, 6, 3, 14, 0, 0, tzinfo=utc_now().tzinfo)
    item_ids: list[str] = []
    with session_factory() as session:
        learner = session.get(Learner, "learner-1")
        if learner is None:
            learner = Learner(id="learner-1", user_id="user-1", display_name="Test Learner")
            session.add(learner)
        learner.daily_item_cap = 3
        for index in range(5):
            item = ReviewQueueItem(
                learner_id="learner-1",
                knowledge_node_id=f"cap-node-{index}",
                reason_code="due-review",
                reason_explanation=f"Review {index}",
                due_at=fixed_now - timedelta(minutes=index),
                priority=0.4 + index * 0.01,
                decision_log={"rule": "test"},
            )
            session.add(item)
            session.flush()
            item_ids.append(item.id)
        add_knowledge_nodes(session, *(f"cap-node-{index}" for index in range(5)))
        session.commit()

    monkeypatch.setattr("lms.auth.models.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: fixed_now)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: fixed_now)

    for item_id in item_ids[:3]:
        with session_factory() as session:
            complete_review_queue_item(session, review_queue_item_id=item_id, actor_id="user-1")
            session.commit()

    review_response = client.get("/app/learner/reviews?learner_id=learner-1")
    assert review_response.status_code == 200
    review_html = review_response.text
    assert "Returned: <strong>0</strong>" in review_html
    assert "Daily cap: <strong>3</strong>" in review_html
    assert "Backlog: <strong>2</strong>" in review_html
    primary_queue = review_html.split('<h2 id="queue-heading">', 1)[1].split("</ul>", 1)[0]
    assert "<li class='queue-item'>" not in primary_queue

    home_response = client.get("/app/learner?learner_id=learner-1")
    assert home_response.status_code == 200
    assert "No reviews due" in home_response.text

    with session_factory() as session:
        block = _next_review_block(session, learner_id="learner-1", ownership_scope="personal")
    assert "next-review empty" in block
