"""HTML contract tests for the minimal Review surface."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from tests.knowledge_nodes import add_knowledge_nodes

from lms.auth.login import require_authenticated_user
from lms.auth.models import User, utc_now
from lms.db.base import Base
from lms.db.session import get_session
from lms.export_import import export_jsonl, import_jsonl
from lms.graphs.repository import create_knowledge_node
from lms.learners.models import Learner
from lms.learners.repository import create_learning_goal
from lms.main import create_app
from lms.scheduling.models import ReviewQueueItem, ReviewSchedule
from lms.scheduling.repository import complete_review_queue_item
from lms.scheduling.service import (
    DEFAULT_DAILY_CAP,
    seed_new_learning_item,
    start_learner_review_pause,
)
from lms.settings import Settings, get_settings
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
    assert "Active pause window:" in html
    assert pause_until.date().isoformat() in html
    primary_queue = html.split('<h2 id="queue-heading">', 1)[1].split("</ul>", 1)[0]
    assert "queue-item empty" in primary_queue
    assert 'class="complete-review"' not in primary_queue


def _aware_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _freeze_clock(monkeypatch: pytest.MonkeyPatch, clock: dict[str, datetime]) -> None:
    monkeypatch.setattr("lms.auth.models.utc_now", lambda: clock["now"])
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: clock["now"])
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: clock["now"])
    monkeypatch.setattr("lms.ui.api.utc_now", lambda: clock["now"])


def test_review_pause_reload_and_export_import_hide_actionable_work(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pause via UI, reload, and export/import keep paused and mid-pause work non-actionable."""
    client, session_factory = api_client
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    clock = {"now": fixed_now}
    _freeze_clock(monkeypatch, clock)

    with session_factory() as session:
        session.add(User(id="user-pause-rt", username="pause-rt", display_name="Pause RT"))
        session.add(
            Learner(id="learner-pause-rt", user_id="user-pause-rt", display_name="Pause RT learner")
        )
        seed_new_learning_item(
            session,
            learner_id="learner-pause-rt",
            knowledge_node_id="node-pause-rt-before",
            now=fixed_now - timedelta(days=1),
        )
        add_knowledge_nodes(session, "node-pause-rt-before")
        session.commit()

    # Pause via the Review UI form.
    pause_response = client.post(
        "/app/learner/reviews/pause",
        data={
            "learner_id": "learner-pause-rt",
            "pause_until": pause_until.isoformat(),
            "daily_cap": "10",
        },
        follow_redirects=False,
    )
    assert pause_response.status_code == 303, pause_response.text

    # Add new work during the pause window.
    clock["now"] = fixed_now + timedelta(hours=3)
    with session_factory() as session:
        seed_new_learning_item(
            session,
            learner_id="learner-pause-rt",
            knowledge_node_id="node-pause-rt-during",
            now=clock["now"],
        )
        add_knowledge_nodes(session, "node-pause-rt-during")
        session.commit()

    # Reload both queue API and Review UI.
    clock["now"] = fixed_now + timedelta(days=1)
    queue_before = client.get("/learners/learner-pause-rt/review-queue?daily_cap=10")
    assert queue_before.status_code == 200
    assert queue_before.json()["items"] == []
    assert queue_before.json()["backlog_total"] == 2
    assert "review pause is active" in queue_before.json()["backlog_note"]

    review_before = client.get("/app/learner/reviews?learner_id=learner-pause-rt&daily_cap=10")
    assert review_before.status_code == 200
    assert "Returned: <strong>0</strong>" in review_before.text
    assert "Active pause window:" in review_before.text
    assert 'class="complete-review"' not in review_before.text

    # Export and import into a fresh database and verify both API and Review UI.
    export_path = tmp_path / "paused-ui-round-trip.jsonl"
    with session_factory() as session:
        export_path.write_text(
            "\n".join(export_jsonl(session, include_pii="all", confirm_all=True)) + "\n",
            encoding="utf-8",
        )

    imported_engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(imported_engine)
    imported_factory = sessionmaker(
        bind=imported_engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    with imported_factory() as imported_session:
        import_jsonl(imported_session, export_path, dry_run=False)
        imported_session.commit()

    def override_imported_session() -> Generator[Session]:
        req_session = imported_factory()
        try:
            yield req_session
        finally:
            req_session.close()

    imported_app = create_app()
    imported_app.dependency_overrides[get_session] = override_imported_session
    try:
        with TestClient(imported_app) as imported_client:
            queue_after = imported_client.get(
                "/learners/learner-pause-rt/review-queue?daily_cap=10"
            )
            assert queue_after.status_code == 200
            assert queue_after.json()["items"] == []
            assert queue_after.json()["backlog_total"] == 2
            assert "review pause is active" in queue_after.json()["backlog_note"]

            review_after = imported_client.get(
                "/app/learner/reviews?learner_id=learner-pause-rt&daily_cap=10"
            )
            assert review_after.status_code == 200
            assert "Returned: <strong>0</strong>" in review_after.text
            assert "Active pause window:" in review_after.text
            assert "review pause is active" in review_after.text
            primary_queue = review_after.text.split('<h2 id="queue-heading">', 1)[1].split(
                "</ul>", 1
            )[0]
            assert 'class="complete-review"' not in primary_queue
    finally:
        imported_app.dependency_overrides.clear()
        Base.metadata.drop_all(imported_engine)
        imported_engine.dispose()


def test_deployed_ui_pause_and_resume_reject_foreign_learner_and_keep_own_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In deployed mode a learner cannot alter another learner's pause and keeps their own queue."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    victim_pause_until = fixed_now + timedelta(days=7)
    clock = {"now": fixed_now}
    _freeze_clock(monkeypatch, clock)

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
    attacker = User(id="user-ui-attacker", username="attacker", display_name="Attacker")
    victim = User(id="user-ui-victim", username="victim", display_name="Victim")
    with session_factory() as session:
        session.add_all([attacker, victim])
        session.add_all(
            [
                Learner(id="learner-ui-attacker", user_id=attacker.id, display_name="Attacker"),
                Learner(
                    id="learner-ui-victim",
                    user_id=victim.id,
                    display_name="Victim",
                    review_pause_started_at=fixed_now,
                    review_pause_until=victim_pause_until,
                ),
            ]
        )
        seed_new_learning_item(
            session,
            learner_id="learner-ui-attacker",
            knowledge_node_id="node-ui-attacker",
            now=fixed_now - timedelta(hours=2),
        )
        add_knowledge_nodes(session, "node-ui-attacker")
        session.commit()

    def override_session() -> Generator[Session]:
        req_session = session_factory()
        try:
            yield req_session
        finally:
            req_session.close()

    deployed_settings = Settings(auth_required=True)
    app = create_app()
    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_settings] = lambda: deployed_settings
    app.dependency_overrides[require_authenticated_user] = lambda: attacker

    try:
        with TestClient(app) as client:
            pause_attempt = client.post(
                "/app/learner/reviews/pause",
                data={
                    "learner_id": "learner-ui-victim",
                    "pause_until": (fixed_now + timedelta(days=14)).isoformat(),
                },
                follow_redirects=False,
            )
            assert pause_attempt.status_code == 403

            resume_attempt = client.post(
                "/app/learner/reviews/resume",
                data={"learner_id": "learner-ui-victim"},
                follow_redirects=False,
            )
            assert resume_attempt.status_code == 403

            with session_factory() as session:
                victim_row = session.get(Learner, "learner-ui-victim")
                assert victim_row is not None
                assert victim_row.review_pause_started_at is not None
                assert victim_row.review_pause_until is not None
                assert _aware_utc(victim_row.review_pause_started_at) == fixed_now
                assert _aware_utc(victim_row.review_pause_until) == victim_pause_until

            own_review = client.get("/app/learner/reviews?learner_id=learner-ui-attacker")
            assert own_review.status_code == 200
            assert "Returned: <strong>1</strong>" in own_review.text
            assert "review pause is active" not in own_review.text
            assert "Active pause window:" not in own_review.text
    finally:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(engine)
        engine.dispose()


@pytest.mark.parametrize("resume_mode", ["early", "expired"])
def test_review_ui_and_http_ramp_four_frozen_items_over_two_days(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
    resume_mode: Literal["early", "expired"],
) -> None:
    """Early UI resume and natural expiry both expose 2 of 4 frozen items on day 1 and 2 on day 2."""
    client, session_factory = api_client
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    clock = {"now": fixed_now}
    _freeze_clock(monkeypatch, clock)

    learner_id = f"learner-ui-ramp-{resume_mode}"
    with session_factory() as session:
        session.add(
            User(
                id=f"user-ui-ramp-{resume_mode}",
                username=f"ui-ramp-{resume_mode}",
                display_name="UI Ramp",
            )
        )
        session.add(
            Learner(
                id=learner_id,
                user_id=f"user-ui-ramp-{resume_mode}",
                display_name="UI Ramp learner",
            )
        )
        seeded_ids: list[str] = []
        for index in range(4):
            node_id = f"node-ui-ramp-{resume_mode}-{index}"
            item = seed_new_learning_item(
                session,
                learner_id=learner_id,
                knowledge_node_id=node_id,
                now=fixed_now - timedelta(days=index + 1),
            )
            seeded_ids.append(item.id)
            add_knowledge_nodes(session, node_id)
        session.commit()

    # Freeze all four via the UI pause route.
    pause_res = client.post(
        "/app/learner/reviews/pause",
        data={
            "learner_id": learner_id,
            "pause_until": pause_until.isoformat(),
            "daily_cap": "10",
        },
        follow_redirects=False,
    )
    assert pause_res.status_code == 303, pause_res.text

    if resume_mode == "early":
        day_one = fixed_now + timedelta(days=3)
        clock["now"] = day_one
        resume_res = client.post(
            "/app/learner/reviews/resume",
            data={
                "learner_id": learner_id,
                "resume_daily_cap": "2",
                "daily_cap": "10",
            },
            follow_redirects=False,
        )
        assert resume_res.status_code == 303, resume_res.text
        day_one_review = client.get(f"/app/learner/reviews?learner_id={learner_id}&daily_cap=10")
    else:
        day_one = pause_until
        clock["now"] = day_one
        day_one_review = client.get(
            f"/app/learner/reviews?learner_id={learner_id}&daily_cap=10&resume_daily_cap=2"
        )

    assert day_one_review.status_code == 200
    assert "Returned: <strong>2</strong>" in day_one_review.text
    assert "Active pause window:" not in day_one_review.text

    queue_day_one = client.get(f"/learners/{learner_id}/review-queue?daily_cap=10")
    assert queue_day_one.status_code == 200
    day_one_items = queue_day_one.json()["items"]
    assert len(day_one_items) == 2

    schedules_resp = client.get("/review-schedules", params={"learner_id": learner_id})
    assert schedules_resp.status_code == 200
    schedule_due_by_item = {
        row["review_queue_item_id"]: _aware_utc(datetime.fromisoformat(row["due_at"]))
        for row in schedules_resp.json()
    }
    for row in day_one_items:
        assert schedule_due_by_item[row["id"]] == _aware_utc(datetime.fromisoformat(row["due_at"]))
        assert _aware_utc(datetime.fromisoformat(row["due_at"])) == day_one

    # Complete the two day-one items via the Review UI.
    for row in day_one_items:
        complete_res = client.post(
            f"/app/learner/reviews/{row['id']}/complete",
            data={"learner_id": learner_id},
            follow_redirects=False,
        )
        assert complete_res.status_code == 303, complete_res.text

    # Remaining two items are not due yet on day one.
    after_day_one = client.get(f"/learners/{learner_id}/review-queue?daily_cap=10")
    assert after_day_one.status_code == 200
    assert after_day_one.json()["items"] == []

    # On day two, the other two items become due and queue + schedule agree.
    day_two = day_one + timedelta(days=1)
    clock["now"] = day_two
    day_two_review = client.get(f"/app/learner/reviews?learner_id={learner_id}&daily_cap=10")
    assert day_two_review.status_code == 200
    assert "Returned: <strong>2</strong>" in day_two_review.text

    queue_day_two = client.get(f"/learners/{learner_id}/review-queue?daily_cap=10")
    assert queue_day_two.status_code == 200
    day_two_items = queue_day_two.json()["items"]
    assert len(day_two_items) == 2
    day_one_ids = {row["id"] for row in day_one_items}
    day_two_ids = {row["id"] for row in day_two_items}
    assert day_one_ids.isdisjoint(day_two_ids)
    assert day_one_ids | day_two_ids == set(seeded_ids)
    for row in day_two_items:
        assert schedule_due_by_item[row["id"]] == _aware_utc(datetime.fromisoformat(row["due_at"]))
        assert _aware_utc(datetime.fromisoformat(row["due_at"])) == day_two


@pytest.mark.parametrize("resume_mode", ["early", "expired"])
def test_repeated_resume_requests_and_page_refreshes_keep_same_dates_and_events(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
    resume_mode: Literal["early", "expired"],
) -> None:
    """Repeated HTTP/UI resume requests and page refreshes are idempotent."""
    client, session_factory = api_client
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    clock = {"now": fixed_now}
    _freeze_clock(monkeypatch, clock)

    learner_id = f"learner-ui-repeat-{resume_mode}"
    with session_factory() as session:
        session.add(
            User(
                id=f"user-ui-repeat-{resume_mode}",
                username=f"ui-repeat-{resume_mode}",
                display_name="UI Repeat",
            )
        )
        session.add(
            Learner(
                id=learner_id,
                user_id=f"user-ui-repeat-{resume_mode}",
                display_name="UI Repeat learner",
            )
        )
        item_ids: list[str] = []
        for index in range(4):
            node_id = f"node-ui-repeat-{resume_mode}-{index}"
            item = seed_new_learning_item(
                session,
                learner_id=learner_id,
                knowledge_node_id=node_id,
                now=fixed_now - timedelta(days=index + 1),
            )
            item_ids.append(item.id)
            add_knowledge_nodes(session, node_id)
        session.commit()

    pause_res = client.post(
        "/app/learner/reviews/pause",
        data={"learner_id": learner_id, "pause_until": pause_until.isoformat()},
        follow_redirects=False,
    )
    assert pause_res.status_code == 303

    if resume_mode == "early":
        day_one = fixed_now + timedelta(days=3)
        clock["now"] = day_one
        first_resume = client.post(
            "/app/learner/reviews/resume",
            data={"learner_id": learner_id, "resume_daily_cap": "2"},
            follow_redirects=False,
        )
        assert first_resume.status_code == 303
    else:
        day_one = pause_until
        clock["now"] = day_one
        first_load = client.get(
            f"/app/learner/reviews?learner_id={learner_id}&daily_cap=10&resume_daily_cap=2"
        )
        assert first_load.status_code == 200

    with session_factory() as session:
        snapshot_dates: dict[str, datetime] = {}
        for item_id in item_ids:
            loaded = session.get(ReviewQueueItem, item_id)
            assert loaded is not None
            snapshot_dates[item_id] = _aware_utc(loaded.due_at)

    # Repeat UI resume, API resume, and Review page refreshes across advancing time.
    for offset_hours in (0, 2):
        clock["now"] = day_one + timedelta(hours=offset_hours)
        repeat_ui = client.post(
            "/app/learner/reviews/resume",
            data={"learner_id": learner_id, "resume_daily_cap": "2"},
            follow_redirects=False,
        )
        assert repeat_ui.status_code == 303

        repeat_api = client.post(
            f"/learners/{learner_id}/review-resume",
            params={"resume_daily_cap": 2},
        )
        assert repeat_api.status_code == 200
        assert repeat_api.json()["queue_items_affected"] == 0

        refresh_ui = client.get(f"/app/learner/reviews?learner_id={learner_id}&daily_cap=10")
        assert refresh_ui.status_code == 200
        assert "Returned: <strong>2</strong>" in refresh_ui.text

        refresh_api = client.get(f"/learners/{learner_id}/review-queue?daily_cap=10")
        assert refresh_api.status_code == 200
        assert len(refresh_api.json()["items"]) == 2

    with session_factory() as session:
        for item_id in item_ids:
            loaded_item = session.get(ReviewQueueItem, item_id)
            assert loaded_item is not None
            assert _aware_utc(loaded_item.due_at) == snapshot_dates[item_id]
            schedule = session.scalar(
                select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item_id)
            )
            assert schedule is not None
            assert _aware_utc(schedule.due_at) == snapshot_dates[item_id]
            ramp_events = [
                event
                for event in loaded_item.decision_log.get("events", [])
                if isinstance(event, dict) and event.get("rule") == "resume-ramp"
            ]
            assert len(ramp_events) == 1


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
