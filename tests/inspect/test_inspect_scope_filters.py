"""Inspect overview scope filtering coverage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import lms.auth.models  # noqa: F401
import lms.evidence.models  # noqa: F401
import lms.graphs.models  # noqa: F401
import lms.learners.models  # noqa: F401
import lms.prompts.models  # noqa: F401
import lms.scheduling.models  # noqa: F401
import lms.sources.models  # noqa: F401
from lms.api.inspect import learner_overview_route
from lms.auth.models import User
from lms.db.base import Base
from lms.evidence.repository import create_evidence_record
from lms.graphs.models import KnowledgeNode
from lms.learners.models import Learner, LearningGoal
from lms.prompts.models import Prompt
from lms.scheduling.models import ReviewQueueItem, SchedulerDecision
from lms.settings import Settings
from lms.sources.models import SourceReference
from lms.sources.repository import create_source_reference, scan_source_references

OTHER_SCOPE = {"personal": "institutional", "institutional": "personal"}


def _learner() -> Learner:
    return Learner(
        id="learner-overview",
        display_name="Overview Learner",
        user=User(username="overview-owner", display_name="Overview Owner"),
    )


def test_overview_honors_ownership_scope_for_every_panel() -> None:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    session: Session = session_factory()
    try:
        node_personal = KnowledgeNode(
            id="node-personal-overview",
            title="Personal Overview Node",
            knowledge_type="factual",
            ownership_scope="personal",
        )
        node_institutional = KnowledgeNode(
            id="node-institutional-overview",
            title="Institutional Overview Node",
            knowledge_type="factual",
            ownership_scope="institutional",
        )
        goal_personal = LearningGoal(
            id="goal-personal-overview",
            learner_id="learner-overview",
            title="Personal Goal",
            knowledge_type="factual",
            ownership_scope="personal",
        )
        goal_institutional = LearningGoal(
            id="goal-institutional-overview",
            learner_id="learner-overview",
            title="Institutional Goal",
            knowledge_type="factual",
            ownership_scope="institutional",
        )
        source_personal = SourceReference(
            id="source-personal-overview",
            source_type="internal-note",
            stable_locator="notes://personal",
            content_hash="a" * 64,
            source_visibility="public",
            drift_status="current",
        )
        source_institutional = SourceReference(
            id="source-institutional-overview",
            source_type="internal-note",
            stable_locator="notes://institutional",
            content_hash="b" * 64,
            source_visibility="public",
            drift_status="current",
        )
        source_unlinked = SourceReference(
            id="source-unlinked-overview",
            source_type="internal-note",
            stable_locator="notes://unlinked",
            content_hash="c" * 64,
            source_visibility="public",
            drift_status="current",
        )
        draft_sources = [
            SourceReference(
                id=f"source-{scope}-draft",
                source_type="internal-note",
                stable_locator=f"notes://{scope}-draft",
                content_hash="d" * 64,
                source_visibility="local-only",
                drift_status="stale",
            )
            for scope in OTHER_SCOPE
        ]
        draft_nodes = [
            KnowledgeNode(
                id=f"node-{scope}-draft",
                title=f"Draft {scope} node without prompts",
                knowledge_type="factual",
                ownership_scope=scope,
                status="draft",
                source_reference_id=f"source-{scope}-draft",
            )
            for scope in OTHER_SCOPE
        ]
        prompt_personal = Prompt(
            id="prompt-personal-overview",
            target_node_id=node_personal.id,
            learning_goal_id=goal_personal.id,
            knowledge_type="factual",
            intended_cognitive_action="recall",
            demand_level="medium",
            expected_answer_form="short-text",
            status="draft",
            authoring_method="human-authored",
            authoring_actor="author-1",
        )
        prompt_institutional = Prompt(
            id="prompt-institutional-overview",
            target_node_id=node_institutional.id,
            learning_goal_id=goal_institutional.id,
            knowledge_type="factual",
            intended_cognitive_action="recall",
            demand_level="medium",
            expected_answer_form="short-text",
            status="draft",
            authoring_method="human-authored",
            authoring_actor="author-2",
        )
        prompt_personal.source_references.append(source_personal)
        prompt_institutional.source_references.append(source_institutional)
        due_at = datetime(2026, 5, 31, 15, 0, tzinfo=UTC)
        queue_personal = ReviewQueueItem(
            learner_id="learner-overview",
            knowledge_node_id=node_personal.id,
            reason_code="due-review",
            reason_explanation="Personal review due.",
            due_at=due_at,
            priority=0.9,
            status="pending",
            decision_log={"scope": "personal"},
        )
        queue_institutional = ReviewQueueItem(
            learner_id="learner-overview",
            knowledge_node_id=node_institutional.id,
            reason_code="remediation",
            reason_explanation="Institutional remediation due.",
            due_at=due_at,
            priority=0.8,
            status="pending",
            decision_log={"scope": "institutional"},
        )
        decision_personal = SchedulerDecision(
            learner_id="learner-overview",
            knowledge_node_id=node_personal.id,
            reason_code="due-review",
            decision_rationale="Personal cadence selected.",
            policy_version="2026.05",
            knowledge_type="factual",
            ownership_scope="personal",
            support_level="none",
            decision_log={"scope": "personal"},
        )
        decision_institutional = SchedulerDecision(
            learner_id="learner-overview",
            knowledge_node_id=node_institutional.id,
            reason_code="remediation",
            decision_rationale="Institutional remediation selected.",
            policy_version="2026.05",
            knowledge_type="factual",
            ownership_scope="institutional",
            support_level="hint",
            decision_log={"scope": "institutional"},
        )
        session.add(_learner())
        session.flush()
        session.add_all(
            [
                node_personal,
                node_institutional,
                goal_personal,
                goal_institutional,
                source_personal,
                source_institutional,
                source_unlinked,
                *draft_sources,
                prompt_personal,
                prompt_institutional,
                queue_personal,
                queue_institutional,
                decision_personal,
                decision_institutional,
            ]
        )
        session.flush()
        session.add_all(draft_nodes)
        session.flush()
        for node in (node_personal, node_institutional):
            create_evidence_record(
                session,
                learner_id="learner-overview",
                knowledge_node_id=node.id,
                confidence_rating=5,
                correctness=node.ownership_scope == "personal",
            )
        session.commit()

        personal_payload = learner_overview_route(
            "learner-overview",
            session,
            current_user=User(
                username="local-inspect", display_name="Local Inspect", is_local=True
            ),
            settings=Settings(auth_required=False),
            ownership_scope="personal",
        )
        institutional_payload = learner_overview_route(
            "learner-overview",
            session,
            current_user=User(
                username="local-inspect", display_name="Local Inspect", is_local=True
            ),
            settings=Settings(auth_required=False),
            ownership_scope="institutional",
        )

        for scope, payload in (
            ("personal", personal_payload),
            ("institutional", institutional_payload),
        ):
            assert {r["knowledge_node_id"] for r in payload["recent_evidence"]} == {
                "node-" + scope + "-overview"
            }
            assert {r["knowledge_node_id"] for r in payload["mastery"]} == {
                "node-" + scope + "-overview"
            }
            assert payload["calibration"]["sample_size"] == 1
            assert payload["calibration"]["buckets"][0]["observed_accuracy"] == (
                1.0 if scope == "personal" else 0.0
            )
            assert {event["knowledge_node_id"] for event in payload["scheduler"]["events"]} == {
                "node-" + scope + "-overview"
            }
            assert {
                decision["knowledge_node_id"] for decision in payload["scheduler"]["decisions"]
            } == {"node-" + scope + "-overview"}
            assert payload["scheduler"]["ownership_scope"] == scope
        assert {row["id"] for row in personal_payload["prompt_provenance"]} == {
            "prompt-personal-overview"
        }
        assert {row["id"] for row in institutional_payload["prompt_provenance"]} == {
            "prompt-institutional-overview"
        }
        assert {row["id"] for row in personal_payload["source_drift"]} == {
            "source-personal-overview",
            "source-personal-draft",
            "source-unlinked-overview",
        }
        assert {row["id"] for row in institutional_payload["source_drift"]} == {
            "source-institutional-overview",
            "source-institutional-draft",
            "source-unlinked-overview",
        }
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


def _source_drift(session: Session, scope: str) -> list[dict[str, Any]]:
    payload = learner_overview_route(
        "learner-overview",
        session,
        current_user=User(username="local-inspect", display_name="Local Inspect", is_local=True),
        settings=Settings(auth_required=False),
        ownership_scope=scope,
    )
    rows: list[dict[str, Any]] = payload["source_drift"]
    return rows


def _node(scope: str, source_id: str | None = None) -> KnowledgeNode:
    return KnowledgeNode(
        title=f"{scope} node",
        knowledge_type="factual",
        ownership_scope=scope,
        status="draft",
        source_reference_id=source_id,
    )


def _source(source_id: str, captured_at: datetime | None = None) -> SourceReference:
    return SourceReference(
        id=source_id,
        source_type="internal-note",
        stable_locator=f"note://{source_id}",
        content_hash="a" * 64,
        captured_at=captured_at or datetime(2026, 5, 1, tzinfo=UTC),
    )


def _link_prompt(session: Session, source: SourceReference, scope: str) -> None:
    """Link ``source`` to ``scope`` through a prompt only."""
    session.add(_learner())
    session.flush()
    node = _node(scope)
    goal = LearningGoal(
        learner_id="learner-overview",
        title=f"{scope} goal",
        knowledge_type="factual",
        ownership_scope=scope,
    )
    session.add_all([node, goal])
    session.flush()
    session.add(
        Prompt(
            target_node_id=node.id,
            learning_goal_id=goal.id,
            knowledge_type="factual",
            intended_cognitive_action="recall",
            demand_level="medium",
            expected_answer_form="short-text",
            status="draft",
            authoring_method="human-authored",
            authoring_actor="author-1",
            source_references=[source],
        )
    )


@pytest.mark.parametrize("scope", ["institutional", "personal"])
def test_stale_source_linked_only_to_node_stays_in_node_scope(
    db_session: Session, scope: str
) -> None:
    """A changed note attached to a prompt-less node shows only in that node's scope."""
    reference = create_source_reference(
        db_session,
        source_type="internal-note",
        stable_locator="note://research/calibration",
        content="original note body",
        actor_id="user:alice",
    )
    db_session.flush()
    db_session.add(_node(scope, reference.id))
    db_session.commit()
    summary = scan_source_references(
        db_session,
        actor_id="system:test",
        note_resolver=lambda ref: "changed note body",
    )
    db_session.commit()
    assert summary.stale == 1

    assert _source_drift(db_session, OTHER_SCOPE[scope]) == []
    assert _source_drift(db_session, scope) == [
        {
            "id": reference.id,
            "source_type": "internal-note",
            "drift_status": "stale",
            "source_visibility": reference.source_visibility,
        }
    ]


@pytest.mark.parametrize("scope", ["personal", "institutional"])
def test_out_of_scope_sources_do_not_crowd_out_in_scope_rows(
    db_session: Session, scope: str
) -> None:
    """The 25-row limit applies after scoping, newest in-scope rows first."""
    base = datetime(2026, 5, 1, tzinfo=UTC)
    in_scope = [_source(f"in-{i:02}", base + timedelta(minutes=i)) for i in range(27)]
    out_of_scope = [_source(f"out-{i:02}", base + timedelta(days=1, minutes=i)) for i in range(30)]
    db_session.add_all([*in_scope, *out_of_scope])
    db_session.flush()
    db_session.add_all(_node(scope, source.id) for source in in_scope)
    db_session.add_all(_node(OTHER_SCOPE[scope], source.id) for source in out_of_scope)
    db_session.commit()

    assert [row["id"] for row in _source_drift(db_session, scope)] == [
        f"in-{i:02}" for i in range(26, 1, -1)
    ]


@pytest.mark.parametrize("prompt_scope", [None, "personal", "institutional"])
def test_dual_scope_source_is_listed_once_per_panel(
    db_session: Session, prompt_scope: str | None
) -> None:
    """Links in both scopes, repeated or of mixed kinds, yield one row per panel."""
    source = _source("source-dual")
    db_session.add(source)
    db_session.flush()
    if prompt_scope is None:
        node_scopes = ["personal", "personal", "institutional", "institutional"]
    else:
        _link_prompt(db_session, source, prompt_scope)
        node_scopes = [OTHER_SCOPE[prompt_scope]]
    db_session.add_all(_node(scope, source.id) for scope in node_scopes)
    db_session.commit()

    for scope in OTHER_SCOPE:
        assert [row["id"] for row in _source_drift(db_session, scope)] == ["source-dual"]
