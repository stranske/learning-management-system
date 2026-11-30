"""Automatic expiry for ephemeral and formative LLM session trace summaries."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from lms.audit.repository import record_audit_event
from lms.llm.config import LLMConfig
from lms.llm.models import TRACE_CLASSES, LLMSession
from lms.llm.trace_controls import _audit_summary

SWEEP_ACTOR_ID = "system:trace-retention"
SWEEP_SOURCE = "llm-trace-retention"


@dataclass(frozen=True)
class TraceClassSweepCounts:
    swept: int = 0
    kept: int = 0


TraceSweepResult = dict[str, TraceClassSweepCounts]

_RETENTION_DAYS: dict[str, str] = {
    "ephemeral": "ephemeral_retention_days",
    "formative": "formative_retention_days",
}


def _as_utc(value: datetime) -> datetime:
    """Normalize naive or aware timestamps for retention comparisons."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def sweep_expired_traces(
    session: Session,
    *,
    now: datetime,
    config: LLMConfig,
) -> TraceSweepResult:
    """Clear verbatim summaries for ephemeral/formative sessions past their window.

    Sessions marked ``kept`` by the learner and ``evidence-grade`` traces are
    never modified. Returns per-class ``swept`` and ``kept`` counts; past-window
    ``kept`` exemptions increment ``kept`` only.
    """
    counts = {trace_class: TraceClassSweepCounts() for trace_class in TRACE_CLASSES}
    rows = session.scalars(select(LLMSession)).all()
    for llm_session in rows:
        trace_class = llm_session.trace_class
        if trace_class not in counts:
            continue
        retention_attr = _RETENTION_DAYS.get(trace_class)
        if retention_attr is None:
            continue
        retention_days = getattr(config, retention_attr)
        expires_at = _as_utc(llm_session.created_at) + timedelta(days=retention_days)
        if _as_utc(now) < expires_at:
            continue
        if llm_session.trace_control_state == "kept":
            counts[trace_class] = TraceClassSweepCounts(
                swept=counts[trace_class].swept,
                kept=counts[trace_class].kept + 1,
            )
            continue

        before = _audit_summary(llm_session)
        llm_session.response_summary = None
        llm_session.transcript_deleted_at = now
        record_audit_event(
            session,
            actor_id=SWEEP_ACTOR_ID,
            action="llm_trace_expired",
            entity_type="LLMSession",
            entity_id=llm_session.id,
            source_subsystem=SWEEP_SOURCE,
            before_summary=before,
            after_summary=_audit_summary(llm_session),
            occurred_at=now,
        )
        counts[trace_class] = TraceClassSweepCounts(
            swept=counts[trace_class].swept + 1,
            kept=counts[trace_class].kept,
        )

    return counts
