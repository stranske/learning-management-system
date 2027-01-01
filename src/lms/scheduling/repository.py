"""Repository helpers for review queue items."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from lms.auth.models import utc_now
from lms.feedback.models import MisconceptionPattern
from lms.graphs.models import OWNERSHIP_SCOPES, KnowledgeNode
from lms.scheduling.models import (
    QUEUE_STATUSES,
    REASON_CODES,
    REMEDIATION_TRIGGER_TYPES,
    RemediationTrigger,
    ReviewPolicy,
    ReviewQueueItem,
    ReviewSchedule,
    SchedulerDecision,
)
from lms.scheduling.schemas import OwnershipScope


def create_review_queue_item(
    session: Session,
    *,
    learner_id: str,
    knowledge_node_id: str,
    reason_code: str,
    reason_explanation: str,
    due_at: datetime,
    decision_log: dict[str, Any],
    priority: float = 0.5,
    status: str = "pending",
    source_attempt_id: str | None = None,
    source_evidence_record_id: str | None = None,
) -> ReviewQueueItem:
    """Validate and persist a review queue item without poisoning the session."""
    if reason_code not in REASON_CODES:
        raise ValueError(f"unknown reason_code {reason_code!r}; expected one of {REASON_CODES}")
    if status not in QUEUE_STATUSES:
        raise ValueError(f"unknown status {status!r}; expected one of {QUEUE_STATUSES}")
    try:
        valid_priority = math.isfinite(priority) and 0.0 <= priority <= 1.0
    except (TypeError, OverflowError):
        valid_priority = False
    if not valid_priority:
        raise ValueError("priority must be a finite float between 0.0 and 1.0")
    item = ReviewQueueItem(
        learner_id=learner_id,
        knowledge_node_id=knowledge_node_id,
        reason_code=reason_code,
        reason_explanation=reason_explanation,
        due_at=due_at,
        decision_log=decision_log,
        priority=priority,
        status=status,
        source_attempt_id=source_attempt_id,
        source_evidence_record_id=source_evidence_record_id,
    )
    session.add(item)
    session.flush()
    return item


def _require_ownership_scope(scope: str) -> None:
    """Reject scopes outside ``OwnershipScope`` instead of silently matching nothing."""
    if scope not in OWNERSHIP_SCOPES:
        raise ValueError(f"unknown ownership scope {scope!r}; expected one of {OWNERSHIP_SCOPES}")


def list_review_queue_for_learner(
    session: Session,
    *,
    learner_id: str,
    scope: OwnershipScope,
    status: str | None = "pending",
    limit: int = 100,
) -> Sequence[ReviewQueueItem]:
    """Return one scope's queue items for a learner ordered by due date then priority."""
    _require_ownership_scope(scope)
    statement = (
        select(ReviewQueueItem)
        .join(KnowledgeNode, KnowledgeNode.id == ReviewQueueItem.knowledge_node_id)
        .where(
            ReviewQueueItem.learner_id == learner_id,
            KnowledgeNode.ownership_scope == scope,
        )
    )
    if status is not None:
        statement = statement.where(ReviewQueueItem.status == status)
    statement = statement.order_by(
        ReviewQueueItem.due_at.asc(),
        ReviewQueueItem.priority.desc(),
        ReviewQueueItem.id,
    ).limit(limit)
    return list(session.scalars(statement))


def count_review_queue_for_learner(
    session: Session,
    *,
    learner_id: str,
    scope: OwnershipScope,
    status: str | None = "pending",
) -> int:
    """Count one scope's queue items for a learner, optionally filtered by status."""
    _require_ownership_scope(scope)
    statement = (
        select(func.count())
        .select_from(ReviewQueueItem)
        .join(KnowledgeNode, KnowledgeNode.id == ReviewQueueItem.knowledge_node_id)
        .where(
            ReviewQueueItem.learner_id == learner_id,
            KnowledgeNode.ownership_scope == scope,
        )
    )
    if status is not None:
        statement = statement.where(ReviewQueueItem.status == status)
    return int(session.scalar(statement) or 0)


def count_review_completions_for_scope_on_local_day(
    session: Session,
    *,
    learner_id: str,
    scope: OwnershipScope,
    day_start_utc: datetime,
    day_end_utc: datetime,
) -> int:
    """Count review-queue completion events for one scope within a local-day window."""
    _require_ownership_scope(scope)
    statement = (
        select(ReviewQueueItem.decision_log)
        .join(KnowledgeNode, KnowledgeNode.id == ReviewQueueItem.knowledge_node_id)
        .where(
            ReviewQueueItem.learner_id == learner_id,
            ReviewQueueItem.status == "completed",
            ReviewQueueItem.reason_code.in_(("due-review", "new-learning")),
            KnowledgeNode.ownership_scope == scope,
        )
    )
    total = 0
    for log in session.scalars(statement):
        events = (log or {}).get("events")
        if not isinstance(events, list):
            continue
        for event in events:
            if not isinstance(event, dict) or event.get("rule") != "review-queue-complete":
                continue
            completed_at_raw = event.get("at")
            if not isinstance(completed_at_raw, str):
                continue
            completed_at = datetime.fromisoformat(completed_at_raw)
            if completed_at.tzinfo is None:
                completed_at = completed_at.replace(tzinfo=day_start_utc.tzinfo)
            if day_start_utc <= completed_at < day_end_utc:
                total += 1
                break
    return total


def lock_review_queue_item(
    session: Session, review_queue_item_id: str, *conditions: ColumnElement[bool]
) -> ReviewQueueItem | None:
    """Load the current queue item under a write lock if it still matches."""
    # The no-op update locks the row on PostgreSQL and takes SQLite's writer lock.
    # Refresh any cached item so the decision uses the state returned by the database.
    return session.scalars(
        update(ReviewQueueItem)
        .where(ReviewQueueItem.id == review_queue_item_id, *conditions)
        .values(updated_at=ReviewQueueItem.updated_at)
        .returning(ReviewQueueItem)
        .execution_options(populate_existing=True, synchronize_session=False)
    ).one_or_none()


def complete_review_queue_item(
    session: Session,
    *,
    review_queue_item_id: str,
    actor_id: str,
) -> ReviewQueueItem | None:
    """Mark a queue item and its durable schedule completed."""
    item = lock_review_queue_item(session, review_queue_item_id)
    if item is None:
        return None
    if item.status == "completed":
        return item
    if item.reason_code not in {"due-review", "new-learning"}:
        raise ValueError(
            "only due-review and new-learning queue items can be completed as " "successful reviews"
        )

    completed_at = utc_now()
    log = dict(item.decision_log or {})
    events = list(log.get("events", []))
    events.append(
        {
            "rule": "review-queue-complete",
            "at": completed_at.isoformat(),
            "actor_id": actor_id,
            "previous_status": item.status,
        }
    )
    log["events"] = events
    item.status = "completed"
    item.updated_at = completed_at
    item.decision_log = log

    schedules = session.scalars(
        select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
    )
    for schedule in schedules:
        schedule.schedule_state = "completed"
        schedule.updated_at = completed_at
    session.flush()
    return item


def _linked_review_schedules(
    session: Session, *, review_queue_item_id: str
) -> list[ReviewSchedule]:
    return list(
        session.scalars(
            select(ReviewSchedule).where(
                ReviewSchedule.review_queue_item_id == review_queue_item_id
            )
        )
    )


def _append_queue_decision_event(item: ReviewQueueItem, event: dict[str, Any]) -> None:
    log = dict(item.decision_log or {})
    events = list(log.get("events", []))
    events.append(event)
    log["events"] = events
    item.decision_log = log


def _has_decision_rule(item: ReviewQueueItem, rule: str) -> bool:
    events = (item.decision_log or {}).get("events", [])
    return any(isinstance(event, dict) and event.get("rule") == rule for event in events)


def re_engage_stale_review_queue_item(
    session: Session,
    *,
    review_queue_item_id: str,
    actor_id: str,
) -> ReviewQueueItem | None:
    """Restore a stale queue item so the learner can work it again."""
    item = lock_review_queue_item(session, review_queue_item_id)
    if item is None:
        return None
    if item.status != "pending":
        return item
    if item.reason_code != "stale":
        if _has_decision_rule(item, "stale-re-engage"):
            return item
        raise ValueError("only stale queue items can be re-engaged")

    restored_reason = "new-learning"
    log = dict(item.decision_log or {})
    for event in reversed(log.get("events", [])):
        if isinstance(event, dict) and event.get("rule") == "mark-stale":
            candidate = event.get("original_reason_code")
            if isinstance(candidate, str) and candidate in {
                "new-learning",
                "due-review",
                "overdue",
            }:
                restored_reason = candidate
            break

    decision_now = utc_now()
    item.reason_code = restored_reason
    item.reason_explanation = (
        "Re-engaged after a stale period. Pick it up when you are ready instead of "
        "forcing catch-up."
    )
    item.due_at = decision_now
    item.priority = max(item.priority, 0.5)
    item.updated_at = decision_now
    _append_queue_decision_event(
        item,
        {
            "rule": "stale-re-engage",
            "at": decision_now.isoformat(),
            "actor_id": actor_id,
            "restored_reason_code": restored_reason,
        },
    )
    for schedule in _linked_review_schedules(session, review_queue_item_id=item.id):
        schedule.schedule_state = "scheduled"
        schedule.reason_code = restored_reason
        schedule.due_at = decision_now
        schedule.updated_at = decision_now
    session.flush()
    return item


def retire_stale_review_queue_item(
    session: Session,
    *,
    review_queue_item_id: str,
    actor_id: str,
) -> ReviewQueueItem | None:
    """Retire a stale item without recording a successful review."""
    item = lock_review_queue_item(session, review_queue_item_id)
    if item is None:
        return None
    if item.status == "skipped":
        return item
    if item.reason_code != "stale":
        if item.status == "pending" and _has_decision_rule(item, "stale-re-engage"):
            return item
        raise ValueError("only stale queue items can be retired")

    decision_now = utc_now()
    _append_queue_decision_event(
        item,
        {
            "rule": "stale-retired",
            "at": decision_now.isoformat(),
            "actor_id": actor_id,
            "previous_status": item.status,
        },
    )
    item.status = "skipped"
    item.updated_at = decision_now
    for schedule in _linked_review_schedules(session, review_queue_item_id=item.id):
        schedule.schedule_state = "skipped"
        schedule.updated_at = decision_now
    session.flush()
    return item


def clear_remediation_queue_item(
    session: Session,
    *,
    review_queue_item_id: str,
    actor_id: str,
) -> ReviewQueueItem | None:
    """Mark a remediation item cleared after the learner finishes remedial work."""
    item = session.get(ReviewQueueItem, review_queue_item_id)
    if item is None:
        return None
    if item.status == "completed":
        return item
    if item.reason_code != "remediation":
        raise ValueError(
            "only remediation queue items can be cleared through the remediation drain path"
        )

    completed_at = utc_now()
    log = dict(item.decision_log or {})
    events = list(log.get("events", []))
    events.append(
        {
            "rule": "remediation-cleared",
            "at": completed_at.isoformat(),
            "actor_id": actor_id,
            "previous_status": item.status,
        }
    )
    log["events"] = events
    item.status = "completed"
    item.updated_at = completed_at
    item.decision_log = log

    schedules = session.scalars(
        select(ReviewSchedule).where(ReviewSchedule.review_queue_item_id == item.id)
    )
    for schedule in schedules:
        schedule.schedule_state = "completed"
        schedule.updated_at = completed_at
    session.flush()
    return item


def get_or_create_review_policy(
    session: Session,
    *,
    reason_code: str,
    policy_version: str,
    name: str,
    settings: dict[str, Any],
    knowledge_type: str | None = None,
    ownership_scope: str | None = None,
) -> ReviewPolicy:
    """Return an active policy row matching the version/scope or create it.

    The (reason_code, policy_version, knowledge_type, ownership_scope) tuple is
    protected by a partial unique index on active rows, so concurrent callers
    that miss the initial SELECT will race on insert; the loser catches the
    resulting ``IntegrityError`` inside a SAVEPOINT and re-queries the winner.
    """
    statement = select(ReviewPolicy).where(
        ReviewPolicy.reason_code == reason_code,
        ReviewPolicy.policy_version == policy_version,
        (
            ReviewPolicy.knowledge_type.is_(knowledge_type)
            if knowledge_type is None
            else ReviewPolicy.knowledge_type == knowledge_type
        ),
        (
            ReviewPolicy.ownership_scope.is_(ownership_scope)
            if ownership_scope is None
            else ReviewPolicy.ownership_scope == ownership_scope
        ),
        ReviewPolicy.is_active.is_(True),
    )
    existing = session.scalar(statement)
    if existing is not None:
        return existing

    policy = ReviewPolicy(
        name=name,
        policy_version=policy_version,
        reason_code=reason_code,
        knowledge_type=knowledge_type,
        ownership_scope=ownership_scope,
        settings=settings,
    )
    try:
        with session.begin_nested():
            session.add(policy)
            session.flush()
    except IntegrityError:
        winner = session.scalar(statement)
        if winner is not None:
            return winner
        raise
    return policy


def create_review_schedule(
    session: Session,
    *,
    learner_id: str,
    knowledge_node_id: str,
    reason_code: str,
    due_at: datetime,
    policy_version: str,
    review_policy_id: str | None = None,
    review_queue_item_id: str | None = None,
    knowledge_type: str | None = None,
    ownership_scope: str | None = None,
    source_evidence_record_id: str | None = None,
    schedule_state: str = "scheduled",
) -> ReviewSchedule:
    """Persist a durable schedule row for a queue decision."""
    schedule = ReviewSchedule(
        learner_id=learner_id,
        knowledge_node_id=knowledge_node_id,
        review_policy_id=review_policy_id,
        review_queue_item_id=review_queue_item_id,
        reason_code=reason_code,
        schedule_state=schedule_state,
        due_at=due_at,
        policy_version=policy_version,
        knowledge_type=knowledge_type,
        ownership_scope=ownership_scope,
        source_evidence_record_id=source_evidence_record_id,
    )
    session.add(schedule)
    session.flush()
    return schedule


def create_scheduler_decision(
    session: Session,
    *,
    learner_id: str,
    knowledge_node_id: str,
    reason_code: str,
    decision_rationale: str,
    policy_version: str,
    decision_log: dict[str, Any],
    review_policy_id: str | None = None,
    review_schedule_id: str | None = None,
    review_queue_item_id: str | None = None,
    source_evidence_record_id: str | None = None,
    knowledge_type: str | None = None,
    ownership_scope: str | None = None,
    support_level: str | None = None,
) -> SchedulerDecision:
    """Persist an explainable scheduler decision row."""
    decision = SchedulerDecision(
        learner_id=learner_id,
        knowledge_node_id=knowledge_node_id,
        review_policy_id=review_policy_id,
        review_schedule_id=review_schedule_id,
        review_queue_item_id=review_queue_item_id,
        source_evidence_record_id=source_evidence_record_id,
        reason_code=reason_code,
        decision_rationale=decision_rationale,
        policy_version=policy_version,
        knowledge_type=knowledge_type,
        ownership_scope=ownership_scope,
        support_level=support_level,
        decision_log=decision_log,
    )
    session.add(decision)
    session.flush()
    return decision


def list_review_policies(
    session: Session,
    *,
    reason_code: str | None = None,
    active_only: bool = True,
    limit: int = 100,
) -> Sequence[ReviewPolicy]:
    """List scheduler policy records."""
    statement = select(ReviewPolicy)
    if reason_code is not None:
        statement = statement.where(ReviewPolicy.reason_code == reason_code)
    if active_only:
        statement = statement.where(ReviewPolicy.is_active.is_(True))
    statement = statement.order_by(ReviewPolicy.created_at.desc(), ReviewPolicy.id).limit(limit)
    return list(session.scalars(statement))


def list_review_schedules(
    session: Session,
    *,
    scope: OwnershipScope,
    learner_id: str | None = None,
    knowledge_node_id: str | None = None,
    schedule_state: str | None = None,
    limit: int = 100,
) -> Sequence[ReviewSchedule]:
    """List durable schedule records with optional learner/node filters."""
    _require_ownership_scope(scope)
    statement = (
        select(ReviewSchedule)
        .join(KnowledgeNode, KnowledgeNode.id == ReviewSchedule.knowledge_node_id)
        .where(KnowledgeNode.ownership_scope == scope)
    )
    if learner_id is not None:
        statement = statement.where(ReviewSchedule.learner_id == learner_id)
    if knowledge_node_id is not None:
        statement = statement.where(ReviewSchedule.knowledge_node_id == knowledge_node_id)
    if schedule_state is not None:
        statement = statement.where(ReviewSchedule.schedule_state == schedule_state)
    statement = statement.order_by(
        ReviewSchedule.due_at.asc(),
        ReviewSchedule.created_at.asc(),
        ReviewSchedule.id,
    ).limit(limit)
    return list(session.scalars(statement))


def list_scheduler_decisions(
    session: Session,
    *,
    scope: OwnershipScope,
    learner_id: str | None = None,
    knowledge_node_id: str | None = None,
    reason_code: str | None = None,
    limit: int = 100,
) -> Sequence[SchedulerDecision]:
    """List explainable scheduler decisions with optional filters."""
    _require_ownership_scope(scope)
    statement = (
        select(SchedulerDecision)
        .join(KnowledgeNode, KnowledgeNode.id == SchedulerDecision.knowledge_node_id)
        .where(KnowledgeNode.ownership_scope == scope)
    )
    if learner_id is not None:
        statement = statement.where(SchedulerDecision.learner_id == learner_id)
    if knowledge_node_id is not None:
        statement = statement.where(SchedulerDecision.knowledge_node_id == knowledge_node_id)
    if reason_code is not None:
        statement = statement.where(SchedulerDecision.reason_code == reason_code)
    statement = statement.order_by(
        SchedulerDecision.created_at.desc(),
        SchedulerDecision.id,
    ).limit(limit)
    return list(session.scalars(statement))


def create_remediation_trigger(
    session: Session,
    *,
    knowledge_node_id: str,
    trigger_type: str,
    trigger_rules: dict[str, Any],
    ownership_scope: str,
    pattern_id: str | None = None,
    is_active: bool = True,
) -> RemediationTrigger:
    """Persist one active remediation trigger rule."""
    if trigger_type not in REMEDIATION_TRIGGER_TYPES:
        raise ValueError(
            f"unknown trigger_type {trigger_type!r}; expected one of {REMEDIATION_TRIGGER_TYPES}"
        )
    if ownership_scope not in OWNERSHIP_SCOPES:
        raise ValueError(
            f"unknown ownership scope {ownership_scope!r}; expected one of {OWNERSHIP_SCOPES}"
        )
    node = session.get(KnowledgeNode, knowledge_node_id)
    if node is None:
        raise ValueError("referenced knowledge node was not found")
    if node.ownership_scope != ownership_scope:
        raise ValueError("remediation trigger knowledge node must match ownership scope")
    if pattern_id is not None:
        pattern = session.get(MisconceptionPattern, pattern_id)
        if pattern is None:
            raise ValueError("referenced misconception pattern was not found")
        if pattern.ownership_scope != ownership_scope:
            raise ValueError("remediation trigger pattern must match ownership scope")
    trigger = RemediationTrigger(
        pattern_id=pattern_id,
        knowledge_node_id=knowledge_node_id,
        trigger_type=trigger_type,
        trigger_rules=trigger_rules,
        ownership_scope=ownership_scope,
        is_active=is_active,
    )
    session.add(trigger)
    session.flush()
    return trigger


def list_remediation_triggers(
    session: Session,
    *,
    knowledge_node_id: str | None = None,
    trigger_type: str | None = None,
    active_only: bool = True,
    limit: int = 100,
) -> Sequence[RemediationTrigger]:
    """List remediation triggers for deterministic matching."""
    statement = select(RemediationTrigger)
    if knowledge_node_id is not None:
        statement = statement.where(RemediationTrigger.knowledge_node_id == knowledge_node_id)
    if trigger_type is not None:
        statement = statement.where(RemediationTrigger.trigger_type == trigger_type)
    if active_only:
        statement = statement.where(RemediationTrigger.is_active.is_(True))
    statement = statement.order_by(RemediationTrigger.created_at.desc(), RemediationTrigger.id)
    return list(session.scalars(statement.limit(limit)))
