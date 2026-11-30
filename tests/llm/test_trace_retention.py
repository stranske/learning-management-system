"""Tests for automatic ephemeral/formative LLM trace retention sweeps."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from lms.audit.models import AuditLog
from lms.evidence.models import Attempt, EvidenceRecord
from lms.evidence.repository import create_attempt
from lms.llm.config import DEFAULT_MODE_MODELS, LLMConfig
from lms.llm.models import LLMFeedbackEvent, LLMSession
from lms.llm.trace_retention import SWEEP_ACTOR_ID, SWEEP_SOURCE, sweep_expired_traces


def _config() -> LLMConfig:
    return LLMConfig(
        mode_models=dict(DEFAULT_MODE_MODELS),
        ephemeral_retention_days=7,
        formative_retention_days=90,
    )


def _session_row(
    *,
    trace_class: str,
    created_at: datetime,
    trace_control_state: str = "default",
    response_summary: str = "stored verbatim coaching transcript",
    cost_micro_usd: int = 42,
) -> LLMSession:
    return LLMSession(
        mode="study-coach",
        trace_class=trace_class,
        provider="fake",
        model="fake-learning-policy",
        learner_id="learner-1",
        coaching_intensity="full",
        input_tokens=10,
        output_tokens=20,
        cost_micro_usd=cost_micro_usd,
        response_summary=response_summary,
        trace_control_state=trace_control_state,
        created_at=created_at,
    )


def _accounting_snapshot(session: Session) -> dict[str, Any]:
    sessions = list(session.scalars(select(LLMSession)).all())
    session_costs = {row.id: row.cost_micro_usd for row in sessions}
    daily_totals: dict[str, int] = defaultdict(int)
    for row in sessions:
        daily_totals[row.created_at.date().isoformat()] += row.cost_micro_usd
    feedback_rows = list(session.scalars(select(LLMFeedbackEvent)).all())
    feedback = {
        row.id: {
            "event_body": row.event_body,
            "event_summary": row.event_summary,
            "cost_metadata": dict(row.cost_metadata),
            "trace_class": row.trace_class,
        }
        for row in feedback_rows
    }
    attempt_rows = list(session.scalars(select(Attempt)).all())
    attempts = {
        row.id: {
            "llm_session_id": row.llm_session_id,
            "response_text": row.response_text,
            "feedback": dict(row.feedback),
            "confidence_rating": row.confidence_rating,
        }
        for row in attempt_rows
    }
    evidence_rows = list(session.scalars(select(EvidenceRecord)).all())
    evidence = {
        row.id: {
            "attempt_id": row.attempt_id,
            "knowledge_node_id": row.knowledge_node_id,
            "normalized_score": row.normalized_score,
        }
        for row in evidence_rows
    }
    return {
        "session_costs": session_costs,
        "daily_totals": dict(daily_totals),
        "feedback": feedback,
        "attempts": attempts,
        "evidence": evidence,
    }


def test_sweep_expired_traces_clears_out_of_window_sessions(db_session: Session) -> None:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    config = _config()

    expired_ephemeral = _session_row(
        trace_class="ephemeral",
        created_at=now - timedelta(days=8),
    )
    expired_formative = _session_row(
        trace_class="formative",
        created_at=now - timedelta(days=91),
    )
    in_window_formative = _session_row(
        trace_class="formative",
        created_at=now - timedelta(days=30),
        response_summary="still within the formative window",
    )
    kept_formative = _session_row(
        trace_class="formative",
        created_at=now - timedelta(days=120),
        trace_control_state="kept",
        response_summary="learner kept this summary",
    )
    kept_ephemeral = _session_row(
        trace_class="ephemeral",
        created_at=now - timedelta(days=30),
        trace_control_state="kept",
        response_summary="learner kept ephemeral summary",
    )
    evidence_session = _session_row(
        trace_class="evidence-grade",
        created_at=now - timedelta(days=365),
        response_summary="evidence-grade summary",
        cost_micro_usd=90,
    )
    for row in (
        expired_ephemeral,
        expired_formative,
        in_window_formative,
        kept_formative,
        kept_ephemeral,
        evidence_session,
    ):
        db_session.add(row)
    db_session.flush()

    for llm_session in (expired_ephemeral, expired_formative):
        db_session.add(
            LLMFeedbackEvent(
                llm_session_id=llm_session.id,
                learner_id="learner-1",
                event_type="source-citation-check",
                trace_class=llm_session.trace_class,
                cost_metadata={"cost_micro_usd": llm_session.cost_micro_usd},
                event_summary="retrieval nudge",
                event_body="cite the source",
            )
        )
    create_attempt(
        db_session,
        learner_id="learner-1",
        prompt_id="prompt-1",
        llm_session_id=evidence_session.id,
        response_text="attempt answer",
        confidence_rating=4,
        feedback={"next_action": "review"},
        evidence={
            "knowledge_node_id": "node-1",
            "correctness": True,
            "normalized_score": 1.0,
        },
    )
    db_session.commit()
    before = _accounting_snapshot(db_session)

    counts = sweep_expired_traces(db_session, now=now, config=config)
    db_session.commit()
    db_session.expire_all()

    assert counts["ephemeral"].swept == 1
    assert counts["ephemeral"].kept == 1
    assert counts["formative"].swept == 1
    assert counts["formative"].kept == 1
    assert counts["evidence-grade"].swept == 0

    swept_ephemeral = db_session.get(LLMSession, expired_ephemeral.id)
    swept_formative = db_session.get(LLMSession, expired_formative.id)
    assert swept_ephemeral is not None
    assert swept_formative is not None
    assert swept_ephemeral.response_summary is None
    assert swept_formative.response_summary is None
    assert swept_ephemeral.transcript_deleted_at is not None
    assert swept_formative.transcript_deleted_at is not None

    stored_in_window = db_session.get(LLMSession, in_window_formative.id)
    stored_kept = db_session.get(LLMSession, kept_formative.id)
    stored_kept_ephemeral = db_session.get(LLMSession, kept_ephemeral.id)
    stored_evidence = db_session.get(LLMSession, evidence_session.id)
    assert (
        stored_in_window is not None
        and stored_kept is not None
        and stored_kept_ephemeral is not None
        and stored_evidence is not None
    )
    assert stored_in_window.response_summary == "still within the formative window"
    assert stored_kept.response_summary == "learner kept this summary"
    assert stored_kept_ephemeral.response_summary == "learner kept ephemeral summary"
    assert stored_evidence.response_summary == "evidence-grade summary"
    assert stored_in_window.transcript_deleted_at is None
    assert stored_kept.transcript_deleted_at is None
    assert stored_kept_ephemeral.transcript_deleted_at is None
    assert stored_evidence.transcript_deleted_at is None

    after = _accounting_snapshot(db_session)
    assert after["session_costs"] == before["session_costs"]
    assert after["daily_totals"] == before["daily_totals"]
    assert after["feedback"] == before["feedback"]
    assert after["attempts"] == before["attempts"]
    assert after["evidence"] == before["evidence"]

    audits = (
        db_session.query(AuditLog)
        .filter(AuditLog.action == "llm_trace_expired")
        .order_by(AuditLog.entity_id)
        .all()
    )
    assert len(audits) == 2
    assert {audit.entity_id for audit in audits} == {
        expired_ephemeral.id,
        expired_formative.id,
    }
    expired_at = now.isoformat()
    for audit in audits:
        assert audit.actor_id == SWEEP_ACTOR_ID
        assert audit.source_subsystem == SWEEP_SOURCE
        assert audit.entity_type == "LLMSession"
        assert audit.before_summary is not None
        assert audit.after_summary is not None
        assert audit.before_summary["response_summary_retained"] is True
        assert audit.after_summary["response_summary_retained"] is False
        assert audit.after_summary["transcript_deleted_at"] == expired_at
        assert audit.before_summary["trace_control_state"] == "default"
        assert audit.after_summary["trace_class"] == audit.before_summary["trace_class"]
