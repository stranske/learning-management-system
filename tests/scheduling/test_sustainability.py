"""Acceptance tests for scheduler sustainability controls (issues #24 and #691).

The original three tests for issue #24 were moved here from
``tests/scheduling/test_review_queue.py``. The ordering regressions for #691
exercise the capped learner-visible queue after stale marking.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Result, create_engine, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import ORMExecuteState, Session, sessionmaker

from lms.auth.models import User, utc_now
from lms.db.base import Base
from lms.learners.identity import require_learner_ownership
from lms.learners.models import Learner
from lms.scheduling.api import (
    complete_review_queue_item_route,
    list_review_queue_route,
    re_engage_stale_review_queue_item_route,
    retire_stale_review_queue_item_route,
)
from lms.scheduling.models import ReviewQueueItem, ReviewSchedule
from lms.scheduling.repository import (
    complete_review_queue_item,
    count_review_completions_for_scope_on_local_day,
    re_engage_stale_review_queue_item,
    retire_stale_review_queue_item,
)
from lms.scheduling.schemas import OwnershipScope
from lms.scheduling.service import (
    ReviewQueueOverview,
    SchedulerSettings,
    apply_resume_ramp,
    classify_stale_review_queue_items,
    freeze_due_items_for_pause,
    get_review_queue_overview,
    mark_stale_queue_items,
    seed_new_learning_item,
)
from lms.settings import Settings
from lms.ui.api import learner_reviews_app_route
from tests.knowledge_nodes import add_knowledge_nodes


def _personal_overview(session: Session, *, learner_id: str, **kwargs: Any) -> ReviewQueueOverview:
    """Persist the learner's queued nodes as personal, then read the personal overview."""
    node_ids = session.scalars(
        select(ReviewQueueItem.knowledge_node_id).where(ReviewQueueItem.learner_id == learner_id)
    )
    add_knowledge_nodes(session, *set(node_ids))
    return get_review_queue_overview(session, learner_id=learner_id, scope="personal", **kwargs)


@pytest.fixture
def review_sessions(tmp_path: Path) -> Generator[sessionmaker[Session]]:
    """Use a file-backed database so requests have independent connections."""
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'review.db'}")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()


def test_daily_cap_limits_returned_queue_items(db_session: Session) -> None:
    """The queue overview returns only today's capped load while reporting total backlog."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    created = [
        seed_new_learning_item(
            db_session,
            learner_id="learner-cap",
            knowledge_node_id=f"node-{index}",
            now=fixed_now - timedelta(minutes=index),
        )
        for index in range(4)
    ]
    db_session.commit()

    overview = _personal_overview(
        db_session,
        learner_id="learner-cap",
        settings=SchedulerSettings(daily_cap=2),
        now=fixed_now,
    )

    assert overview.backlog_total == 4
    assert overview.daily_cap == 2
    assert len(overview.items) == 2
    assert {item.id for item in overview.items} <= {item.id for item in created}
    assert overview.items[0].due_at <= overview.items[1].due_at
    assert "informational" in overview.backlog_note
    assert "obligation score" in overview.backlog_note


def test_pause_freezes_due_times_and_resume_ramps_items(db_session: Session) -> None:
    """Pause mode defers due items and resume ramp spreads the backlog."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    pause_until = fixed_now + timedelta(days=7)
    items = [
        seed_new_learning_item(
            db_session,
            learner_id="learner-pause",
            knowledge_node_id=f"node-{index}",
            now=fixed_now - timedelta(days=index + 1),
        )
        for index in range(4)
    ]

    frozen = freeze_due_items_for_pause(
        db_session,
        learner_id="learner-pause",
        pause_until=pause_until,
        now=fixed_now,
    )
    assert frozen == 4
    assert {item.due_at for item in items} == {pause_until}
    assert all(item.decision_log["events"][-1]["rule"] == "pause-freeze" for item in items)

    resume_now = pause_until + timedelta(days=1)
    changed = apply_resume_ramp(
        db_session,
        learner_id="learner-pause",
        daily_cap=2,
        now=resume_now,
    )

    assert changed == 4
    due_dates = [item.due_at for item in items]
    assert due_dates.count(resume_now) == 2
    assert due_dates.count(resume_now + timedelta(days=1)) == 2
    assert all(item.decision_log["events"][-1]["rule"] == "resume-ramp" for item in items)


def test_stale_item_is_flagged(db_session: Session) -> None:
    """Very old pending items receive stale flags and a decision-log event."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    stale = seed_new_learning_item(
        db_session,
        learner_id="learner-stale",
        knowledge_node_id="node-old",
        now=fixed_now - timedelta(days=90),
    )
    fresh = seed_new_learning_item(
        db_session,
        learner_id="learner-stale",
        knowledge_node_id="node-fresh",
        now=fixed_now - timedelta(days=2),
    )

    count = mark_stale_queue_items(
        db_session,
        learner_id="learner-stale",
        stale_after_days=45,
        now=fixed_now,
    )

    assert count == 1
    assert stale.reason_code == "stale"
    assert stale.priority == 0.3
    assert "Re-engage it, retire it, or adjust the learning goal" in stale.reason_explanation
    assert stale.decision_log["events"][-1]["rule"] == "mark-stale"
    assert fresh.reason_code == "new-learning"


def test_stale_item_updates_linked_review_schedule(db_session: Session) -> None:
    """Marking stale keeps the durable review schedule in the stale state."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    stale = seed_new_learning_item(
        db_session,
        learner_id="learner-stale-schedule",
        knowledge_node_id="node-old-schedule",
        now=fixed_now - timedelta(days=90),
    )

    mark_stale_queue_items(
        db_session,
        learner_id="learner-stale-schedule",
        stale_after_days=45,
        now=fixed_now,
    )

    schedule = db_session.scalar(
        select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == stale.id)
    )
    assert schedule is not None
    assert schedule.schedule_state == "stale"
    assert schedule.reason_code == "stale"


@pytest.mark.parametrize("scope", ["personal", "institutional"])
@pytest.mark.parametrize("preload_item", [False, True], ids=["fresh-session", "cached-item"])
@pytest.mark.parametrize(
    ("daily_cap", "expected_returned"), [(1, 0), (2, 1)], ids=["cap-filled", "one-slot-left"]
)
def test_stale_classification_preserves_concurrent_completion(
    review_sessions: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    preload_item: bool,
    scope: OwnershipScope,
    daily_cap: int,
    expected_returned: int,
) -> None:
    """Opening Review preserves and counts a completion after stale candidate selection."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    paused_at = now - timedelta(days=91)
    pause_until = now - timedelta(days=90)
    completed_at = now + timedelta(minutes=1)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: completed_at)
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: now)
    learner_id = "learner-race"
    user = User(id="learner-tab", username="learner-tab", display_name="Learner")
    with review_sessions.begin() as setup:
        setup.add_all([user, Learner(id=learner_id, user=user, display_name="Learner")])
        add_knowledge_nodes(setup, "old", "still-pending", "fresh", scope=scope)
        old = seed_new_learning_item(
            setup, learner_id=learner_id, knowledge_node_id="old", now=paused_at
        )
        assert (
            freeze_due_items_for_pause(
                setup, learner_id=learner_id, pause_until=pause_until, now=paused_at
            )
            == 1
        )
        original_log = old.decision_log
        assert [entry["rule"] for entry in original_log["events"]] == ["pause-freeze"]
        still_pending = seed_new_learning_item(
            setup,
            learner_id=learner_id,
            knowledge_node_id="still-pending",
            now=now - timedelta(days=90),
        )
        fresh = seed_new_learning_item(
            setup, learner_id=learner_id, knowledge_node_id="fresh", now=now
        )

    def complete_after_candidate_read(state: ORMExecuteState) -> Result[Any]:
        assert state.is_select
        candidates = state.invoke_statement().freeze()
        with review_sessions() as other_tab:
            completed = complete_review_queue_item_route(
                review_queue_item_id=old.id,
                session=other_tab,
                current_user=user,
                settings=Settings(auth_required=True),
            )
            assert completed.id == old.id and completed.status == "completed"
        return candidates()

    with review_sessions() as review_tab:
        if preload_item:
            cached = review_tab.get(ReviewQueueItem, old.id)
            assert cached is not None and cached.status == "pending"
        event.listen(review_tab, "do_orm_execute", complete_after_candidate_read, once=True)
        html = learner_reviews_app_route(
            review_tab, learner_id, daily_cap=daily_cap, ownership_scope=scope
        )

    with review_sessions() as persisted:
        item = persisted.get(ReviewQueueItem, old.id)
        assert item is not None and item.status == "completed"
        assert item.decision_log == {
            **original_log,
            "events": [
                *original_log["events"],
                {
                    "rule": "review-queue-complete",
                    "at": completed_at.isoformat(),
                    "actor_id": "learner-tab",
                    "previous_status": "pending",
                },
            ],
        }
        assert item.reason_code == "new-learning"
        assert item.reason_explanation == old.reason_explanation
        assert item.priority == old.priority
        assert item.updated_at.replace(tzinfo=now.tzinfo) == completed_at
        schedule = persisted.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == old.id)
        )
        assert schedule is not None and schedule.schedule_state == "completed"
        assert schedule.reason_code == "new-learning"
        assert schedule.updated_at.replace(tzinfo=now.tzinfo) == completed_at
        start_of_day = now.replace(hour=0)
        assert (
            count_review_completions_for_scope_on_local_day(
                persisted,
                learner_id=learner_id,
                scope=scope,
                day_start_utc=start_of_day,
                day_end_utc=start_of_day + timedelta(days=1),
            )
            == 1
        )

        pending = persisted.get(ReviewQueueItem, still_pending.id)
        assert (
            pending is not None and pending.status == "pending" and pending.reason_code == "stale"
        )
        pending_schedule = persisted.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == still_pending.id)
        )
        assert pending_schedule is not None and pending_schedule.schedule_state == "stale"

    assert "Backlog: <strong>2</strong>" in html
    assert f"Returned: <strong>{expected_returned}</strong>" in html
    fresh_completion_action = f'action="/app/learner/reviews/{fresh.id}/complete"'
    assert (fresh_completion_action in html) == (expected_returned == 1)


def test_stale_classification_preserves_first_committed_classification(
    review_sessions: sessionmaker[Session],
) -> None:
    """A second Review request cannot replace the stale decision it raced with."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    first_marked_at = now - timedelta(minutes=1)
    learner_id = "learner-concurrent-classification"
    with review_sessions.begin() as setup:
        item = seed_new_learning_item(
            setup, learner_id=learner_id, knowledge_node_id="old", now=now - timedelta(days=90)
        )

    def classify_after_candidate_read(state: ORMExecuteState) -> Result[Any]:
        assert state.is_select
        candidates = state.invoke_statement().freeze()
        with review_sessions.begin() as other_tab:
            assert (
                classify_stale_review_queue_items(
                    other_tab, learner_id=learner_id, now=first_marked_at
                )
                == 1
            )
        return candidates()

    with review_sessions.begin() as review_tab:
        event.listen(review_tab, "do_orm_execute", classify_after_candidate_read, once=True)
        marked = classify_stale_review_queue_items(review_tab, learner_id=learner_id, now=now)

    with review_sessions() as persisted:
        classified = persisted.get(ReviewQueueItem, item.id)
        assert classified is not None and classified.reason_code == "stale"
        events = classified.decision_log["events"]
        assert [(entry["rule"], entry["at"]) for entry in events] == [
            ("mark-stale", first_marked_at.isoformat())
        ]
        schedule = persisted.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
        )
        assert schedule is not None and schedule.schedule_state == "stale"
        assert schedule.updated_at.replace(tzinfo=now.tzinfo) == first_marked_at
    assert marked == 0


def test_completion_rechecks_item_after_concurrent_stale_classification(
    review_sessions: sessionmaker[Session],
) -> None:
    """A completion request uses the classification committed after its initial read."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    learner_id = "learner-classified-first"
    with review_sessions.begin() as setup:
        add_knowledge_nodes(setup, "old")
        item = seed_new_learning_item(
            setup, learner_id=learner_id, knowledge_node_id="old", now=now - timedelta(days=90)
        )

    with review_sessions() as completion_tab:
        cached = completion_tab.get(ReviewQueueItem, item.id)
        assert cached is not None and cached.reason_code == "new-learning"
        with review_sessions.begin() as review_tab:
            assert (
                classify_stale_review_queue_items(review_tab, learner_id=learner_id, now=now) == 1
            )

        with pytest.raises(ValueError, match="only due-review and new-learning"):
            complete_review_queue_item(
                completion_tab, review_queue_item_id=item.id, actor_id="completion-tab"
            )
        completion_tab.rollback()

    with review_sessions() as persisted:
        classified = persisted.get(ReviewQueueItem, item.id)
        assert classified is not None and classified.status == "pending"
        assert classified.reason_code == "stale"
        assert [event["rule"] for event in classified.decision_log["events"]] == ["mark-stale"]
        schedule = persisted.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
        )
        assert schedule is not None and schedule.schedule_state == "stale"


def test_daily_cap_counts_completion_when_queue_item_is_already_loaded(
    review_sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap reflects a committed completion even with an older item in memory."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: now)
    learner_id = "learner-cap-race"
    with review_sessions.begin() as setup:
        add_knowledge_nodes(setup, "first", "next")
        first = seed_new_learning_item(
            setup, learner_id=learner_id, knowledge_node_id="first", now=now - timedelta(days=1)
        )
        seed_new_learning_item(setup, learner_id=learner_id, knowledge_node_id="next", now=now)

    with review_sessions() as review_tab:
        cached = review_tab.get(ReviewQueueItem, first.id)
        assert cached is not None and cached.status == "pending"
        with review_sessions.begin() as other_tab:
            completed = complete_review_queue_item(
                other_tab, review_queue_item_id=first.id, actor_id="learner-tab"
            )
            assert completed is not None and completed.status == "completed"

        overview = get_review_queue_overview(
            review_tab,
            learner_id=learner_id,
            scope="personal",
            settings=SchedulerSettings(daily_cap=1),
            now=now,
        )
        assert overview.backlog_total == 1
        assert overview.items == []


# <!-- deliberate-break: test=tests/scheduling/test_sustainability.py::test_stale_classification_appends_single_mark_stale_event_when_run_twice test-file=tests/scheduling/test_sustainability.py break-file=src/lms/scheduling/service.py -->
def test_stale_classification_appends_single_mark_stale_event_when_run_twice(
    db_session: Session,
) -> None:
    """Repeated stale classification must not append duplicate mark-stale events."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    stale = seed_new_learning_item(
        db_session,
        learner_id="learner-stale-idempotent",
        knowledge_node_id="node-idempotent",
        now=fixed_now - timedelta(days=90),
    )

    assert (
        classify_stale_review_queue_items(
            db_session, learner_id="learner-stale-idempotent", now=fixed_now
        )
        == 1
    )
    assert (
        classify_stale_review_queue_items(
            db_session, learner_id="learner-stale-idempotent", now=fixed_now
        )
        == 0
    )

    mark_events = [
        event
        for event in stale.decision_log.get("events", [])
        if isinstance(event, dict) and event.get("rule") == "mark-stale"
    ]
    assert len(mark_events) == 1


def test_stale_re_engage_and_retire_update_schedules_without_successful_review(
    db_session: Session,
) -> None:
    """Re-engage and retire persist schedule changes without review-queue-complete events."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    reengage_item = seed_new_learning_item(
        db_session,
        learner_id="learner-reengage",
        knowledge_node_id="node-reengage",
        now=fixed_now - timedelta(days=90),
    )
    retire_item = seed_new_learning_item(
        db_session,
        learner_id="learner-retire",
        knowledge_node_id="node-retire",
        now=fixed_now - timedelta(days=90),
    )
    mark_stale_queue_items(db_session, learner_id="learner-reengage", now=fixed_now)
    mark_stale_queue_items(db_session, learner_id="learner-retire", now=fixed_now)

    re_engage_stale_review_queue_item(
        db_session,
        review_queue_item_id=reengage_item.id,
        actor_id="user-1",
    )
    retire_stale_review_queue_item(
        db_session,
        review_queue_item_id=retire_item.id,
        actor_id="user-1",
    )
    db_session.commit()

    reengage_schedule = db_session.scalar(
        select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == reengage_item.id)
    )
    retire_schedule = db_session.scalar(
        select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == retire_item.id)
    )
    assert reengage_item.reason_code == "new-learning"
    assert reengage_schedule is not None and reengage_schedule.schedule_state == "scheduled"
    assert retire_item.status == "skipped"
    assert retire_schedule is not None and retire_schedule.schedule_state == "skipped"
    complete_events = [
        event
        for item in (reengage_item, retire_item)
        for event in item.decision_log.get("events", [])
        if isinstance(event, dict) and event.get("rule") == "review-queue-complete"
    ]
    assert complete_events == []


@pytest.mark.parametrize("retire_first", [True, False], ids=["retire-wins", "re-engage-wins"])
def test_stale_resolution_preserves_first_committed_action(
    review_sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, retire_first: bool
) -> None:
    """Both API requests return the committed outcome and preserve its audit event."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: now)
    monkeypatch.setattr("lms.scheduling.service.utc_now", lambda: now)
    old_due_at = now - timedelta(days=90)
    learner_id = "learner-stale-race"
    learner_user = User(id="learner-user", username="learner-user", display_name="Learner")
    auth_settings = Settings(auth_required=True)
    with review_sessions.begin() as setup:
        setup.add_all(
            [learner_user, Learner(id=learner_id, user=learner_user, display_name="Learner")]
        )
        add_knowledge_nodes(setup, "old", "fresh")
        item = seed_new_learning_item(
            setup, learner_id=learner_id, knowledge_node_id="old", now=old_due_at
        )
        fresh = seed_new_learning_item(
            setup, learner_id=learner_id, knowledge_node_id="fresh", now=now
        )
        assert mark_stale_queue_items(setup, learner_id=learner_id, now=now) == 1
        stale_log = item.decision_log

    if retire_first:
        first, second = (
            retire_stale_review_queue_item_route,
            re_engage_stale_review_queue_item_route,
        )
        status, reason, schedule_state = "skipped", "stale", "skipped"
        expected_due_at = old_due_at
        action_event = {"rule": "stale-retired", "previous_status": "pending"}
    else:
        first, second = (
            re_engage_stale_review_queue_item_route,
            retire_stale_review_queue_item_route,
        )
        status, reason, schedule_state = "pending", "new-learning", "scheduled"
        expected_due_at = now
        action_event = {"rule": "stale-re-engage", "restored_reason_code": "new-learning"}

    def commit_first_action_after_read(
        session: Session, *, user: User, settings: Settings, learner_id: str
    ) -> str:
        owner = require_learner_ownership(
            session, user=user, settings=settings, learner_id=learner_id
        )
        if session is later_tab:
            # The later request has already loaded the stale row for its ownership check.
            with review_sessions() as first_tab:
                winner = first(item.id, first_tab, user, settings)
                assert (winner.status, winner.reason_code) == (status, reason)
            monkeypatch.setattr(
                "lms.scheduling.repository.utc_now", lambda: now + timedelta(minutes=1)
            )
        return owner

    with review_sessions() as later_tab:
        monkeypatch.setattr(
            "lms.scheduling.api.require_learner_ownership", commit_first_action_after_read
        )
        result = second(item.id, later_tab, learner_user, auth_settings)

    with review_sessions() as persisted:
        resolved = persisted.get(ReviewQueueItem, item.id)
        assert resolved is not None
        assert resolved.decision_log == {
            **stale_log,
            "events": [
                *stale_log["events"],
                {**action_event, "actor_id": learner_user.id, "at": now.isoformat()},
            ],
        }
        assert resolved.status == status
        assert resolved.reason_code == reason
        assert resolved.due_at.replace(tzinfo=now.tzinfo) == expected_due_at
        assert resolved.updated_at.replace(tzinfo=now.tzinfo) == now

        schedule = persisted.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
        )
        assert schedule is not None and schedule.schedule_state == schedule_state
        assert schedule.reason_code == reason
        assert schedule.due_at.replace(tzinfo=now.tzinfo) == expected_due_at
        assert schedule.updated_at.replace(tzinfo=now.tzinfo) == now
        assert (result.status, result.reason_code) == (status, reason)
        assert result.decision_log == resolved.decision_log

    with review_sessions() as reload_tab:
        queue = list_review_queue_route(
            learner_id, reload_tab, learner_user, auth_settings, daily_cap=2
        )
        expected_ids = {fresh.id} if retire_first else {fresh.id, item.id}
        assert queue.backlog_total == queue.returned_count == len(expected_ids)
        assert {entry.id for entry in queue.items} == expected_ids


@pytest.mark.parametrize("retire_first", [True, False], ids=["retire-wins", "re-engage-wins"])
def test_stale_resolution_locks_before_transition_writes(
    review_sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, retire_first: bool
) -> None:
    """The losing action must wait for the queue lock before changing anything."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    monkeypatch.setattr("lms.scheduling.repository.utc_now", lambda: now)
    old_due_at = now - timedelta(days=90)
    learner_id = "learner-stale-lock"
    with review_sessions.begin() as setup:
        item = seed_new_learning_item(
            setup, learner_id=learner_id, knowledge_node_id="old", now=old_due_at
        )
        assert mark_stale_queue_items(setup, learner_id=learner_id, now=now) == 1

    if retire_first:
        first, second = retire_stale_review_queue_item, re_engage_stale_review_queue_item
        status, reason, schedule_state, rule = "skipped", "stale", "skipped", "stale-retired"
        expected_due_at = old_due_at
    else:
        first, second = re_engage_stale_review_queue_item, retire_stale_review_queue_item
        status, reason, schedule_state, rule = (
            "pending",
            "new-learning",
            "scheduled",
            "stale-re-engage",
        )
        expected_due_at = now

    with review_sessions() as contender, review_sessions() as winner:
        contender.connection().exec_driver_sql("PRAGMA busy_timeout = 25")
        first(winner, review_queue_item_id=item.id, actor_id="winner")
        with pytest.raises(OperationalError) as blocked:
            second(contender, review_queue_item_id=item.id, actor_id="contender")

        assert isinstance(blocked.value.orig, sqlite3.OperationalError)
        assert blocked.value.orig.sqlite_errorcode == sqlite3.SQLITE_BUSY
        statement = blocked.value.statement
        assert statement is not None and statement.startswith(
            "UPDATE review_queue_items SET updated_at=review_queue_items.updated_at WHERE "
        ), "contention must occur at the locking UPDATE, before transition writes"
        assert not contender.dirty
        contender.rollback()
        winner.commit()

        result = second(contender, review_queue_item_id=item.id, actor_id="contender")
        assert result is not None and (result.status, result.reason_code) == (status, reason)
        contender.commit()

    with review_sessions() as persisted:
        resolved = persisted.get(ReviewQueueItem, item.id)
        assert resolved is not None and (resolved.status, resolved.reason_code) == (status, reason)
        assert resolved.due_at.replace(tzinfo=now.tzinfo) == expected_due_at
        schedule = persisted.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
        )
        assert schedule is not None
        assert (schedule.schedule_state, schedule.reason_code) == (schedule_state, reason)
        assert schedule.due_at.replace(tzinfo=now.tzinfo) == expected_due_at
        events = resolved.decision_log["events"]
        assert [event["rule"] for event in events] == ["mark-stale", rule]
        assert events[-1]["actor_id"] == "winner"
        assert events[-1]["at"] == now.isoformat()


def test_stale_re_engage_and_retire_are_idempotent(db_session: Session) -> None:
    """Repeated re-engage or retire after success does not raise or append duplicate events."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    reengage_item = seed_new_learning_item(
        db_session,
        learner_id="learner-reengage-idempotent",
        knowledge_node_id="node-reengage-idempotent",
        now=fixed_now - timedelta(days=90),
    )
    retire_item = seed_new_learning_item(
        db_session,
        learner_id="learner-retire-idempotent",
        knowledge_node_id="node-retire-idempotent",
        now=fixed_now - timedelta(days=90),
    )
    mark_stale_queue_items(db_session, learner_id="learner-reengage-idempotent", now=fixed_now)
    mark_stale_queue_items(db_session, learner_id="learner-retire-idempotent", now=fixed_now)

    re_engage_stale_review_queue_item(
        db_session,
        review_queue_item_id=reengage_item.id,
        actor_id="user-1",
    )
    re_engage_stale_review_queue_item(
        db_session,
        review_queue_item_id=reengage_item.id,
        actor_id="user-1",
    )
    retire_stale_review_queue_item(
        db_session,
        review_queue_item_id=retire_item.id,
        actor_id="user-1",
    )
    retire_stale_review_queue_item(
        db_session,
        review_queue_item_id=retire_item.id,
        actor_id="user-1",
    )
    db_session.commit()

    reengage_events = [
        event
        for event in reengage_item.decision_log.get("events", [])
        if isinstance(event, dict) and event.get("rule") == "stale-re-engage"
    ]
    retire_events = [
        event
        for event in retire_item.decision_log.get("events", [])
        if isinstance(event, dict) and event.get("rule") == "stale-retired"
    ]
    assert len(reengage_events) == 1
    assert len(retire_events) == 1


def test_stale_items_sort_behind_fresh_items(db_session: Session) -> None:
    """Fresh due-review items precede older stale items in the overview."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    stale = [
        seed_new_learning_item(
            db_session,
            learner_id="learner-stale-order",
            knowledge_node_id=f"old-{index}",
            now=fixed_now - timedelta(days=90, minutes=index),
        )
        for index in range(2)
    ]
    fresh = [
        seed_new_learning_item(
            db_session,
            learner_id="learner-stale-order",
            knowledge_node_id=f"fresh-{index}",
            now=fixed_now - timedelta(minutes=index),
        )
        for index in range(2)
    ]
    for item in fresh:
        item.reason_code = "due-review"

    assert mark_stale_queue_items(db_session, learner_id="learner-stale-order", now=fixed_now) == 2
    overview = _personal_overview(db_session, learner_id="learner-stale-order", now=fixed_now)

    assert [item.id for item in overview.items[:2]] == [fresh[1].id, fresh[0].id]
    assert [item.id for item in overview.items[2:]] == [stale[1].id, stale[0].id]


def test_fresh_items_keep_existing_queue_tiebreak_order(db_session: Session) -> None:
    """The stale rank does not disturb due-time, priority, or id ordering."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    earlier_due_at = fixed_now - timedelta(minutes=1)
    low_priority = seed_new_learning_item(
        db_session,
        learner_id="learner-fresh-tiebreaks",
        knowledge_node_id="low-priority",
        priority=0.2,
        now=earlier_due_at,
    )
    same_due_and_priority = [
        seed_new_learning_item(
            db_session,
            learner_id="learner-fresh-tiebreaks",
            knowledge_node_id=f"high-priority-{index}",
            priority=0.8,
            now=earlier_due_at,
        )
        for index in range(2)
    ]
    later = seed_new_learning_item(
        db_session,
        learner_id="learner-fresh-tiebreaks",
        knowledge_node_id="later",
        priority=1.0,
        now=fixed_now,
    )

    overview = _personal_overview(db_session, learner_id="learner-fresh-tiebreaks", now=fixed_now)

    expected = [
        *sorted(same_due_and_priority, key=lambda item: item.id),
        low_priority,
        later,
    ]
    assert [item.id for item in overview.items] == [item.id for item in expected]


def test_fresh_items_survive_a_stale_backlog(db_session: Session) -> None:
    """The daily cap cannot be consumed entirely by a stale backlog."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=utc_now().tzinfo)
    for index in range(30):
        seed_new_learning_item(
            db_session,
            learner_id="learner-stale-backlog",
            knowledge_node_id=f"old-{index}",
            now=fixed_now - timedelta(days=90, minutes=index),
        )
    fresh = [
        seed_new_learning_item(
            db_session,
            learner_id="learner-stale-backlog",
            knowledge_node_id=f"fresh-{index}",
            now=fixed_now - timedelta(minutes=index),
        )
        for index in range(3)
    ]
    for item in fresh:
        item.reason_code = "due-review"

    assert (
        mark_stale_queue_items(db_session, learner_id="learner-stale-backlog", now=fixed_now) == 30
    )
    overview = _personal_overview(
        db_session,
        learner_id="learner-stale-backlog",
        settings=SchedulerSettings(daily_cap=25),
        now=fixed_now,
    )

    assert overview.backlog_total == 33
    assert len(overview.items) == 25
    assert {item.id for item in fresh} <= {item.id for item in overview.items}
