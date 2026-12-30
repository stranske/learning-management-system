"""Unit tests for goal-directed practice prompt selection."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from lms.auth.models import User
from lms.evidence.repository import create_evidence_record
from lms.graphs.models import KnowledgeEdge
from lms.graphs.repository import create_knowledge_edge, create_knowledge_node
from lms.learners.models import Learner, LearningGoal
from lms.learners.repository import create_learning_goal
from lms.prompts.models import Prompt, PromptVersion
from lms.prompts.repository import publish_prompt
from lms.scheduling import service as scheduling_service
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
        target_scope="personal",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_select_next_stops_safely_on_prerequisite_cycle(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Walker must terminate when prerequisite data contains a cycle (defense in depth)."""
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


def _ensure_learner(session: Session) -> None:
    if session.get(Learner, "learner-1") is None:
        session.add(User(id="user-learner-1", username="learner-one", display_name="Learner One"))
        session.add(Learner(id="learner-1", user_id="user-learner-1", display_name="Learner One"))
        session.flush()


def _node(session: Session, title: str, scope: str = "personal") -> str:
    return create_knowledge_node(
        session,
        title=title,
        knowledge_type="conceptual",
        scope=scope,
        actor_id="author-1",
        status="published",
    ).id


def _edge(
    session: Session,
    source_id: str,
    target_id: str,
    *,
    scope: str = "personal",
    target_scope: str | None = None,
    edge_type: str = "prerequisite",
) -> None:
    create_knowledge_edge(
        session,
        source_node_id=source_id,
        target_node_id=target_id,
        edge_type=edge_type,
        scope=scope,
        target_scope=target_scope,
        is_graph_reference=target_scope is not None and target_scope != scope,
        actor_id="author-1",
        status="published",
    )


def _personal_goal(session: Session, target_ids: list[str]) -> str:
    return create_learning_goal(
        session,
        learner_id="learner-1",
        title="Goal",
        knowledge_type="conceptual",
        target_node_ids=target_ids,
        ownership_scope="personal",
    ).id


def _publish(session: Session, *, prompt_id: str, node_id: str, goal_id: str) -> None:
    prompt = Prompt(
        id=prompt_id,
        target_node_id=node_id,
        learning_goal_id=goal_id,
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
        versions=[PromptVersion(version_number=1, body="Body.", created_by="author-1")],
    )
    session.add(prompt)
    session.flush()
    publish_prompt(session, prompt, reviewing_actor="reviewer-1")


def _master(session: Session, node_id: str) -> None:
    for _ in range(6):
        create_evidence_record(
            session,
            learner_id="learner-1",
            knowledge_node_id=node_id,
            knowledge_type="conceptual",
            normalized_score=1.0,
            correctness=True,
        )


def test_mastered_cross_scope_prerequisite_does_not_block_personal_goal(
    db_session: Session,
) -> None:
    _ensure_learner(db_session)
    target = _node(db_session, "Personal target")
    shared = _node(db_session, "Institutional prerequisite", scope="institutional")
    _edge(db_session, target, shared, scope="personal", target_scope="institutional")
    goal_id = _personal_goal(db_session, [target])
    _publish(db_session, prompt_id="prompt-shared", node_id=shared, goal_id=goal_id)
    _publish(db_session, prompt_id="prompt-target", node_id=target, goal_id=goal_id)
    db_session.commit()

    blocked = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)
    assert blocked.prompt_id == "prompt-shared"
    assert blocked.blocking_topic_id == shared

    _master(db_session, shared)
    db_session.commit()

    unblocked = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)
    assert unblocked.prompt_id == "prompt-target"
    assert unblocked.blocked_topic_id is None


def test_multi_hop_cross_scope_prerequisite_is_selected(db_session: Session) -> None:
    _ensure_learner(db_session)
    target = _node(db_session, "Personal target")
    mid = _node(db_session, "Institutional middle", scope="institutional")
    deep = _node(db_session, "Institutional deep", scope="institutional")
    _edge(db_session, target, mid, scope="personal", target_scope="institutional")
    _edge(db_session, mid, deep, scope="institutional")
    goal_id = _personal_goal(db_session, [target])
    _publish(db_session, prompt_id="prompt-deep", node_id=deep, goal_id=goal_id)
    _publish(db_session, prompt_id="prompt-target", node_id=target, goal_id=goal_id)
    db_session.commit()

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)

    assert selection.prompt_id == "prompt-deep"
    assert selection.blocked_topic_id == target
    assert selection.blocking_topic_id == deep


def test_persisted_prerequisite_cycle_does_not_block_target_on_itself(
    db_session: Session,
) -> None:
    _ensure_learner(db_session)
    target = _node(db_session, "Cycle target")
    other = _node(db_session, "Cycle prerequisite")
    _edge(db_session, target, other)
    # The repository refuses to close a cycle, so persist the back edge directly.
    db_session.add(
        KnowledgeEdge(
            source_node_id=other,
            target_node_id=target,
            edge_type="prerequisite",
            source_scope="personal",
            target_scope="personal",
            status="published",
        )
    )
    goal_id = _personal_goal(db_session, [target])
    _publish(db_session, prompt_id="prompt-target", node_id=target, goal_id=goal_id)
    db_session.commit()

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)

    assert selection.prompt_id is None
    assert selection.blocked_topic_id == target
    assert selection.blocking_topic_id == other
    assert selection.blocking_topic_id != target


def test_diamond_prerequisite_subgraph_is_expanded_once(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_learner(db_session)
    target = _node(db_session, "Diamond target")
    left = _node(db_session, "Diamond left")
    right = _node(db_session, "Diamond right")
    shared = _node(db_session, "Diamond shared")
    leaf = _node(db_session, "Diamond leaf")
    for source, prereq in (
        (target, left),
        (target, right),
        (left, shared),
        (right, shared),
        (shared, leaf),
    ):
        _edge(db_session, source, prereq)
    goal_id = _personal_goal(db_session, [target])
    _publish(db_session, prompt_id="prompt-target", node_id=target, goal_id=goal_id)
    db_session.commit()

    expanded: list[str] = []
    original = scheduling_service._prerequisite_edges_for_node

    def counting(session, *, ownership_scope, source_node_id):
        expanded.append(source_node_id)
        return original(session, ownership_scope=ownership_scope, source_node_id=source_node_id)

    monkeypatch.setattr("lms.scheduling.service._prerequisite_edges_for_node", counting)

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)

    assert selection.prompt_id is None
    assert selection.blocked_topic_id == target
    assert selection.blocking_topic_id == left
    assert expanded.count(shared) == 1
    assert expanded.count(leaf) == 1
    assert sorted(expanded) == sorted([target, left, right, shared, leaf])


def test_prerequisite_edges_are_paginated_past_one_batch(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("lms.scheduling.service._PREREQUISITE_EDGE_BATCH_SIZE", 2)
    _ensure_learner(db_session)
    target = _node(db_session, "Wide target")
    prereqs = [_node(db_session, f"Wide prerequisite {index}") for index in range(5)]
    for prereq in prereqs:
        _edge(db_session, target, prereq)
    goal_id = _personal_goal(db_session, [target])
    # Edges list newest-first, so the oldest edge sits on the last page.
    _publish(db_session, prompt_id="prompt-oldest", node_id=prereqs[0], goal_id=goal_id)
    _publish(db_session, prompt_id="prompt-target", node_id=target, goal_id=goal_id)
    db_session.commit()

    edges = scheduling_service._prerequisite_edges_for_node(
        db_session, ownership_scope="personal", source_node_id=target
    )
    assert [edge.target_node_id for edge in edges] == prereqs

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)

    assert selection.prompt_id == "prompt-oldest"
    assert selection.blocking_topic_id == prereqs[0]


def test_goal_without_target_nodes_is_not_reported_mastered(db_session: Session) -> None:
    _ensure_learner(db_session)
    target = _node(db_session, "Soon removed target")
    goal_id = _personal_goal(db_session, [target])
    goal = db_session.get(LearningGoal, goal_id)
    assert goal is not None
    goal.target_nodes = []
    db_session.commit()

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)

    assert selection.prompt_id is None
    assert not selection.all_goal_topics_mastered


def test_select_next_ignores_draft_prerequisite_edge(db_session: Session) -> None:
    """Published-only regression: a draft edge alone must not block practice-next selection.

    The only prerequisite edge is a draft; its unmastered prerequisite has a published
    prompt. If draft edges were walked, the prerequisite prompt would be offered instead.
    """
    _ensure_learner(db_session)
    target = _node(db_session, "Target topic")
    draft_prereq = _node(db_session, "Draft prerequisite topic")
    db_session.add(
        KnowledgeEdge(
            source_node_id=target,
            target_node_id=draft_prereq,
            edge_type="prerequisite",
            source_scope="personal",
            target_scope="personal",
            is_graph_reference=False,
            status="draft",
        )
    )
    goal_id = _personal_goal(db_session, [target])
    _publish(db_session, prompt_id="prompt-draft-prereq", node_id=draft_prereq, goal_id=goal_id)
    _publish(db_session, prompt_id="prompt-target", node_id=target, goal_id=goal_id)
    db_session.commit()

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)

    assert selection.prompt_id == "prompt-target"
    assert selection.prompt_id != "prompt-draft-prereq"
    assert selection.blocking_topic_id is None


def test_unmastered_prerequisite_with_draft_prompt_still_blocks_target(
    db_session: Session,
) -> None:
    """Changing a prerequisite prompt to draft must keep the target blocked and named."""
    ids = _seed_prerequisite_goal(db_session)
    prereq_prompt = db_session.get(Prompt, ids["prereq_prompt_id"])
    assert prereq_prompt is not None
    prereq_prompt.status = "draft"
    db_session.commit()

    selection = select_next_practice_prompt(
        db_session, learner_id="learner-1", goal_id=ids["goal_id"]
    )

    assert selection.prompt_id is None
    assert selection.blocked_topic_id == ids["target_id"]
    assert selection.blocked_topic_title == "Target topic"
    assert selection.blocking_topic_id == ids["prereq_id"]
    assert selection.blocking_topic_title == "Prerequisite topic"
    assert not selection.all_goal_topics_mastered


def test_unmastered_promptless_prerequisite_chain_blocks_target(db_session: Session) -> None:
    """A chain of unmastered promptless prerequisites must not fall back to the target."""
    _ensure_learner(db_session)
    target = _node(db_session, "Target topic")
    mid = _node(db_session, "Middle prerequisite")
    deep = _node(db_session, "Deep prerequisite")
    _edge(db_session, target, mid)
    _edge(db_session, mid, deep)
    goal_id = _personal_goal(db_session, [target])
    _publish(db_session, prompt_id="prompt-target", node_id=target, goal_id=goal_id)
    db_session.commit()

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)

    assert selection.prompt_id is None
    assert selection.blocked_topic_id == target
    assert selection.blocked_topic_title == "Target topic"
    assert selection.blocking_topic_id == mid
    assert selection.blocking_topic_title == "Middle prerequisite"


def test_promptless_prerequisite_does_not_hide_sibling_prerequisite_with_prompt(
    db_session: Session,
) -> None:
    """An unmastered sibling prerequisite with a published prompt is preferred over a promptless one."""
    _ensure_learner(db_session)
    target = _node(db_session, "Target topic")
    promptless_prereq = _node(db_session, "Promptless prerequisite")
    published_prereq = _node(db_session, "Published prerequisite")
    _edge(db_session, target, promptless_prereq)
    _edge(db_session, target, published_prereq)
    goal_id = _personal_goal(db_session, [target])
    _publish(
        db_session,
        prompt_id="prompt-published-prereq",
        node_id=published_prereq,
        goal_id=goal_id,
    )
    _publish(db_session, prompt_id="prompt-target", node_id=target, goal_id=goal_id)
    db_session.commit()

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)

    assert selection.prompt_id == "prompt-published-prereq"
    assert selection.blocked_topic_id == target
    assert selection.blocking_topic_id == published_prereq


def test_blocked_promptless_target_allows_unblocked_sibling_target_in_same_goal(
    db_session: Session,
) -> None:
    """A promptless blocker on one goal target skips that target rather than offering it."""
    _ensure_learner(db_session)
    blocked_target = _node(db_session, "Blocked target")
    promptless_prereq = _node(db_session, "Promptless prerequisite")
    ready_target = _node(db_session, "Ready target")
    _edge(db_session, blocked_target, promptless_prereq)
    goal_id = _personal_goal(db_session, [blocked_target, ready_target])
    _publish(
        db_session,
        prompt_id="prompt-blocked-target",
        node_id=blocked_target,
        goal_id=goal_id,
    )
    _publish(
        db_session,
        prompt_id="prompt-ready-target",
        node_id=ready_target,
        goal_id=goal_id,
    )
    db_session.commit()

    selection = select_next_practice_prompt(db_session, learner_id="learner-1", goal_id=goal_id)

    assert selection.prompt_id == "prompt-ready-target"
    assert selection.blocked_topic_id is None
    assert selection.blocking_topic_id is None
