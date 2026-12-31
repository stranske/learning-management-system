"""HTML contract tests for the learner activity attempt flow surface."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from lms.auth.models import utc_now
from lms.evidence.models import Attempt, EvidenceRecord
from lms.evidence.repository import create_attempt
from lms.feedback.repository import create_rubric
from lms.feedback.scoring import score_attempt_with_rubric
from lms.graphs.models import KnowledgeNode
from lms.prompts.models import Prompt, PromptVersion
from lms.prompts.repository import publish_prompt, version_prompt
from lms.sources.models import SourceReference

ATTEMPTS_PATH = "/app/learner/attempts"
FEEDBACK_PATH = "/app/learner/attempts/feedback"


def test_attempt_flow_records_response_confidence_and_reference_access(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")

    response = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-1",
            "response_text": "Retrieval practice strengthens durable recall.",
            "confidence_rating": "4",
            "reference_accessed": "true",
            "elapsed_seconds": "42",
        },
    )

    assert response.status_code == 200
    html = response.text
    # The flow routes the learner to scored feedback after submitting.
    assert "<h1>Feedback</h1>" in html
    assert "Review feedback and continue practice." in html
    assert "Next review" in html

    with session_factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.learner_id == "learner-1")).one()
    assert attempt.prompt_id == "prompt-1"
    assert attempt.response_text == "Retrieval practice strengthens durable recall."
    assert attempt.confidence_rating == 4
    assert attempt.reference_accessed is True
    assert attempt.elapsed_seconds == 42


def test_attempt_flow_routes_to_feedback_after_rubric_scoring(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")
        rubric_id, criterion_id = _seed_rubric(session)

    submit = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-1",
            "response_text": "A partial answer that misses the main idea.",
            "confidence_rating": "2",
        },
    )
    assert submit.status_code == 200

    # A downstream scorer scores the attempt below the feedback threshold,
    # which creates a remediation/revision feedback action.
    with session_factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.learner_id == "learner-1")).one()
        score_attempt_with_rubric(
            session,
            rubric_id=rubric_id,
            attempt_id=attempt.id,
            scorer_type="rubric-self",
            criterion_scores=[{"criterion_id": criterion_id, "points": 1.0}],
        )
        session.commit()

    response = client.get(f"{FEEDBACK_PATH}?learner_id=learner-1&prompt_id=prompt-1")

    assert response.status_code == 200
    html = response.text
    assert "<h1>Feedback</h1>" in html
    assert "Rubric score" in html
    assert "1/4" in html
    assert "25%" in html
    assert "Revise the attempt using rubric feedback" in html
    assert "Next review" in html


def test_attempt_start_renders_prompt_metadata_provenance_and_citations(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")

    response = client.get(f"{ATTEMPTS_PATH}?learner_id=learner-1&prompt_id=prompt-1")

    assert response.status_code == 200
    html = response.text
    assert "Explain the retrieval practice idea." in html
    assert "Demand level:" in html
    assert "Expected answer form:" in html
    assert 'name="confidence_rating"' in html
    assert 'name="reference_accessed"' in html
    assert 'name="prompt_version_id"' in html
    assert "Provenance: human-authored; author author-1; reviewer reviewer-1." in html
    assert "Source citations after attempt" in html
    assert "https://example.test/source" in html


def test_presented_version_survives_submission_and_delayed_self_grade(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, factory = api_client
    with factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")
    start = client.get(f"{ATTEMPTS_PATH}?learner_id=learner-1&prompt_id=prompt-1")
    match = re.search(r'name="prompt_version_id" value="([^"]+)"', start.text)
    assert match is not None
    presented_id = match.group(1)
    # A new version can be published while the learner's form remains open.
    with factory() as session:
        prompt = session.get(Prompt, "prompt-1")
        assert prompt is not None
        version_prompt(
            session,
            prompt,
            body="Version two wording",
            actor_id="author-1",
            demand_level="high",
            knowledge_type="factual",
        )
        publish_prompt(session, prompt, reviewing_actor="reviewer-1")
        session.commit()
    submitted = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-1",
            "prompt_version_id": presented_id,
            "response_text": "A full response",
            "confidence_rating": "1",
            "reference_accessed": "true",
            "elapsed_seconds": "42",
        },
    )
    assert submitted.status_code == 200
    with factory() as session:
        attempt = session.scalars(select(Attempt)).one()
        assert attempt.prompt_version_id == presented_id
        assert attempt.task_context == {
            "target_node_id": "node-1",
            "learning_goal_id": "goal-1",
            "knowledge_type": "conceptual",
            "intended_cognitive_action": "explain",
            "demand_level": "medium",
            "expected_answer_form": "short-text",
            "source_reference_ids": ["source-1"],
        }
        attempt_id = attempt.id
        snapshot = dict(attempt.task_context or {})
        # Response metadata is also copied, including nested values.
        attempt.response_metadata = {"client": {"surface": "activity"}}
        prompt = session.get(Prompt, "prompt-1")
        assert prompt is not None
        version_prompt(session, prompt, body="Version three wording", actor_id="author-1")
        publish_prompt(session, prompt, reviewing_actor="reviewer-1")
        session.commit()
    graded = client.post(
        "/app/learner/attempts/self-grade",
        data={
            "learner_id": "learner-1",
            "attempt_id": attempt_id,
            "grade": "correct",
        },
    )
    assert graded.status_code == 200
    with factory() as session:
        evidence = session.scalars(select(EvidenceRecord)).one()
        assert evidence.prompt_version_id == presented_id
        assert evidence.demand_level == "medium"
        assert evidence.knowledge_type == "conceptual"
        assert evidence.confidence_rating == 1
        assert evidence.reference_accessed is True
        assert evidence.hint_used is False
        assert evidence.support_level == "none"
        assert evidence.response_time_seconds == 42
        assert evidence.attempt_context == {
            "client": {"surface": "activity"},
            "task_context": snapshot,
        }


@pytest.mark.parametrize("surface", ["ui", "api"])
@pytest.mark.parametrize("version_id", ["missing-version", "unrelated-version"])
def test_attempt_submission_rejects_invalid_prompt_version(
    api_client: tuple[TestClient, sessionmaker[Session]], surface: str, version_id: str
) -> None:
    client, factory = api_client
    with factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")
        session.add(
            PromptVersion(
                id="unrelated-version",
                prompt_id="other-prompt",
                version_number=1,
                body="Other prompt",
                created_by="author-1",
            )
        )
        session.commit()
    payload = {
        "learner_id": "learner-1",
        "prompt_id": "prompt-1",
        "prompt_version_id": version_id,
        "response_text": "Answer",
    }
    response = (
        client.post(ATTEMPTS_PATH, data=payload)
        if surface == "ui"
        else client.post(
            "/attempts",
            json={
                **payload,
                "feedback": {
                    "goal": "Explain",
                    "observed_evidence": "Answer",
                    "next_action": "Review",
                },
            },
        )
    )
    assert response.status_code == 422
    assert "version of this prompt" in response.json()["detail"]
    with factory() as session:
        assert session.scalar(select(Attempt)) is None


def test_attempt_start_hides_local_only_source_locator(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_prompt(
            session,
            visibility="local-only",
            locator="file:///Users/private/full-note-body.md",
        )

    response = client.get(f"{ATTEMPTS_PATH}?learner_id=learner-1&prompt_id=prompt-1")

    assert response.status_code == 200
    html = response.text
    assert "local-only source hidden" in html
    assert "file:///Users/private/full-note-body.md" not in html
    assert "hash-123" in html


def test_attempt_start_handles_missing_prompt(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, _ = api_client

    no_prompt = client.get(f"{ATTEMPTS_PATH}?learner_id=learner-1")
    assert no_prompt.status_code == 200
    assert "No prompt selected" in no_prompt.text

    unknown = client.get(f"{ATTEMPTS_PATH}?learner_id=learner-1&prompt_id=missing")
    assert unknown.status_code == 200
    assert "No prompt selected" in unknown.text


def test_attempt_start_handles_unpublished_prompt(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_prompt(
            session,
            visibility="public",
            locator="https://example.test/source",
            status="draft",
        )

    response = client.get(f"{ATTEMPTS_PATH}?learner_id=learner-1&prompt_id=prompt-1")

    assert response.status_code == 200
    html = response.text
    assert "Prompt not available" in html
    assert "draft" in html
    assert 'name="response_text"' not in html


def test_attempt_start_flags_already_submitted_attempt(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")

    first = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-1",
            "response_text": "First attempt.",
            "confidence_rating": "3",
        },
    )
    assert first.status_code == 200

    response = client.get(f"{ATTEMPTS_PATH}?learner_id=learner-1&prompt_id=prompt-1")

    assert response.status_code == 200
    html = response.text
    assert "You already submitted an attempt for this prompt" in html
    assert f"{FEEDBACK_PATH}?learner_id=learner-1&prompt_id=prompt-1" in html


def test_attempt_start_url_encodes_feedback_link(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    learner_id = "learner & one"
    prompt_id = "prompt&admin=true"
    with session_factory() as session:
        _seed_prompt(
            session,
            visibility="public",
            locator="https://example.test/source",
            prompt_id=prompt_id,
        )
        create_attempt(
            session,
            learner_id=learner_id,
            prompt_id=prompt_id,
            response_text="Previous response.",
            confidence_rating=3,
            feedback={"goal": "Record", "next_action": "Review feedback."},
        )
        session.commit()

    response = client.get(
        f"{ATTEMPTS_PATH}?learner_id=learner+%26+one&prompt_id=prompt%26admin%3Dtrue"
    )

    assert response.status_code == 200
    assert (
        f"{FEEDBACK_PATH}?learner_id=learner+%26+one&prompt_id=prompt%26admin%3Dtrue"
        in response.text
    )
    assert f"{FEEDBACK_PATH}?learner_id=learner &amp; one" not in response.text


def test_attempt_flow_rejects_empty_response_inline(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")

    response = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-1",
            "response_text": "",
            "confidence_rating": "3",
        },
    )

    assert response.status_code == 200
    assert "Enter a response" in response.text
    with session_factory() as session:
        attempts = session.scalars(select(Attempt)).all()
    assert attempts == []


def test_attempt_flow_rejects_invalid_numeric_fields_inline(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")

    response = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-1",
            "response_text": "A response with invalid numeric fields.",
            "confidence_rating": "not-a-number",
            "elapsed_seconds": "also-bad",
        },
    )

    assert response.status_code == 200
    assert "Enter a response" in response.text
    with session_factory() as session:
        attempts = session.scalars(select(Attempt)).all()
    assert attempts == []


def test_feedback_route_rejects_attempt_id_for_other_learner(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")
        attempt = create_attempt(
            session,
            learner_id="learner-2",
            prompt_id="prompt-1",
            response_text="Other learner response.",
            confidence_rating=4,
            feedback={"goal": "Record", "next_action": "Review feedback."},
        )
        session.commit()
        attempt_id = attempt.id

    response = client.get(
        f"{FEEDBACK_PATH}?learner_id=learner-1&prompt_id=prompt-1&attempt_id={attempt_id}"
    )

    assert response.status_code == 200
    assert "No attempt yet" in response.text
    assert "Other learner response." not in response.text


def _seed_prompt(
    session: Session,
    *,
    visibility: str,
    locator: str,
    status: str = "published",
    prompt_id: str = "prompt-1",
    node_id: str = "node-1",
) -> None:
    node = session.get(KnowledgeNode, node_id)
    if node is None:
        node = KnowledgeNode(
            id=node_id,
            title="Test Node",
            knowledge_type="conceptual",
            ownership_scope="personal",
            status="published",
        )
        session.add(node)
        session.flush()
    source_id = "source-1" if node_id == "node-1" else f"source-{node_id}"
    source = SourceReference(
        id=source_id,
        source_type="markdown-file",
        stable_locator=locator,
        passage_range="L1-L4",
        content_hash="hash-123",
        source_visibility=visibility,
        drift_status="current",
    )
    published = status == "published"
    prompt = session.get(Prompt, prompt_id)
    if prompt is None:
        prompt = Prompt(
            id=prompt_id,
            target_node_id=node_id,
            learning_goal_id="goal-1",
            knowledge_type="conceptual",
            intended_cognitive_action="explain",
            demand_level="medium",
            expected_answer_form="short-text",
            status=status,
            authoring_method="human-authored",
            authoring_actor="author-1",
            reviewing_actor="reviewer-1" if published else None,
            approval_timestamp=utc_now() if published else None,
            source_references=[source],
        )
        prompt.versions.append(
            PromptVersion(
                version_number=1, body="Explain the retrieval practice idea.", created_by="a"
            )
        )
        session.add(prompt)
    session.commit()


def _seed_rubric(session: Session) -> tuple[str, str]:
    node = session.get(KnowledgeNode, "node-1")
    if node is None:
        node = KnowledgeNode(
            id="node-1",
            title="Retrieval practice",
            knowledge_type="conceptual",
            ownership_scope="personal",
            status="published",
        )
        session.add(node)
        session.flush()
    rubric = create_rubric(
        session,
        title="Explanation rubric",
        ownership_scope="personal",
        authoring_actor="author-1",
        prompt_id="prompt-1",
        status="published",
        criteria=[
            {
                "criterion_order": 1,
                "description": "States the main retrieval-practice idea",
                "max_points": 4.0,
            }
        ],
    )
    session.commit()
    return rubric.id, rubric.criteria[0].id


def test_self_grade_rejects_invalid_grade(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, factory = api_client
    with factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")
    submitted = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-1",
            "response_text": "My answer",
            "confidence_rating": "3",
        },
    )
    assert submitted.status_code == 200
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.learner_id == "learner-1"))
        assert attempt is not None
        attempt_id = attempt.id
        assert session.scalars(select(EvidenceRecord)).all() == []

    response = client.post(
        "/app/learner/attempts/self-grade",
        data={"learner_id": "learner-1", "attempt_id": attempt_id, "grade": "typo"},
    )
    assert response.status_code == 200
    assert "validation-error" in response.text
    assert "Invalid grade. Choose one of: incorrect, partial, correct." in response.text
    with factory() as session:
        assert session.scalars(select(EvidenceRecord)).all() == []


def test_invalid_self_grade_after_existing_evidence_shows_error(api_client):
    client, factory = api_client
    with factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")
    client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-1",
            "response_text": "My answer",
            "confidence_rating": "3",
        },
    )
    with factory() as session:
        attempt_id = session.scalar(select(Attempt.id).where(Attempt.learner_id == "learner-1"))
    graded = client.post(
        "/app/learner/attempts/self-grade",
        data={"learner_id": "learner-1", "attempt_id": attempt_id, "grade": "correct"},
    )
    assert graded.status_code == 200
    assert "validation-error" not in graded.text

    stale = client.post(
        "/app/learner/attempts/self-grade",
        data={"learner_id": "learner-1", "attempt_id": attempt_id, "grade": "typo"},
    )
    assert stale.status_code == 200
    assert "Invalid grade. Choose one of: incorrect, partial, correct." in stale.text
    with factory() as session:
        assert len(session.scalars(select(EvidenceRecord)).all()) == 1


def test_partial_self_grade_sends_hard_to_scheduler(api_client):
    from lms.scheduling.models import ReviewQueueItem

    client, factory = api_client
    with factory() as session:
        _seed_prompt(session, visibility="public", locator="https://example.test/source")
    submitted = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-1",
            "response_text": "Partly remembered",
            "confidence_rating": "4",
        },
    )
    assert submitted.status_code == 200
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.learner_id == "learner-1"))
        attempt_id = attempt.id
    graded = client.post(
        "/app/learner/attempts/self-grade",
        data={"learner_id": "learner-1", "attempt_id": attempt_id, "grade": "partial"},
    )
    assert graded.status_code == 200
    with factory() as session:
        item = session.scalar(
            select(ReviewQueueItem).where(ReviewQueueItem.source_attempt_id == attempt_id)
        )
        assert item.decision_log["fsrs_rating"]["value"] == 2
        assert item.decision_log["signal"] == "low-confidence-success"


@pytest.mark.parametrize("scope", ["personal", "institutional"])
def test_prompt_scope_follows_target_node(
    db_session: Session, published_prompt: Prompt, scope: str
) -> None:
    from lms.ui.attempts import _prompt_scope

    published_prompt.target_node.ownership_scope = scope
    db_session.flush()

    assert _prompt_scope(db_session, published_prompt) == scope


def test_prompt_scope_defaults_to_personal_without_prompt_or_node(
    db_session: Session,
) -> None:
    from lms.ui.attempts import _prompt_scope

    orphan = Prompt(id="prompt-orphan", target_node_id="missing-node")

    assert _prompt_scope(db_session, None) == "personal"
    assert _prompt_scope(db_session, orphan) == "personal"


def test_feedback_next_review_uses_prompt_scope(
    db_session: Session, published_prompt: Prompt, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from lms.ui import attempts as attempts_ui

    published_prompt.target_node.ownership_scope = "institutional"
    attempt = create_attempt(
        db_session,
        learner_id="learner-1",
        prompt_id=published_prompt.id,
        response_text="answer",
        feedback={"goal": "g", "observed_evidence": "o", "next_action": "n"},
    )
    db_session.flush()
    seen: list[str] = []

    def fake_overview(
        session: Session, *, learner_id: str, scope: str, settings: object
    ) -> SimpleNamespace:
        seen.append(scope)
        return SimpleNamespace(items=[], backlog_note="nothing due")

    monkeypatch.setattr(attempts_ui, "get_review_queue_overview", fake_overview)

    html = attempts_ui._attempt_feedback_surface(
        session=db_session,
        learner_id="learner-1",
        prompt_id=published_prompt.id,
        attempt_id=attempt.id,
        just_submitted=False,
    )

    assert seen == ["institutional"]
    assert "nothing due" in html


def test_feedback_next_review_shows_practiced_node(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    from datetime import timedelta

    from lms.auth.models import utc_now
    from lms.scheduling.repository import create_review_queue_item

    client, session_factory = api_client

    with session_factory() as session:
        _seed_prompt(
            session,
            visibility="public",
            locator="https://example.test/source1",
            prompt_id="prompt-1",
        )
        _seed_prompt(
            session,
            visibility="public",
            locator="https://example.test/source2",
            prompt_id="prompt-2",
            node_id="node-2",
        )
        session.commit()

    with session_factory() as session:
        now = utc_now()
        create_review_queue_item(
            session,
            learner_id="learner-1",
            knowledge_node_id="node-1",
            reason_code="due-review",
            reason_explanation="First node review",
            due_at=now - timedelta(minutes=2),
            decision_log={"test": True},
        )
        create_review_queue_item(
            session,
            learner_id="learner-1",
            knowledge_node_id="node-2",
            reason_code="due-review",
            reason_explanation="Second node review",
            due_at=now - timedelta(minutes=1),
            decision_log={"test": True},
        )
        session.commit()

    response = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": "prompt-2",
            "response_text": "Answer for node 2",
            "confidence_rating": "3",
        },
    )

    assert response.status_code == 200
    html = response.text
    assert "<h1>Feedback</h1>" in html
    assert "Next review" in html
    assert "node node-2" in html
