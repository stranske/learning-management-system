"""Tests for ``lms demo run`` — the real-persistence Minimum Demo path (#181).

These tests verify two properties the issue spec calls out explicitly:

1. The seed writes real rows through the actual repository writers, not the
   smoke fixture's hard-coded dataclasses. We assert this by querying the
   persistence layer via ``select(...)`` and matching the issue's count
   thresholds (≥10 source references, ≥30 prompts, ≥1 attempt+evidence per
   prompt, ≥4 distinct REASON_CODES).

2. The printed summary numbers equal the DB query results — proving no
   hard-coded tuples leak into the live path. We do this by running the
   seed, then by comparing the live summary's field values against direct
   ``select(count(...))`` queries against the same session.
"""

from __future__ import annotations

import sys
from collections.abc import Generator
from dataclasses import replace

import pytest
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

# Register all model modules so Base.metadata.create_all picks them up.
import lms.__main__ as lms_main
import lms.audit.models  # noqa: F401
import lms.cases.models  # noqa: F401
import lms.competencies.models  # noqa: F401
import lms.db.session as lms_db_session
import lms.evidence.models  # noqa: F401
import lms.feedback.models  # noqa: F401
import lms.graphs.models  # noqa: F401
import lms.learners.models  # noqa: F401
import lms.llm.models  # noqa: F401
import lms.llm.proposals  # noqa: F401
import lms.prompts.models  # noqa: F401
import lms.scheduling.models  # noqa: F401
import lms.sources.models  # noqa: F401
from lms.__main__ import main
from lms.auth.repository import LOCAL_DEV_USERNAME
from lms.db.base import Base
from lms.demo import (
    DemoOwnerSliceSelection,
    compute_live_demo_summary,
    compute_owner_slice_demo_status,
    render_live_demo_summary,
)
from lms.demo_seed import (
    SEED_NOTE_COUNT,
    SEED_PROMPT_COUNT,
    SEED_REASON_CODES,
    is_synthetic_demo_seed_source_reference,
    seed_minimum_demo,
    seed_minimum_demo_status_fixture,
)
from lms.evidence.models import Attempt, EvidenceRecord
from lms.evidence.repository import create_attempt
from lms.graphs.models import KnowledgeNode
from lms.learners.models import LearningGoal
from lms.llm.models import LLMSession
from lms.prompts.models import Prompt
from lms.prompts.repository import create_prompt, publish_prompt
from lms.scheduling.models import ReviewQueueItem
from lms.sources.models import SourceReference


@pytest.fixture
def demo_session() -> Generator[Session]:
    """An in-memory SQLite session with the full schema applied."""
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False
    )
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_demo_run_writes_real_rows_through_repositories(demo_session: Session) -> None:
    """The seeder produces real rows that meet the issue's count thresholds."""
    result = seed_minimum_demo(demo_session)
    demo_session.commit()

    # Issue acceptance criterion: ≥10 source references.
    source_count = demo_session.scalar(select(func.count(SourceReference.id))) or 0
    assert source_count >= 10, source_count
    assert source_count == SEED_NOTE_COUNT, "seed dimensions drifted"

    # ≥30 prompts.
    prompt_count = demo_session.scalar(select(func.count(Prompt.id))) or 0
    assert prompt_count >= 30, prompt_count
    assert prompt_count == SEED_PROMPT_COUNT, "seed dimensions drifted"

    # ≥1 attempt + ≥1 evidence per prompt.
    attempt_count = demo_session.scalar(select(func.count(Attempt.id))) or 0
    evidence_count = demo_session.scalar(select(func.count(EvidenceRecord.id))) or 0
    assert attempt_count >= prompt_count, (attempt_count, prompt_count)
    assert evidence_count >= prompt_count, (evidence_count, prompt_count)
    # Stronger: exactly one attempt + one evidence per prompt in the seeder.
    assert attempt_count == prompt_count
    assert evidence_count == prompt_count

    # All seeded reason codes are present and they're valid DB codes.
    codes_rows = demo_session.execute(
        select(ReviewQueueItem.reason_code).distinct().order_by(ReviewQueueItem.reason_code)
    ).all()
    codes = {row[0] for row in codes_rows}
    # The issue lists conceptual codes (some from the smoke fixture's fake
    # vocabulary). We assert the production-schema equivalents: each of the
    # four codes seeded by demo_seed.SEED_REASON_CODES must be present.
    for code in SEED_REASON_CODES:
        assert code in codes, f"missing reason code: {code}"
    assert len(codes) >= 4

    # SeedResult bookkeeping matches.
    assert len(result.source_reference_ids) == SEED_NOTE_COUNT
    assert len(result.prompt_ids) == SEED_PROMPT_COUNT
    assert len(result.attempt_ids) == SEED_PROMPT_COUNT
    assert len(result.evidence_record_ids) == SEED_PROMPT_COUNT
    assert len(result.review_queue_item_ids) == len(SEED_REASON_CODES)
    assert len(result.llm_session_ids) >= 1


def test_demo_run_summary_counts_match_direct_db_queries(demo_session: Session) -> None:
    """The printed live summary equals what the DB actually holds — no hardcoded tuples."""
    seed_minimum_demo(demo_session)
    demo_session.commit()

    summary = compute_live_demo_summary(demo_session)

    # Each summary field must equal a fresh count() query against the same DB.
    assert summary.source_reference_count == (
        demo_session.scalar(select(func.count(SourceReference.id))) or 0
    )
    assert summary.prompt_count == (demo_session.scalar(select(func.count(Prompt.id))) or 0)
    assert summary.attempt_count == (demo_session.scalar(select(func.count(Attempt.id))) or 0)
    assert summary.evidence_record_count == (
        demo_session.scalar(select(func.count(EvidenceRecord.id))) or 0
    )

    distinct_codes = sorted(
        row[0] for row in demo_session.execute(select(ReviewQueueItem.reason_code).distinct()).all()
    )
    assert summary.review_reason_codes == tuple(distinct_codes)

    inspect_count = demo_session.scalar(
        select(func.count(func.distinct(EvidenceRecord.knowledge_node_id)))
    )
    assert summary.inspect_row_count == (inspect_count or 0)

    coach_count = demo_session.scalar(
        select(func.count(LLMSession.id)).where(LLMSession.mode == "study-coach")
    )
    assert summary.study_coach_session_count == (coach_count or 0)

    cost_total = demo_session.scalar(
        select(func.coalesce(func.sum(LLMSession.cost_micro_usd), 0)).where(
            LLMSession.mode == "study-coach"
        )
    )
    assert summary.daily_cost_micro_usd == int(cost_total or 0)


def test_demo_run_summary_renders_in_smoke_compatible_format(demo_session: Session) -> None:
    """The live renderer's line shape matches the smoke renderer (one entry per requirement)."""
    seed_minimum_demo(demo_session)
    demo_session.commit()

    summary = compute_live_demo_summary(demo_session)
    rendered = render_live_demo_summary(summary)

    # The header explicitly distinguishes ``run`` from ``smoke`` so log
    # consumers can tell which path produced the output.
    assert rendered.startswith("minimum demo run: ok")
    # Every required count line is present.
    expected_count_keys = (
        "notes=",
        "prompts=",
        "attempts=",
        "evidence_rows=",
        "review_queue_reason_codes=",
        "inspect_rows=",
        "study_coach_sessions=",
        "daily_cost_micro_usd=",
    )
    for key in expected_count_keys:
        assert key in rendered, f"missing line for {key}"

    # And the numeric values must match the summary dataclass (so the
    # renderer can't sneak in a constant).
    assert f"notes={summary.source_reference_count}" in rendered
    assert f"prompts={summary.prompt_count}" in rendered
    assert f"attempts={summary.attempt_count}" in rendered
    assert f"evidence_rows={summary.evidence_record_count}" in rendered
    assert f"inspect_rows={summary.inspect_row_count}" in rendered
    assert f"study_coach_sessions={summary.study_coach_session_count}" in rendered
    assert f"daily_cost_micro_usd={summary.daily_cost_micro_usd}" in rendered


def test_demo_run_evidence_rows_each_have_a_knowledge_node(demo_session: Session) -> None:
    """Inspect mastery sits on knowledge_node_id — each evidence row must populate it.

    This guards a wiring property: if the seeder ever stops passing
    ``knowledge_node_id`` to ``create_attempt(... evidence=...)``, the Inspect
    surface would see zero rows even though ``EvidenceRecord`` rows exist.
    """
    seed_minimum_demo(demo_session)
    demo_session.commit()

    rows = demo_session.execute(select(EvidenceRecord.id, EvidenceRecord.knowledge_node_id)).all()
    assert len(rows) > 0
    for evidence_id, node_id in rows:
        assert node_id, f"evidence {evidence_id} missing knowledge_node_id"


@pytest.mark.parametrize("descending", [True, False], ids=["descending", "ascending"])
def test_weekly_review_report_verifiable_minimum_demo_evidence_for_a_selected_owner_slice(
    demo_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    descending: bool,
) -> None:
    """Owner slice status counts durable links and ignores seed noise (issue #913)."""
    fixture = seed_minimum_demo_status_fixture(demo_session)
    demo_session.commit()

    # Exercise both selection orders with randomly generated topic IDs.
    selected_verified_topic_ids = tuple(sorted(fixture.verified_topic_ids, reverse=descending))
    missing_topic_id = "missing-owner-slice-topic"
    distinct_topic_ids = (
        *selected_verified_topic_ids,
        fixture.ambiguous_topic_id,
        missing_topic_id,
        fixture.other_topic_id,
        fixture.unlinked_topic_id,
        fixture.seed_topic_id,
    )
    selection = DemoOwnerSliceSelection(
        owner_username=fixture.owner_username,
        topic_ids=(*distinct_topic_ids, fixture.ambiguous_topic_id),
        source_reference_ids=(
            *fixture.verified_source_reference_ids,
            fixture.ambiguous_source_reference_id,
            fixture.other_source_reference_id,
            fixture.seed_source_reference_id,
        ),
    )

    status = compute_owner_slice_demo_status(demo_session, selection)
    assert status.learner_id == fixture.learner_id

    by_key = {row.key: row for row in status.criteria}
    notes = by_key["1_import_notes"]
    prompts = by_key["2_retrieval_prompts"]
    attempts = by_key["3_attempts_and_evidence"]
    review = by_key["4_review_queue_and_inspect"]
    coach = by_key["5_study_coach_sessions"]

    assert notes.verified_count == 3
    assert notes.selected_count == 6
    assert notes.ambiguous_ids == (fixture.ambiguous_source_reference_id,)
    # The selected foreign source is the only not_owned_sources entry.
    assert notes.missing_ids == (fixture.other_source_reference_id,)
    assert notes.excluded_seed_count == 1

    assert prompts.verified_count == 6
    assert prompts.selected_count == 9
    assert prompts.ambiguous_ids == (fixture.ambiguous_topic_id,)
    assert prompts.excluded_seed_count == 1
    assert prompts.missing_ids == (
        missing_topic_id,
        fixture.other_topic_id,
        fixture.unlinked_topic_id,
        fixture.promptless_topic_id,
    )

    assert attempts.verified_count == 5
    assert attempts.selected_count == 6
    assert attempts.missing_ids == (fixture.cross_topic_prompt_id,)

    assert review.verified_count == 2
    assert review.selected_count == 3
    assert coach.verified_count == 0
    assert coach.selected_count == len(distinct_topic_ids)
    assert coach.missing_ids == distinct_topic_ids

    seed_source_count = demo_session.scalar(
        select(func.count(SourceReference.id)).where(
            SourceReference.stable_locator.startswith("docs/demo/topic-")
        )
    )
    assert (seed_source_count or 0) >= SEED_NOTE_COUNT
    assert notes.verified_count < (seed_source_count or 0)

    other_attempt_count = demo_session.scalar(
        select(func.count(Attempt.id)).where(Attempt.learner_id != fixture.learner_id)
    )
    total_attempt_count = demo_session.scalar(select(func.count(Attempt.id))) or 0
    assert (other_attempt_count or 0) >= 1
    assert attempts.verified_count < total_attempt_count

    for source in demo_session.scalars(select(SourceReference)).all():
        if is_synthetic_demo_seed_source_reference(source):
            assert source.id not in notes.missing_ids

    bind = demo_session.get_bind()
    demo_session.rollback()

    def persisted_row_counts() -> dict[str, int]:
        with Session(bind) as session:
            return {
                table.name: session.scalar(select(func.count()).select_from(table)) or 0
                for table in Base.metadata.tables.values()
            }

    row_counts_before = persisted_row_counts()
    monkeypatch.setattr(lms_db_session, "get_engine", lambda: bind)
    argv = ["lms", "demo", "status", "--owner", fixture.owner_username]
    for topic_id in selection.topic_ids:
        argv.extend(("--topic", topic_id))
    for source_id in selection.source_reference_ids:
        argv.extend(("--source", source_id))
    monkeypatch.setattr("sys.argv", argv)
    lms_main.main()
    rendered = capsys.readouterr().out

    assert persisted_row_counts() == row_counts_before
    assert rendered.startswith("minimum demo status: ok")
    assert f"owner={fixture.owner_username}" in rendered
    assert "manual_viewing=owner checks review queue reason codes and Inspect mastery" in rendered
    assert "retention_protocol=manual" in rendered
    assert "docs/handoff/demo-retention-protocol.md" in rendered
    lines = rendered.splitlines()
    assert (
        f"- 1_import_notes: verified=3/6 excluded_seed=1 "
        f"missing={fixture.other_source_reference_id} ambiguous={fixture.ambiguous_source_reference_id}"
    ) in lines
    assert (
        f"- 2_retrieval_prompts: verified=6/9 excluded_seed=1 "
        f"missing={missing_topic_id},{fixture.other_topic_id},{fixture.unlinked_topic_id},"
        f"{fixture.promptless_topic_id} ambiguous={fixture.ambiguous_topic_id}"
    ) in lines
    assert (
        f"- 3_attempts_and_evidence: verified=5/6 excluded_seed=0 "
        f"missing={fixture.cross_topic_prompt_id} ambiguous=-"
    ) in lines
    assert (
        f"- 5_study_coach_sessions: verified=0/{len(distinct_topic_ids)} "
        f"excluded_seed=0 missing={','.join(distinct_topic_ids)} ambiguous=-"
    ) in lines
    assert (
        "- 5_study_coach_sessions_note: learner-scoped sessions are not "
        "attributable to selected topics"
    ) in lines

    other_learner_id = demo_session.scalar(
        select(LearningGoal.learner_id)
        .join(Prompt)
        .where(Prompt.target_node_id == fixture.other_topic_id)
    )
    missing_prompt = demo_session.get(Prompt, attempts.missing_ids[0])
    assert other_learner_id is not None and other_learner_id != fixture.learner_id
    assert missing_prompt is not None
    create_attempt(
        demo_session,
        learner_id=other_learner_id,
        prompt_id=missing_prompt.id,
        response_text="Cross-owner response on a selected prompt.",
        feedback={},
        evidence={
            "knowledge_node_id": missing_prompt.target_node_id,
            "correctness": True,
            "knowledge_type": missing_prompt.knowledge_type,
            "demand_level": missing_prompt.demand_level,
        },
    )
    demo_session.commit()
    assert compute_owner_slice_demo_status(demo_session, selection).criteria[2] == attempts

    for model in (ReviewQueueItem, EvidenceRecord):
        demo_session.execute(
            delete(model).where(
                model.learner_id == fixture.learner_id,
                model.knowledge_node_id.in_(fixture.verified_topic_ids),
            )
        )
    demo_session.flush()

    for topic_ids in (
        selected_verified_topic_ids,
        tuple(reversed(selected_verified_topic_ids)),
    ):
        missing_review = compute_owner_slice_demo_status(
            demo_session, replace(selection, topic_ids=topic_ids)
        ).criteria[3]
        assert missing_review.selected_count == 3
        assert missing_review.verified_count == 0
        assert missing_review.missing_ids == topic_ids


def test_demo_status_study_coach_missing_ids_follow_topic_selection_order(
    demo_session: Session,
) -> None:
    """Criterion 5 must list missing study-coach topics in ``topic_ids`` order."""
    fixture = seed_minimum_demo_status_fixture(demo_session)
    demo_session.commit()

    for topic_ids in (fixture.verified_topic_ids, tuple(reversed(fixture.verified_topic_ids))):
        status = compute_owner_slice_demo_status(
            demo_session,
            DemoOwnerSliceSelection(
                owner_username=fixture.owner_username,
                topic_ids=topic_ids,
                source_reference_ids=fixture.verified_source_reference_ids,
            ),
        )
        assert status.criteria[4].missing_ids == topic_ids


def test_demo_status_verified_topics_without_published_prompt_follow_topic_order(
    demo_session: Session,
) -> None:
    """Criterion 2 must list topics without published prompts in ``topic_ids`` order."""
    fixture = seed_minimum_demo_status_fixture(demo_session)
    for prompt in demo_session.scalars(
        select(Prompt).where(Prompt.target_node_id.in_(fixture.verified_topic_ids))
    ):
        prompt.status = "draft"
    demo_session.commit()

    for topic_ids in (fixture.verified_topic_ids, tuple(reversed(fixture.verified_topic_ids))):
        status = compute_owner_slice_demo_status(
            demo_session,
            DemoOwnerSliceSelection(
                owner_username=fixture.owner_username,
                topic_ids=topic_ids,
                source_reference_ids=fixture.verified_source_reference_ids,
            ),
        )
        assert status.criteria[1].missing_ids == topic_ids


def test_demo_status_excludes_selected_seed_records_with_custom_actor(
    demo_session: Session,
) -> None:
    seed = seed_minimum_demo(demo_session, actor_id="custom:seed-actor")
    demo_session.commit()

    status = compute_owner_slice_demo_status(
        demo_session,
        DemoOwnerSliceSelection(
            owner_username=LOCAL_DEV_USERNAME,
            topic_ids=seed.node_ids,
            source_reference_ids=seed.source_reference_ids,
        ),
    )

    assert status.learner_id == seed.learner_id
    assert status.criteria[0].excluded_seed_count == len(seed.source_reference_ids) > 0
    assert status.criteria[1].excluded_seed_count == len(seed.node_ids) > 0
    assert all(criterion.verified_count == 0 for criterion in status.criteria)


def test_demo_status_scopes_topics_and_prompts_to_the_personal_owner_slice(
    demo_session: Session,
) -> None:
    fixture = seed_minimum_demo_status_fixture(demo_session)
    personal_topic_id, institutional_topic_id, promptless_topic_id = fixture.verified_topic_ids
    personal_source_id, institutional_source_id, _ = fixture.verified_source_reference_ids
    personal_topic = demo_session.get(KnowledgeNode, personal_topic_id)
    institutional_topic = demo_session.get(KnowledgeNode, institutional_topic_id)
    other_goal = demo_session.scalar(
        select(LearningGoal).join(Prompt).where(Prompt.target_node_id == fixture.other_topic_id)
    )
    assert personal_topic is not None and institutional_topic is not None and other_goal is not None

    # Goal membership alone must not admit an institutional topic.
    institutional_topic.ownership_scope = "institutional"
    other_goal.target_nodes.append(personal_topic)
    demo_session.flush()
    other_prompt = create_prompt(
        demo_session,
        target_node_id=personal_topic_id,
        learning_goal_id=other_goal.id,
        knowledge_type="conceptual",
        intended_cognitive_action="recall",
        demand_level="medium",
        expected_answer_form="short-text",
        body="Other owner's prompt for the shared topic.",
        source_reference_ids=[personal_source_id],
        authoring_method="human-authored",
        authoring_actor="test:other-owner",
    )
    publish_prompt(demo_session, other_prompt, reviewing_actor="test:other-owner")
    demo_session.commit()

    status = compute_owner_slice_demo_status(
        demo_session,
        DemoOwnerSliceSelection(
            owner_username=fixture.owner_username,
            topic_ids=fixture.verified_topic_ids,
            source_reference_ids=fixture.verified_source_reference_ids,
        ),
    )

    notes, prompts, attempts, _, _ = status.criteria
    assert notes.verified_count == 2
    assert notes.missing_ids == (institutional_source_id,)
    assert prompts.verified_count == 3
    assert prompts.missing_ids == (institutional_topic_id, promptless_topic_id)
    assert attempts.selected_count == 3


def test_demo_status_cli_reports_manual_retention_without_writing(
    demo_session: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = seed_minimum_demo_status_fixture(demo_session)
    demo_session.commit()
    engine = demo_session.get_bind()
    monkeypatch.setattr("lms.db.session.get_engine", lambda: engine)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "lms",
            "demo",
            "status",
            "--owner",
            fixture.owner_username,
            "--topic",
            fixture.verified_topic_ids[0],
            "--source",
            fixture.verified_source_reference_ids[0],
        ],
    )

    def row_counts() -> dict[str, int | None]:
        return {
            table.name: demo_session.scalar(select(func.count()).select_from(table))
            for table in Base.metadata.sorted_tables
        }

    counts_before = row_counts()
    changes_before = demo_session.scalar(select(func.total_changes()))
    demo_session.commit()
    assert main() is None

    output = capsys.readouterr()
    assert output.out.startswith("minimum demo status: ok\n")
    assert f"owner={fixture.owner_username}\n" in output.out
    assert "retention_protocol=manual" in output.out
    assert "1_import_notes: verified=1/1" in output.out
    assert output.err == ""
    assert row_counts() == counts_before
    assert demo_session.scalar(select(func.total_changes())) == changes_before
