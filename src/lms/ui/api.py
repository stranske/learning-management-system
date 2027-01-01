"""Minimal HTML surfaces for testing the learner loop."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from html import escape
from importlib.resources import files
from json import JSONDecodeError, loads
from math import isfinite
from typing import Annotated, Any
from urllib.parse import parse_qs, quote_plus
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from lms.analytics.calibration import calibration_for_learner
from lms.auth.login import SettingsDep
from lms.auth.models import User, utc_now
from lms.capability.models import CapabilityTarget, MaintenancePlan
from lms.capability.repository import list_capability_targets, list_maintenance_plans
from lms.cases.repository import add_decision_point, create_case, get_case, list_cases
from lms.db.session import get_session
from lms.evidence.models import Attempt, EvidenceRecord
from lms.evidence.schemas import AttemptCreate, StructuredFeedback
from lms.evidence.service import record_attempt
from lms.feedback.models import FeedbackAction
from lms.feedback.repository import (
    create_feedback_template,
    create_rubric,
    get_feedback_template,
    list_feedback_actions,
    list_feedback_templates,
    list_rubrics,
    render_feedback_template,
)
from lms.graphs.models import (
    EDGE_STATUSES,
    EDGE_TYPES,
    KNOWLEDGE_TYPES,
    NODE_STATUSES,
    KnowledgeNode,
)
from lms.graphs.repository import (
    create_knowledge_edge,
    create_knowledge_node,
    list_knowledge_edges,
    list_knowledge_nodes,
)
from lms.graphs.schemas import OwnershipScope
from lms.learners.identity import (
    CurrentUserDep,
    LearnerIdDep,
    require_learner_ownership,
    resolve_learner_id,
)
from lms.learners.models import (
    GOAL_STATUSES,
    Learner,
    LearnerReflection,
    LearningGoal,
    learning_goal_nodes,
)
from lms.learners.repository import (
    create_learning_goal,
    goal_progress_for_learner,
    list_learning_goals_for_learner,
    list_reflections_for_learner,
)
from lms.mastery.service import mastery_estimates_for_learner
from lms.prompts.models import ANSWER_FORMS, COGNITIVE_ACTIONS, DEMAND_LEVELS, Prompt
from lms.prompts.repository import (
    acknowledge_prompt_drift,
    capture_prompt_source_states,
    create_prompt,
    get_prompt,
    list_prompts,
    prompt_drift_status,
    prompt_source_state_digest,
    source_state_digest,
)
from lms.scheduling.models import ReviewPolicy, ReviewQueueItem, ReviewSchedule, SchedulerDecision
from lms.scheduling.repository import (
    clear_remediation_queue_item,
    complete_review_queue_item,
    list_review_policies,
    list_review_schedules,
    list_scheduler_decisions,
    re_engage_stale_review_queue_item,
    retire_stale_review_queue_item,
)
from lms.scheduling.service import (
    DEFAULT_DAILY_CAP,
    DEFAULT_RESUME_DAILY_CAP,
    ReviewQueueOverview,
    SchedulerSettings,
    classify_stale_review_queue_items,
    end_learner_review_pause,
    get_review_queue_overview,
    start_learner_review_pause,
)
from lms.settings import Settings
from lms.sources.models import SourceReference
from lms.sources.repository import list_source_references
from lms.ui.attempts import _attempt_feedback_surface
from lms.ui.forms import FormValueError, optional_float, optional_int
from lms.ui.shell import empty_state, render_page

router = APIRouter(tags=["learner-ui"])
SessionDep = Annotated[Session, Depends(get_session)]
_STATIC_FILES = files("lms.ui.static")
_MANIFEST_CONTENT = _STATIC_FILES.joinpath("manifest.webmanifest").read_text()
_SERVICE_WORKER_CONTENT = _STATIC_FILES.joinpath("service-worker.js").read_text()


@router.get("/manifest.webmanifest")
def manifest_route() -> Response:
    """Serve the PWA manifest from the package static directory."""
    return Response(_MANIFEST_CONTENT, media_type="application/manifest+json")


@router.get("/service-worker.js")
def service_worker_route() -> Response:
    """Serve the service worker placeholder from the package static directory."""
    return Response(_SERVICE_WORKER_CONTENT, media_type="application/javascript")


@router.get("/app/learner", response_class=HTMLResponse)
def learner_app_route(
    session: SessionDep,
    learner_id: LearnerIdDep,
    ownership_scope: Annotated[OwnershipScope, Query()] = "personal",
) -> str:
    """Return the learner home dashboard."""
    return _dashboard_surface(
        session=session, learner_id=learner_id, ownership_scope=ownership_scope
    )


@router.get("/app/learner/calibration", response_class=HTMLResponse)
def learner_calibration_route(
    session: SessionDep,
    learner_id: LearnerIdDep,
    ownership_scope: Annotated[OwnershipScope, Query()] = "personal",
) -> str:
    """Show calibration for the learner resolved through authenticated ownership."""
    report = calibration_for_learner(session, learner_id, scope=ownership_scope).as_dict()
    rows = []
    for bucket in report["buckets"]:
        timing = bucket["median_response_time_seconds"]
        timing_label = f"{timing:g} seconds" if timing is not None else "Not recorded"
        rows.append(
            f'<tr><th scope="row">{bucket["confidence_rating"]}/5</th>'
            f'<td>{bucket["count"]}</td><td>{bucket["observed_accuracy"]:.0%}</td>'
            f"<td>{timing_label}</td>"
            f'<td>{"Yes" if bucket["overconfident"] else "No"}</td></tr>'
        )
    table = (
        "<table><caption>Accuracy by reported confidence</caption><thead><tr>"
        '<th scope="col">Confidence</th><th scope="col">Scored records</th>'
        '<th scope="col">Observed accuracy</th><th scope="col">Median response time</th>'
        '<th scope="col">Overconfident</th></tr></thead><tbody>'
        + "".join(rows)
        + "</tbody></table>"
        if rows
        else empty_state(
            "No calibration evidence yet",
            "Complete and score confidence-rated attempts to compare confidence with accuracy.",
        )
    )
    flag = "Yes" if report["overconfident"] else "No"
    learner_query = _learner_scope_query(learner_id, ownership_scope)
    return render_page(
        "Calibration",
        f"""
        <main class="surface app-surface">
          <h1>Confidence and accuracy</h1>
          <p>Scored records: {report["sample_size"]}. Overconfidence flagged: {flag}.</p>
          <p>A bucket is flagged when confidence is at least 4/5 and observed accuracy
          is below 50%. Unscored or unrated records are excluded.</p>
          {table}
          <p><a href="/app/learner?{learner_query}">Back to learner home</a></p>
        </main>
        """,
        active_path="/app/learner",
    )


@router.get("/learn", response_class=HTMLResponse)
def learn_surface_route(
    session: SessionDep,
    learner_id: LearnerIdDep,
    prompt_id: Annotated[str | None, Query(min_length=1, max_length=36)] = None,
) -> str:
    """Return the legacy Learn route for compatibility."""
    return _learn_surface(session=session, learner_id=learner_id, prompt_id=prompt_id)


def _learn_surface(
    *,
    session: Session,
    learner_id: str,
    prompt_id: str | None,
    error: str | None = None,
    response_text: str = "",
) -> str:
    """Return a mobile-friendly Learn surface wired to the attempt API."""
    prompt = session.get(Prompt, prompt_id) if prompt_id is not None else None
    if prompt is not None and prompt.status != "published":
        # Mirror the canonical activity surface (lms.ui.attempts): only
        # published prompts may be attempted, so no submit form is rendered.
        # A response typed before the prompt became unavailable stays visible
        # read-only so the learner can copy it.
        saved_response = (
            f"""
          <section aria-labelledby="saved-response-heading">
            <h2 id="saved-response-heading">Your response (not submitted)</h2>
            <pre class="saved-response">{escape(response_text)}</pre>
          </section>"""
            if response_text
            else ""
        )
        return render_page(
            "Learn",
            f"""
        <main class="surface learn-surface">
          <header>
            <p class="eyebrow">Assigned next task</p>
            <h1>Learn</h1>
          </header>
          {_notice(None, error)}
          <section aria-labelledby="prompt-heading">
            <h2 id="prompt-heading">Prompt not available</h2>
            <p>This prompt is {escape(prompt.status)} and cannot be attempted until it is
            published. Ask the author to publish it before practising.</p>
          </section>{saved_response}
        </main>
        """,
            active_path="/app/learner",
        )
    prompt_body = _prompt_body(prompt) if prompt is not None else "No prompt selected."
    citations = _source_citation_items(prompt) if prompt is not None else []
    provenance = (
        _prompt_provenance(prompt) if prompt is not None else "No prompt provenance available."
    )
    attempt_summary = _latest_attempt_summary(session, learner_id=learner_id, prompt_id=prompt_id)
    presented_version = prompt.versions[-1] if prompt is not None and prompt.versions else None
    presented_version_id = presented_version.id if presented_version is not None else ""

    return render_page(
        "Learn",
        f"""
        <main class="surface learn-surface">
          <header>
            <p class="eyebrow">Assigned next task</p>
            <h1>Learn</h1>
          </header>
          {_notice(None, error)}
          <section aria-labelledby="prompt-heading">
            <h2 id="prompt-heading">Prompt</h2>
            <p class="prompt-text">{escape(prompt_body)}</p>
            <p class="prompt-provenance">{escape(provenance)}</p>
          </section>
          <form class="attempt-form" method="post" action="/learn/attempts">
            <input type="hidden" name="learner_id" value="{escape(learner_id)}">
            <input type="hidden" name="prompt_id" value="{escape(prompt_id or "")}">
            <input type="hidden" name="prompt_version_id" value="{escape(presented_version_id)}">
            <input type="hidden" id="elapsed_seconds" name="elapsed_seconds" value="">
            <label for="response_text">Response</label>
            <textarea id="response_text" name="response_text" rows="6">{escape(response_text)}</textarea>
            <label for="confidence_rating">Confidence</label>
            <select id="confidence_rating" name="confidence_rating">
              <option value="1">1 - unsure</option>
              <option value="2">2</option>
              <option value="3">3</option>
              <option value="4">4</option>
              <option value="5">5 - confident</option>
            </select>
            <label class="check">
              <input type="checkbox" name="reference_accessed" value="true">
              I opened a reference during the attempt
            </label>
            <button type="submit">Submit attempt</button>
          </form>
          <section aria-labelledby="feedback-heading">
            <h2 id="feedback-heading">Feedback and next action</h2>
            <p>{escape(attempt_summary)}</p>
          </section>
          <section aria-labelledby="sources-heading" class="source-panel">
            <h2 id="sources-heading">Source citations after attempt</h2>
            <ul>{"".join(citations) if citations else "<li>No source citations linked.</li>"}</ul>
          </section>
          <script>
            (function () {{
              var form = document.querySelector(".attempt-form");
              if (!form) {{ return; }}
              var startedAt = Date.now();
              form.addEventListener("submit", function () {{
                var field = form.querySelector("#elapsed_seconds");
                if (field && !field.value) {{
                  field.value = Math.round((Date.now() - startedAt) / 1000);
                }}
              }});
            }})();
          </script>
        </main>
        """,
        active_path="/app/learner",
    )


@router.post("/learn/attempts", response_class=HTMLResponse)
async def submit_learn_attempt_route(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    current_user: CurrentUserDep,
) -> str:
    """Accept the Learn surface form and record an attempt."""
    raw_form = parse_qs((await request.body()).decode(), keep_blank_values=True)
    form = {key: values[-1] for key, values in raw_form.items()}
    learner_id = resolve_learner_id(
        session,
        user=current_user,
        settings=settings,
        requested=form.get("learner_id") or None,
    )
    try:
        confidence_rating = optional_int(form.get("confidence_rating"))
        payload = AttemptCreate(
            learner_id=learner_id,
            prompt_id=form.get("prompt_id", ""),
            prompt_version_id=form.get("prompt_version_id") or None,
            response_text=form.get("response_text", ""),
            confidence_rating=confidence_rating,
            reference_accessed=form.get("reference_accessed") == "true",
            elapsed_seconds=optional_int(form.get("elapsed_seconds")),
            feedback=StructuredFeedback(
                goal="Record learner attempt",
                observed_evidence=form.get("response_text", ""),
                next_action="Review feedback and continue practice.",
            ),
        )
    except FormValueError as exc:
        return _learn_surface(
            session=session,
            learner_id=learner_id,
            prompt_id=form.get("prompt_id") or None,
            error=str(exc),
            response_text=form.get("response_text", ""),
        )
    except (ValidationError, ValueError):
        return _learn_surface(
            session=session,
            learner_id=learner_id,
            prompt_id=form.get("prompt_id") or None,
            error="Enter a response and a confidence rating between 1 and 5 before submitting.",
            response_text=form.get("response_text", ""),
        )
    submitted_prompt = session.get(Prompt, payload.prompt_id)
    if submitted_prompt is not None and submitted_prompt.status != "published":
        return _learn_surface(
            session=session,
            learner_id=learner_id,
            prompt_id=payload.prompt_id,
            error="This prompt is not published and cannot be attempted.",
            response_text=form.get("response_text", ""),
        )
    try:
        recorded = record_attempt(session, **payload.model_dump())
    except ValueError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    session.commit()
    attempt = recorded.attempt
    session.refresh(attempt)
    return _attempt_feedback_surface(
        session=session,
        learner_id=learner_id,
        prompt_id=attempt.prompt_id,
        attempt_id=attempt.id,
        just_submitted=True,
    )


@router.get("/app/learner/reviews", response_class=HTMLResponse)
def learner_reviews_app_route(
    session: SessionDep,
    learner_id: LearnerIdDep,
    daily_cap: Annotated[int | None, Query(ge=1, le=100)] = None,
    resume_daily_cap: Annotated[int | None, Query(ge=1, le=100)] = None,
    ownership_scope: Annotated[OwnershipScope, Query()] = "personal",
) -> str:
    """Return the canonical learner review route."""
    return _review_surface(
        session=session,
        learner_id=learner_id,
        daily_cap=daily_cap,
        resume_daily_cap=resume_daily_cap,
        ownership_scope=ownership_scope,
    )


@router.get("/app/learner/review", response_class=HTMLResponse)
def learner_review_app_route(
    session: SessionDep,
    learner_id: LearnerIdDep,
    daily_cap: Annotated[int | None, Query(ge=1, le=100)] = None,
    resume_daily_cap: Annotated[int | None, Query(ge=1, le=100)] = None,
    ownership_scope: Annotated[OwnershipScope, Query()] = "personal",
) -> str:
    """Return the legacy learner review route for compatibility."""
    return _review_surface(
        session=session,
        learner_id=learner_id,
        daily_cap=daily_cap,
        resume_daily_cap=resume_daily_cap,
        ownership_scope=ownership_scope,
    )


@router.get("/review", response_class=HTMLResponse)
def review_surface_route(
    session: SessionDep,
    learner_id: LearnerIdDep,
    daily_cap: Annotated[int | None, Query(ge=1, le=100)] = None,
    resume_daily_cap: Annotated[int | None, Query(ge=1, le=100)] = None,
    ownership_scope: Annotated[OwnershipScope, Query()] = "personal",
) -> str:
    """Return the legacy Review route for compatibility."""
    return _review_surface(
        session=session,
        learner_id=learner_id,
        daily_cap=daily_cap,
        resume_daily_cap=resume_daily_cap,
        ownership_scope=ownership_scope,
    )


def _review_redirect_url(
    *,
    learner_id: str,
    ownership_scope: str | None = None,
    daily_cap: str | None = None,
) -> str:
    parts = [f"learner_id={quote_plus(learner_id)}"]
    if ownership_scope == "institutional":
        parts.append("ownership_scope=institutional")
    if daily_cap and daily_cap.isdigit():
        cap_value = int(daily_cap)
        if 1 <= cap_value <= 100:
            parts.append(f"daily_cap={cap_value}")
    return f"/app/learner/reviews?{'&'.join(parts)}"


@router.post("/app/learner/reviews/pause")
async def pause_reviews_from_ui_route(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    current_user: CurrentUserDep,
) -> RedirectResponse:
    """Start a learner review pause window from the Review surface."""
    raw_form = parse_qs((await request.body()).decode(), keep_blank_values=True)
    form = {key: values[-1] for key, values in raw_form.items()}
    learner_id = resolve_learner_id(
        session,
        user=current_user,
        settings=settings,
        requested=form.get("learner_id") or None,
    )
    raw_until = (form.get("pause_until") or "").strip()
    raw_days = (form.get("pause_days") or "").strip()
    try:
        if raw_until:
            pause_until = _as_utc(datetime.fromisoformat(raw_until))
        elif raw_days:
            pause_days = int(raw_days)
            if not 1 <= pause_days <= 365:
                raise ValueError("pause_days must be between 1 and 365")
            pause_until = _as_utc(utc_now()) + timedelta(days=pause_days)
        else:
            pause_until = _as_utc(utc_now()) + timedelta(days=7)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid pause window: {exc}",
        ) from exc
    try:
        start_learner_review_pause(
            session,
            learner_id=learner_id,
            pause_until=pause_until,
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
    return RedirectResponse(
        url=_review_redirect_url(
            learner_id=learner_id,
            ownership_scope=form.get("ownership_scope"),
            daily_cap=form.get("daily_cap"),
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/app/learner/reviews/resume")
async def resume_reviews_from_ui_route(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    current_user: CurrentUserDep,
) -> RedirectResponse:
    """End an active review pause from the Review surface (idempotent on repeats)."""
    raw_form = parse_qs((await request.body()).decode(), keep_blank_values=True)
    form = {key: values[-1] for key, values in raw_form.items()}
    learner_id = resolve_learner_id(
        session,
        user=current_user,
        settings=settings,
        requested=form.get("learner_id") or None,
    )
    raw_resume_cap = (form.get("resume_daily_cap") or "").strip()
    if raw_resume_cap:
        try:
            resume_cap = int(raw_resume_cap)
            if not 1 <= resume_cap <= 100:
                raise ValueError("resume_daily_cap must be between 1 and 100")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
    else:
        learner = session.get(Learner, learner_id)
        learner_cap = learner.daily_item_cap if learner is not None else DEFAULT_DAILY_CAP
        resume_cap = min(learner_cap, DEFAULT_RESUME_DAILY_CAP)
    try:
        end_learner_review_pause(
            session,
            learner_id=learner_id,
            resume_daily_cap=resume_cap,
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
    return RedirectResponse(
        url=_review_redirect_url(
            learner_id=learner_id,
            ownership_scope=form.get("ownership_scope"),
            daily_cap=form.get("daily_cap"),
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/app/learner/reviews/{review_queue_item_id}/complete")
async def complete_review_from_ui_route(
    review_queue_item_id: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    current_user: CurrentUserDep,
) -> RedirectResponse:
    """Complete a due review from the Review surface and return to the queue."""
    raw_form = parse_qs((await request.body()).decode(), keep_blank_values=True)
    form = {key: values[-1] for key, values in raw_form.items()}
    learner_id = resolve_learner_id(
        session,
        user=current_user,
        settings=settings,
        requested=form.get("learner_id") or None,
    )
    item = session.get(ReviewQueueItem, review_queue_item_id)
    if item is None or item.learner_id != learner_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Review queue item not found for this learner.",
        )
    try:
        if item.reason_code == "remediation":
            clear_remediation_queue_item(
                session,
                review_queue_item_id=review_queue_item_id,
                actor_id=current_user.id,
            )
        else:
            complete_review_queue_item(
                session,
                review_queue_item_id=review_queue_item_id,
                actor_id=current_user.id,
            )
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    session.commit()
    # Return to the scope the item belongs to so remaining items in that queue stay visible.
    node = session.get(KnowledgeNode, item.knowledge_node_id)
    scope_query = (
        "&ownership_scope=institutional"
        if node is not None and node.ownership_scope == "institutional"
        else ""
    )
    return RedirectResponse(
        url=f"/app/learner/reviews?learner_id={quote_plus(learner_id)}{scope_query}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


async def _stale_action_from_ui_redirect(
    *,
    review_queue_item_id: str,
    request: Request,
    session: Session,
    settings: Settings,
    current_user: User,
    action: str,
) -> RedirectResponse:
    raw_form = parse_qs((await request.body()).decode(), keep_blank_values=True)
    form = {key: values[-1] for key, values in raw_form.items()}
    learner_id = resolve_learner_id(
        session,
        user=current_user,
        settings=settings,
        requested=form.get("learner_id") or None,
    )
    item = session.get(ReviewQueueItem, review_queue_item_id)
    if item is None or item.learner_id != learner_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Review queue item not found for this learner.",
        )
    try:
        if action == "re-engage":
            re_engage_stale_review_queue_item(
                session,
                review_queue_item_id=review_queue_item_id,
                actor_id=current_user.id,
            )
        else:
            retire_stale_review_queue_item(
                session,
                review_queue_item_id=review_queue_item_id,
                actor_id=current_user.id,
            )
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    session.commit()
    node = session.get(KnowledgeNode, item.knowledge_node_id)
    scope_query = (
        "&ownership_scope=institutional"
        if node is not None and node.ownership_scope == "institutional"
        else ""
    )
    return RedirectResponse(
        url=f"/app/learner/reviews?learner_id={quote_plus(learner_id)}{scope_query}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/app/learner/reviews/{review_queue_item_id}/re-engage")
async def re_engage_stale_from_ui_route(
    review_queue_item_id: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    current_user: CurrentUserDep,
) -> RedirectResponse:
    """Re-engage a stale review item from the Review surface."""
    return await _stale_action_from_ui_redirect(
        review_queue_item_id=review_queue_item_id,
        request=request,
        session=session,
        settings=settings,
        current_user=current_user,
        action="re-engage",
    )


@router.post("/app/learner/reviews/{review_queue_item_id}/retire")
async def retire_stale_from_ui_route(
    review_queue_item_id: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    current_user: CurrentUserDep,
) -> RedirectResponse:
    """Retire a stale review item from the Review surface."""
    return await _stale_action_from_ui_redirect(
        review_queue_item_id=review_queue_item_id,
        request=request,
        session=session,
        settings=settings,
        current_user=current_user,
        action="retire",
    )


def _review_surface(
    *,
    session: Session,
    learner_id: str,
    daily_cap: int | None,
    ownership_scope: OwnershipScope,
    resume_daily_cap: int | None = None,
) -> str:
    """Return a mobile-friendly Review surface with scheduler reason codes."""
    effective_cap = daily_cap
    if effective_cap is None:
        learner = session.get(Learner, learner_id)
        effective_cap = learner.daily_item_cap if learner is not None else DEFAULT_DAILY_CAP
    effective_resume_cap = (
        resume_daily_cap
        if resume_daily_cap is not None
        else min(effective_cap, DEFAULT_RESUME_DAILY_CAP)
    )
    classify_stale_review_queue_items(session, learner_id=learner_id)
    session.commit()
    overview = get_review_queue_overview(
        session,
        learner_id=learner_id,
        scope=ownership_scope,
        settings=SchedulerSettings(
            daily_cap=effective_cap,
            resume_daily_cap=effective_resume_cap,
        ),
    )
    session.commit()
    schedules = list_review_schedules(
        session, scope=ownership_scope, learner_id=learner_id, limit=50
    )
    decisions = list_scheduler_decisions(
        session, scope=ownership_scope, learner_id=learner_id, limit=50
    )
    policies = list_review_policies(session, limit=50)
    zone = _learner_zone(session, learner_id)
    titles = _node_titles(session, [item.knowledge_node_id for item in overview.items])
    items = [
        (
            "<li class='queue-item'>"
            f"<strong>{escape(_node_label(item.knowledge_node_id, titles))}</strong>"
            f"<span>{escape(item.reason_explanation)}</span>"
            f"<small>{escape(item.reason_code)} · "
            f"{escape(_queue_status_label(item.status, item.reason_code))} · "
            f"due {escape(_relative_day(item.due_at, zone))}</small>"
            f"{_attempt_link(session, item)}"
            f"{_complete_review_form(item)}"
            f"{_stale_resolution_controls(session, item)}"
            "</li>"
        )
        for item in overview.items
    ]
    if not items:
        blocked_total = sum(
            1 for schedule in schedules if schedule.reason_code == "blocked-prerequisite"
        )
        if overview.pause_until is not None:
            empty_text = "Reviews are paused until the vacation window ends."
        elif blocked_total:
            empty_text = "All review items are blocked by prerequisites."
        else:
            empty_text = "No due review items."
        items.append(f"<li class='queue-item empty'>{escape(empty_text)}</li>")
    schedule_items = [_review_schedule_item(schedule) for schedule in schedules]
    if not schedule_items:
        schedule_items.append("<li class='queue-item empty'>No durable review schedules.</li>")
    decision_items = [_scheduler_decision_item(decision) for decision in decisions]
    if not decision_items:
        decision_items.append("<li class='queue-item empty'>No scheduler decisions recorded.</li>")
    policy_items = [_review_policy_item(policy) for policy in policies]
    if not policy_items:
        policy_items.append("<li class='queue-item empty'>No active review policies.</li>")
    controls_html = _review_pause_controls(
        overview=overview,
        learner_id=learner_id,
        ownership_scope=ownership_scope,
        daily_cap=daily_cap,
        zone=zone,
    )

    return render_page(
        "Review",
        f"""
        <main class="surface review-surface">
          <header>
            <p class="eyebrow">Due review queue</p>
            <h1>Review</h1>
          </header>
          <section class="queue-summary" aria-label="Review queue summary">
            <p>Daily cap: <strong>{overview.daily_cap}</strong></p>
            <p>Returned: <strong>{len(overview.items)}</strong></p>
            <p>Backlog: <strong>{overview.backlog_total}</strong></p>
            <p>{escape(overview.backlog_note)}</p>
          </section>
          <section aria-labelledby="queue-heading">
            <h2 id="queue-heading">Reason codes</h2>
            <ul class="review-queue">{"".join(items)}</ul>
          </section>
          <section aria-labelledby="schedule-heading">
            <h2 id="schedule-heading">Schedule detail</h2>
            <ul class="review-queue">{"".join(schedule_items)}</ul>
          </section>
          <section aria-labelledby="decision-heading">
            <h2 id="decision-heading">Scheduler decisions</h2>
            <ul class="review-queue">{"".join(decision_items)}</ul>
          </section>
          <section aria-labelledby="policy-heading">
            <h2 id="policy-heading">Review policy</h2>
            <ul class="review-queue">{"".join(policy_items)}</ul>
          </section>
          <section aria-labelledby="controls-heading">
            <h2 id="controls-heading">Review controls</h2>
            {controls_html}
          </section>
        </main>
        """,
        active_path="/app/learner",
    )


def _review_pause_controls(
    *,
    overview: ReviewQueueOverview,
    learner_id: str,
    ownership_scope: OwnershipScope,
    daily_cap: int | None,
    zone: ZoneInfo,
) -> str:
    """Render enabled Pause/Resume forms and any active review pause window."""
    scope_input = (
        f'<input type="hidden" name="ownership_scope" value="{escape(ownership_scope)}">'
        if ownership_scope != "personal"
        else ""
    )
    cap_input = (
        f'<input type="hidden" name="daily_cap" value="{daily_cap}">'
        if daily_cap is not None
        else ""
    )
    window_html = ""
    if overview.pause_started_at is not None and overview.pause_until is not None:
        started = _as_utc(overview.pause_started_at)
        until = _as_utc(overview.pause_until)
        window_html = (
            '<p class="pause-window">'
            f"Active pause window: <strong>{escape(_local_day(started, zone))}</strong> "
            f"until <strong>{escape(_local_day(until, zone))}</strong> "
            f'(<time datetime="{escape(until.isoformat())}">'
            f"{escape(until.date().isoformat())}</time>)."
            "</p>"
        )
    return (
        f"{window_html}"
        '<form method="post" action="/app/learner/reviews/pause" class="review-pause-form">'
        f'<input type="hidden" name="learner_id" value="{escape(learner_id)}">'
        f"{scope_input}"
        f"{cap_input}"
        '<label for="pause_until">Pause until</label>'
        '<input id="pause_until" name="pause_until" type="date" value="">'
        '<button type="submit" data-action="pause-review">Pause review</button>'
        "</form>"
        '<form method="post" action="/app/learner/reviews/resume" class="review-resume-form">'
        f'<input type="hidden" name="learner_id" value="{escape(learner_id)}">'
        f"{scope_input}"
        f"{cap_input}"
        '<button type="submit" data-action="resume-review">Resume</button>'
        "</form>"
    )


def _review_schedule_item(schedule: ReviewSchedule) -> str:
    return (
        "<li class='queue-item'>"
        f"<strong>{escape(schedule.reason_code)} - {escape(schedule.schedule_state)}</strong>"
        f"<span>Due {escape(_date_label(schedule.due_at))}; "
        f"policy {escape(schedule.policy_version)}</span>"
        f"<small>node {escape(schedule.knowledge_node_id)}"
        f"{_optional_detail('type', schedule.knowledge_type)}"
        f"{_optional_detail('scope', schedule.ownership_scope)}</small>"
        "</li>"
    )


def _scheduler_decision_item(decision: SchedulerDecision) -> str:
    return (
        "<li class='queue-item'>"
        f"<strong>{escape(decision.reason_code)}</strong>"
        f"<span>{escape(decision.decision_rationale)}</span>"
        f"<small>policy {escape(decision.policy_version)}; "
        f"node {escape(decision.knowledge_node_id)}"
        f"{_optional_detail('support', decision.support_level)}</small>"
        "</li>"
    )


def _review_policy_item(policy: ReviewPolicy) -> str:
    setting_bits = ", ".join(f"{key}: {value}" for key, value in sorted(policy.settings.items()))
    setting_text = setting_bits or "No custom settings"
    return (
        "<li class='queue-item'>"
        f"<strong>{escape(policy.name)}</strong>"
        f"<span>{escape(policy.reason_code)}; version {escape(policy.policy_version)}</span>"
        f"<small>{escape(setting_text)}</small>"
        "</li>"
    )


def _attempt_link(session: Session, item: ReviewQueueItem) -> str:
    """Link a queue item to the attempt surface for its prompt.

    Items born from an attempt reuse that prompt; items without one (e.g.
    new-learning or remediation) fall back to the node's first published
    prompt so every actionable item has a path into the loop.
    """
    prompt_id: str | None = None
    if item.source_attempt_id is not None:
        attempt = session.get(Attempt, item.source_attempt_id)
        if attempt is not None:
            prompt_id = attempt.prompt_id
    if prompt_id is None:
        prompt_id = session.scalars(
            select(Prompt.id)
            .where(
                Prompt.target_node_id == item.knowledge_node_id,
                Prompt.status == "published",
            )
            .order_by(Prompt.created_at, Prompt.id)
            .limit(1)
        ).first()
    if prompt_id is None:
        return ""
    return (
        f'<a href="/app/learner/attempts?learner_id={escape(item.learner_id)}'
        f'&amp;prompt_id={escape(prompt_id)}">Open attempt</a>'
    )


def _complete_review_form(item: ReviewQueueItem) -> str:
    """Per-item completion control so the ramp can advance from the UI."""
    if item.status != "pending":
        return ""
    if item.reason_code == "remediation":
        button_label = "Clear remediation"
    elif item.reason_code in {"due-review", "new-learning"}:
        button_label = "Mark reviewed"
    else:
        return ""
    return (
        f'<form method="post" action="/app/learner/reviews/{escape(item.id)}/complete" '
        'class="complete-review">'
        f'<input type="hidden" name="learner_id" value="{escape(item.learner_id)}">'
        f'<button type="submit">{button_label}</button>'
        "</form>"
    )


def _learning_goal_for_node(
    session: Session, *, learner_id: str, knowledge_node_id: str
) -> LearningGoal | None:
    goal = session.scalars(
        select(LearningGoal)
        .join(learning_goal_nodes)
        .where(
            LearningGoal.learner_id == learner_id,
            learning_goal_nodes.c.knowledge_node_id == knowledge_node_id,
        )
        .limit(1)
    ).first()
    return goal


def _stale_resolution_controls(session: Session, item: ReviewQueueItem) -> str:
    """Per-row re-engage, retire, and goal-adjust controls for stale queue items."""
    if item.status != "pending" or item.reason_code != "stale":
        return ""
    goal = _learning_goal_for_node(
        session,
        learner_id=item.learner_id,
        knowledge_node_id=item.knowledge_node_id,
    )
    goal_link = ""
    if goal is not None:
        goal_link = (
            f'<a class="stale-adjust-goal" href="/app/author/goals?learner_id='
            f"{escape(item.learner_id)}&amp;ownership_scope={escape(goal.ownership_scope)}"
            f'">Adjust learning goal</a>'
        )
    return (
        '<div class="stale-resolution">'
        f'<form method="post" action="/app/learner/reviews/{escape(item.id)}/re-engage" '
        'class="stale-re-engage">'
        f'<input type="hidden" name="learner_id" value="{escape(item.learner_id)}">'
        f'<button type="submit" data-action="stale-re-engage">Re-engage</button>'
        "</form>"
        f'<form method="post" action="/app/learner/reviews/{escape(item.id)}/retire" '
        'class="stale-retire">'
        f'<input type="hidden" name="learner_id" value="{escape(item.learner_id)}">'
        f'<button type="submit" data-action="stale-retire">Retire</button>'
        "</form>"
        f"{goal_link}"
        "</div>"
    )


def _optional_detail(label: str, value: str | None) -> str:
    return f"; {escape(label)} {escape(value)}" if value else ""


def _queue_status_label(status: str, reason_code: str) -> str:
    if reason_code == "blocked-prerequisite":
        return "blocked"
    if status == "pending":
        return "available"
    return status


def _learner_zone(session: Session, learner_id: str) -> ZoneInfo:
    """Return the learner's configured timezone, defaulting to UTC.

    Scheduling stores UTC. Rendering UTC to a learner in a western timezone
    made "due today" read as tomorrow's date, which is exactly the kind of
    small wrongness that erodes trust in a daily tool.
    """
    learner = session.get(Learner, learner_id)
    name = (learner.timezone if learner is not None else None) or "UTC"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _as_utc(value: datetime) -> datetime:
    """Treat naive datetimes as UTC (SQLite reads them back without tzinfo)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _local_day(value: datetime | None, zone: ZoneInfo) -> str:
    """Render a date in the learner's timezone, e.g. ``Sun 3 Aug 2026``."""
    if value is None:
        return "unknown"
    return _as_utc(value).astimezone(zone).strftime("%a %-d %b %Y")


def _relative_day(value: datetime | None, zone: ZoneInfo, *, now: datetime | None = None) -> str:
    """Render a due date the way a person would say it."""
    if value is None:
        return "unknown"
    reference = (now or utc_now()).astimezone(zone).date()
    target = _as_utc(value).astimezone(zone).date()
    delta = (target - reference).days
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    if delta == -1:
        return "yesterday"
    if delta < 0:
        return f"{abs(delta)} days ago"
    if delta <= 14:
        return f"in {delta} days"
    return _local_day(value, zone)


def _node_titles(session: Session, node_ids: Sequence[str]) -> dict[str, str]:
    """Map knowledge-node ids to titles for display.

    Learner surfaces used to print bare UUIDs, which are unreadable and make
    the queue impossible to skim. Ids with no matching node fall back to the
    id so nothing silently disappears.
    """
    unique = {node_id for node_id in node_ids if node_id}
    if not unique:
        return {}
    rows = session.execute(
        select(KnowledgeNode.id, KnowledgeNode.title).where(KnowledgeNode.id.in_(unique))
    ).all()
    return {row[0]: row[1] for row in rows}


def _node_label(node_id: str, titles: Mapping[str, str]) -> str:
    """Return a node's title, falling back to a short id when unknown."""
    title = titles.get(node_id)
    if title:
        return title
    return f"node {node_id[:8]}" if node_id else "unknown topic"


def _date_label(value: object) -> str:
    isoformat = getattr(value, "isoformat", None)
    return isoformat(timespec="minutes") if callable(isoformat) else str(value)


@router.get("/app/author", response_class=HTMLResponse)
def author_app_route() -> str:
    """Return the author app index route."""
    return render_page(
        "Author",
        """
        <main class="surface author-surface">
          <header>
            <p class="eyebrow">Author workspace</p>
            <h1>Author</h1>
          </header>
          <section class="empty-state" aria-labelledby="author-start-heading">
            <h2 id="author-start-heading">Authoring tools</h2>
            <p>Create learning objects, feedback instruments, and transfer cases.</p>
            <nav aria-label="Author tools">
              <a href="/app/author/goals">Goals</a>
              <a href="/app/author/knowledge">Knowledge graph</a>
              <a href="/app/author/prompts">Prompts</a>
              <a href="/app/author/rubrics">Rubrics</a>
              <a href="/app/author/feedback-templates">Feedback templates</a>
              <a href="/app/author/cases">Cases</a>
            </nav>
          </section>
        </main>
        """,
        active_path="/app/author",
    )


@router.get("/app/author/goals", response_class=HTMLResponse)
def author_goals_route(
    session: SessionDep,
    learner_id: LearnerIdDep,
    ownership_scope: Annotated[str, Query()] = "personal",
) -> str:
    """Return goal authoring forms and current goals."""
    return _author_goals_surface(
        session=session,
        learner_id=learner_id,
        ownership_scope=ownership_scope,
        message=None,
        error=None,
    )


@router.post("/app/author/goals", response_class=HTMLResponse)
async def create_author_goal_route(
    request: Request,
    session: SessionDep,
    current_user: CurrentUserDep,
    settings: SettingsDep,
) -> str:
    """Create a learning goal from the author form."""
    form = await _read_form(request)
    learner_id = form.get("learner_id", "")
    require_learner_ownership(session, user=current_user, settings=settings, learner_id=learner_id)
    ownership_scope = form.get("ownership_scope", "personal")
    try:
        create_learning_goal(
            session,
            learner_id=learner_id,
            title=form.get("title", ""),
            knowledge_type=form.get("knowledge_type", "conceptual"),
            target_node_ids=_split_ids(form.get("target_node_ids", "")),
            ownership_scope=ownership_scope,
            status=form.get("status", "active"),
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        return _author_goals_surface(
            session=session,
            learner_id=learner_id,
            ownership_scope=ownership_scope,
            message=None,
            error=str(exc),
        )
    return _author_goals_surface(
        session=session,
        learner_id=learner_id,
        ownership_scope=ownership_scope,
        message="Goal saved.",
        error=None,
    )


@router.get("/app/author/knowledge", response_class=HTMLResponse)
def author_knowledge_route(
    session: SessionDep,
    ownership_scope: Annotated[str, Query()] = "personal",
) -> str:
    """Return knowledge node and edge authoring forms."""
    return _author_knowledge_surface(
        session=session,
        ownership_scope=ownership_scope,
        message=None,
        error=None,
    )


@router.post("/app/author/knowledge/nodes", response_class=HTMLResponse)
async def create_author_node_route(request: Request, session: SessionDep) -> str:
    """Create a knowledge node from the author form."""
    form = await _read_form(request)
    ownership_scope = form.get("ownership_scope", "personal")
    try:
        create_knowledge_node(
            session,
            title=form.get("title", ""),
            description=form.get("description") or None,
            knowledge_type=form.get("knowledge_type", "conceptual"),
            scope=ownership_scope,
            status=form.get("status", "draft"),
            actor_id="author-ui",
            source_reference_id=form.get("source_reference_id") or None,
            source_subsystem="author-ui",
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        return _author_knowledge_surface(
            session=session,
            ownership_scope=ownership_scope,
            message=None,
            error=str(exc),
        )
    return _author_knowledge_surface(
        session=session,
        ownership_scope=ownership_scope,
        message="Knowledge node saved.",
        error=None,
    )


@router.post("/app/author/knowledge/edges", response_class=HTMLResponse)
async def create_author_edge_route(request: Request, session: SessionDep) -> str:
    """Create a knowledge edge from the author form."""
    form = await _read_form(request)
    ownership_scope = form.get("ownership_scope", "personal")
    try:
        confidence = optional_float(form.get("confidence"))
        create_knowledge_edge(
            session,
            source_node_id=form.get("source_node_id", ""),
            target_node_id=form.get("target_node_id", ""),
            edge_type=form.get("edge_type", "prerequisite"),
            scope=ownership_scope,
            target_scope=form.get("target_scope") or ownership_scope,
            is_graph_reference=form.get("is_graph_reference") == "true",
            confidence=confidence,
            status=form.get("status", "draft"),
            actor_id="author-ui",
            source_subsystem="author-ui",
        )
        session.commit()
    except FormValueError as exc:
        session.rollback()
        return _author_knowledge_surface(
            session=session,
            ownership_scope=ownership_scope,
            message=None,
            error=str(exc),
        )
    except ValueError as exc:
        session.rollback()
        return _author_knowledge_surface(
            session=session,
            ownership_scope=ownership_scope,
            message=None,
            error=str(exc),
        )
    return _author_knowledge_surface(
        session=session,
        ownership_scope=ownership_scope,
        message="Knowledge edge saved.",
        error=None,
    )


@router.get("/app/author/prompts", response_class=HTMLResponse)
def author_prompts_route(
    session: SessionDep,
    ownership_scope: Annotated[str, Query()] = "personal",
) -> str:
    """Return prompt authoring forms and current prompts."""
    return _author_prompts_surface(
        session=session,
        ownership_scope=ownership_scope,
        message=None,
        error=None,
    )


@router.post("/app/author/prompts", response_class=HTMLResponse)
async def create_author_prompt_route(request: Request, session: SessionDep) -> str:
    """Create a prompt from the author form."""
    form = await _read_form(request)
    ownership_scope = form.get("ownership_scope", "personal")
    try:
        create_prompt(
            session,
            target_node_id=form.get("target_node_id", ""),
            learning_goal_id=form.get("learning_goal_id", ""),
            knowledge_type=form.get("knowledge_type", "conceptual"),
            intended_cognitive_action=form.get("intended_cognitive_action", "explain"),
            demand_level=form.get("demand_level", "medium"),
            expected_answer_form=form.get("expected_answer_form", "short-text"),
            body=form.get("body", ""),
            source_reference_ids=_split_ids(form.get("source_reference_ids", "")),
            authoring_method="human-authored",
            authoring_actor="author-ui",
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        return _author_prompts_surface(
            session=session,
            ownership_scope=ownership_scope,
            message=None,
            error=str(exc),
        )
    return _author_prompts_surface(
        session=session,
        ownership_scope=ownership_scope,
        message="Prompt saved as draft.",
        error=None,
    )


@router.post("/app/author/prompts/{prompt_id}/acknowledge-drift", response_class=HTMLResponse)
async def acknowledge_author_prompt_drift_route(
    prompt_id: str,
    request: Request,
    session: SessionDep,
) -> str:
    """Record author review of prompt-level source drift for the latest version."""
    form = await _read_form(request)
    ownership_scope = form.get("ownership_scope", "personal")
    submitted_version_id = _optional_text(form.get("prompt_version_id"))
    prompt = get_prompt(session, prompt_id)
    if prompt is None:
        return _author_prompts_surface(
            session=session,
            ownership_scope=ownership_scope,
            message=None,
            error="Prompt not found.",
        )
    if not prompt.versions or submitted_version_id != prompt.versions[-1].id:
        return _author_prompts_surface(
            session=session,
            ownership_scope=ownership_scope,
            message=None,
            error="Prompt version changed before drift was acknowledged; review the latest version.",
        )
    submitted_source_digest = _optional_text(form.get("source_state_digest"))
    reviewed_states = capture_prompt_source_states(prompt)
    if submitted_source_digest != source_state_digest(reviewed_states):
        return _author_prompts_surface(
            session=session,
            ownership_scope=ownership_scope,
            message=None,
            error="Source state changed before drift was acknowledged; review the latest source state.",
        )
    try:
        acknowledge_prompt_drift(
            session,
            prompt,
            actor_id="author-ui",
            prompt_version_id=submitted_version_id,
            source_subsystem="author-ui",
            reviewed_source_states=reviewed_states,
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        return _author_prompts_surface(
            session=session,
            ownership_scope=ownership_scope,
            message=None,
            error=str(exc),
        )
    return _author_prompts_surface(
        session=session,
        ownership_scope=ownership_scope,
        message="Prompt drift acknowledged.",
        error=None,
    )


@router.get("/app/author/rubrics", response_class=HTMLResponse)
def author_rubrics_route(session: SessionDep) -> str:
    """Return rubric authoring forms backed by durable rubric repositories."""
    return _author_rubrics_page(session)


@router.post("/app/author/rubrics", response_class=HTMLResponse)
async def create_author_rubric_route(request: Request, session: SessionDep) -> str:
    """Create a rubric with one initial criterion from the authoring surface."""
    form = _form_dict(await request.body())
    notice = "Rubric created."
    try:
        create_rubric(
            session,
            title=_required_text(form, "title"),
            description=_optional_text(form.get("description")),
            ownership_scope=_required_text(form, "ownership_scope"),
            status=_required_text(form, "status"),
            authoring_actor=_required_text(form, "authoring_actor"),
            prompt_id=_optional_text(form.get("prompt_id")),
            knowledge_node_id=_optional_text(form.get("knowledge_node_id")),
            criteria=[
                {
                    "criterion_order": _required_int(form, "criterion_order"),
                    "description": _required_text(form, "criterion_description"),
                    "max_points": _required_float(form, "max_points"),
                    "validity_scope": _optional_text(form.get("validity_scope")),
                    "performance_levels": _json_object(form.get("performance_levels")),
                }
            ],
        )
        session.commit()
    except (ValueError, JSONDecodeError) as exc:
        session.rollback()
        notice = str(exc)
    return _author_rubrics_page(session, notice=notice)


@router.get("/app/author/feedback-templates", response_class=HTMLResponse)
def author_feedback_templates_route(session: SessionDep) -> str:
    """Return feedback template authoring and preview controls."""
    return _author_templates_page(session)


@router.post("/app/author/feedback-templates", response_class=HTMLResponse)
async def create_author_feedback_template_route(request: Request, session: SessionDep) -> str:
    """Create a reusable feedback template from the authoring surface."""
    form = _form_dict(await request.body())
    notice = "Feedback template created."
    try:
        create_feedback_template(
            session,
            name=_required_text(form, "name"),
            template_body=_required_text(form, "template_body"),
            placeholder_schema={"required": _csv_values(form.get("required_placeholders", ""))},
            feedback_level=_required_text(form, "feedback_level"),
            action_type=_required_text(form, "action_type"),
            ownership_scope=_required_text(form, "ownership_scope"),
            status=_required_text(form, "status"),
            authoring_actor=_required_text(form, "authoring_actor"),
        )
        session.commit()
    except ValueError as exc:
        session.rollback()
        notice = str(exc)
    return _author_templates_page(session, notice=notice)


@router.post("/app/author/feedback-templates/preview", response_class=HTMLResponse)
async def preview_author_feedback_template_route(request: Request, session: SessionDep) -> str:
    """Render a feedback template preview using supplied placeholder values."""
    form = _form_dict(await request.body())
    notice = ""
    preview = ""
    try:
        template = get_feedback_template(session, _required_text(form, "template_id"))
        if template is None:
            raise ValueError("feedback template was not found")
        preview = render_feedback_template(template, _json_object(form.get("values_json")))
        notice = "Preview rendered."
    except (ValueError, JSONDecodeError) as exc:
        notice = str(exc)
    return _author_templates_page(session, notice=notice, preview=preview)


@router.get("/app/author/cases", response_class=HTMLResponse)
def author_cases_route(session: SessionDep) -> str:
    """Return transfer case authoring controls."""
    return _author_cases_page(session)


@router.post("/app/author/cases", response_class=HTMLResponse)
async def create_author_case_route(request: Request, session: SessionDep) -> str:
    """Create a transfer case shell with nested step/evidence/decision data."""
    form = _form_dict(await request.body())
    notice = "Case created."
    try:
        case = create_case(
            session,
            title=_required_text(form, "title"),
            description=_optional_text(form.get("description")),
            ownership_scope=_required_text(form, "ownership_scope"),
            rubric_id=_optional_text(form.get("rubric_id")),
            knowledge_node_id=_optional_text(form.get("knowledge_node_id")),
            status=_required_text(form, "status"),
            steps=[
                {
                    "step_order": _required_int(form, "step_order"),
                    "title": _required_text(form, "step_title"),
                    "prompt": _required_text(form, "step_prompt"),
                    "expected_work_product": _optional_text(form.get("expected_work_product")),
                }
            ],
            evidence_packets=[
                {
                    "title": _required_text(form, "evidence_title"),
                    "summary": _optional_text(form.get("evidence_summary")),
                    "packet_metadata": _json_object(form.get("packet_metadata")),
                }
            ],
        )
        session.flush()
        case = get_case(session, case.id) or case
        add_decision_point(
            session,
            case_step_id=case.steps[0].id,
            title=_required_text(form, "decision_title"),
            prompt=_required_text(form, "decision_prompt"),
            decision_type=_required_text(form, "decision_type"),
            evidence_packet_id=case.evidence_packets[0].id,
            options=_json_list(form.get("decision_options")),
        )
        session.commit()
    except (ValueError, JSONDecodeError) as exc:
        session.rollback()
        notice = str(exc)
    return _author_cases_page(session, notice=notice)


def _dashboard_surface(
    *, session: Session, learner_id: str, ownership_scope: OwnershipScope
) -> str:
    """Return the learner home dashboard aggregating the learner's own state."""
    goals = list_learning_goals_for_learner(session, learner_id=learner_id)
    goal_progress = {
        goal.id: goal_progress_for_learner(session, learner_id=learner_id, goal_id=goal.id)
        for goal in goals
    }
    mastery = mastery_estimates_for_learner(session, learner_id, scope=ownership_scope)
    learner = session.get(Learner, learner_id)
    saved_cap = learner.daily_item_cap if learner is not None else DEFAULT_DAILY_CAP
    review = get_review_queue_overview(
        session,
        learner_id=learner_id,
        scope=ownership_scope,
        settings=SchedulerSettings(
            daily_cap=saved_cap,
            resume_daily_cap=min(saved_cap, DEFAULT_RESUME_DAILY_CAP),
        ),
    )
    session.commit()
    actions = list_feedback_actions(session, learner_id=learner_id, status="open")
    evidence = _recent_evidence(session, learner_id=learner_id)
    targets = list_capability_targets(session, learner_id=learner_id)
    plans = list_maintenance_plans(session, learner_id=learner_id)
    reflections = list_reflections_for_learner(session, learner_id=learner_id, limit=5)
    zone = _learner_zone(session, learner_id)
    titles = _node_titles(
        session,
        [record.knowledge_node_id for record in evidence]
        + [item.knowledge_node_id for item in review.items],
    )

    return render_page(
        "Learner",
        f"""
        <main class="surface learner-dashboard">
          <header>
            <p class="eyebrow">Your learning home</p>
            <h1>Learner dashboard</h1>
            <p>Everything below reflects your own evidence and goals. Counts are
            informational, not scores.</p>
          </header>
          {_onboarding_panel(goals=goals, evidence=evidence, review=review)}
          {_dashboard_quick_links(learner_id=learner_id, ownership_scope=ownership_scope)}
          <div class="dashboard-grid">
            {_next_actions_panel(
                actions,
                zone=zone,
                learner_id=learner_id,
                ownership_scope=ownership_scope,
            )}
            {_reviews_panel(review, titles=titles, zone=zone)}
            {_recent_evidence_panel(evidence, titles=titles, zone=zone)}
            {_goals_panel(goals, goal_progress)}
            {_mastery_panel(session, mastery)}
            {_capability_panel(targets)}
            {_maintenance_panel(plans)}
            {_reflections_panel(reflections)}
          </div>
        </main>
        """,
        active_path="/app/learner",
    )


def _onboarding_panel(
    *,
    goals: list[LearningGoal],
    evidence: Sequence[EvidenceRecord],
    review: ReviewQueueOverview,
) -> str:
    """Return a start-here panel when the learner has no content yet."""
    if goals or evidence or review.items:
        return ""
    return """
        <section class="panel onboarding" aria-labelledby="onboarding-heading">
          <h2 id="onboarding-heading">Start here</h2>
          <p>This is a fresh learning home. To begin the learning loop:</p>
          <ol>
            <li><a href="/app/author/knowledge">Create your first knowledge
            node</a> for something you are learning.</li>
            <li><a href="/app/author/prompts">Write a retrieval prompt</a>
            for that node and publish it.</li>
            <li><a href="/app/learner/attempts">Answer the prompt</a> — your
            evidence, reviews, and mastery estimates grow from there.</li>
          </ol>
        </section>
    """


def _learner_scope_query(learner_id: str, ownership_scope: OwnershipScope) -> str:
    query = f"learner_id={quote_plus(learner_id)}"
    if ownership_scope != "personal":
        query += f"&amp;ownership_scope={ownership_scope}"
    return query


def _practice_next_href(*, learner_id: str, ownership_scope: OwnershipScope) -> str:
    query = _learner_scope_query(learner_id, ownership_scope)
    return f"/app/learner/practice-next?{query}"


def _dashboard_quick_links(*, learner_id: str, ownership_scope: OwnershipScope) -> str:
    learner_query = _learner_scope_query(learner_id, ownership_scope)
    practice_next = _practice_next_href(learner_id=learner_id, ownership_scope=ownership_scope)
    return (
        '<nav class="dashboard-links" aria-label="Dashboard quick links"><ul>'
        f'<li><a href="{practice_next}">Start or continue an attempt</a></li>'
        '<li><a href="/app/learner/review">Open the review queue</a></li>'
        '<li><a href="/app/learner/maintenance">Keep knowledge reachable</a></li>'
        f'<li><a href="/app/learner/calibration?{learner_query}">'
        "Compare confidence and accuracy</a></li>"
        '<li><a href="#next-actions">See feedback actions</a></li>'
        '<li><a href="#capability">See capability targets</a></li>'
        "</ul></nav>"
    )


def _panel(*, panel_id: str, heading: str, intro: str, body: str) -> str:
    heading_id = f"{panel_id}-heading"
    intro_html = f"<p>{intro}</p>" if intro else ""
    return (
        f'<section class="panel" id="{panel_id}" aria-labelledby="{heading_id}">'
        f'<h2 id="{heading_id}">{escape(heading)}</h2>{intro_html}{body}</section>'
    )


def _next_actions_panel(
    actions: Sequence[FeedbackAction],
    *,
    zone: ZoneInfo,
    learner_id: str,
    ownership_scope: OwnershipScope,
) -> str:
    if not actions:
        return _panel(
            panel_id="next-actions",
            heading="Next actions",
            intro="",
            body=empty_state(
                "No next actions",
                "You have no open follow-up actions right now. New next actions appear "
                "here after you get feedback on an attempt.",
            ),
        )
    # Actions are generated per attempt, so a normal week produces dozens of
    # byte-identical "Schedule a follow-up review" rows. Rendering them one by
    # one buried the few distinct actions that actually needed attention, so
    # identical (title, type, status) actions collapse into one counted row.
    grouped: dict[tuple[str, str, str], list[FeedbackAction]] = {}
    for action in actions:
        key = (action.title, action.action_type, action.status)
        grouped.setdefault(key, []).append(action)

    items = []
    for (title, action_type, action_status), group in grouped.items():
        count = len(group)
        soonest = min(
            (action.due_at for action in group if action.due_at is not None),
            default=None,
        )
        due = f" · due {_relative_day(soonest, zone)}" if soonest is not None else ""
        tally = f" <span class='tally'>×{count}</span>" if count > 1 else ""
        instructions = escape(group[0].instructions or "")
        items.append(
            "<li class='panel-item'>"
            f"<strong>{escape(title)}</strong>{tally}"
            f"<span>{escape(action_type)} · {escape(action_status)}{escape(due)}</span>"
            + (f"<small>{instructions}</small>" if instructions else "")
            + "</li>"
        )
    return _panel(
        panel_id="next-actions",
        heading="Next actions",
        intro=(
            f'<a href="{_practice_next_href(learner_id=learner_id, ownership_scope=ownership_scope)}">'
            "Start or continue an attempt</a>"
        ),
        body=f'<ul class="panel-list">{"".join(items)}</ul>',
    )


def _reviews_panel(
    review: ReviewQueueOverview, *, titles: Mapping[str, str], zone: ZoneInfo
) -> str:
    items = review.items
    if not items:
        return _panel(
            panel_id="reviews",
            heading="Due reviews",
            intro="",
            body=empty_state(
                "No reviews due",
                "Nothing is due for review today. Scheduled reviews show up here; the "
                "backlog total is informational, not an obligation score.",
            ),
        )
    rendered = []
    for item in items:
        rendered.append(
            "<li class='panel-item'>"
            f"<strong>{escape(_node_label(item.knowledge_node_id, titles))}</strong>"
            f"<span>{escape(item.reason_explanation)}</span>"
            f"<small>{escape(item.reason_code)} · "
            f"due {escape(_relative_day(item.due_at, zone))}</small>"
            "</li>"
        )
    intro = (
        '<a href="/app/learner/review">Open the review queue</a>'
        f"<br><span class='note'>{escape(review.backlog_note)}</span>"
    )
    return _panel(
        panel_id="reviews",
        heading="Due reviews",
        intro=intro,
        body=f'<ul class="panel-list">{"".join(rendered)}</ul>',
    )


def _recent_evidence_panel(
    evidence: list[EvidenceRecord], *, titles: Mapping[str, str], zone: ZoneInfo
) -> str:
    if not evidence:
        return _panel(
            panel_id="recent-evidence",
            heading="Recent evidence",
            intro="",
            body=empty_state(
                "No recent evidence",
                "No attempts are recorded yet. Your recent evidence will appear here "
                "after your first attempt.",
            ),
        )
    items = []
    for record in evidence:
        items.append(
            "<li class='panel-item'>"
            f"<strong>{escape(_node_label(record.knowledge_node_id, titles))}</strong>"
            f"<span>{escape(_evidence_outcome(record))}</span>"
            f"<small>{escape(_support_note(record))}observed "
            f"{escape(_relative_day(record.observed_at, zone))}</small>"
            "</li>"
        )
    return _panel(
        panel_id="recent-evidence",
        heading="Recent evidence",
        intro="",
        body=f'<ul class="panel-list">{"".join(items)}</ul>',
    )


def _goals_panel(
    goals: Sequence[LearningGoal], goal_progress: dict[str, dict[str, object]] | None = None
) -> str:
    if not goals:
        return _panel(
            panel_id="goals",
            heading="Goals",
            intro="",
            body=empty_state(
                "No goals yet",
                "You have not set any learning goals yet. Add a goal whenever you are "
                "ready to focus your practice.",
            ),
        )
    items = []
    for goal in goals:
        progress_info = (goal_progress or {}).get(goal.id, {})
        mastered = progress_info.get("mastered_count", "?")
        target = progress_info.get("target_count", "?")
        pct = progress_info.get("progress")
        progress_label = (
            f" · {mastered}/{target} mastered ({float(pct):.0%})"  # type: ignore[arg-type]
            if pct is not None
            else ""
        )
        items.append(
            "<li class='panel-item'>"
            f"<strong>{escape(goal.title)}</strong>"
            f"<span>{escape(goal.knowledge_type)} · {escape(goal.status)}"
            f"{escape(progress_label)}</span>"
            "</li>"
        )
    return _panel(
        panel_id="goals",
        heading="Goals",
        intro="",
        body=f'<ul class="panel-list">{"".join(items)}</ul>',
    )


def _reflections_panel(reflections: Sequence[LearnerReflection]) -> str:
    if not reflections:
        return _panel(
            panel_id="reflections",
            heading="Recent reflections",
            intro="",
            body=empty_state(
                "No reflections yet",
                "Reflection prompts appear here after you complete a review. "
                "They help you notice patterns in your learning.",
            ),
        )
    items = []
    for reflection in reflections:
        prompt_text = escape(reflection.prompt)
        response_text = escape(reflection.response)
        items.append(
            "<li class='panel-item'>"
            f"<strong>{prompt_text}</strong>"
            f"<small>{response_text}</small>"
            "</li>"
        )
    return _panel(
        panel_id="reflections",
        heading="Recent reflections",
        intro="",
        body=f'<ul class="panel-list">{"".join(items)}</ul>',
    )


def _mastery_panel(session: Session, mastery: list[dict[str, Any]]) -> str:
    if not mastery:
        return _panel(
            panel_id="mastery",
            heading="Mastery summary",
            intro="",
            body=empty_state(
                "No mastery estimates yet",
                "Mastery estimates appear once you have collected evidence. Estimates "
                "are model-based and update as you practice.",
            ),
        )
    items = []
    for estimate in mastery:
        node_id = str(estimate["knowledge_node_id"])
        title = _node_title(session, node_id)
        current = float(estimate["current_estimate"])
        evidence_count = estimate["evidence_count"]
        items.append(
            "<li class='panel-item'>"
            f"<strong>{escape(title)}</strong>"
            f"<span>estimate {current:.0%}; evidence count {escape(str(evidence_count))}</span>"
            "</li>"
        )
    attribution = escape(str(mastery[0]["model_attribution"]))
    return _panel(
        panel_id="mastery",
        heading="Mastery summary",
        intro="",
        body=(
            f'<ul class="panel-list">{"".join(items)}</ul>'
            f'<p class="note">Model attribution: {attribution}</p>'
        ),
    )


def _capability_panel(targets: Sequence[CapabilityTarget]) -> str:
    if not targets:
        return _panel(
            panel_id="capability",
            heading="Capability targets",
            intro="",
            body=empty_state(
                "No capability targets yet",
                "No capability targets yet. Targets help you track transfer-ready "
                "capabilities at your own pace.",
            ),
        )
    items = []
    for target in targets:
        description = escape(target.description or "")
        items.append(
            "<li class='panel-item'>"
            f"<strong>{escape(target.title)}</strong>"
            f"<span>{escape(target.status)} · confidence threshold "
            f"{float(target.confidence_threshold):.0%}</span>"
            + (f"<small>{description}</small>" if description else "")
            + "</li>"
        )
    return _panel(
        panel_id="capability",
        heading="Capability targets",
        intro="",
        body=f'<ul class="panel-list">{"".join(items)}</ul>',
    )


def _maintenance_panel(plans: Sequence[MaintenancePlan]) -> str:
    steps: list[dict[str, Any]] = []
    for plan in plans:
        steps.extend(plan.plan_steps)
    if not steps:
        return _panel(
            panel_id="maintenance",
            heading="Maintenance plan",
            intro="",
            body=empty_state(
                "No maintenance-plan steps yet",
                "No maintenance-plan steps yet. Steps are generated from a gap analysis "
                "when there is something specific to maintain.",
            ),
        )
    items = []
    for step in steps:
        number = escape(str(step.get("step_number", "")))
        action_type = escape(str(step.get("action_type", "review")))
        rationale = escape(str(step.get("rationale", "")))
        status = escape(str(step.get("status", "planned")))
        items.append(
            "<li class='panel-item'>"
            f"<strong>Step {number}: {action_type}</strong>"
            f"<span>{rationale}</span>"
            f"<small>status {status}</small>"
            "</li>"
        )
    return _panel(
        panel_id="maintenance",
        heading="Maintenance plan",
        intro="",
        body=f'<ul class="panel-list">{"".join(items)}</ul>',
    )


def _recent_evidence(session: Session, *, learner_id: str, limit: int = 5) -> list[EvidenceRecord]:
    return list(
        session.scalars(
            select(EvidenceRecord)
            .where(EvidenceRecord.learner_id == learner_id)
            .order_by(EvidenceRecord.observed_at.desc(), EvidenceRecord.id)
            .limit(limit)
        )
    )


def _evidence_outcome(record: EvidenceRecord) -> str:
    if record.normalized_score is not None:
        return f"score {float(record.normalized_score):.0%}"
    if record.correctness is True:
        return "marked correct"
    if record.correctness is False:
        return "needs another pass"
    return "evidence recorded"


def _support_note(record: EvidenceRecord) -> str:
    markers: list[str] = []
    if record.hint_used:
        markers.append("hint")
    if record.reference_accessed:
        markers.append("reference")
    if record.support_level not in ("none", ""):
        markers.append(f"support {record.support_level}")
    return f"used {', '.join(markers)}; " if markers else ""


def _node_title(session: Session, node_id: str) -> str:
    node = session.get(KnowledgeNode, node_id)
    return node.title if node is not None else node_id


def _due_suffix(due_at: datetime | None) -> str:
    return f"; due {_format_day(due_at)}" if due_at is not None else ""


def _format_day(value: datetime | None) -> str:
    return value.date().isoformat() if value is not None else "unknown"


def _prompt_body(prompt: Prompt) -> str:
    if not prompt.versions:
        return "Prompt wording unavailable."
    return prompt.versions[-1].body


def _prompt_provenance(prompt: Prompt) -> str:
    return (
        f"Provenance: {prompt.authoring_method}; "
        f"author {prompt.authoring_actor}; reviewer {prompt.reviewing_actor}."
    )


def _source_citation_items(prompt: Prompt) -> list[str]:
    items: list[str] = []
    for source in prompt.source_references:
        if source.source_visibility == "local-only":
            citation = (
                f"{escape(source.id)}: local-only source hidden; "
                f"{escape(source.hash_algorithm)}={escape(source.content_hash)}"
            )
        else:
            citation = f"{escape(source.id)}: {escape(source.stable_locator)}"
        items.append(f"<li>{citation}</li>")
    return items


def _latest_attempt_summary(session: Session, *, learner_id: str, prompt_id: str | None) -> str:
    if prompt_id is None:
        return "Feedback appears after an attempt is recorded through the attempts API."
    attempt = session.scalars(
        select(Attempt)
        .where(Attempt.learner_id == learner_id, Attempt.prompt_id == prompt_id)
        .order_by(Attempt.created_at.desc(), Attempt.id.desc())
        .limit(1)
    ).first()
    if attempt is None:
        return "Feedback appears after an attempt is recorded through the attempts API."

    correctness = next(
        (
            record.correctness
            for record in attempt.evidence_records
            if record.correctness is not None
        ),
        None,
    )
    correctness_label = (
        "pending scoring evidence"
        if correctness is None
        else "correct" if correctness else "incorrect"
    )
    return (
        f"Latest evidence: confidence {_confidence_label(attempt.confidence_rating)}; "
        f"correctness {correctness_label}."
    )


def _confidence_label(value: int | None) -> str:
    return "not recorded" if value is None else f"{value}/5"


async def _read_form(request: Request) -> dict[str, str]:
    raw_form = parse_qs((await request.body()).decode(), keep_blank_values=True)
    return {key: values[-1] for key, values in raw_form.items()}


def _author_goals_surface(
    *,
    session: Session,
    learner_id: str,
    ownership_scope: str,
    message: str | None,
    error: str | None,
) -> str:
    goals = list_learning_goals_for_learner(
        session,
        learner_id=learner_id,
        ownership_scope=ownership_scope,
    )
    nodes = list_knowledge_nodes(session, scope=ownership_scope)
    goal_items = [
        (
            "<li>"
            f"<strong>{escape(goal.title)}</strong>"
            f"<span>{escape(goal.status)}; {escape(goal.knowledge_type)}; "
            f"{len(goal.target_nodes)} target nodes</span>"
            "</li>"
        )
        for goal in goals
    ] or ["<li class='empty'>No goals yet.</li>"]

    return render_page(
        "Author Goals",
        f"""
        <main class="surface author-surface">
          {_notice(message, error)}
          <header>
            <p class="eyebrow">Author</p>
            <h1>Goals</h1>
          </header>
          <form method="post" action="/app/author/goals">
            <input type="hidden" name="learner_id" value="{escape(learner_id)}">
            {_select("ownership_scope", ("personal", "institutional"), ownership_scope)}
            <label for="goal-title">Goal title</label>
            <input id="goal-title" name="title" required>
            {_select("knowledge_type", KNOWLEDGE_TYPES, "conceptual")}
            {_select("status", GOAL_STATUSES, "active")}
            <label for="target-node-ids">Target node ids</label>
            <input id="target-node-ids" name="target_node_ids"
              aria-describedby="available-nodes">
            <small id="available-nodes">{escape(_node_hint(nodes))}</small>
            <button type="submit">Save goal</button>
          </form>
          <section aria-labelledby="goal-list-heading">
            <h2 id="goal-list-heading">Current goals</h2>
            <ul class="author-list">{"".join(goal_items)}</ul>
          </section>
        </main>
        """,
        active_path="/app/author",
    )


def _author_knowledge_surface(
    *,
    session: Session,
    ownership_scope: str,
    message: str | None,
    error: str | None,
) -> str:
    nodes = list_knowledge_nodes(session, scope=ownership_scope)
    edges = list_knowledge_edges(session, scope=ownership_scope)
    node_items = [
        (
            "<li>"
            f"<strong>{escape(node.title)}</strong>"
            f"<span>{escape(node.status)}; {escape(node.knowledge_type)}; "
            f"{escape(node.ownership_scope)}; id {escape(node.id)}</span>"
            "</li>"
        )
        for node in nodes
    ] or ["<li class='empty'>No knowledge nodes yet.</li>"]
    edge_items = [
        (
            "<li>"
            f"<strong>{escape(edge.edge_type)}</strong>"
            f"<span>{escape(edge.source_node_id)} to {escape(edge.target_node_id)}; "
            f"{escape(edge.status)}; confidence {_confidence_value(edge.confidence)}</span>"
            "</li>"
        )
        for edge in edges
    ] or ["<li class='empty'>No knowledge edges yet.</li>"]

    return render_page(
        "Author Knowledge",
        f"""
        <main class="surface author-surface">
          {_notice(message, error)}
          <header>
            <p class="eyebrow">Author</p>
            <h1>Knowledge graph</h1>
          </header>
          <section aria-labelledby="node-form-heading">
            <h2 id="node-form-heading">Node</h2>
            <form method="post" action="/app/author/knowledge/nodes">
              {_select("ownership_scope", ("personal", "institutional"), ownership_scope, id_prefix="node")}
              <label for="node-title">Title</label>
              <input id="node-title" name="title" required>
              <label for="node-description">Description</label>
              <textarea id="node-description" name="description" rows="3"></textarea>
              {_select("knowledge_type", KNOWLEDGE_TYPES, "conceptual", id_prefix="node")}
              {_select("status", NODE_STATUSES, "draft", id_prefix="node")}
              <label for="source-reference-id">Source reference id</label>
              <input id="source-reference-id" name="source_reference_id">
              <button type="submit">Save node</button>
            </form>
          </section>
          <section aria-labelledby="edge-form-heading">
            <h2 id="edge-form-heading">Edge</h2>
            <form method="post" action="/app/author/knowledge/edges">
              {_select("ownership_scope", ("personal", "institutional"), ownership_scope, id_prefix="edge")}
              <label for="source-node-id">Source node id</label>
              <input id="source-node-id" name="source_node_id" required>
              <label for="target-node-id">Target node id</label>
              <input id="target-node-id" name="target_node_id" required>
              {_select("target_scope", ("personal", "institutional"), ownership_scope, id_prefix="edge")}
              {_select("edge_type", EDGE_TYPES, "prerequisite", id_prefix="edge")}
              {_select("status", EDGE_STATUSES, "draft", id_prefix="edge")}
              <label for="confidence">Confidence</label>
              <input id="confidence" name="confidence" inputmode="decimal">
              <label class="check">
                <input type="checkbox" name="is_graph_reference" value="true">
                Allow explicit cross-scope graph reference
              </label>
              <button type="submit">Save edge</button>
            </form>
          </section>
          <section aria-labelledby="node-list-heading">
            <h2 id="node-list-heading">Nodes</h2>
            <ul class="author-list">{"".join(node_items)}</ul>
          </section>
          <section aria-labelledby="edge-list-heading">
            <h2 id="edge-list-heading">Edges</h2>
            <ul class="author-list">{"".join(edge_items)}</ul>
          </section>
        </main>
        """,
        active_path="/app/author",
    )


def _author_prompts_surface(
    *,
    session: Session,
    ownership_scope: str,
    message: str | None,
    error: str | None,
) -> str:
    nodes = list_knowledge_nodes(session, scope=ownership_scope, status="published")
    sources = list_source_references(session)
    prompts = list_prompts(session)
    prompt_items: list[str] = []
    for prompt in prompts:
        drift_status = prompt_drift_status(prompt)
        acknowledge_form = ""
        if drift_status != "current" and prompt.versions:
            latest_version_id = prompt.versions[-1].id
            acknowledge_form = (
                f"<form method='post' action='/app/author/prompts/{escape(prompt.id)}"
                f"/acknowledge-drift'>"
                f"<input type='hidden' name='ownership_scope' value='{escape(ownership_scope)}'>"
                f"<input type='hidden' name='prompt_version_id' value='{escape(latest_version_id)}'>"
                f"<input type='hidden' name='source_state_digest' "
                f"value='{escape(prompt_source_state_digest(prompt))}'>"
                "<button type='submit'>Acknowledge drift</button></form>"
            )
        prompt_items.append(
            "<li>"
            f"<strong>{escape(_prompt_body(prompt))}</strong>"
            f"<span>{escape(prompt.status)}; {escape(prompt.demand_level)}; "
            f"{escape(prompt.intended_cognitive_action)}; "
            f"provenance {escape(_prompt_provenance(prompt))}; "
            f"drift {escape(drift_status)}</span>"
            f"{acknowledge_form}"
            "</li>"
        )
    if not prompt_items:
        prompt_items = ["<li class='empty'>No prompts yet.</li>"]

    return render_page(
        "Author Prompts",
        f"""
        <main class="surface author-surface">
          {_notice(message, error)}
          <header>
            <p class="eyebrow">Author</p>
            <h1>Prompts</h1>
          </header>
          <form method="post" action="/app/author/prompts">
            {_select("ownership_scope", ("personal", "institutional"), ownership_scope)}
            <label for="learning-goal-id">Learning goal id</label>
            <input id="learning-goal-id" name="learning_goal_id" required>
            <label for="target-node-id">Published target node id</label>
            <input id="target-node-id" name="target_node_id" required
              aria-describedby="published-node-hint">
            <small id="published-node-hint">{escape(_node_hint(nodes))}</small>
            {_select("knowledge_type", KNOWLEDGE_TYPES, "conceptual")}
            {_select("intended_cognitive_action", COGNITIVE_ACTIONS, "explain")}
            {_select("demand_level", DEMAND_LEVELS, "medium")}
            {_select("expected_answer_form", ANSWER_FORMS, "short-text")}
            <label for="source-reference-ids">Source reference ids</label>
            <input id="source-reference-ids" name="source_reference_ids" required
              aria-describedby="source-reference-hint">
            <small id="source-reference-hint">{escape(_source_hint(sources))}</small>
            <label for="prompt-body">Prompt body</label>
            <textarea id="prompt-body" name="body" rows="5" required></textarea>
            <button type="submit">Save prompt</button>
          </form>
          <section aria-labelledby="prompt-list-heading">
            <h2 id="prompt-list-heading">Current prompts</h2>
            <ul class="author-list">{"".join(prompt_items)}</ul>
          </section>
        </main>
        """,
        active_path="/app/author",
    )


def _author_rubrics_page(session: Session, *, notice: str | None = None) -> str:
    rubrics = list_rubrics(session)
    items = [
        (
            "<li>"
            f"<strong>{escape(rubric.title)}</strong>"
            f"<span>{escape(rubric.ownership_scope)} scope; {escape(rubric.status)}; "
            f"{len(rubric.criteria)} criteria</span>"
            f"<small>Linked prompt: {escape(rubric.prompt_id or 'none')} | "
            f"source node: {escape(rubric.knowledge_node_id or 'none')}</small>"
            "</li>"
        )
        for rubric in rubrics
    ]
    return render_page(
        "Author rubrics",
        f"""
        <main class="surface author-surface">
          {_author_header("Rubrics")}
          {_notice(notice)}
          <form method="post" action="/app/author/rubrics">
            <label for="title">Rubric title</label>
            <input id="title" name="title" required>
            <label for="description">Description</label>
            <textarea id="description" name="description" rows="2"></textarea>
            {_scope_status_actor_fields()}
            <label for="prompt_id">Linked prompt</label>
            <input id="prompt_id" name="prompt_id">
            <label for="knowledge_node_id">Linked source node</label>
            <input id="knowledge_node_id" name="knowledge_node_id">
            <fieldset>
              <legend>Criterion</legend>
              <label for="criterion_order">Order</label>
              <input id="criterion_order" name="criterion_order" type="number" min="1" value="1" required>
              <label for="criterion_description">Description</label>
              <textarea id="criterion_description" name="criterion_description" rows="3" required></textarea>
              <label for="max_points">Max points</label>
              <input id="max_points" name="max_points" type="number" min="0.1" step="0.1" value="4" required>
              <label for="validity_scope">Validity scope</label>
              <input id="validity_scope" name="validity_scope">
              <label for="performance_levels">Performance levels JSON</label>
              <textarea id="performance_levels" name="performance_levels" rows="3">{{"meets": "Complete and sourced"}}</textarea>
            </fieldset>
            <button type="submit">Create rubric</button>
          </form>
          <section aria-labelledby="rubrics-list-heading">
            <h2 id="rubrics-list-heading">Rubric library</h2>
            {"<ul class='author-list'>" + "".join(items) + "</ul>" if items else empty_state("No rubrics", "Create the first rubric to make prompt and case scoring selectable.")}
          </section>
        </main>
        """,
        active_path="/app/author",
    )


def _author_templates_page(
    session: Session, *, notice: str | None = None, preview: str = ""
) -> str:
    templates = list_feedback_templates(session)
    items = [
        (
            "<li>"
            f"<strong>{escape(template.name)}</strong>"
            f"<span>{escape(template.ownership_scope)} scope; {escape(template.status)}; "
            f"{escape(template.feedback_level)} feedback</span>"
            f"<small>ID {escape(template.id)} | placeholders "
            f"{escape(', '.join(template.placeholder_schema.get('required', [])) or 'none')}</small>"
            "</li>"
        )
        for template in templates
    ]
    options = "".join(
        f'<option value="{escape(template.id)}">{escape(template.name)}</option>'
        for template in templates
    )
    return render_page(
        "Author feedback templates",
        f"""
        <main class="surface author-surface">
          {_author_header("Feedback templates")}
          {_notice(notice)}
          <form method="post" action="/app/author/feedback-templates">
            <label for="name">Template name</label>
            <input id="name" name="name" required>
            <label for="template_body">Template body</label>
            <textarea id="template_body" name="template_body" rows="4" required>Focus next on {{next_action}} because {{gap}}.</textarea>
            <label for="required_placeholders">Required placeholders</label>
            <input id="required_placeholders" name="required_placeholders" value="gap,next_action">
            <label for="feedback_level">Feedback level</label>
            <select id="feedback_level" name="feedback_level">
              <option value="coaching">coaching</option>
              <option value="remediation">remediation</option>
              <option value="review">review</option>
            </select>
            <label for="action_type">Action type</label>
            <select id="action_type" name="action_type">
              <option value="retry">retry</option>
              <option value="revision">revision</option>
              <option value="prerequisite-remediation">prerequisite-remediation</option>
            </select>
            {_scope_status_actor_fields()}
            <button type="submit">Create template</button>
          </form>
          <form method="post" action="/app/author/feedback-templates/preview">
            <label for="template_id">Template preview</label>
            <select id="template_id" name="template_id" required>{options}</select>
            <label for="values_json">Placeholder values JSON</label>
            <textarea id="values_json" name="values_json" rows="3">{{"gap": "cite the source", "next_action": "revise the evidence paragraph"}}</textarea>
            <button type="submit">Render preview</button>
          </form>
          {_preview(preview)}
          <section aria-labelledby="templates-list-heading">
            <h2 id="templates-list-heading">Template library</h2>
            {"<ul class='author-list'>" + "".join(items) + "</ul>" if items else empty_state("No feedback templates", "Create a template before testing placeholder rendering.")}
          </section>
        </main>
        """,
        active_path="/app/author",
    )


def _author_cases_page(session: Session, *, notice: str | None = None) -> str:
    cases = list_cases(session)
    rubrics = list_rubrics(session)
    rubric_options = '<option value="">None</option>' + "".join(
        f'<option value="{escape(rubric.id)}">{escape(rubric.title)}</option>' for rubric in rubrics
    )
    items = [
        (
            "<li>"
            f"<strong>{escape(case.title)}</strong>"
            f"<span>{escape(case.ownership_scope)} scope; {escape(case.status)}; "
            f"{len(case.steps)} steps; {len(case.evidence_packets)} evidence packets</span>"
            f"<small>Rubric: {escape(case.rubric_id or 'none')} | "
            f"source node: {escape(case.knowledge_node_id or 'none')}</small>"
            "</li>"
        )
        for case in cases
    ]
    return render_page(
        "Author cases",
        f"""
        <main class="surface author-surface">
          {_author_header("Cases")}
          {_notice(notice)}
          <form method="post" action="/app/author/cases">
            <label for="case-title">Case title</label>
            <input id="case-title" name="title" required>
            <label for="case-description">Description</label>
            <textarea id="case-description" name="description" rows="2"></textarea>
            {_scope_status_actor_fields(include_actor=False)}
            <label for="rubric_id">Linked rubric</label>
            <select id="rubric_id" name="rubric_id">{rubric_options}</select>
            <label for="case-node">Linked source node</label>
            <input id="case-node" name="knowledge_node_id">
            <fieldset>
              <legend>Step</legend>
              <label for="step_order">Order</label>
              <input id="step_order" name="step_order" type="number" min="1" value="1" required>
              <label for="step_title">Step title</label>
              <input id="step_title" name="step_title" required>
              <label for="step_prompt">Step prompt</label>
              <textarea id="step_prompt" name="step_prompt" rows="3" required></textarea>
              <label for="expected_work_product">Expected work product</label>
              <input id="expected_work_product" name="expected_work_product" placeholder="memo, rationale, or analysis">
            </fieldset>
            <fieldset>
              <legend>Evidence packet</legend>
              <label for="evidence_title">Evidence title</label>
              <input id="evidence_title" name="evidence_title" required>
              <label for="evidence_summary">Evidence summary</label>
              <textarea id="evidence_summary" name="evidence_summary" rows="2"></textarea>
              <label for="packet_metadata">Packet metadata JSON</label>
              <textarea id="packet_metadata" name="packet_metadata" rows="2">{{"source": "author"}}</textarea>
            </fieldset>
            <fieldset>
              <legend>Decision point</legend>
              <label for="decision_title">Decision title</label>
              <input id="decision_title" name="decision_title" required>
              <label for="decision_prompt">Decision prompt</label>
              <textarea id="decision_prompt" name="decision_prompt" rows="2" required></textarea>
              <label for="decision_type">Decision type</label>
              <select id="decision_type" name="decision_type">
                <option value="single-choice">single-choice</option>
                <option value="free-response">free-response</option>
                <option value="evidence-selection">evidence-selection</option>
              </select>
              <label for="decision_options">Decision options JSON</label>
              <textarea id="decision_options" name="decision_options" rows="2">[{{"label": "Approve", "value": "approve"}}]</textarea>
            </fieldset>
            <button type="submit">Create case</button>
          </form>
          <section aria-labelledby="cases-list-heading">
            <h2 id="cases-list-heading">Case library</h2>
            {"<ul class='author-list'>" + "".join(items) + "</ul>" if items else empty_state("No cases", "Create the first case shell with a step, evidence packet, and decision point.")}
          </section>
        </main>
        """,
        active_path="/app/author",
    )


def _author_header(title: str) -> str:
    return f"""
      <header>
        <p class="eyebrow">Authoring workspace</p>
        <h1>{escape(title)}</h1>
      </header>
      <nav class="subnav" aria-label="Authoring tools">
        <a href="/app/author/goals">Goals</a>
        <a href="/app/author/knowledge">Knowledge graph</a>
        <a href="/app/author/prompts">Prompts</a>
        <a href="/app/author/rubrics">Rubrics</a>
        <a href="/app/author/feedback-templates">Feedback templates</a>
        <a href="/app/author/cases">Cases</a>
      </nav>
    """


def _scope_status_actor_fields(*, include_actor: bool = True) -> str:
    actor = (
        """
        <label for="authoring_actor">Authoring actor</label>
        <input id="authoring_actor" name="authoring_actor" value="author-1" required>
        """
        if include_actor
        else ""
    )
    return f"""
      <label for="ownership_scope">Ownership scope</label>
      <select id="ownership_scope" name="ownership_scope">
        <option value="personal">personal</option>
        <option value="institutional">institutional</option>
      </select>
      <label for="status">Status</label>
      <select id="status" name="status">
        <option value="draft">draft</option>
        <option value="published">published</option>
      </select>
      {actor}
    """


def _preview(preview: str) -> str:
    if not preview:
        return ""
    return (
        '<section class="preview" aria-label="Template preview">'
        f"<h2>Preview</h2><p>{escape(preview)}</p>"
        "</section>"
    )


def _notice(message: str | None, error: str | None = None) -> str:
    if error is not None:
        return f"<p role='alert' class='validation-error'>{escape(error)}</p>"
    if message is not None:
        return f"<p class='success'>{escape(message)}</p>"
    return ""


def _select(
    name: str,
    choices: tuple[str, ...],
    selected: str,
    *,
    id_prefix: str | None = None,
) -> str:
    label = name.replace("_", " ")
    field_id = f"{id_prefix}-{name}" if id_prefix is not None else name
    options = [
        f'<option value="{escape(choice)}"'
        f"{' selected' if choice == selected else ''}>{escape(choice)}</option>"
        for choice in choices
    ]
    return (
        f'<label for="{escape(field_id)}">{escape(label)}</label>'
        f'<select id="{escape(field_id)}" name="{escape(name)}">{"".join(options)}</select>'
    )


def _split_ids(value: str) -> list[str]:
    return [part.strip() for part in value.replace("\n", ",").split(",") if part.strip()]


def _confidence_value(value: float | None) -> str:
    return "not recorded" if value is None else f"{value:.2f}"


def _node_hint(nodes: Sequence[KnowledgeNode]) -> str:
    if not nodes:
        return "No nodes are available in this scope."
    return ", ".join(f"{node.title} ({node.id})" for node in nodes)


def _source_hint(sources: Sequence[SourceReference]) -> str:
    if not sources:
        return "No source references are available."
    return ", ".join(
        f"{_author_source_label(source)} ({source.id}, drift {source.drift_status})"
        for source in sources
    )


def _author_source_label(source: SourceReference) -> str:
    if source.source_visibility == "local-only":
        return f"local-only source hidden; {source.hash_algorithm}={source.content_hash}"
    return source.stable_locator


def _form_dict(body: bytes) -> dict[str, str]:
    raw_form = parse_qs(body.decode(), keep_blank_values=True)
    return {key: values[-1] for key, values in raw_form.items()}


def _required_text(form: dict[str, str], key: str) -> str:
    value = _optional_text(form.get(key))
    if value is None:
        raise ValueError(f"{key} is required")
    return value


def _optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _required_int(form: dict[str, str], key: str) -> int:
    try:
        return int(_required_text(form, key))
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer") from exc


def _required_float(form: dict[str, str], key: str) -> float:
    try:
        value = float(_required_text(form, key))
    except ValueError as exc:
        raise ValueError(f"{key} must be a number") from exc
    if not isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    return value


def _json_object(value: str | None) -> dict[str, object]:
    text = _optional_text(value)
    if text is None:
        return {}
    parsed = loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("JSON value must be an object")
    return parsed


def _json_list(value: str | None) -> list[dict[str, object]]:
    text = _optional_text(value)
    if text is None:
        return []
    parsed = loads(text)
    if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
        raise ValueError("JSON value must be a list of objects")
    return parsed


def _csv_values(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]
