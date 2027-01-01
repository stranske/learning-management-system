"""Acceptance tests for scheduler sustainability controls (issues #24 and #691).

The original three tests for issue #24 were moved here from
``tests/scheduling/test_review_queue.py``. The ordering regressions for #691
exercise the capped learner-visible queue after stale marking.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from lms.auth.models import User, utc_now
from lms.db.base import Base
from lms.export_import import export_jsonl, import_jsonl
from lms.learners.models import Learner
from lms.scheduling.models import ReviewQueueItem, ReviewSchedule
from lms.scheduling.repository import (
    complete_review_queue_item,
    re_engage_stale_review_queue_item,
    retire_stale_review_queue_item,
)
from lms.scheduling.service import (
    ReviewQueueOverview,
    SchedulerSettings,
    apply_resume_ramp,
    classify_stale_review_queue_items,
    end_learner_review_pause,
    freeze_due_items_for_pause,
    get_review_queue_overview,
    mark_stale_queue_items,
    seed_new_learning_item,
    start_learner_review_pause,
)
from tests.knowledge_nodes import add_knowledge_nodes


def _aware_due_at(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _assert_overview_matches_schedules(session: Session, overview: ReviewQueueOverview) -> None:
    for item in overview.items:
        schedule = session.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
        )
        assert schedule is not None
        assert _aware_due_at(schedule.due_at) == _aware_due_at(item.due_at)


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


def test_active_pause_hides_actionable_queue_and_freezes_new_items(db_session: Session) -> None:
    """During pause the capped overview is empty and work added mid-window is frozen."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    db_session.add(User(id="user-pause-queue", username="pause-queue", display_name="Pause"))
    db_session.add(
        Learner(id="learner-pause-queue", user_id="user-pause-queue", display_name="Pause learner")
    )
    db_session.commit()
    seed_new_learning_item(
        db_session,
        learner_id="learner-pause-queue",
        knowledge_node_id="node-before",
        now=fixed_now - timedelta(days=2),
    )
    start_learner_review_pause(
        db_session,
        learner_id="learner-pause-queue",
        pause_until=pause_until,
        now=fixed_now,
    )
    added_during_pause = seed_new_learning_item(
        db_session,
        learner_id="learner-pause-queue",
        knowledge_node_id="node-during",
        now=fixed_now + timedelta(hours=2),
    )
    db_session.commit()

    assert _aware_due_at(added_during_pause.due_at) == pause_until
    overview = _personal_overview(
        db_session,
        learner_id="learner-pause-queue",
        now=fixed_now + timedelta(days=1),
    )
    assert overview.items == []
    assert overview.backlog_total == 2
    assert "review pause is active" in overview.backlog_note


def test_pause_queue_survives_export_import_round_trip(tmp_path: Path, db_session: Session) -> None:
    """Reloaded imports with an active pause keep the review queue non-actionable."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    user = User(id="user-pause-export", username="pause-export", display_name="Export")
    learner = Learner(id="learner-pause-export", user_id=user.id, display_name="Export learner")
    db_session.add_all([user, learner])
    seed_new_learning_item(
        db_session,
        learner_id=learner.id,
        knowledge_node_id="node-export-a",
        now=fixed_now - timedelta(days=1),
    )
    start_learner_review_pause(
        db_session,
        learner_id=learner.id,
        pause_until=pause_until,
        now=fixed_now,
    )
    seed_new_learning_item(
        db_session,
        learner_id=learner.id,
        knowledge_node_id="node-export-b",
        now=fixed_now + timedelta(hours=1),
    )
    add_knowledge_nodes(db_session, "node-export-a", "node-export-b")
    db_session.commit()

    export_path = tmp_path / "pause-queue.jsonl"
    export_path.write_text(
        "\n".join(line for line in export_jsonl(db_session, include_pii="all", confirm_all=True))
        + "\n",
        encoding="utf-8",
    )

    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with session_factory() as imported_session:
        import_jsonl(imported_session, export_path, dry_run=False)
        imported_session.commit()
        overview = get_review_queue_overview(
            imported_session,
            learner_id=learner.id,
            scope="personal",
            now=fixed_now + timedelta(days=2),
        )
        assert overview.items == []
        assert overview.backlog_total == 2
        assert "review pause is active" in overview.backlog_note
        assert overview.pause_until == pause_until

        # Verify import reconciliation did not overwrite original pause-freeze
        # metadata, so an early resume after import still ramps frozen items.
        early_resume = fixed_now + timedelta(days=3)
        _, ramped = end_learner_review_pause(
            imported_session,
            learner_id=learner.id,
            resume_daily_cap=1,
            now=early_resume,
        )
        imported_session.commit()
        assert ramped == 2
        ramped_overview = get_review_queue_overview(
            imported_session,
            learner_id=learner.id,
            scope="personal",
            settings=SchedulerSettings(daily_cap=10, resume_daily_cap=1),
            now=early_resume,
        )
        assert len(ramped_overview.items) == 1
        _assert_overview_matches_schedules(imported_session, ramped_overview)


def test_pause_on_one_learner_leaves_another_learners_queue_actionable(
    db_session: Session,
) -> None:
    """An active pause on learner A does not hide due work for learner B."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    db_session.add(User(id="user-a", username="pause-a", display_name="Learner A"))
    db_session.add(User(id="user-b", username="pause-b", display_name="Learner B"))
    db_session.add_all(
        [
            Learner(id="learner-pause-a", user_id="user-a", display_name="Paused learner"),
            Learner(id="learner-pause-b", user_id="user-b", display_name="Active learner"),
        ]
    )
    seed_new_learning_item(
        db_session,
        learner_id="learner-pause-a",
        knowledge_node_id="node-a",
        now=fixed_now - timedelta(days=1),
    )
    seed_new_learning_item(
        db_session,
        learner_id="learner-pause-b",
        knowledge_node_id="node-b",
        now=fixed_now - timedelta(days=1),
    )
    start_learner_review_pause(
        db_session,
        learner_id="learner-pause-a",
        pause_until=pause_until,
        now=fixed_now,
    )
    db_session.commit()

    paused_overview = _personal_overview(
        db_session,
        learner_id="learner-pause-a",
        now=fixed_now + timedelta(hours=1),
    )
    active_overview = _personal_overview(
        db_session,
        learner_id="learner-pause-b",
        now=fixed_now + timedelta(hours=1),
        settings=SchedulerSettings(daily_cap=5),
    )

    assert paused_overview.items == []
    assert "review pause is active" in paused_overview.backlog_note
    assert len(active_overview.items) == 1
    assert "review pause is active" not in active_overview.backlog_note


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


def test_early_resume_restores_frozen_items_before_ramp(db_session: Session) -> None:
    """Ending pause before ``pause_until`` still ramps frozen backlog gradually."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    early_resume = fixed_now + timedelta(days=3)
    db_session.add(User(id="user-early", username="early", display_name="Early"))
    db_session.add(Learner(id="learner-early", user_id="user-early", display_name="Early learner"))
    items = [
        seed_new_learning_item(
            db_session,
            learner_id="learner-early",
            knowledge_node_id=f"node-{index}",
            now=fixed_now - timedelta(days=index + 1),
        )
        for index in range(4)
    ]
    start_learner_review_pause(
        db_session,
        learner_id="learner-early",
        pause_until=pause_until,
        now=fixed_now,
    )

    _, ramped = end_learner_review_pause(
        db_session,
        learner_id="learner-early",
        resume_daily_cap=2,
        now=early_resume,
    )

    assert ramped == 4
    due_dates = [item.due_at for item in items]
    assert due_dates.count(early_resume) == 2
    assert due_dates.count(early_resume + timedelta(days=1)) == 2
    for item in items:
        assert item.decision_log["events"][-1]["rule"] == "resume-ramp"
        schedule = db_session.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
        )
        assert schedule is not None
        assert _aware_due_at(schedule.due_at) == _aware_due_at(item.due_at)


@pytest.mark.parametrize("resume_mode", ["early", "expired"])
def test_resume_cap_two_exposes_four_frozen_items_over_two_days(
    db_session: Session, resume_mode: Literal["early", "expired"]
) -> None:
    """Early resume and natural expiry both ramp two items per day with matching schedules."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    learner_id = f"learner-ramp-{resume_mode}"
    db_session.add(
        User(id=f"user-{resume_mode}", username=f"ramp-{resume_mode}", display_name="Ramp")
    )
    db_session.add(
        Learner(id=learner_id, user_id=f"user-{resume_mode}", display_name="Ramp learner")
    )
    items = [
        seed_new_learning_item(
            db_session,
            learner_id=learner_id,
            knowledge_node_id=f"node-{index}",
            now=fixed_now - timedelta(days=index + 1),
        )
        for index in range(4)
    ]
    start_learner_review_pause(
        db_session,
        learner_id=learner_id,
        pause_until=pause_until,
        now=fixed_now,
    )
    ramp_settings = SchedulerSettings(daily_cap=10, resume_daily_cap=2)

    if resume_mode == "early":
        day_one = fixed_now + timedelta(days=3)
        end_learner_review_pause(
            db_session,
            learner_id=learner_id,
            resume_daily_cap=2,
            now=day_one,
        )
    else:
        day_one = pause_until
        _personal_overview(db_session, learner_id=learner_id, settings=ramp_settings, now=day_one)
        learner = db_session.get(Learner, learner_id)
        assert learner is not None
        assert learner.review_pause_started_at is None
        assert learner.review_pause_until is None

    ramped_due_dates = sorted(_aware_due_at(item.due_at) for item in items)
    assert ramped_due_dates.count(day_one) == 2
    assert ramped_due_dates.count(day_one + timedelta(days=1)) == 2

    overview_day_one = _personal_overview(
        db_session, learner_id=learner_id, settings=ramp_settings, now=day_one
    )
    assert len(overview_day_one.items) == 2
    _assert_overview_matches_schedules(db_session, overview_day_one)

    for item in overview_day_one.items:
        complete_review_queue_item(
            db_session, review_queue_item_id=item.id, actor_id=f"user-{resume_mode}"
        )
    db_session.flush()

    day_two = day_one + timedelta(days=1)
    overview_day_two = _personal_overview(
        db_session, learner_id=learner_id, settings=ramp_settings, now=day_two
    )
    assert len(overview_day_two.items) == 2
    _assert_overview_matches_schedules(db_session, overview_day_two)
    day_one_ids = {item.id for item in overview_day_one.items}
    day_two_ids = {item.id for item in overview_day_two.items}
    assert day_one_ids.isdisjoint(day_two_ids)
    assert day_one_ids | day_two_ids == {item.id for item in items}


@pytest.mark.parametrize("resume_mode", ["early", "expired"])
def test_repeated_resume_and_queue_reads_keep_dates_and_single_ramp_event(
    db_session: Session, resume_mode: Literal["early", "expired"]
) -> None:
    """Repeated resume calls and queue reads do not drift dates or duplicate ramp events."""
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    pause_until = fixed_now + timedelta(days=7)
    learner_id = f"learner-idempotent-resume-{resume_mode}"
    db_session.add(
        User(id=f"user-idem-{resume_mode}", username=f"idem-{resume_mode}", display_name="Idem")
    )
    db_session.add(
        Learner(id=learner_id, user_id=f"user-idem-{resume_mode}", display_name="Idem learner")
    )
    items = [
        seed_new_learning_item(
            db_session,
            learner_id=learner_id,
            knowledge_node_id=f"node-idem-{resume_mode}-{index}",
            now=fixed_now - timedelta(days=index + 1),
        )
        for index in range(4)
    ]
    start_learner_review_pause(
        db_session,
        learner_id=learner_id,
        pause_until=pause_until,
        now=fixed_now,
    )
    db_session.commit()

    # Starting a second pause while active fails cleanly even after SQLite round-trip.
    with pytest.raises(ValueError, match="already active"):
        start_learner_review_pause(
            db_session,
            learner_id=learner_id,
            pause_until=pause_until + timedelta(days=1),
            now=fixed_now + timedelta(hours=1),
        )

    ramp_settings = SchedulerSettings(daily_cap=10, resume_daily_cap=2)
    if resume_mode == "early":
        day_one = fixed_now + timedelta(days=3)
        _, first_ramped = end_learner_review_pause(
            db_session,
            learner_id=learner_id,
            resume_daily_cap=2,
            now=day_one,
        )
        assert first_ramped == 4
    else:
        day_one = pause_until
        _personal_overview(db_session, learner_id=learner_id, settings=ramp_settings, now=day_one)
    db_session.commit()

    initial_item_dates = {item.id: _aware_due_at(item.due_at) for item in items}
    initial_schedule_dates = {
        item.id: _aware_due_at(
            db_session.scalar(
                select(ReviewSchedule.due_at).where(ReviewSchedule.review_queue_item_id == item.id)
            )
            or fixed_now
        )
        for item in items
    }
    assert initial_schedule_dates == initial_item_dates

    # Repeat resume and overview reads even as the clock moves forward.
    for offset_hours in (0, 2, 5):
        later = day_one + timedelta(hours=offset_hours)
        _, repeated_ramped = end_learner_review_pause(
            db_session,
            learner_id=learner_id,
            resume_daily_cap=2,
            now=later,
        )
        assert repeated_ramped == 0
        _personal_overview(db_session, learner_id=learner_id, settings=ramp_settings, now=later)
    db_session.commit()

    for item in items:
        db_session.refresh(item)
        assert _aware_due_at(item.due_at) == initial_item_dates[item.id]
        schedule = db_session.scalar(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
        )
        assert schedule is not None
        assert _aware_due_at(schedule.due_at) == initial_item_dates[item.id]
        ramp_events = [
            event
            for event in item.decision_log.get("events", [])
            if isinstance(event, dict) and event.get("rule") == "resume-ramp"
        ]
        assert len(ramp_events) == 1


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
