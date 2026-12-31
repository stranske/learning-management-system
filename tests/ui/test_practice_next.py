"""HTML contract tests for goal-directed practice-next selection.

Deliberate-break verification (2026-12-24): with ``_prerequisite_edges_for_node`` forced to
return ``[]`` in ``src/lms/scheduling/service.py``,
``test_blocked_topic_sends_the_learner_to_its_prerequisite`` fails (page offers the target
prompt, not the prerequisite; pytest exit 1). With edge traversal restored, the same test
passes (pytest exit 0).
``test_blocked_topic_requires_published_prerequisite_edges`` keeps that contract in CI.

<!-- deliberate-break: test=tests/ui/test_practice_next.py::test_blocked_topic_sends_the_learner_to_its_prerequisite test-file=tests/ui/test_practice_next.py break-file=src/lms/scheduling/service.py -->
"""

from __future__ import annotations

import re
from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from lms.auth.models import User
from lms.graphs.repository import create_knowledge_edge, create_knowledge_node
from lms.learners.models import Learner, LearningGoal
from lms.learners.repository import create_learning_goal
from lms.prompts.models import Prompt, PromptVersion
from lms.prompts.repository import publish_prompt
from lms.sources.models import SourceReference

PRACTICE_NEXT_PATH = "/app/learner/practice-next"
ATTEMPTS_PATH = "/app/learner/attempts"
SELF_GRADE_PATH = "/app/learner/attempts/self-grade"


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

    def _published_prompt(*, prompt_id: str, node_id: str, body: str) -> Prompt:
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
                PromptVersion(version_number=1, body=body, created_by="author-1"),
            ],
        )
        session.add(prompt)
        session.flush()
        publish_prompt(session, prompt, reviewing_actor="reviewer-1")
        return prompt

    prereq_prompt = _published_prompt(
        prompt_id="prompt-prereq",
        node_id=prereq.id,
        body="Explain the prerequisite.",
    )
    target_prompt = _published_prompt(
        prompt_id="prompt-target",
        node_id=target.id,
        body="Explain the target.",
    )
    session.commit()
    return {
        "goal_id": goal.id,
        "prereq_prompt_id": prereq_prompt.id,
        "target_prompt_id": target_prompt.id,
    }


class _AnchorCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)


def _attempt_prompt_ids(html: str) -> list[str]:
    """Return the prompt_id of every ``<a>`` that starts an attempt."""
    collector = _AnchorCollector()
    collector.feed(html)
    prompt_ids: list[str] = []
    for href in collector.hrefs:
        parsed = urlparse(href)
        query = parse_qs(parsed.query)
        if parsed.path == ATTEMPTS_PATH and "prompt_id" in query:
            prompt_ids.extend(query["prompt_id"])
    return prompt_ids


def _assert_blocked_prerequisite_practice_page(html: str, ids: dict[str, str]) -> None:
    assert _attempt_prompt_ids(html) == [ids["prereq_prompt_id"]]
    assert f'prompt_id={ids["prereq_prompt_id"]}' in html
    assert f'prompt_id={ids["target_prompt_id"]}' not in html
    assert "Prerequisite topic" in html
    assert "Target topic" in html


def test_blocked_topic_sends_the_learner_to_its_prerequisite(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        ids = _seed_prerequisite_goal(session)

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1&goal_id={ids['goal_id']}")

    assert response.status_code == 200
    _assert_blocked_prerequisite_practice_page(response.text, ids)


def test_practice_next_without_goal_id_uses_active_goals(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        ids = _seed_prerequisite_goal(session)

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1")

    assert response.status_code == 200
    _assert_blocked_prerequisite_practice_page(response.text, ids)


def test_blocked_topic_requires_published_prerequisite_edges(
    api_client: tuple[TestClient, sessionmaker[Session]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ignoring prerequisite edges violates the blocked-topic practice-next contract."""
    client, session_factory = api_client
    with session_factory() as session:
        ids = _seed_prerequisite_goal(session)
    monkeypatch.setattr(
        "lms.scheduling.service._prerequisite_edges_for_node",
        lambda *args, **kwargs: [],
    )

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1&goal_id={ids['goal_id']}")
    assert response.status_code == 200
    html = response.text
    with pytest.raises(AssertionError):
        _assert_blocked_prerequisite_practice_page(html, ids)
    assert f'prompt_id={ids["target_prompt_id"]}' in html
    assert f'prompt_id={ids["prereq_prompt_id"]}' not in html


def test_answer_changes_with_the_grade(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        ids = _seed_prerequisite_goal(session)

    def practice_html() -> str:
        response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1&goal_id={ids['goal_id']}")
        assert response.status_code == 200
        return response.text

    assert f'prompt_id={ids["prereq_prompt_id"]}' in practice_html()

    submitted = client.post(
        ATTEMPTS_PATH,
        data={
            "learner_id": "learner-1",
            "prompt_id": ids["prereq_prompt_id"],
            "response_text": "A first try.",
            "confidence_rating": "4",
        },
    )
    assert submitted.status_code == 200
    match = re.search(r'name="attempt_id" value="([^"]+)"', submitted.text)
    assert match is not None
    attempt_id = match.group(1)

    graded_incorrect = client.post(
        SELF_GRADE_PATH,
        data={"learner_id": "learner-1", "attempt_id": attempt_id, "grade": "incorrect"},
    )
    assert graded_incorrect.status_code == 200
    assert f'prompt_id={ids["prereq_prompt_id"]}' in practice_html()

    for _ in range(4):
        submitted = client.post(
            ATTEMPTS_PATH,
            data={
                "learner_id": "learner-1",
                "prompt_id": ids["prereq_prompt_id"],
                "response_text": "Correct recall.",
                "confidence_rating": "5",
            },
        )
        assert submitted.status_code == 200
        match = re.search(r'name="attempt_id" value="([^"]+)"', submitted.text)
        assert match is not None
        graded = client.post(
            SELF_GRADE_PATH,
            data={"learner_id": "learner-1", "attempt_id": match.group(1), "grade": "correct"},
        )
        assert graded.status_code == 200

    final_html = practice_html()
    assert f'prompt_id={ids["target_prompt_id"]}' in final_html
    assert f'prompt_id={ids["prereq_prompt_id"]}' not in final_html


def test_everything_mastered_offers_no_prompt(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    from lms.evidence.repository import create_evidence_record

    client, session_factory = api_client
    with session_factory() as session:
        ids = _seed_prerequisite_goal(session)
        goal = session.get(LearningGoal, ids["goal_id"])
        assert goal is not None
        for node in goal.target_nodes:
            for _ in range(6):
                create_evidence_record(
                    session,
                    learner_id="learner-1",
                    knowledge_node_id=node.id,
                    knowledge_type="conceptual",
                    normalized_score=1.0,
                    correctness=True,
                )
        session.commit()

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1&goal_id={ids['goal_id']}")

    assert response.status_code == 200
    html = response.text
    assert "mastered" in html.lower()
    assert "prompt_id=" not in html


def test_everything_mastered_without_goal_id_offers_no_prompt(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    from lms.evidence.repository import create_evidence_record

    client, session_factory = api_client
    with session_factory() as session:
        ids = _seed_prerequisite_goal(session)
        goal = session.get(LearningGoal, ids["goal_id"])
        assert goal is not None
        for node in goal.target_nodes:
            for _ in range(6):
                create_evidence_record(
                    session,
                    learner_id="learner-1",
                    knowledge_node_id=node.id,
                    knowledge_type="conceptual",
                    normalized_score=1.0,
                    correctness=True,
                )
        session.commit()

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1")

    assert response.status_code == 200
    html = response.text
    assert "mastered" in html.lower()
    assert "prompt_id=" not in html


def test_cannot_read_another_learners_goal(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        ids = _seed_prerequisite_goal(session)
        session.add(
            User(
                id="user-learner-2",
                username="learner-two",
                display_name="Learner Two",
            )
        )
        session.add(
            Learner(
                id="learner-2",
                user_id="user-learner-2",
                display_name="Learner Two",
            )
        )
        session.commit()

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-2&goal_id={ids['goal_id']}")

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_dashboard_links_to_practice_next(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, _session_factory = api_client
    response = client.get("/app/learner?learner_id=learner-1")

    assert response.status_code == 200
    html = response.text
    assert "/app/learner/practice-next?learner_id=learner-1" in html
    assert "Start or continue an attempt" in html


def _seed_learner(session: Session) -> None:
    if session.get(Learner, "learner-1") is None:
        session.add(User(id="user-learner-1", username="learner-one", display_name="Learner One"))
        session.add(Learner(id="learner-1", user_id="user-learner-1", display_name="Learner One"))
        session.flush()


def _seed_goal(
    session: Session,
    *,
    title: str,
    prompt_id: str | None,
    status: str = "active",
    mastered: bool = False,
    prerequisite_title: str | None = None,
) -> str:
    """Create a one-topic goal, optionally with a published prompt or mastered topic."""
    from lms.evidence.repository import create_evidence_record

    _seed_learner(session)
    node = create_knowledge_node(
        session,
        title=title,
        knowledge_type="conceptual",
        scope="personal",
        actor_id="author-1",
        status="published",
    )
    goal = create_learning_goal(
        session,
        learner_id="learner-1",
        title=title,
        knowledge_type="conceptual",
        target_node_ids=[node.id],
        ownership_scope="personal",
        status=status,
    )
    if prerequisite_title is not None:
        prerequisite = create_knowledge_node(
            session,
            title=prerequisite_title,
            knowledge_type="conceptual",
            scope="personal",
            actor_id="author-1",
            status="published",
        )
        create_knowledge_edge(
            session,
            source_node_id=node.id,
            target_node_id=prerequisite.id,
            edge_type="prerequisite",
            scope="personal",
            actor_id="author-1",
            status="published",
        )
    if prompt_id is not None:
        prompt = Prompt(
            id=prompt_id,
            target_node_id=node.id,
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
            versions=[PromptVersion(version_number=1, body=f"Explain {title}.", created_by="a")],
        )
        session.add(prompt)
        session.flush()
        publish_prompt(session, prompt, reviewing_actor="reviewer-1")
    if mastered:
        for _ in range(6):
            create_evidence_record(
                session,
                learner_id="learner-1",
                knowledge_node_id=node.id,
                knowledge_type="conceptual",
                normalized_score=1.0,
                correctness=True,
            )
    session.commit()
    return goal.id


def test_practice_next_without_goal_id_and_no_active_goals(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_learner(session)
        session.commit()

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1")

    assert response.status_code == 200
    assert "no active learning goals" in response.text.lower()
    assert _attempt_prompt_ids(response.text) == []


def test_practice_next_without_goal_id_ignores_inactive_goals(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_goal(session, title="Paused topic", prompt_id="prompt-paused", status="paused")
        _seed_goal(session, title="Archived topic", prompt_id="prompt-archived", status="archived")

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1")

    assert response.status_code == 200
    assert "no active learning goals" in response.text.lower()
    assert _attempt_prompt_ids(response.text) == []


def test_practice_next_without_goal_id_skips_mastered_first_goal(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        # Goals list newest first, so the mastered goal is considered first.
        _seed_goal(session, title="Open topic", prompt_id="prompt-open")
        _seed_goal(session, title="Mastered topic", prompt_id="prompt-mastered", mastered=True)

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1")

    assert response.status_code == 200
    assert _attempt_prompt_ids(response.text) == ["prompt-open"]


def test_practice_next_without_goal_id_skips_promptless_first_goal(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        _seed_goal(session, title="Open topic", prompt_id="prompt-open")
        _seed_goal(session, title="Promptless topic", prompt_id=None)

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1")

    assert response.status_code == 200
    assert _attempt_prompt_ids(response.text) == ["prompt-open"]


def test_draft_prerequisite_prompt_blocks_target_without_offering_target_link(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    """Changing only the prerequisite prompt to draft must keep the target blocked on Practice Next."""
    client, session_factory = api_client
    with session_factory() as session:
        ids = _seed_prerequisite_goal(session)
        prereq_prompt = session.get(Prompt, ids["prereq_prompt_id"])
        assert prereq_prompt is not None
        prereq_prompt.status = "draft"
        session.commit()

    for url in (
        f"{PRACTICE_NEXT_PATH}?learner_id=learner-1&goal_id={ids['goal_id']}",
        f"{PRACTICE_NEXT_PATH}?learner_id=learner-1",
    ):
        response = client.get(url)
        assert response.status_code == 200
        html = response.text
        assert _attempt_prompt_ids(html) == []
        assert f'prompt_id={ids["target_prompt_id"]}' not in html
        assert "Target topic" in html
        assert "Prerequisite topic" in html
        assert "blocked" in html.lower()


def _order_active_goals(session: Session, *, first_id: str, second_id: str) -> None:
    # The route lists active goals newest first.
    first = session.get_one(LearningGoal, first_id)
    second = session.get_one(LearningGoal, second_id)
    first.created_at = second.created_at + timedelta(days=1)
    session.commit()


def test_practice_next_without_goal_id_prefers_actionable_goal_over_blocked_first_goal(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        blocked_id = _seed_goal(
            session,
            title="Blocked topic",
            prompt_id="prompt-blocked-target",
            prerequisite_title="Promptless prerequisite",
        )
        actionable_id = _seed_goal(session, title="Open topic", prompt_id="prompt-open")
        _order_active_goals(session, first_id=blocked_id, second_id=actionable_id)

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1")

    assert response.status_code == 200
    assert _attempt_prompt_ids(response.text) == ["prompt-open"]
    assert "prompt-blocked-target" not in response.text


def test_practice_next_without_goal_id_shows_first_blocker_when_both_goals_are_blocked(
    api_client: tuple[TestClient, sessionmaker[Session]],
) -> None:
    client, session_factory = api_client
    with session_factory() as session:
        first_id = _seed_goal(
            session,
            title="First target topic",
            prompt_id="prompt-first-target",
            prerequisite_title="First prerequisite topic",
        )
        second_id = _seed_goal(
            session,
            title="Second target topic",
            prompt_id="prompt-second-target",
            prerequisite_title="Second prerequisite topic",
        )
        _order_active_goals(session, first_id=first_id, second_id=second_id)

    response = client.get(f"{PRACTICE_NEXT_PATH}?learner_id=learner-1")

    assert response.status_code == 200
    html = response.text
    assert "First target topic" in html
    assert "First prerequisite topic" in html
    assert "Second target topic" not in html
    assert "Second prerequisite topic" not in html
    assert _attempt_prompt_ids(html) == []
    assert "blocked" in html.lower()
