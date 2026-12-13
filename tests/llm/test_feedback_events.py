"""Tests for LLM per-turn feedback event persistence."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from lms.llm import api as llm_api
from lms.llm.budgets import DailyBudgetTracker
from lms.llm.client import LLMClient
from lms.llm.config import DEFAULT_MODE_MODELS, LLMConfig
from lms.llm.interaction_policy import InteractionContext, PolicyDecision
from lms.llm.models import LearningInteractionSkill, LLMFeedbackEvent, LLMSession
from lms.llm.providers import FakeProvider
from lms.llm.redaction import REDACTED


def _llm_session(db_session: Session, *, trace_class: str = "formative") -> LLMSession:
    session = LLMSession(
        mode="study-coach",
        trace_class=trace_class,
        provider="fake",
        model="fake-learning-policy",
        learner_id="learner-1",
        cost_micro_usd=12,
    )
    db_session.add(session)
    db_session.flush()
    return session


def test_llm_feedback_event_records_trace_class_and_citations(db_session: Session) -> None:
    """Feedback events preserve trace class, source references, and cost metadata."""
    llm_session = _llm_session(db_session, trace_class="evidence-grade")
    skill = LearningInteractionSkill(
        name="retrieval-nudge",
        mode="study-coach",
        policy_version="study-coach-policy-v1",
        description="Prompt learners to use cited retrieval before direct answers.",
        allowed_trace_classes=["evidence-grade", "formative"],
    )
    db_session.add(skill)
    db_session.flush()

    event = LLMFeedbackEvent(
        llm_session_id=llm_session.id,
        learner_id="learner-1",
        skill_id=skill.id,
        event_type="source-citation-check",
        trace_class="evidence-grade",
        source_reference_ids=["source-1", "source-2"],
        unverified=True,
        cost_metadata={"cost_micro_usd": 12, "input_tokens": 4, "output_tokens": 8},
        event_summary="retrieval required before direct answer",
        event_body="Use the linked source before answering.",
    )
    db_session.add(event)
    db_session.commit()

    fetched = db_session.get(LLMFeedbackEvent, event.id)

    assert fetched is not None
    assert fetched.trace_class == "evidence-grade"
    assert fetched.source_reference_ids == ["source-1", "source-2"]
    assert fetched.cost_metadata["cost_micro_usd"] == 12
    assert fetched.unverified is True
    assert fetched.skill_id == skill.id


def test_ephemeral_feedback_event_excludes_verbatim_body_by_default(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """The API records ephemeral feedback metadata without retaining the verbatim body."""
    client, _session_factory = api_client
    session_response = client.post(
        "/llm/sessions",
        json={
            "learner_id": "learner-1",
            "mode": "study-coach",
            "user_message": "I think this is true without a source.",
            "retrieval_active": False,
        },
    )
    assert session_response.status_code == 200
    llm_session_id = session_response.json()["session_id"]

    response = client.post(
        "/llm/feedback-events",
        json={
            "llm_session_id": llm_session_id,
            "learner_id": "learner-1",
            "event_type": "manual-review",
            "trace_class": "ephemeral",
            "event_summary": "learner asked for a transient hint",
            "event_body": "verbatim learner text should not be retained",
            "cost_metadata": {"cost_micro_usd": 12},
        },
    )

    assert response.status_code == 201
    body: dict[str, Any] = response.json()
    assert body["trace_class"] == "ephemeral"
    assert body["body_retained"] is False


def _create_study_coach_session(client: TestClient, *, learner_id: str = "learner-1") -> str:
    response = client.post(
        "/llm/sessions",
        json={
            "learner_id": learner_id,
            "mode": "study-coach",
            "user_message": "Explain spaced practice.",
            "retrieval_active": False,
        },
    )
    assert response.status_code == 200
    return str(response.json()["session_id"])


def test_feedback_event_learner_mismatch_returns_422(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """A feedback event whose learner differs from the linked session learner is rejected."""
    client, _session_factory = api_client
    llm_session_id = _create_study_coach_session(client, learner_id="learner-1")

    response = client.post(
        "/llm/feedback-events",
        json={
            "llm_session_id": llm_session_id,
            "learner_id": "learner-2",
            "event_type": "manual-review",
            "trace_class": "formative",
        },
    )

    assert response.status_code == 422


def test_feedback_event_trace_class_outside_skill_allowed_returns_422(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """A feedback event trace class outside the linked skill's allowed set is rejected."""
    client, _session_factory = api_client
    llm_session_id = _create_study_coach_session(client)
    skill_response = client.post(
        "/llm/interaction-skills",
        json={
            "name": "evidence-only-skill",
            "mode": "study-coach",
            "policy_version": "v1",
            "description": "Only evidence-grade traces permitted.",
            "allowed_trace_classes": ["evidence-grade"],
        },
    )
    assert skill_response.status_code == 201
    skill_id = skill_response.json()["id"]

    response = client.post(
        "/llm/feedback-events",
        json={
            "llm_session_id": llm_session_id,
            "learner_id": "learner-1",
            "skill_id": skill_id,
            "event_type": "manual-review",
            "trace_class": "formative",
        },
    )

    assert response.status_code == 422


def test_feedback_event_inactive_skill_returns_422(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """A feedback event linked to an inactive skill is rejected."""
    client, _session_factory = api_client
    llm_session_id = _create_study_coach_session(client)
    skill_response = client.post(
        "/llm/interaction-skills",
        json={
            "name": "inactive-skill",
            "mode": "study-coach",
            "policy_version": "v1",
            "description": "Inactive skill.",
            "allowed_trace_classes": ["evidence-grade", "formative", "ephemeral"],
            "active": False,
        },
    )
    assert skill_response.status_code == 201
    skill_id = skill_response.json()["id"]

    response = client.post(
        "/llm/feedback-events",
        json={
            "llm_session_id": llm_session_id,
            "learner_id": "learner-1",
            "skill_id": skill_id,
            "event_type": "manual-review",
            "trace_class": "formative",
        },
    )

    assert response.status_code == 422


def _local_llm_client(responder: Callable[[str, str], str]) -> LLMClient:
    config = LLMConfig(
        mode_models=dict.fromkeys(DEFAULT_MODE_MODELS, "fake-learning-policy"),
        global_daily_cap_micro_usd=100_000,
        default_provider="fake",
    )
    return LLMClient(
        config=config,
        providers={"fake": FakeProvider(responder=responder)},
        budget=DailyBudgetTracker(
            mode_caps_micro_usd={},
            global_cap_micro_usd=100_000,
        ),
    )


def test_weekly_review_persist_the_effective_trace_class_on_automatic_study_feedback(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Automatic study feedback persists the linked session's effective trace class and body rule."""
    client, session_factory = api_client
    evidence_grade_text = "Compare your recalled definition against the rubric criteria."
    mostly_pii_text = "a@example.com b@example.com c@example.com d@example.com"
    control_email = "learner@example.com"

    def _responder(_model: str, prompt: str) -> str:
        if "DEMOTE_TO_EPHEMERAL" in prompt:
            return mostly_pii_text
        return f"{evidence_grade_text} Send your notes to {control_email}."

    def _evidence_grade_policy(context: InteractionContext) -> PolicyDecision:
        return PolicyDecision(
            behavior="productive-learning-turn",
            learning_risk="low",
            next_action="Record rubric-aligned study feedback.",
            response_style="guided-response",
            direct_answer_allowed=True,
            trace_class="evidence-grade",
            source_constraints=context.source_constraints,
        )

    local_client = _local_llm_client(_responder)
    monkeypatch.setattr(llm_api, "_default_client", lambda: local_client)
    monkeypatch.setattr(llm_api, "decide_interaction_policy", _evidence_grade_policy)

    # 1. Demoted turn: policy requests evidence-grade, PII signal loss demotes session to ephemeral.
    demoted_response = client.post(
        "/llm/sessions",
        json={
            "learner_id": "learner-1",
            "mode": "study-coach",
            "user_message": "DEMOTE_TO_EPHEMERAL",
        },
    )
    assert demoted_response.status_code == 200
    demoted_body = demoted_response.json()
    assert demoted_body["trace_class"] == "ephemeral"
    assert demoted_body["external_export_allowed"] is False

    with session_factory() as db:
        demoted_session = db.get(LLMSession, demoted_body["session_id"])
        demoted_event = db.get(LLMFeedbackEvent, demoted_body["feedback_event_id"])

    assert demoted_session is not None
    assert demoted_event is not None
    assert demoted_event.llm_session_id == demoted_session.id
    assert demoted_session.trace_class == "ephemeral"
    assert demoted_event.trace_class == "ephemeral"
    assert demoted_event.trace_class == demoted_session.trace_class
    assert demoted_event.event_body is None

    demoted_list = client.get(
        "/llm/feedback-events",
        params={"llm_session_id": demoted_body["session_id"]},
    )
    assert demoted_list.status_code == 200
    assert len(demoted_list.json()) == 1
    assert demoted_list.json()[0]["trace_class"] == "ephemeral"
    assert demoted_list.json()[0]["body_retained"] is False

    # 2. Normal evidence-grade control: retains evidence-grade class and permitted body content.
    control_response = client.post(
        "/llm/sessions",
        json={
            "learner_id": "learner-1",
            "mode": "study-coach",
            "user_message": "Review my rubric answer.",
        },
    )
    assert control_response.status_code == 200
    control_body = control_response.json()
    assert control_body["trace_class"] == "evidence-grade"
    assert control_body["external_export_allowed"] is True

    with session_factory() as db:
        control_session = db.get(LLMSession, control_body["session_id"])
        control_event = db.get(LLMFeedbackEvent, control_body["feedback_event_id"])

    assert control_session is not None
    assert control_event is not None
    assert control_event.llm_session_id == control_session.id
    assert control_session.trace_class == "evidence-grade"
    assert control_event.trace_class == "evidence-grade"
    assert control_event.trace_class == control_session.trace_class
    assert control_event.event_body == f"{evidence_grade_text} Send your notes to {REDACTED}."

    control_list = client.get(
        "/llm/feedback-events",
        params={"llm_session_id": control_body["session_id"]},
    )
    assert control_list.status_code == 200
    assert len(control_list.json()) == 1
    assert control_list.json()[0]["trace_class"] == "evidence-grade"
    assert control_list.json()[0]["body_retained"] is True


def test_formative_demotion_and_control_keep_session_and_event_aligned(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default formative turns align session and automatic feedback event across demotion."""
    client, session_factory = api_client
    mostly_pii_text = "alice@x.com bob@y.com carol@z.com dave@q.com"
    clean_text = "Try recalling the core concept before checking your notes."

    def _responder(_model: str, prompt: str) -> str:
        if "DEMOTE_FORMATIVE" in prompt:
            return mostly_pii_text
        return clean_text

    local_client = _local_llm_client(_responder)
    monkeypatch.setattr(llm_api, "_default_client", lambda: local_client)

    demoted = client.post(
        "/llm/sessions",
        json={
            "learner_id": "learner-1",
            "mode": "study-coach",
            "user_message": "DEMOTE_FORMATIVE",
        },
    )
    assert demoted.status_code == 200
    demoted_body = demoted.json()

    normal = client.post(
        "/llm/sessions",
        json={
            "learner_id": "learner-1",
            "mode": "study-coach",
            "user_message": "Explain spaced practice.",
        },
    )
    assert normal.status_code == 200
    normal_body = normal.json()

    with session_factory() as db:
        demoted_session = db.get(LLMSession, demoted_body["session_id"])
        demoted_event = db.get(LLMFeedbackEvent, demoted_body["feedback_event_id"])
        normal_session = db.get(LLMSession, normal_body["session_id"])
        normal_event = db.get(LLMFeedbackEvent, normal_body["feedback_event_id"])

    assert demoted_session is not None and demoted_event is not None
    assert demoted_session.trace_class == "ephemeral"
    assert demoted_event.trace_class == "ephemeral"
    assert demoted_event.event_body is None

    assert normal_session is not None and normal_event is not None
    assert normal_session.trace_class == "formative"
    assert normal_event.trace_class == "formative"
    assert normal_event.event_body is None


def test_demoted_session_clears_formative_only_skill_on_automatic_feedback(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-completion demotion drops a skill link that does not allow ephemeral traces."""
    client, session_factory = api_client
    mostly_pii_text = "alice@x.com bob@y.com carol@z.com dave@q.com"

    def _responder(_model: str, _prompt: str) -> str:
        return mostly_pii_text

    skill_response = client.post(
        "/llm/interaction-skills",
        json={
            "name": "formative-only-coach",
            "mode": "study-coach",
            "policy_version": "study-coach-policy-v1",
            "description": "Formative traces only.",
            "allowed_trace_classes": ["formative"],
        },
    )
    assert skill_response.status_code == 201
    formative_only_skill_id = skill_response.json()["id"]

    compatible_skill_response = client.post(
        "/llm/interaction-skills",
        json={
            "name": "formative-ephemeral-coach",
            "mode": "study-coach",
            "policy_version": "study-coach-policy-v1",
            "description": "Formative and ephemeral traces.",
            "allowed_trace_classes": ["formative", "ephemeral"],
        },
    )
    assert compatible_skill_response.status_code == 201
    compatible_skill_id = compatible_skill_response.json()["id"]

    local_client = _local_llm_client(_responder)
    monkeypatch.setattr(llm_api, "_default_client", lambda: local_client)

    demoted = client.post(
        "/llm/sessions",
        json={
            "learner_id": "learner-1",
            "mode": "study-coach",
            "user_message": "DEMOTE_WITH_SKILL",
            "skill_id": formative_only_skill_id,
        },
    )
    assert demoted.status_code == 200
    demoted_body = demoted.json()
    assert demoted_body["trace_class"] == "ephemeral"

    with session_factory() as db:
        demoted_session = db.get(LLMSession, demoted_body["session_id"])
        demoted_event = db.get(LLMFeedbackEvent, demoted_body["feedback_event_id"])

    assert demoted_session is not None and demoted_event is not None
    assert demoted_session.trace_class == "ephemeral"
    assert demoted_event.trace_class == "ephemeral"
    assert demoted_event.event_body is None
    assert demoted_event.skill_id is None

    retained = client.post(
        "/llm/sessions",
        json={
            "learner_id": "learner-1",
            "mode": "study-coach",
            "user_message": "DEMOTE_COMPATIBLE_SKILL",
            "skill_id": compatible_skill_id,
        },
    )
    assert retained.status_code == 200
    retained_body = retained.json()
    assert retained_body["trace_class"] == "ephemeral"

    with session_factory() as db:
        retained_event = db.get(LLMFeedbackEvent, retained_body["feedback_event_id"])

    assert retained_event is not None
    assert retained_event.skill_id == compatible_skill_id


def test_manual_feedback_event_cannot_upgrade_demoted_session_trace_class(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Manual feedback events inherit an ephemeral session's demoted class and drop body text."""
    client, session_factory = api_client
    with session_factory() as db:
        demoted_session = _llm_session(db, trace_class="ephemeral")
        evidence_session = _llm_session(db, trace_class="evidence-grade")
        db.commit()
        demoted_session_id = demoted_session.id
        evidence_session_id = evidence_session.id

    ephemeral_skill = client.post(
        "/llm/interaction-skills",
        json={
            "name": "ephemeral-only-manual",
            "mode": "study-coach",
            "policy_version": "study-coach-policy-v1",
            "description": "Ephemeral traces only.",
            "allowed_trace_classes": ["ephemeral"],
        },
    )
    assert ephemeral_skill.status_code == 201
    ephemeral_skill_id = ephemeral_skill.json()["id"]

    evidence_only_skill = client.post(
        "/llm/interaction-skills",
        json={
            "name": "evidence-only-manual",
            "mode": "study-coach",
            "policy_version": "study-coach-policy-v1",
            "description": "Evidence-grade traces only.",
            "allowed_trace_classes": ["evidence-grade"],
        },
    )
    assert evidence_only_skill.status_code == 201
    evidence_only_skill_id = evidence_only_skill.json()["id"]

    ephemeral_skill_accepted = client.post(
        "/llm/feedback-events",
        json={
            "llm_session_id": demoted_session_id,
            "learner_id": "learner-1",
            "skill_id": ephemeral_skill_id,
            "event_type": "manual-review",
            "trace_class": "evidence-grade",
            "event_summary": "uses effective ephemeral class for skill check",
        },
    )
    assert ephemeral_skill_accepted.status_code == 201
    assert ephemeral_skill_accepted.json()["trace_class"] == "ephemeral"

    evidence_only_rejected = client.post(
        "/llm/feedback-events",
        json={
            "llm_session_id": demoted_session_id,
            "learner_id": "learner-1",
            "skill_id": evidence_only_skill_id,
            "event_type": "manual-review",
            "trace_class": "evidence-grade",
            "event_summary": "payload class must not bypass session demotion",
        },
    )
    assert evidence_only_rejected.status_code == 422

    demoted_event_response = client.post(
        "/llm/feedback-events",
        json={
            "llm_session_id": demoted_session_id,
            "learner_id": "learner-1",
            "event_type": "manual-review",
            "trace_class": "evidence-grade",
            "event_summary": "reviewer note",
            "event_body": "verbatim text must not be persisted on a demoted session",
        },
    )
    assert demoted_event_response.status_code == 201
    demoted_event_body = demoted_event_response.json()
    assert demoted_event_body["trace_class"] == "ephemeral"
    assert demoted_event_body["body_retained"] is False

    evidence_event_response = client.post(
        "/llm/feedback-events",
        json={
            "llm_session_id": evidence_session_id,
            "learner_id": "learner-1",
            "event_type": "manual-review",
            "trace_class": "evidence-grade",
            "event_summary": "rubric review",
            "event_body": "Permitted evidence-grade verbatim content.",
        },
    )
    assert evidence_event_response.status_code == 201
    evidence_event_body = evidence_event_response.json()
    assert evidence_event_body["trace_class"] == "evidence-grade"
    assert evidence_event_body["body_retained"] is True

    with session_factory() as db:
        stored_demoted = db.get(LLMFeedbackEvent, demoted_event_body["id"])
        stored_evidence = db.get(LLMFeedbackEvent, evidence_event_body["id"])

    assert stored_demoted is not None
    assert stored_demoted.trace_class == "ephemeral"
    assert stored_demoted.event_body is None

    assert stored_evidence is not None
    assert stored_evidence.trace_class == "evidence-grade"
    assert stored_evidence.event_body == "Permitted evidence-grade verbatim content."
