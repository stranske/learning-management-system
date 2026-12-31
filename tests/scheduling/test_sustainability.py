"""Acceptance tests for scheduler sustainability controls (issues #24 and #691).

The original three tests for issue #24 were moved here from
``tests/scheduling/test_review_queue.py``. The ordering regressions for #691
exercise the capped learner-visible queue after stale marking.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from lms.auth.models import utc_now
from lms.scheduling.models import ReviewQueueItem, ReviewSchedule
from lms.scheduling.repository import (
    re_engage_stale_review_queue_item,
    retire_stale_review_queue_item,
)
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
from tests.knowledge_nodes import add_knowledge_nodes


def _personal_overview(session: Session, *, learner_id: str, **kwargs: Any) -> ReviewQueueOverview:
    """Persist the learner's queued nodes as personal, then read the personal overview."""
    node_ids = session.scalars(
        select(ReviewQueueItem.knowledge_node_id).where(ReviewQueueItem.learner_id == learner_id)
    )
    add_knowledge_nodes(session, *set(node_ids))
    return get_review_queue_overview(session, learner_id=learner_id, scope="personal", **kwargs)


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
