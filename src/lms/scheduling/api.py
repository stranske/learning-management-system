"""HTTP routes for the review queue."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from lms.auth.login import SettingsDep, require_authenticated_user
from lms.auth.models import User
from lms.db.session import get_session
from lms.graphs.models import KnowledgeNode
from lms.learners.identity import require_learner_ownership, resolve_learner_id
from lms.learners.models import Learner
from lms.scheduling.models import ReviewQueueItem
from lms.scheduling.repository import (
    clear_remediation_queue_item,
    complete_review_queue_item,
    count_review_queue_for_learner,
    create_remediation_trigger,
    list_remediation_triggers,
    list_review_policies,
    list_review_queue_for_learner,
    list_review_schedules,
    list_scheduler_decisions,
    re_engage_stale_review_queue_item,
    retire_stale_review_queue_item,
)
from lms.scheduling.schemas import (
    OwnershipScope,
    QueueStatus,
    ReasonCode,
    RemediationTriggerCreate,
    RemediationTriggerRead,
    ReviewPauseCreate,
    ReviewPauseStateRead,
    ReviewPolicyRead,
    ReviewQueueItemRead,
    ReviewQueueResponse,
    ReviewScheduleRead,
    SchedulerDecisionRead,
    ScheduleState,
)
from lms.scheduling.service import (
    DEFAULT_DAILY_CAP,
    DEFAULT_RESUME_DAILY_CAP,
    SchedulerSettings,
    classify_stale_review_queue_items,
    end_learner_review_pause,
    get_review_queue_overview,
    start_learner_review_pause,
)

router = APIRouter(tags=["scheduling"])
SessionDep = Annotated[Session, Depends(get_session)]
CurrentUserDep = Annotated[User, Depends(require_authenticated_user)]
OwnershipScopeQuery = Annotated[
    OwnershipScope,
    Query(description="Ownership scope whose queue items and backlog are returned."),
]


def _resolved_daily_cap(session: Session, learner_id: str, daily_cap: int | None) -> int:
    """Use the query override when provided, otherwise the learner's saved cap."""
    if daily_cap is not None:
        return daily_cap
    learner = session.get(Learner, learner_id)
    return learner.daily_item_cap if learner is not None else DEFAULT_DAILY_CAP


def _queue_item_read(item: ReviewQueueItem, ownership_scope: str | None) -> ReviewQueueItemRead:
    """Serialize a queue item tagged with the scope its node was filtered by."""
    data = {
        field: getattr(item, field)
        for field in ReviewQueueItemRead.model_fields
        if field != "ownership_scope"
    }
    return ReviewQueueItemRead.model_validate({**data, "ownership_scope": ownership_scope})


@router.get(
    "/learners/{learner_id}/review-queue",
    response_model=ReviewQueueResponse,
)
def list_review_queue_route(
    learner_id: str,
    session: SessionDep,
    current_user: CurrentUserDep,
    settings: SettingsDep,
    status: Annotated[
        QueueStatus | None,
        Query(description="Filter by queue item status (default: pending)."),
    ] = "pending",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    daily_cap: Annotated[
        int | None,
        Query(
            ge=1,
            le=100,
            description="Override today's configured review cap; defaults to the learner setting.",
        ),
    ] = None,
    resume_daily_cap: Annotated[
        int | None,
        Query(
            ge=1,
            le=100,
            description="Gradual resume cap applied if an expired pause finalizes on read.",
        ),
    ] = None,
    ownership_scope: OwnershipScopeQuery = "personal",
) -> ReviewQueueResponse:
    """Return review queue items with reason codes, explanations, and backlog context."""
    require_learner_ownership(session, user=current_user, settings=settings, learner_id=learner_id)
    configured_cap = _resolved_daily_cap(session, learner_id, daily_cap)
    effective_resume_cap = (
        resume_daily_cap
        if resume_daily_cap is not None
        else min(configured_cap, DEFAULT_RESUME_DAILY_CAP)
    )
    if status == "pending":
        classify_stale_review_queue_items(session, learner_id=learner_id)
        session.commit()
        overview = get_review_queue_overview(
            session,
            learner_id=learner_id,
            scope=ownership_scope,
            settings=SchedulerSettings(
                daily_cap=configured_cap,
                resume_daily_cap=effective_resume_cap,
            ),
            page_limit=limit,
        )
        session.commit()
        items = [_queue_item_read(item, ownership_scope) for item in overview.items]
        return ReviewQueueResponse(
            learner_id=learner_id,
            ownership_scope=ownership_scope,
            daily_cap=overview.daily_cap,
            backlog_total=overview.backlog_total,
            returned_count=len(items),
            backlog_note=overview.backlog_note,
            items=items,
        )

    items_raw = list_review_queue_for_learner(
        session,
        learner_id=learner_id,
        scope=ownership_scope,
        status=status,
        limit=limit,
    )
    items = [_queue_item_read(item, ownership_scope) for item in items_raw]
    backlog_total = count_review_queue_for_learner(
        session,
        learner_id=learner_id,
        scope=ownership_scope,
        status=status,
    )
    return ReviewQueueResponse(
        learner_id=learner_id,
        ownership_scope=ownership_scope,
        daily_cap=configured_cap,
        backlog_total=backlog_total,
        returned_count=len(items),
        backlog_note=(
            f"{backlog_total} item(s) for this filter; backlog totals are informational, "
            "not an obligation score."
        ),
        items=items,
    )


def _review_pause_state_read(
    learner: Learner, *, queue_items_affected: int
) -> ReviewPauseStateRead:
    return ReviewPauseStateRead(
        learner_id=learner.id,
        review_pause_started_at=learner.review_pause_started_at,
        review_pause_until=learner.review_pause_until,
        queue_items_affected=queue_items_affected,
    )


@router.post(
    "/learners/{learner_id}/review-pause",
    response_model=ReviewPauseStateRead,
)
def start_review_pause_route(
    learner_id: str,
    payload: ReviewPauseCreate,
    session: SessionDep,
    current_user: CurrentUserDep,
    settings: SettingsDep,
) -> ReviewPauseStateRead:
    """Start a vacation window: freeze due reviews until ``pause_until``."""
    require_learner_ownership(session, user=current_user, settings=settings, learner_id=learner_id)
    try:
        learner, frozen_count = start_learner_review_pause(
            session,
            learner_id=learner_id,
            pause_until=payload.pause_until,
        )
    except LookupError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learner resource not found.",
        ) from exc
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    session.commit()
    session.refresh(learner)
    return _review_pause_state_read(learner, queue_items_affected=frozen_count)


@router.post(
    "/learners/{learner_id}/review-resume",
    response_model=ReviewPauseStateRead,
)
def resume_review_pause_route(
    learner_id: str,
    session: SessionDep,
    current_user: CurrentUserDep,
    settings: SettingsDep,
    resume_daily_cap: Annotated[
        int | None,
        Query(
            ge=1,
            le=100,
            description="Gradual resume cap; defaults to the scheduler resume ramp.",
        ),
    ] = None,
) -> ReviewPauseStateRead:
    """End an active pause and spread any due backlog over subsequent days."""
    require_learner_ownership(session, user=current_user, settings=settings, learner_id=learner_id)
    cap = resume_daily_cap if resume_daily_cap is not None else DEFAULT_RESUME_DAILY_CAP
    try:
        learner, ramped_count = end_learner_review_pause(
            session,
            learner_id=learner_id,
            resume_daily_cap=cap,
        )
    except LookupError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learner resource not found.",
        ) from exc
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    session.commit()
    session.refresh(learner)
    return _review_pause_state_read(learner, queue_items_affected=ramped_count)


@router.post(
    "/review-queue/{review_queue_item_id}/complete",
    response_model=ReviewQueueItemRead,
)
def complete_review_queue_item_route(
    review_queue_item_id: str,
    session: SessionDep,
    current_user: CurrentUserDep,
    settings: SettingsDep,
) -> ReviewQueueItemRead:
    """Mark a due review satisfied so future scheduling can advance the ramp."""
    existing = session.get(ReviewQueueItem, review_queue_item_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learner resource not found.",
        )
    require_learner_ownership(
        session, user=current_user, settings=settings, learner_id=existing.learner_id
    )
    try:
        if existing.reason_code == "remediation":
            item = clear_remediation_queue_item(
                session,
                review_queue_item_id=review_queue_item_id,
                actor_id=current_user.id,
            )
        else:
            item = complete_review_queue_item(
                session,
                review_queue_item_id=review_queue_item_id,
                actor_id=current_user.id,
            )
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learner resource not found.",
        )
    session.commit()
    session.refresh(item)
    node = session.get(KnowledgeNode, item.knowledge_node_id)
    return _queue_item_read(item, node.ownership_scope if node is not None else None)


@router.post(
    "/review-queue/{review_queue_item_id}/re-engage",
    response_model=ReviewQueueItemRead,
)
def re_engage_stale_review_queue_item_route(
    review_queue_item_id: str,
    session: SessionDep,
    current_user: CurrentUserDep,
    settings: SettingsDep,
) -> ReviewQueueItemRead:
    """Bring a stale queue item back into the active review loop."""
    existing = session.get(ReviewQueueItem, review_queue_item_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learner resource not found.",
        )
    require_learner_ownership(
        session, user=current_user, settings=settings, learner_id=existing.learner_id
    )
    try:
        item = re_engage_stale_review_queue_item(
            session,
            review_queue_item_id=review_queue_item_id,
            actor_id=current_user.id,
        )
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learner resource not found.",
        )
    session.commit()
    session.refresh(item)
    node = session.get(KnowledgeNode, item.knowledge_node_id)
    return _queue_item_read(item, node.ownership_scope if node is not None else None)


@router.post(
    "/review-queue/{review_queue_item_id}/retire",
    response_model=ReviewQueueItemRead,
)
def retire_stale_review_queue_item_route(
    review_queue_item_id: str,
    session: SessionDep,
    current_user: CurrentUserDep,
    settings: SettingsDep,
) -> ReviewQueueItemRead:
    """Retire a stale queue item without counting a successful review."""
    existing = session.get(ReviewQueueItem, review_queue_item_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learner resource not found.",
        )
    require_learner_ownership(
        session, user=current_user, settings=settings, learner_id=existing.learner_id
    )
    try:
        item = retire_stale_review_queue_item(
            session,
            review_queue_item_id=review_queue_item_id,
            actor_id=current_user.id,
        )
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learner resource not found.",
        )
    session.commit()
    session.refresh(item)
    node = session.get(KnowledgeNode, item.knowledge_node_id)
    return _queue_item_read(item, node.ownership_scope if node is not None else None)


@router.post(
    "/remediation-triggers",
    response_model=RemediationTriggerRead,
    status_code=status.HTTP_201_CREATED,
)
def create_remediation_trigger_route(
    payload: RemediationTriggerCreate,
    session: SessionDep,
) -> RemediationTriggerRead:
    """Create a deterministic remediation trigger."""
    try:
        trigger = create_remediation_trigger(session, **payload.model_dump())
        session.commit()
        session.refresh(trigger)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return RemediationTriggerRead.model_validate(trigger)


@router.get("/remediation-triggers", response_model=list[RemediationTriggerRead])
def list_remediation_triggers_route(
    session: SessionDep,
    knowledge_node_id: Annotated[str | None, Query(min_length=1, max_length=36)] = None,
    trigger_type: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    active_only: bool = True,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[RemediationTriggerRead]:
    """Return remediation triggers with common filters."""
    triggers = list_remediation_triggers(
        session,
        knowledge_node_id=knowledge_node_id,
        trigger_type=trigger_type,
        active_only=active_only,
        limit=limit,
    )
    return [RemediationTriggerRead.model_validate(trigger) for trigger in triggers]


@router.get("/review-policies", response_model=list[ReviewPolicyRead])
def list_review_policies_route(
    session: SessionDep,
    reason_code: Annotated[
        ReasonCode | None,
        Query(description="Filter policies by queue/schedule reason code."),
    ] = None,
    active_only: Annotated[bool, Query(description="Return only active policies.")] = True,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[ReviewPolicyRead]:
    """Return durable scheduler policy records."""
    return [
        ReviewPolicyRead.model_validate(policy)
        for policy in list_review_policies(
            session,
            reason_code=reason_code,
            active_only=active_only,
            limit=limit,
        )
    ]


@router.get("/review-schedules", response_model=list[ReviewScheduleRead])
def list_review_schedules_route(
    session: SessionDep,
    current_user: CurrentUserDep,
    settings: SettingsDep,
    learner_id: Annotated[str | None, Query(description="Filter by learner id.")] = None,
    knowledge_node_id: Annotated[
        str | None,
        Query(description="Filter by knowledge node id."),
    ] = None,
    schedule_state: Annotated[
        ScheduleState | None,
        Query(description="Filter by durable schedule state."),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ownership_scope: OwnershipScopeQuery = "personal",
) -> list[ReviewScheduleRead]:
    """Return durable review schedule records."""
    scoped_learner_id = (
        resolve_learner_id(session, user=current_user, settings=settings, requested=learner_id)
        if settings.auth_required
        else learner_id
    )
    return [
        ReviewScheduleRead.model_validate(schedule)
        for schedule in list_review_schedules(
            session,
            scope=ownership_scope,
            learner_id=scoped_learner_id,
            knowledge_node_id=knowledge_node_id,
            schedule_state=schedule_state,
            limit=limit,
        )
    ]


@router.get("/scheduler-decisions", response_model=list[SchedulerDecisionRead])
def list_scheduler_decisions_route(
    session: SessionDep,
    current_user: CurrentUserDep,
    settings: SettingsDep,
    learner_id: Annotated[str | None, Query(description="Filter by learner id.")] = None,
    knowledge_node_id: Annotated[
        str | None,
        Query(description="Filter by knowledge node id."),
    ] = None,
    reason_code: Annotated[
        ReasonCode | None,
        Query(description="Filter decisions by emitted reason code."),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ownership_scope: OwnershipScopeQuery = "personal",
) -> list[SchedulerDecisionRead]:
    """Return explainable scheduler decisions."""
    scoped_learner_id = (
        resolve_learner_id(session, user=current_user, settings=settings, requested=learner_id)
        if settings.auth_required
        else learner_id
    )
    return [
        SchedulerDecisionRead.model_validate(decision)
        for decision in list_scheduler_decisions(
            session,
            scope=ownership_scope,
            learner_id=scoped_learner_id,
            knowledge_node_id=knowledge_node_id,
            reason_code=reason_code,
            limit=limit,
        )
    ]
