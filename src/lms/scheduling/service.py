"""Scheduler service that maps attempts and evidence into review queue items.

The v1 policy is deliberately deterministic and explainable. For the
success path the FSRS evidence adapter is consulted: its rating label and
rule_id are recorded in the decision log for the Inspect surface. When FSRS
returns the terminal ``insufficient-signal`` fallback the internal
``_classify_signal`` function is used so edge cases (e.g.
no explicit correctness flag but a partial score) are handled conservatively.
Non-finite scores use ``non-finite-score`` and map to fail like other Again=1 rules.
Excluded evidence returns a non-FSRS receipt without seeding or advancing a card.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from lms.auth.models import utc_now
from lms.evidence.models import Attempt, EvidenceRecord
from lms.graphs.models import OWNERSHIP_SCOPES, KnowledgeNode
from lms.graphs.repository import list_knowledge_edges
from lms.learners.models import MASTERY_THRESHOLD, Learner
from lms.learners.repository import get_learning_goal
from lms.mastery.service import mastery_estimates_all_scopes
from lms.prompts.models import Prompt
from lms.scheduling import fsrs_engine
from lms.scheduling.card_state import advance_card_state, get_or_seed_card_state
from lms.scheduling.fsrs_adapter import (
    TRANSFER_EXCLUDED_DISTANCES,
    FSRSRating,
    evidence_to_fsrs_rating,
)
from lms.scheduling.models import RemediationTrigger, ReviewQueueItem, ReviewSchedule
from lms.scheduling.repository import (
    count_review_completions_for_scope_on_local_day,
    create_remediation_trigger,
    create_review_queue_item,
    create_review_schedule,
    create_scheduler_decision,
    get_or_create_review_policy,
    list_remediation_triggers,
)
from lms.scheduling.schemas import OwnershipScope


@dataclass(frozen=True)
class ExcludedSchedulingOutcome:
    """Retained evidence that produced no FSRS card, queue item or due date."""

    decision_log: dict[str, Any]
    due_at: None = None
    reason_code: str = "transfer-excluded"
    priority: float = 0.0


DEFAULT_DAILY_CAP = 25
DEFAULT_RESUME_DAILY_CAP = 10
DEFAULT_STALE_AFTER_DAYS = 45
SCHEDULER_POLICY_VERSION = "v1"

SUCCESS_INTERVALS_DAYS: tuple[int, ...] = (1, 3, 7, 14, 28)
LOW_CONFIDENCE_INTERVAL_DAYS = 1
SUCCESS_SCORE_THRESHOLD = 0.85
FAILURE_SCORE_THRESHOLD = 0.5
LOW_CONFIDENCE_RATING_CEILING = 2


@dataclass(frozen=True)
class ScheduleDecision:
    """A scheduler decision rendered into a review queue item."""

    reason_code: str
    reason_explanation: str
    due_at: datetime
    priority: float
    rule: str


@dataclass(frozen=True)
class SchedulerSettings:
    """Learner-level scheduling controls for the v1 queue policy."""

    daily_cap: int = DEFAULT_DAILY_CAP
    pause_until: datetime | None = None
    resume_daily_cap: int = DEFAULT_RESUME_DAILY_CAP
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS

    def __post_init__(self) -> None:
        if self.daily_cap < 1:
            raise ValueError("daily_cap must be at least 1")
        if self.resume_daily_cap < 1:
            raise ValueError("resume_daily_cap must be at least 1")
        if self.stale_after_days < 1:
            raise ValueError("stale_after_days must be at least 1")


@dataclass(frozen=True)
class ReviewQueueOverview:
    """A capped queue plus total backlog context for API responses."""

    items: list[ReviewQueueItem]
    backlog_total: int
    daily_cap: int
    backlog_note: str
    ownership_scope: OwnershipScope
    pause_started_at: datetime | None = None
    pause_until: datetime | None = None


def apply_remediation_triggers(
    session: Session,
    *,
    attempt: Attempt,
    evidence_record: EvidenceRecord,
    now: datetime | None = None,
    rubric_below_feedback_threshold: bool | None = None,
) -> list[ReviewQueueItem]:
    """Apply active remediation triggers that match an attempt/evidence signal."""
    decision_now = now or utc_now()
    matched_items: list[ReviewQueueItem] = []
    triggers = list_remediation_triggers(
        session,
        knowledge_node_id=evidence_record.knowledge_node_id,
    )
    for trigger in triggers:
        if not _trigger_matches(
            trigger.trigger_type,
            trigger.trigger_rules,
            attempt,
            evidence_record,
            rubric_below_feedback_threshold=rubric_below_feedback_threshold,
        ):
            continue
        policy = get_or_create_review_policy(
            session,
            reason_code="remediation",
            policy_version=SCHEDULER_POLICY_VERSION,
            name="M5 deterministic remediation trigger",
            settings={
                "trigger_id": trigger.id,
                "trigger_type": trigger.trigger_type,
                "trigger_rules": trigger.trigger_rules,
            },
            ownership_scope=trigger.ownership_scope,
        )
        rationale = _trigger_rationale(trigger.trigger_type, trigger.trigger_rules)
        item = create_review_queue_item(
            session,
            learner_id=attempt.learner_id,
            knowledge_node_id=evidence_record.knowledge_node_id,
            reason_code="remediation",
            reason_explanation=rationale,
            due_at=decision_now,
            decision_log={
                "rule": trigger.trigger_type,
                "signal": "remediation-trigger",
                "inputs": {
                    "attempt_id": attempt.id,
                    "evidence_record_id": evidence_record.id,
                    "trigger_id": trigger.id,
                    "pattern_id": trigger.pattern_id,
                },
            },
            priority=float(trigger.trigger_rules.get("priority", 0.9)),
            source_attempt_id=attempt.id,
            source_evidence_record_id=evidence_record.id,
        )
        _maybe_freeze_queue_item_for_active_pause(session, item, now=decision_now)
        schedule = create_review_schedule(
            session,
            learner_id=attempt.learner_id,
            knowledge_node_id=evidence_record.knowledge_node_id,
            reason_code="remediation",
            due_at=item.due_at,
            policy_version=SCHEDULER_POLICY_VERSION,
            review_policy_id=policy.id,
            review_queue_item_id=item.id,
            knowledge_type=evidence_record.knowledge_type,
            ownership_scope=trigger.ownership_scope,
            source_evidence_record_id=evidence_record.id,
        )
        create_scheduler_decision(
            session,
            learner_id=attempt.learner_id,
            knowledge_node_id=evidence_record.knowledge_node_id,
            reason_code="remediation",
            decision_rationale=rationale,
            policy_version=SCHEDULER_POLICY_VERSION,
            decision_log={
                "rule": trigger.trigger_type,
                "trigger_id": trigger.id,
                "trigger_rules": trigger.trigger_rules,
            },
            review_policy_id=policy.id,
            review_schedule_id=schedule.id,
            review_queue_item_id=item.id,
            source_evidence_record_id=evidence_record.id,
            knowledge_type=evidence_record.knowledge_type,
            ownership_scope=trigger.ownership_scope,
            support_level=evidence_record.support_level,
        )
        matched_items.append(item)
    session.flush()
    return matched_items


def create_failed_prerequisite_trigger(
    session: Session,
    *,
    knowledge_node_id: str,
    ownership_scope: str,
    pattern_id: str | None = None,
    prerequisite_node_id: str | None = None,
    priority: float = 0.9,
) -> RemediationTrigger:
    """Create the common M5 failed-prerequisite trigger shape."""
    rules: dict[str, Any] = {"priority": priority}
    if prerequisite_node_id is not None:
        rules["prerequisite_node_id"] = prerequisite_node_id
    return create_remediation_trigger(
        session,
        knowledge_node_id=knowledge_node_id,
        trigger_type="failed-prerequisite",
        trigger_rules=rules,
        ownership_scope=ownership_scope,
        pattern_id=pattern_id,
    )


def _binary_incorrect_signal(
    evidence_record: EvidenceRecord,
    *,
    rubric_below_feedback_threshold: bool | None,
) -> bool:
    if evidence_record.correctness is False:
        return True
    return evidence_record.correctness is None and rubric_below_feedback_threshold is True


def _trigger_matches(
    trigger_type: str,
    trigger_rules: dict[str, Any],
    attempt: Attempt,
    evidence_record: EvidenceRecord,
    *,
    rubric_below_feedback_threshold: bool | None = None,
) -> bool:
    if trigger_type == "failed-prerequisite":
        if not _binary_incorrect_signal(
            evidence_record,
            rubric_below_feedback_threshold=rubric_below_feedback_threshold,
        ):
            return False
        prerequisite_node_id = trigger_rules.get("prerequisite_node_id")
        if prerequisite_node_id is None:
            return True
        metadata = attempt.response_metadata or {}
        failed_prerequisite_ids = metadata.get("failed_prerequisite_ids") or []
        return prerequisite_node_id in failed_prerequisite_ids
    if trigger_type == "repeated-incorrect-attempts":
        minimum = int(trigger_rules.get("min_attempts", 2))
        metadata = attempt.response_metadata or {}
        return int(metadata.get("incorrect_attempt_count", 0)) >= minimum
    if trigger_type == "high-confidence-error":
        minimum_confidence = int(trigger_rules.get("min_confidence", 4))
        confidence = evidence_record.confidence_rating or attempt.confidence_rating or 0
        return (
            _binary_incorrect_signal(
                evidence_record,
                rubric_below_feedback_threshold=rubric_below_feedback_threshold,
            )
            and confidence >= minimum_confidence
        )
    if trigger_type == "hint-dependence":
        return (
            evidence_record.hint_used
            or attempt.hint_used
            or evidence_record.support_level in {"hint", "reference", "worked-example", "coach"}
        )
    if trigger_type == "manual-author-flag":
        return bool((attempt.response_metadata or {}).get("manual_author_flag"))
    return False


def _trigger_rationale(trigger_type: str, trigger_rules: dict[str, Any]) -> str:
    if trigger_type == "failed-prerequisite":
        prerequisite = trigger_rules.get("prerequisite_node_id")
        suffix = f" for prerequisite {prerequisite}" if prerequisite else ""
        return f"Schedule remediation after a failed prerequisite signal{suffix}."
    if trigger_type == "repeated-incorrect-attempts":
        return "Schedule remediation after repeated incorrect attempts."
    if trigger_type == "high-confidence-error":
        return "Schedule remediation for a high-confidence error."
    if trigger_type == "hint-dependence":
        return "Schedule remediation because the learner depended on support."
    return "Schedule remediation from an author-flagged trigger."


def _count_prior_successful_reviews(
    session: Session, *, learner_id: str, knowledge_node_id: str
) -> int:
    """Count past completed due-review/new-learning items for this learner+node."""
    statement = (
        select(func.count())
        .select_from(ReviewQueueItem)
        .where(
            ReviewQueueItem.learner_id == learner_id,
            ReviewQueueItem.knowledge_node_id == knowledge_node_id,
            ReviewQueueItem.status == "completed",
            ReviewQueueItem.reason_code.in_(("due-review", "new-learning")),
        )
    )
    return int(session.scalar(statement) or 0)


def _local_day_bounds_utc(*, zone: ZoneInfo, instant: datetime) -> tuple[datetime, datetime]:
    """Return UTC half-open bounds for the local calendar day containing ``instant``."""
    aware = instant if instant.tzinfo is not None else instant.replace(tzinfo=UTC)
    local = aware.astimezone(zone)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def _learner_zone(learner: Learner | None) -> ZoneInfo:
    """Resolve the learner's IANA timezone, falling back to UTC when invalid or missing."""
    key = learner.timezone if learner is not None and learner.timezone else "UTC"
    try:
        return ZoneInfo(key)
    except Exception:
        return ZoneInfo("UTC")


def _pending_queue_statement(*, learner_id: str, scope: OwnershipScope | None) -> Any:
    """Return the standard pending queue statement ordered by scheduler priority.

    ``scope`` is required so every caller states its ownership boundary; ``None``
    is reserved for learner-wide queue maintenance (pause, stale, resume ramp),
    never for learner-facing reads.
    """
    statement = select(ReviewQueueItem).where(
        ReviewQueueItem.learner_id == learner_id,
        ReviewQueueItem.status == "pending",
    )
    if scope is not None:
        statement = statement.join(
            KnowledgeNode, KnowledgeNode.id == ReviewQueueItem.knowledge_node_id
        ).where(KnowledgeNode.ownership_scope == scope)
    return statement.order_by(
        case((ReviewQueueItem.reason_code == "stale", 1), else_=0),
        ReviewQueueItem.due_at.asc(),
        ReviewQueueItem.priority.desc(),
        ReviewQueueItem.id,
    )


def _append_decision_event(item: ReviewQueueItem, event: dict[str, Any]) -> None:
    """Add a deterministic event to the queue item's decision log."""
    log = dict(item.decision_log or {})
    events = list(log.get("events", []))
    events.append(event)
    log["events"] = events
    item.decision_log = log


def _normalize_due_at(value: datetime) -> datetime:
    """Compare and persist due times in UTC regardless of tz-aware input."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _due_at_from_decision_log(value: str) -> datetime:
    """Parse an ISO due timestamp stored on a decision-log event."""
    return _normalize_due_at(datetime.fromisoformat(value))


def _latest_decision_event(item: ReviewQueueItem, rule: str) -> dict[str, Any] | None:
    """Return the newest decision-log event with ``rule``, if any."""
    events = list((item.decision_log or {}).get("events", []))
    for raw_event in reversed(events):
        if not isinstance(raw_event, dict):
            continue
        event: dict[str, Any] = raw_event
        if event.get("rule") == rule:
            return event
    return None


def _sync_review_schedules_for_queue_item(session: Session, item: ReviewQueueItem) -> int:
    """Align scheduled ``ReviewSchedule`` rows with the queue item's ``due_at``."""
    target_due_at = _normalize_due_at(item.due_at)
    changed = 0
    for schedule in session.scalars(
        select(ReviewSchedule).where(
            ReviewSchedule.review_queue_item_id == item.id,
            ReviewSchedule.schedule_state == "scheduled",
        )
    ):
        if _normalize_due_at(schedule.due_at) != target_due_at:
            schedule.due_at = target_due_at
            changed += 1
    return changed


def _active_review_pause_window(
    learner: Learner | None,
    decision_now: datetime,
) -> tuple[datetime, datetime] | None:
    """Return ``(pause_started, pause_until)`` when a vacation window is in effect."""
    if learner is None:
        return None
    if learner.review_pause_started_at is None or learner.review_pause_until is None:
        return None
    now_utc = _normalize_due_at(decision_now)
    pause_until = _normalize_due_at(learner.review_pause_until)
    if now_utc >= pause_until:
        return None
    pause_started = _normalize_due_at(learner.review_pause_started_at)
    return pause_started, pause_until


def _maybe_freeze_queue_item_for_active_pause(
    session: Session,
    item: ReviewQueueItem,
    *,
    now: datetime | None = None,
) -> bool:
    """Freeze one new queue item when its learner is in an active review pause."""
    decision_now = _normalize_due_at(now or utc_now())
    learner = session.get(Learner, item.learner_id)
    window = _active_review_pause_window(learner, decision_now)
    if window is None:
        return False
    _, pause_until = window
    if item.reason_code == "stale":
        return False
    if _normalize_due_at(item.due_at) > pause_until:
        return False
    latest_freeze = _latest_decision_event(item, "pause-freeze")
    if (
        _normalize_due_at(item.due_at) == pause_until
        and latest_freeze is not None
        and _due_at_from_decision_log(latest_freeze["pause_until"]) == pause_until
    ):
        return False
    original_due_at = _normalize_due_at(item.due_at)
    item.due_at = pause_until
    item.priority = min(item.priority, 0.6)
    _append_decision_event(
        item,
        {
            "rule": "pause-freeze",
            "at": decision_now.isoformat(),
            "original_due_at": original_due_at.isoformat(),
            "pause_until": pause_until.isoformat(),
        },
    )
    _sync_review_schedules_for_queue_item(session, item)
    session.flush()
    return True


def reconcile_active_review_pauses_after_import(
    session: Session,
    *,
    now: datetime | None = None,
) -> int:
    """Reconcile queue freeze state for learners with an active pause after import."""
    decision_now = _normalize_due_at(now or utc_now())
    frozen_total = 0
    learners = session.scalars(
        select(Learner).where(
            Learner.review_pause_started_at.is_not(None),
            Learner.review_pause_until.is_not(None),
        )
    )
    for learner in learners:
        window = _active_review_pause_window(learner, decision_now)
        if window is None:
            continue
        _, pause_until = window
        frozen_total += freeze_due_items_for_pause(
            session,
            learner_id=learner.id,
            pause_until=pause_until,
            now=decision_now,
        )
    return frozen_total


def start_learner_review_pause(
    session: Session,
    *,
    learner_id: str,
    pause_until: datetime,
    now: datetime | None = None,
) -> tuple[Learner, int]:
    """Persist a pause window on the learner and freeze due queue items."""
    decision_now = _normalize_due_at(now or utc_now())
    pause_until_utc = _normalize_due_at(pause_until)
    if pause_until_utc <= decision_now:
        raise ValueError("pause_until must be after the current time")
    learner = session.get(Learner, learner_id)
    if learner is None:
        raise LookupError(f"learner {learner_id!r} not found")
    if (
        learner.review_pause_started_at is not None
        and learner.review_pause_until is not None
        and _normalize_due_at(learner.review_pause_until) > decision_now
    ):
        raise ValueError("review pause is already active")
    learner.review_pause_started_at = decision_now
    learner.review_pause_until = pause_until_utc
    frozen_count = freeze_due_items_for_pause(
        session,
        learner_id=learner_id,
        pause_until=pause_until_utc,
        now=decision_now,
    )
    return learner, frozen_count


def end_learner_review_pause(
    session: Session,
    *,
    learner_id: str,
    resume_daily_cap: int = DEFAULT_RESUME_DAILY_CAP,
    now: datetime | None = None,
) -> tuple[Learner, int]:
    """Clear the learner pause window and spread any due backlog gradually.

    Repeated resume requests after the pause has already been cleared (either
    manually or via natural expiry) are idempotent: they leave existing due
    dates untouched and append no duplicate ramp events.
    """
    decision_now = _normalize_due_at(now or utc_now())
    learner = session.get(Learner, learner_id)
    if learner is None:
        raise LookupError(f"learner {learner_id!r} not found")
    if learner.review_pause_started_at is None or learner.review_pause_until is None:
        return learner, 0
    learner.review_pause_started_at = None
    learner.review_pause_until = None
    restore_pause_frozen_due_times(session, learner_id=learner_id, now=decision_now)
    ramped_count = apply_resume_ramp(
        session,
        learner_id=learner_id,
        daily_cap=resume_daily_cap,
        now=decision_now,
    )
    return learner, ramped_count


def maybe_finalize_expired_review_pause(
    session: Session,
    *,
    learner_id: str,
    resume_daily_cap: int = DEFAULT_RESUME_DAILY_CAP,
    now: datetime | None = None,
) -> int:
    """Apply resume ramp when ``pause_until`` has passed but the window is still stored."""
    decision_now = _normalize_due_at(now or utc_now())
    learner = session.get(Learner, learner_id)
    if learner is None:
        return 0
    if learner.review_pause_started_at is None or learner.review_pause_until is None:
        return 0
    pause_until = _normalize_due_at(learner.review_pause_until)
    if decision_now < pause_until:
        return 0
    learner.review_pause_started_at = None
    learner.review_pause_until = None
    restore_pause_frozen_due_times(session, learner_id=learner_id, now=decision_now)
    ramped_count = apply_resume_ramp(
        session,
        learner_id=learner_id,
        daily_cap=resume_daily_cap,
        now=decision_now,
    )
    return ramped_count


def restore_pause_frozen_due_times(
    session: Session,
    *,
    learner_id: str,
    now: datetime | None = None,
) -> int:
    """Restore ``due_at`` from the latest ``pause-freeze`` event before resume ramp."""
    decision_now = _normalize_due_at(now or utc_now())
    items = list(session.scalars(_pending_queue_statement(learner_id=learner_id, scope=None)))
    restored = 0
    for item in items:
        if item.reason_code == "stale":
            continue
        freeze_event = _latest_decision_event(item, "pause-freeze")
        if freeze_event is None:
            continue
        pause_until = _due_at_from_decision_log(freeze_event["pause_until"])
        original_due_at = _due_at_from_decision_log(freeze_event["original_due_at"])
        if _normalize_due_at(item.due_at) != pause_until:
            continue
        if _normalize_due_at(item.due_at) == original_due_at:
            continue
        item.due_at = original_due_at
        _append_decision_event(
            item,
            {
                "rule": "pause-unfreeze",
                "at": decision_now.isoformat(),
                "original_due_at": original_due_at.isoformat(),
                "pause_until": pause_until.isoformat(),
            },
        )
        _sync_review_schedules_for_queue_item(session, item)
        restored += 1
    session.flush()
    return restored


def freeze_due_items_for_pause(
    session: Session,
    *,
    learner_id: str,
    pause_until: datetime,
    now: datetime | None = None,
) -> int:
    """Freeze pending items due within the pause window until the window ends."""
    decision_now = _normalize_due_at(now or utc_now())
    pause_until_utc = _normalize_due_at(pause_until)
    if pause_until_utc <= decision_now:
        return 0

    items = list(
        session.scalars(
            _pending_queue_statement(learner_id=learner_id, scope=None).where(
                ReviewQueueItem.due_at <= pause_until_utc,
                ReviewQueueItem.reason_code != "stale",
            )
        )
    )
    frozen = 0
    for item in items:
        latest_freeze = _latest_decision_event(item, "pause-freeze")
        if (
            _normalize_due_at(item.due_at) == pause_until_utc
            and latest_freeze is not None
            and _due_at_from_decision_log(latest_freeze["pause_until"]) == pause_until_utc
        ):
            _sync_review_schedules_for_queue_item(session, item)
            continue
        original_due_at = _normalize_due_at(item.due_at)
        item.due_at = pause_until_utc
        item.priority = min(item.priority, 0.6)
        _append_decision_event(
            item,
            {
                "rule": "pause-freeze",
                "at": decision_now.isoformat(),
                "original_due_at": original_due_at.isoformat(),
                "pause_until": pause_until_utc.isoformat(),
            },
        )
        _sync_review_schedules_for_queue_item(session, item)
        frozen += 1
    session.flush()
    return frozen


def mark_stale_queue_items(
    session: Session,
    *,
    learner_id: str,
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS,
    now: datetime | None = None,
) -> int:
    """Mark old pending items stale instead of forcing a large overdue queue."""
    if stale_after_days < 1:
        raise ValueError("stale_after_days must be at least 1")
    decision_now = now or utc_now()
    stale_before = decision_now - timedelta(days=stale_after_days)
    items = list(
        session.scalars(
            _pending_queue_statement(learner_id=learner_id, scope=None).where(
                ReviewQueueItem.due_at < stale_before,
                ReviewQueueItem.reason_code.in_(("new-learning", "due-review", "overdue")),
            )
        )
    )
    for item in items:
        original_reason_code = item.reason_code
        original_due_at = item.due_at
        item.reason_code = "stale"
        item.reason_explanation = (
            "This item is old enough to be treated as stale. Re-engage it, retire it, "
            "or adjust the learning goal instead of forcing catch-up."
        )
        item.priority = min(item.priority, 0.3)
        _append_decision_event(
            item,
            {
                "rule": "mark-stale",
                "at": decision_now.isoformat(),
                "stale_after_days": stale_after_days,
                "original_reason_code": original_reason_code,
                "original_due_at": original_due_at.isoformat(),
            },
        )
        schedules = session.scalars(
            select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
        )
        for schedule in schedules:
            schedule.schedule_state = "stale"
            schedule.reason_code = "stale"
            schedule.updated_at = decision_now
    session.flush()
    return len(items)


def classify_stale_review_queue_items(
    session: Session,
    *,
    learner_id: str,
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS,
    now: datetime | None = None,
) -> int:
    """Run stale classification before queue reads; safe to call repeatedly."""
    return mark_stale_queue_items(
        session,
        learner_id=learner_id,
        stale_after_days=stale_after_days,
        now=now,
    )


def apply_resume_ramp(
    session: Session,
    *,
    learner_id: str,
    daily_cap: int = DEFAULT_RESUME_DAILY_CAP,
    now: datetime | None = None,
) -> int:
    """Spread an overdue backlog over future days after a pause."""
    if daily_cap < 1:
        raise ValueError("daily_cap must be at least 1")
    decision_now = _normalize_due_at(now or utc_now())
    due_items = list(
        session.scalars(
            _pending_queue_statement(learner_id=learner_id, scope=None).where(
                ReviewQueueItem.due_at <= decision_now,
                ReviewQueueItem.reason_code != "stale",
            )
        )
    )
    changed = 0
    for index, item in enumerate(due_items):
        day_offset = index // daily_cap
        target_due_at = decision_now + timedelta(days=day_offset)
        target_due_at = _normalize_due_at(target_due_at)
        if _normalize_due_at(item.due_at) != target_due_at:
            original_due_at = item.due_at
            item.due_at = target_due_at
            _append_decision_event(
                item,
                {
                    "rule": "resume-ramp",
                    "at": decision_now.isoformat(),
                    "daily_cap": daily_cap,
                    "original_due_at": original_due_at.isoformat(),
                    "new_due_at": target_due_at.isoformat(),
                },
            )
            changed += 1
        _sync_review_schedules_for_queue_item(session, item)
    session.flush()
    return changed


def get_review_queue_overview(
    session: Session,
    *,
    learner_id: str,
    scope: OwnershipScope,
    settings: SchedulerSettings | None = None,
    now: datetime | None = None,
    page_limit: int | None = None,
) -> ReviewQueueOverview:
    """Return one scope's capped pending queue view.

    Both ``backlog_total`` and the ``daily_cap`` slice are computed after the
    ownership-scope filter, so one scope's load never spends the other's cap.
    Completed reviews earlier in the learner's local day reduce the remaining
    allowance without changing ``daily_cap``.

    When a stored pause window has ended, this call finalizes it and spreads
    frozen items using ``resume_daily_cap`` before computing the visible queue.
    """
    if scope not in OWNERSHIP_SCOPES:
        raise ValueError(f"unknown ownership scope {scope!r}; expected one of {OWNERSHIP_SCOPES}")
    scheduler_settings = settings or SchedulerSettings()
    decision_now = _normalize_due_at(now or utc_now())
    learner = session.get(Learner, learner_id)
    maybe_finalize_expired_review_pause(
        session,
        learner_id=learner_id,
        resume_daily_cap=scheduler_settings.resume_daily_cap,
        now=decision_now,
    )
    if learner is not None:
        session.refresh(learner)
    zone = _learner_zone(learner)
    day_start, day_end = _local_day_bounds_utc(zone=zone, instant=decision_now)
    completed_today = count_review_completions_for_scope_on_local_day(
        session,
        learner_id=learner_id,
        scope=scope,
        day_start_utc=day_start,
        day_end_utc=day_end,
    )
    remaining_allowance = max(0, scheduler_settings.daily_cap - completed_today)
    pending = _pending_queue_statement(learner_id=learner_id, scope=scope)

    backlog_total = int(
        session.scalar(select(func.count()).select_from(pending.order_by(None).subquery())) or 0
    )
    pause_window = _active_review_pause_window(learner, decision_now)
    due_pending = pending.where(ReviewQueueItem.due_at <= decision_now)
    if pause_window is not None:
        _, pause_until = pause_window
        due_pending = due_pending.where(ReviewQueueItem.due_at >= pause_until)
    offer_limit = remaining_allowance
    if page_limit is not None:
        offer_limit = min(offer_limit, page_limit)
    if offer_limit < 1:
        items: list[ReviewQueueItem] = []
    else:
        items = list(session.scalars(due_pending.limit(offer_limit)))
    if remaining_allowance < 1 and completed_today >= scheduler_settings.daily_cap:
        allowance_note = (
            f"Today's review allowance is complete ({scheduler_settings.daily_cap}). "
            "More due work resumes on the next local day. "
        )
    elif remaining_allowance < scheduler_settings.daily_cap:
        allowance_note = f"showing up to {remaining_allowance} more today. "
    else:
        allowance_note = f"showing up to {scheduler_settings.daily_cap} today. "
    if pause_window is not None:
        allowance_note = "review pause is active; due work resumes after the vacation window ends. "
    backlog_note = (
        f"{backlog_total} pending item(s); {allowance_note}"
        "The total is informational, not an obligation score."
    )
    return ReviewQueueOverview(
        items=items,
        backlog_total=backlog_total,
        daily_cap=scheduler_settings.daily_cap,
        backlog_note=backlog_note,
        ownership_scope=scope,
        pause_started_at=pause_window[0] if pause_window is not None else None,
        pause_until=pause_window[1] if pause_window is not None else None,
    )


def _success_interval_days(prior_successes: int) -> int:
    """Pick a v1 spaced-repetition interval from a fixed ramp."""
    if prior_successes < 0:
        prior_successes = 0
    if prior_successes >= len(SUCCESS_INTERVALS_DAYS):
        return SUCCESS_INTERVALS_DAYS[-1]
    return SUCCESS_INTERVALS_DAYS[prior_successes]


_SIGNAL_ORDER: dict[str, int] = {"fail": 0, "low-confidence-success": 1, "success": 2}


def _fsrs_to_signal(rating: FSRSRating) -> str | None:
    """Map a clear FSRS rating to an internal signal string.

    Only the terminal insufficient-signal fallback defers to the internal
    classifier. Excluded evidence is intercepted before this mapping and cannot
    become an interval update.
    """
    if not rating.scheduling_included or rating.rule_id == "insufficient-signal":
        return None
    if rating.value == 1:
        return "fail"
    if rating.value == 2:
        return "low-confidence-success"
    return "success"


_RATING_VALUE_BY_SIGNAL: dict[str, int] = {
    "fail": 1,
    "low-confidence-success": 2,
    "success": 3,
}


def _signal_to_rating_value(signal: str, *, fsrs_value: int | None = None) -> int:
    """Map the blended internal signal onto an FSRS 1-4 rating value."""
    value = _RATING_VALUE_BY_SIGNAL.get(signal, 2)
    if fsrs_value is None:
        return value
    return min(fsrs_value, 4 if signal == "success" else value)


def _conservative_signal(a: str, b: str) -> str:
    """Return the more conservative (lower-confidence) of two signal strings."""
    return a if _SIGNAL_ORDER[a] <= _SIGNAL_ORDER[b] else b


def _classify_signal(
    *,
    correctness: bool | None,
    normalized_score: float | None,
    confidence_rating: int | None,
    support_level: str,
) -> str:
    """Return one of: 'fail', 'low-confidence-success', 'success'."""
    if correctness is False:
        return "fail"
    if normalized_score is not None and normalized_score < FAILURE_SCORE_THRESHOLD:
        return "fail"
    if (
        confidence_rating is not None
        and confidence_rating <= LOW_CONFIDENCE_RATING_CEILING
        and (correctness is True or normalized_score is not None)
    ):
        return "low-confidence-success"
    if support_level not in ("none", ""):
        return "low-confidence-success"
    if normalized_score is not None and normalized_score < SUCCESS_SCORE_THRESHOLD:
        return "low-confidence-success"
    if correctness is True or (
        normalized_score is not None and normalized_score >= SUCCESS_SCORE_THRESHOLD
    ):
        return "success"
    return "low-confidence-success"


def _explain_success_fsrs(*, prior_successes: int, interval_days: float, tier: str) -> str:
    """Render the explanation for an FSRS-scheduled future review."""
    policy = fsrs_engine.tier_policy(tier)
    rounded = int(round(interval_days))
    target = int(round(policy.desired_retention * 100))
    if prior_successes == 0:
        return (
            f"Correct on first review. Next check in {rounded} day(s), the point where "
            f"recall is predicted to fall to the {tier} target of {target}%."
        )
    return (
        f"{prior_successes} prior successful review(s). Next check in {rounded} day(s) — "
        f"the {tier} tier holds predicted recall at {target}%."
    )


def _explain_success(prior_successes: int, interval_days: int) -> str:
    """Render plain-language explanation for a scheduled future review."""
    if prior_successes == 0:
        return (
            f"Correct on first review. Re-checking in {interval_days} day(s) to "
            "confirm retention while the memory is fresh."
        )
    return (
        f"{prior_successes} prior successful review(s) on this concept. "
        f"Next check scheduled in {interval_days} day(s) using the v1 spaced ramp."
    )


def _explain_low_confidence(reason: str) -> str:
    """Render plain-language explanation for a low-confidence success."""
    return (
        "Got it, but with low confidence or support "
        f"({reason}). Scheduling a short follow-up review to consolidate before "
        "stretching the interval."
    )


def _explain_failure() -> str:
    """Render plain-language explanation for a failed retrieval."""
    return (
        "Did not retrieve the target. Adding an immediate remediation item so the "
        "learner can rebuild the connection before more practice."
    )


def _decide(
    *,
    signal: str,
    now: datetime,
    prior_successes: int,
    confidence_rating: int | None,
    support_level: str,
    normalized_score: float | None,
    success_due_at: datetime | None = None,
    success_tier: str | None = None,
) -> ScheduleDecision:
    """Translate a classified signal into a single scheduling decision."""
    if signal == "fail":
        return ScheduleDecision(
            reason_code="remediation",
            reason_explanation=_explain_failure(),
            due_at=now,
            priority=0.9,
            rule="failure-immediate-remediation",
        )
    if signal == "low-confidence-success":
        reasons: list[str] = []
        if confidence_rating is not None and confidence_rating <= LOW_CONFIDENCE_RATING_CEILING:
            reasons.append(f"confidence={confidence_rating}/5")
        if support_level not in ("none", ""):
            reasons.append(f"support={support_level}")
        if normalized_score is not None and normalized_score < SUCCESS_SCORE_THRESHOLD:
            reasons.append(f"normalized_score={normalized_score:.2f}")
        if not reasons:
            reasons.append("low-confidence signal")
        return ScheduleDecision(
            reason_code="due-review",
            reason_explanation=_explain_low_confidence(", ".join(reasons)),
            due_at=now + timedelta(days=LOW_CONFIDENCE_INTERVAL_DAYS),
            priority=0.7,
            rule="low-confidence-shortened-interval",
        )
    if success_due_at is None:
        # No memory state supplied (helper-level callers and tests): fall back
        # to the legacy ladder so the function stays usable standalone.
        interval = _success_interval_days(prior_successes)
        return ScheduleDecision(
            reason_code="due-review",
            reason_explanation=_explain_success(prior_successes, interval),
            due_at=now + timedelta(days=interval),
            priority=0.4,
            rule=f"success-ramp-step-{prior_successes}",
        )
    interval_days = max(0.0, (success_due_at - now).total_seconds() / 86400.0)
    return ScheduleDecision(
        reason_code="due-review",
        reason_explanation=_explain_success_fsrs(
            prior_successes=prior_successes,
            interval_days=interval_days,
            tier=success_tier or fsrs_engine.DEFAULT_RETENTION_TIER,
        ),
        due_at=success_due_at,
        priority=0.4,
        rule=f"fsrs-{success_tier or fsrs_engine.DEFAULT_RETENTION_TIER}-review",
    )


def _knowledge_node_metadata(
    session: Session,
    *,
    knowledge_node_id: str,
    fallback_knowledge_type: str | None = None,
) -> tuple[str | None, str | None]:
    """Return knowledge type and ownership scope when a graph node exists."""
    node = session.get(KnowledgeNode, knowledge_node_id)
    if node is None:
        return fallback_knowledge_type, None
    return node.knowledge_type, node.ownership_scope


def _record_schedule_and_decision(
    session: Session,
    *,
    item: ReviewQueueItem,
    policy_settings: dict[str, Any],
    decision_log: dict[str, Any],
    knowledge_type: str | None,
    ownership_scope: str | None,
    support_level: str | None,
) -> None:
    """Persist durable policy, schedule, and decision rows for a queue item."""
    policy = get_or_create_review_policy(
        session,
        reason_code=item.reason_code,
        policy_version=SCHEDULER_POLICY_VERSION,
        name=f"Scheduler {SCHEDULER_POLICY_VERSION} {item.reason_code}",
        knowledge_type=knowledge_type,
        ownership_scope=ownership_scope,
        settings=policy_settings,
    )
    schedule = create_review_schedule(
        session,
        learner_id=item.learner_id,
        knowledge_node_id=item.knowledge_node_id,
        review_policy_id=policy.id,
        review_queue_item_id=item.id,
        reason_code=item.reason_code,
        due_at=item.due_at,
        policy_version=policy.policy_version,
        knowledge_type=knowledge_type,
        ownership_scope=ownership_scope,
        source_evidence_record_id=item.source_evidence_record_id,
    )
    create_scheduler_decision(
        session,
        learner_id=item.learner_id,
        knowledge_node_id=item.knowledge_node_id,
        review_policy_id=policy.id,
        review_schedule_id=schedule.id,
        review_queue_item_id=item.id,
        source_evidence_record_id=item.source_evidence_record_id,
        reason_code=item.reason_code,
        decision_rationale=item.reason_explanation,
        policy_version=policy.policy_version,
        knowledge_type=knowledge_type,
        ownership_scope=ownership_scope,
        support_level=support_level,
        decision_log=decision_log,
    )


PROMPT_CLASS_TIMING_MIN_SAMPLES = 3


def _prompt_class_timing_context(
    session: Session, attempt: Attempt, evidence: EvidenceRecord
) -> tuple[float | None, int, bool]:
    """Use prior unassisted successes in this learner's ownership-scoped class.

    A class is knowledge type, cognitive action, demand and answer form. Missing
    prompts or insufficient history have no Easy timing threshold.
    """
    prior_attempt = (
        Attempt.learner_id == attempt.learner_id,
        Attempt.id != attempt.id,
        Attempt.created_at < attempt.created_at,
    )
    first = not bool(
        session.scalar(
            select(Attempt.id)
            .where(*prior_attempt, Attempt.prompt_id == attempt.prompt_id)
            .limit(1)
        )
    )
    prompt = session.get(Prompt, attempt.prompt_id)
    node = session.get(KnowledgeNode, evidence.knowledge_node_id)
    if prompt is None or node is None or prompt.target_node_id != node.id:
        return None, 0, first
    # Resolve the current grade before filtering. Otherwise an older successful
    # row survives a later failing/supported grade on the same attempt.
    latest_evidence = (
        select(
            EvidenceRecord.id,
            func.row_number()
            .over(
                partition_by=EvidenceRecord.attempt_id,
                order_by=(EvidenceRecord.timestamp.desc(), EvidenceRecord.id.desc()),
            )
            .label("ordinal"),
        )
        .join(Attempt, EvidenceRecord.attempt_id == Attempt.id)
        .where(*prior_attempt)
        .subquery()
    )
    samples = session.scalars(
        select(EvidenceRecord)
        .join(Attempt, EvidenceRecord.attempt_id == Attempt.id)
        .join(Prompt, EvidenceRecord.prompt_id == Prompt.id)
        .join(KnowledgeNode, Prompt.target_node_id == KnowledgeNode.id)
        .join(latest_evidence, latest_evidence.c.id == EvidenceRecord.id)
        .where(
            latest_evidence.c.ordinal == 1,
            *prior_attempt,
            EvidenceRecord.learner_id == attempt.learner_id,
            EvidenceRecord.knowledge_node_id == Prompt.target_node_id,
            Attempt.prompt_id == Prompt.id,
            KnowledgeNode.ownership_scope == node.ownership_scope,
            Prompt.knowledge_type == prompt.knowledge_type,
            Prompt.intended_cognitive_action == prompt.intended_cognitive_action,
            Prompt.demand_level == prompt.demand_level,
            Prompt.expected_answer_form == prompt.expected_answer_form,
            EvidenceRecord.response_time_seconds > 0,
            EvidenceRecord.correctness.is_(True),
            EvidenceRecord.confidence_rating >= 3,
            EvidenceRecord.hint_used.is_(False),
            EvidenceRecord.reference_accessed.is_(False),
            EvidenceRecord.support_level.in_(["none", ""]),
        )
    )
    # Keep at most one timing observation per attempt. Imported/rubric variants
    # must not multiply one response's weight in the prompt-class population.
    times: dict[str, int] = {}
    for sample in samples:
        if (sample.transfer_distance or "").strip().lower() in TRANSFER_EXCLUDED_DISTANCES:
            continue
        if evidence_to_fsrs_rating(sample).value != 3:
            continue
        if sample.attempt_id is not None and sample.response_time_seconds is not None:
            times[sample.attempt_id] = sample.response_time_seconds
    count = len(times)
    return (
        float(median(times.values())) if count >= PROMPT_CLASS_TIMING_MIN_SAMPLES else None,
        count,
        first,
    )


def schedule_from_attempt(
    session: Session,
    *,
    attempt: Attempt,
    evidence_record: EvidenceRecord | None,
    now: datetime | None = None,
    retention_tier: str | None = None,
) -> ReviewQueueItem | ExcludedSchedulingOutcome:
    """Create a review queue item from an attempt and (optionally) its evidence.

    Returns a new queue item or an explicit excluded outcome. The log captures inputs and
    the rule that fired so the Inspect surface can render the explanation.
    """
    if evidence_record is not None and evidence_record.attempt_id != attempt.id:
        raise ValueError("evidence_record does not belong to attempt")
    if evidence_record is None:
        raise ValueError("schedule_from_attempt requires an evidence_record for v1")

    decision_now = now or utc_now()
    prior_successes = _count_prior_successful_reviews(
        session,
        learner_id=attempt.learner_id,
        knowledge_node_id=evidence_record.knowledge_node_id,
    )
    correctness = evidence_record.correctness
    normalized_score = evidence_record.normalized_score
    confidence_rating = evidence_record.confidence_rating
    support_level = evidence_record.support_level or "none"

    timing_median, timing_samples, first_attempt = _prompt_class_timing_context(
        session, attempt, evidence_record
    )
    fsrs_rating = evidence_to_fsrs_rating(
        evidence_record, prompt_class_median_seconds=timing_median, first_attempt=first_attempt
    )
    if not fsrs_rating.scheduling_included:
        exclusion_log = {
            "rule": fsrs_rating.rule_id,
            "signal": "excluded",
            "card_mutated": False,
            "interval_source": "none",
            "fsrs_state": None,
            "fsrs_rating": {
                "label": fsrs_rating.label,
                "value": fsrs_rating.value,
                "rule_id": fsrs_rating.rule_id,
                "scheduling_included": False,
            },
            "inputs": {
                "prior_successful_reviews": prior_successes,
                "evidence_record_id": evidence_record.id,
                "attempt_id": attempt.id,
            },
            "output": {"reason_code": "transfer-excluded", "due_at": None, "priority": 0.0},
        }
        # Keep the non-FSRS receipt with the existing attempt; do not fabricate a
        # dated queue/schedule record for evidence that has no FSRS interval.
        attempt.response_metadata = {
            **(attempt.response_metadata or {}),
            "scheduling_outcome": exclusion_log,
        }
        return ExcludedSchedulingOutcome(decision_log=exclusion_log)
    internal_signal = _classify_signal(
        correctness=correctness,
        normalized_score=normalized_score,
        confidence_rating=confidence_rating,
        support_level=support_level,
    )
    fsrs_signal = _fsrs_to_signal(fsrs_rating)
    # When FSRS gives a clear verdict, blend conservatively with the internal
    # classifier so low-confidence or supported responses are never upgraded.
    signal = (
        _conservative_signal(fsrs_signal, internal_signal)
        if fsrs_signal is not None
        else internal_signal
    )

    # FSRS memory state for this learner/node pair. Items with v1 ladder
    # history are seeded from it rather than reset (see card_state module).
    card = get_or_seed_card_state(
        session,
        learner_id=attempt.learner_id,
        subject_id=evidence_record.knowledge_node_id,
        prior_successes=prior_successes,
        retention_tier=retention_tier,
        now=decision_now,
    )
    # The rating handed to FSRS is the CONSERVATIVELY BLENDED signal, not the
    # raw adapter rating: a hint-supported or low-confidence correct answer
    # must never be promoted to "good" just because the score was high.
    outcome = advance_card_state(
        session,
        state=card,
        rating_value=_signal_to_rating_value(
            signal, fsrs_value=fsrs_rating.value if fsrs_signal is not None else None
        ),
        now=decision_now,
    )

    decision = _decide(
        signal=signal,
        now=decision_now,
        prior_successes=prior_successes,
        confidence_rating=confidence_rating,
        support_level=support_level,
        normalized_score=normalized_score,
        success_due_at=outcome.due_at,
        success_tier=card.retention_tier,
    )
    decision_log: dict[str, Any] = {
        "rule": decision.rule,
        "signal": signal,
        "fsrs_state": {
            "retention_tier": card.retention_tier,
            "desired_retention": fsrs_engine.tier_policy(card.retention_tier).desired_retention,
            "stability": outcome.stability,
            "difficulty": outcome.difficulty,
            "interval_days": round(outcome.interval_days, 3),
            "review_count": outcome.review_count,
            "lapse_count": outcome.lapse_count,
            "seeded_from_legacy_ladder": card.seeded_from_legacy_ladder,
        },
        "fsrs_rating": {
            "label": fsrs_rating.label,
            "value": fsrs_rating.value,
            "rule_id": fsrs_rating.rule_id,
            "scheduling_included": fsrs_rating.scheduling_included,
        },
        "inputs": {
            "correctness": correctness,
            "normalized_score": normalized_score,
            "confidence_rating": confidence_rating,
            "support_level": support_level,
            "prior_successful_reviews": prior_successes,
            "prompt_class_timing": {
                "median_seconds": timing_median,
                "sample_count": timing_samples,
                "minimum_samples": PROMPT_CLASS_TIMING_MIN_SAMPLES,
                "first_attempt": first_attempt,
            },
            "evidence_record_id": evidence_record.id,
            "attempt_id": attempt.id,
        },
        "output": {
            "reason_code": decision.reason_code,
            "due_at": decision.due_at.isoformat(),
            "priority": decision.priority,
        },
    }
    knowledge_type, ownership_scope = _knowledge_node_metadata(
        session,
        knowledge_node_id=evidence_record.knowledge_node_id,
        fallback_knowledge_type=evidence_record.knowledge_type,
    )
    item = create_review_queue_item(
        session,
        learner_id=attempt.learner_id,
        knowledge_node_id=evidence_record.knowledge_node_id,
        reason_code=decision.reason_code,
        reason_explanation=decision.reason_explanation,
        due_at=decision.due_at,
        priority=decision.priority,
        source_attempt_id=attempt.id,
        source_evidence_record_id=evidence_record.id,
        decision_log=decision_log,
    )
    _maybe_freeze_queue_item_for_active_pause(session, item, now=decision_now)
    _record_schedule_and_decision(
        session,
        item=item,
        policy_settings={
            "rule": decision.rule,
            "success_intervals_days": list(SUCCESS_INTERVALS_DAYS),
            "low_confidence_interval_days": LOW_CONFIDENCE_INTERVAL_DAYS,
            "success_score_threshold": SUCCESS_SCORE_THRESHOLD,
            "failure_score_threshold": FAILURE_SCORE_THRESHOLD,
        },
        decision_log=decision_log,
        knowledge_type=knowledge_type,
        ownership_scope=ownership_scope,
        support_level=support_level,
    )
    return item


def seed_new_learning_item(
    session: Session,
    *,
    learner_id: str,
    knowledge_node_id: str,
    explanation: str | None = None,
    priority: float = 0.5,
    now: datetime | None = None,
) -> ReviewQueueItem:
    """Add a ``new-learning`` queue item for a learner+node with no prior evidence."""
    decision_now = now or utc_now()
    text = (
        explanation
        or "Introducing this concept. Surfaces a first practice item before any "
        "evidence has been collected."
    )
    decision_log = {
        "rule": "seed-new-learning",
        "signal": "new-learning",
        "inputs": {
            "learner_id": learner_id,
            "knowledge_node_id": knowledge_node_id,
        },
        "output": {
            "reason_code": "new-learning",
            "due_at": decision_now.isoformat(),
            "priority": priority,
        },
    }
    knowledge_type, ownership_scope = _knowledge_node_metadata(
        session,
        knowledge_node_id=knowledge_node_id,
    )
    item = create_review_queue_item(
        session,
        learner_id=learner_id,
        knowledge_node_id=knowledge_node_id,
        reason_code="new-learning",
        reason_explanation=text,
        due_at=decision_now,
        priority=priority,
        decision_log=decision_log,
    )
    _maybe_freeze_queue_item_for_active_pause(session, item, now=decision_now)
    _record_schedule_and_decision(
        session,
        item=item,
        policy_settings={
            "rule": "seed-new-learning",
            "default_priority": priority,
        },
        decision_log=decision_log,
        knowledge_type=knowledge_type,
        ownership_scope=ownership_scope,
        support_level=None,
    )
    return item


_PREREQUISITE_EDGE_TYPES: tuple[str, ...] = ("key-prerequisite", "prerequisite")
_PREREQUISITE_EDGE_BATCH_SIZE = 200


@dataclass(frozen=True)
class PracticePromptSelection:
    """Next practice prompt for one goal, optionally blocked by a prerequisite."""

    goal_id: str
    prompt_id: str | None
    blocked_topic_id: str | None = None
    blocked_topic_title: str | None = None
    blocking_topic_id: str | None = None
    blocking_topic_title: str | None = None
    all_goal_topics_mastered: bool = False


def select_next_practice_prompt(
    session: Session,
    *,
    learner_id: str,
    goal_id: str,
    mastery_threshold: float = MASTERY_THRESHOLD,
) -> PracticePromptSelection:
    """Pick the next published prompt for an unmastered goal target.

    For each target node below ``mastery_threshold``, walk published
    prerequisite edges (source has the prerequisite, target is the prerequisite)
    and return the first unmastered prerequisite that has a published prompt.
    If an unmastered prerequisite blocks a target but no unmastered prerequisite
    in its subgraph has a published prompt, do not fall back to that target's
    own prompt; continue checking remaining unmastered targets for an actionable
    prompt, and if none exists report the blocker with ``prompt_id=None``.
    When nothing blocks a target, return that target's own published prompt.
    """
    if not math.isfinite(mastery_threshold) or not 0.0 <= mastery_threshold <= 1.0:
        raise ValueError("mastery_threshold must be a finite float between 0.0 and 1.0 (inclusive)")
    goal = get_learning_goal(session, learner_id=learner_id, goal_id=goal_id)
    if goal is None:
        raise ValueError("learning goal not found for this learner")

    estimates = mastery_estimates_all_scopes(session, learner_id)
    estimate_by_node = {
        str(estimate["knowledge_node_id"]): float(estimate["current_estimate"])
        for estimate in estimates
    }

    def is_mastered(node_id: str) -> bool:
        return estimate_by_node.get(node_id, 0.0) >= mastery_threshold

    target_nodes = list(goal.target_nodes)
    if not target_nodes:
        return PracticePromptSelection(goal_id=goal_id, prompt_id=None)
    unmastered_targets = [node for node in target_nodes if not is_mastered(node.id)]
    if not unmastered_targets:
        return PracticePromptSelection(
            goal_id=goal_id,
            prompt_id=None,
            all_goal_topics_mastered=True,
        )

    first_promptless_blocker: PracticePromptSelection | None = None
    for target in unmastered_targets:
        blocked = _first_blocking_prerequisite(
            session,
            target_node=target,
            is_mastered=is_mastered,
        )
        if blocked is not None:
            blocking_id, prompt_id = blocked
            blocking_node = session.get(KnowledgeNode, blocking_id)
            selection = PracticePromptSelection(
                goal_id=goal_id,
                prompt_id=prompt_id,
                blocked_topic_id=target.id,
                blocked_topic_title=target.title,
                blocking_topic_id=blocking_id,
                blocking_topic_title=(
                    blocking_node.title if blocking_node is not None else blocking_id
                ),
            )
            if prompt_id is not None:
                return selection
            if first_promptless_blocker is None:
                first_promptless_blocker = selection
            continue
        target_prompt_id = _published_prompt_id_for_node(session, target.id)
        if target_prompt_id is not None:
            return PracticePromptSelection(goal_id=goal_id, prompt_id=target_prompt_id)

    if first_promptless_blocker is not None:
        return first_promptless_blocker
    return PracticePromptSelection(goal_id=goal_id, prompt_id=None)


def _published_prompt_id_for_node(session: Session, knowledge_node_id: str) -> str | None:
    return session.scalar(
        select(Prompt.id)
        .where(Prompt.target_node_id == knowledge_node_id, Prompt.status == "published")
        .order_by(Prompt.created_at.asc(), Prompt.id)
        .limit(1)
    )


def _prerequisite_edges_for_node(
    session: Session, *, ownership_scope: str, source_node_id: str
) -> list[Any]:
    edges: list[Any] = []
    for edge_type in _PREREQUISITE_EDGE_TYPES:
        offset = 0
        while True:
            batch = list_knowledge_edges(
                session,
                scope=ownership_scope,
                edge_type=edge_type,
                status="published",
                source_node_id=source_node_id,
                limit=_PREREQUISITE_EDGE_BATCH_SIZE,
                offset=offset,
            )
            edges.extend(batch)
            if len(batch) < _PREREQUISITE_EDGE_BATCH_SIZE:
                break
            offset += len(batch)
    edges.sort(
        key=lambda edge: (
            0 if edge.edge_type == "key-prerequisite" else 1,
            edge.created_at,
            edge.id,
        )
    )
    return edges


def _first_blocking_prerequisite(
    session: Session,
    *,
    target_node: KnowledgeNode,
    is_mastered: Callable[[str], bool],
) -> tuple[str, str | None] | None:
    """Return ``(blocking_node_id, prompt_id)`` when an unmastered prerequisite blocks the target.

    Prefers the first unmastered prerequisite with a published prompt. When
    unmastered prerequisites exist but none has a published prompt, returns
    ``(first_unmastered_prereq_id, None)`` so the target stays blocked.
    """
    # Nodes whose whole prerequisite subgraph was explored without finding a
    # published prompt; shared sub-DAGs (diamonds) are never expanded twice.
    explored: set[str] = set()
    first_promptless_blocker: str | None = None

    def walk(
        current_id: str, current_scope: str, visited: frozenset[str]
    ) -> tuple[str, str] | None:
        nonlocal first_promptless_blocker
        if current_id in visited:
            return None
        next_visited = frozenset({*visited, current_id})
        for edge in _prerequisite_edges_for_node(
            session, ownership_scope=current_scope, source_node_id=current_id
        ):
            prereq_id = edge.target_node_id
            if prereq_id in next_visited or prereq_id in explored:
                continue
            if is_mastered(prereq_id):
                continue
            prompt_id = _published_prompt_id_for_node(session, prereq_id)
            if prompt_id is not None:
                return prereq_id, prompt_id
            if first_promptless_blocker is None:
                first_promptless_blocker = prereq_id
            deeper = walk(prereq_id, edge.target_scope, next_visited)
            if deeper is not None:
                return deeper
        explored.add(current_id)
        return None

    found = walk(target_node.id, target_node.ownership_scope, frozenset())
    if found is not None:
        return found
    if first_promptless_blocker is not None:
        return first_promptless_blocker, None
    return None
