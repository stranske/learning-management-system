"""Unit tests for goal-directed practice prompt selection."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from lms.auth.models import User
from lms.evidence.repository import create_evidence_record
from lms.graphs.repository import create_knowledge_edge, create_knowledge_node
from lms.learners.models import Learner, LearningGoal
from lms.learners.repository import create_learning_goal
from lms.prompts.models import Prompt, PromptVersion
from lms.prompts.repository import publish_prompt
from lms.scheduling.service import select_next_practice_prompt
from lms.sources.models import SourceReference


def _seed_prerequisite_goal(session: Session) -> dict[str, str]:
    if session.get(Learner, "learner-1") is None:
        session.add(
            User(
                id="user-learner-1",
                username="learner-one",
                display_name="Learner One",
            )
        )
        session.add(
            Learner(
                id="learner-1",
                user_id="user-learner-1",
                display_name="Learner One",
            )
        )
        session.flush()
    prereq = create_knowledge_node(
        session,
        title="Prerequisite topic",
        knowledge_type="conceptual",
        scope="personal",
        actor_id="author-1",
        status="published",
    )
    target = create_knowledge_node(
        session,
        title="Target topic",
        knowledge_type="conceptual",
        scope="personal",
        actor_id="author-1",
        status="published",
    )
    create_knowledge_edge(
        session,
        source_node_id=target.id,
        target_node_id=prereq.id,
        edge_type="prerequisite",
        scope="personal",
        actor_id="author-1",
        status="published",
    )
    goal = create_learning_goal(
        session,
        learner_id="learner-1",
        title="Learn the target",
        knowledge_type="conceptual",
        target_node_ids=[target.id],
        ownership_scope="personal",
    )

    def _published_prompt(*, prompt_id: str, node_id: str) -> Prompt:
        prompt = Prompt(
            id=prompt_id,
            target_node_id=node_id,
            learning_goal_id=goal.id,
            knowledge_type="conceptual",
            intended_cognitive_action="explain",
            demand_level="medium",
            expected_answer_form="short-text",
            authoring_method="human-authored",
            authoring_actor="author-1",
            source_references=[
                SourceReference(
                    id=f"source-{prompt_id}",
                    source_type="url",
                    stable_locator="https://example.test/practice-next",
                    content_hash=f"hash-{prompt_id}",
                    source_visibility="public",
                    drift_status="current",
                )
            ],
            versions=[
                PromptVersion(version_number=1, body="Practice body.", created_by="author-1"),
            ],
        )
        session.add(prompt)
        session.flush()
        publish_prompt(session, prompt, reviewing_actor="reviewer-1")
        return prompt

    prereq_prompt = _published_prompt(prompt_id="prompt-prereq", node_id=prereq.id)
    target_prompt = _published_prompt(prompt_id="prompt-target", node_id=target.id)
    session.commit()
    return {
        "goal_id": goal.id,
        "prereq_prompt_id": prereq_prompt.id,
        "target_prompt_id": target_prompt.id,
        "prereq_id": prereq.id,
        "target_id": target.id,
    }


def test_select_next_returns_prerequisite_prompt_when_unmastered(db_session: Session) -> None:
    ids = _seed_prerequisite_goal(db_session)

    selection = select_next_practice_prompt(
        db_session, learner_id="learner-1", goal_id=ids["goal_id"]
    )

    assert selection.prompt_id == ids["prereq_prompt_id"]
    assert selection.blocked_topic_id == ids["target_id"]
    assert selection.blocking_topic_id == ids["prereq_id"]
    assert selection.blocked_topic_title == "Target topic"
    assert selection.blocking_topic_title == "Prerequisite topic"
    assert not selection.all_goal_topics_mastered


def test_select_next_ignoring_prerequisite_edges_offers_target_prompt(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards deliberate-break: edge walk must drive blocking, not goal targets alone."""
    ids = _seed_prerequisite_goal(db_session)
    monkeypatch.setattr(
        "lms.scheduling.service._prerequisite_edges_for_node",
        lambda *args, **kwargs: [],
    )

    selection = select_next_practice_prompt(
        db_session, learner_id="learner-1", goal_id=ids["goal_id"]
    )

    assert selection.prompt_id == ids["target_prompt_id"]
    assert selection.blocked_topic_id is None


def test_select_next_returns_target_when_prerequisite_mastered(db_session: Session) -> None:
    ids = _seed_prerequisite_goal(db_session)
    for _ in range(6):
        create_evidence_record(
            db_session,
            learner_id="learner-1",
            knowledge_node_id=ids["prereq_id"],
            knowledge_type="conceptual",
            normalized_score=1.0,
            correctness=True,
        )
    db_session.commit()

    selection = select_next_practice_prompt(
        db_session, learner_id="learner-1", goal_id=ids["goal_id"]
    )

    assert selection.prompt_id == ids["target_prompt_id"]
    assert selection.blocked_topic_id is None
    assert not selection.all_goal_topics_mastered


def test_select_next_reports_all_mastered(db_session: Session) -> None:
    ids = _seed_prerequisite_goal(db_session)
    goal = db_session.get(LearningGoal, ids["goal_id"])
    assert goal is not None
    for node in goal.target_nodes:
        for _ in range(6):
            create_evidence_record(
                db_session,
                learner_id="learner-1",
                knowledge_node_id=node.id,
                knowledge_type="conceptual",
                normalized_score=1.0,
                correctness=True,
            )
    db_session.commit()

    selection = select_next_practice_prompt(
        db_session, learner_id="learner-1", goal_id=ids["goal_id"]
    )

    assert selection.prompt_id is None
    assert selection.all_goal_topics_mastered


def test_nested_prerequisites_offer_deepest_unmastered_prompt(db_session: Session) -> None:
    if db_session.get(Learner, "learner-1") is None:
        db_session.add(
            User(
                id="user-learner-1",
                username="learner-one",
                display_name="Learner One",
            )
        )
        db_session.add(
            Learner(
                id="learner-1",
                user_id="user-learner-1",
                display_name="Learner One",
            )
        )
        db_session.flush()
    deep = create_knowledge_node(
        db_session,
        title="Deep topic",
        knowledge_type="conceptual",
        scope="personal",
        actor_id="author-1",
        status="published",
    )
    mid = create_knowledge_node(
        db_session,
        title="Middle topic",
        knowledge_type="conceptual",
        scope="personal",
        actor_id="author-1",
        status="published",
    )
    target = create_knowledge_node(
        db_session,
        title="Target topic",
        knowledge_type="conceptual",
        scope="personal",
        actor_id="author-1",
        status="published",
    )
    create_knowledge_edge(
        db_session,
        source_node_id=target.id,
        target_node_id=mid.id,
        edge_type="prerequisite",
        scope="personal",
        actor_id="author-1",
        status="published",
    )
    create_knowledge_edge(
        db_session,
        source_node_id=mid.id,
        target_node_id=deep.id,
        edge_type="key-prerequisite",
        scope="personal",
        actor_id="author-1",
        status="published",
    )
    goal = create_learning_goal(
        db_session,
        learner_id="learner-1",
        title="Learn the target",
        knowledge_type="conceptual",
        target_node_ids=[target.id],
        ownership_scope="personal",
    )

    def _published(prompt_id: str, node_id: str) -> None:
        prompt = Prompt(
            id=prompt_id,
            target_node_id=node_id,
            learning_goal_id=goal.id,
            knowledge_type="conceptual",
            intended_cognitive_action="explain",
            demand_level="medium",
            expected_answer_form="short-text",
            authoring_method="human-authored",
            authoring_actor="author-1",
            source_references=[
                SourceReference(
                    id=f"source-{prompt_id}",
                    source_type="url",
                    stable_locator=f"https://example.test/{prompt_id}",
                    content_hash=f"hash-{prompt_id}",
                    source_visibility="public",
                    drift_status="current",
                )
            ],
            versions=[
                PromptVersion(version_number=1, body="Nested body.", created_by="author-1"),
            ],
        )
        db_session.add(prompt)
        db_session.flush()
        publish_prompt(db_session, prompt, reviewing_actor="reviewer-1")

    _published("prompt-deep", deep.id)
    _published("prompt-target", target.id)
    db_session.commit()

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal.id)

    assert selection.prompt_id == "prompt-deep"
    assert selection.blocked_topic_id == target.id
    assert selection.blocking_topic_id == deep.id


def _fake_prerequisite_edge(*, edge_id: str, target_node_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=edge_id,
        target_node_id=target_node_id,
        edge_type="prerequisite",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_select_next_stops_safely_on_prerequisite_cycle(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Walker must terminate when prerequisite data contains a cycle (defense in depth)."""
    from lms.scheduling import service as scheduling_service

    ids = _seed_prerequisite_goal(db_session)

    def cyclic_edges(session, *, ownership_scope, source_node_id: str):
        if source_node_id == ids["target_id"]:
            return [_fake_prerequisite_edge(edge_id="e-t-p", target_node_id=ids["prereq_id"])]
        if source_node_id == ids["prereq_id"]:
            return [_fake_prerequisite_edge(edge_id="e-p-t", target_node_id=ids["target_id"])]
        return scheduling_service._prerequisite_edges_for_node(
            session, ownership_scope=ownership_scope, source_node_id=source_node_id
        )

    monkeypatch.setattr(
        "lms.scheduling.service._prerequisite_edges_for_node",
        cyclic_edges,
    )

    selection = select_next_practice_prompt(
        db_session, learner_id="learner-1", goal_id=ids["goal_id"]
    )

    assert selection.prompt_id == ids["prereq_prompt_id"]
    assert selection.blocked_topic_id == ids["target_id"]
    assert selection.blocking_topic_id == ids["prereq_id"]
