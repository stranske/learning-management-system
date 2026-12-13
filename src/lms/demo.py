"""Minimum Demo coverage fixtures and live-query reporting.

Two paths share this module:

- ``build_minimum_demo_smoke_summary`` returns hard-coded dataclasses for the
  CI-safe ``lms demo smoke`` command. No DB writes happen; this only proves
  the coverage matrix can be rendered without provider credentials or a
  30-day wait.
- ``compute_live_demo_summary`` (added 2026-05-30, issue #181) queries a real
  DB session that was first populated via :func:`lms.demo_seed.seed_minimum_demo`,
  so the Milestone-4 persistence wiring can be verified end-to-end. The live
  path is exposed via ``lms demo run``.

The two paths intentionally share the renderer line format so observers can
compare the same six-part coverage matrix across smoke vs. real-persistence
runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from lms.auth.repository import get_user_by_username
from lms.demo_seed import (
    is_synthetic_demo_seed_source_reference,
    source_attribution_flags,
)
from lms.evidence.models import Attempt, EvidenceRecord
from lms.graphs.models import KnowledgeNode
from lms.learners.models import LearningGoal, learning_goal_nodes
from lms.learners.repository import list_learners_for_user
from lms.llm.models import LLMSession
from lms.prompts.models import Prompt, prompt_source_references
from lms.scheduling.models import ReviewQueueItem
from lms.sources.models import SourceReference

DEMO_REQUIREMENTS: tuple[str, ...] = (
    "10 notes",
    "30 prompts",
    "attempts and evidence",
    "review queue reason codes",
    "Inspect mastery data",
    "study-coach sessions and cost summary",
)


@dataclass(frozen=True)
class DemoNote:
    """A seeded source note used by the CI-safe demo smoke path."""

    note_id: str
    topic: str
    stable_locator: str


@dataclass(frozen=True)
class DemoPrompt:
    """A source-cited retrieval prompt generated from a demo note."""

    prompt_id: str
    note_id: str
    cognitive_action: str
    source_locator: str


@dataclass(frozen=True)
class DemoAttempt:
    """A simulated learner attempt with calibration metadata."""

    attempt_id: str
    prompt_id: str
    confidence_rating: int
    elapsed_seconds: int


@dataclass(frozen=True)
class DemoEvidence:
    """A verbose evidence row produced from a simulated attempt."""

    evidence_id: str
    attempt_id: str
    normalized_score: float
    review_reason_code: str


@dataclass(frozen=True)
class DemoInspectRow:
    """Inspect-facing mastery and scheduler summary for one topic."""

    topic: str
    mastery_score: float
    reason_code: str


@dataclass(frozen=True)
class DemoLLMSession:
    """A fake-provider study-coach session with trace and cost metadata."""

    session_id: str
    topic: str
    mode: str
    trace_class: str
    cost_micro_usd: int


@dataclass(frozen=True)
class DemoSmokeSummary:
    """Aggregate counts emitted by the Minimum Demo smoke command."""

    notes: tuple[DemoNote, ...]
    prompts: tuple[DemoPrompt, ...]
    attempts: tuple[DemoAttempt, ...]
    evidence: tuple[DemoEvidence, ...]
    inspect_rows: tuple[DemoInspectRow, ...]
    llm_sessions: tuple[DemoLLMSession, ...]
    coverage_matrix: tuple[tuple[str, str], ...]

    @property
    def review_reason_codes(self) -> tuple[str, ...]:
        """Return the distinct scheduler reason codes represented in the smoke data."""
        return tuple(sorted({row.review_reason_code for row in self.evidence}))

    @property
    def daily_cost_micro_usd(self) -> int:
        """Return the fake-provider daily LLM cost total."""
        return sum(session.cost_micro_usd for session in self.llm_sessions)


def build_minimum_demo_smoke_summary() -> DemoSmokeSummary:
    """Build a deterministic, CI-safe Minimum Demo smoke summary.

    The smoke path intentionally uses local fake data. Its job is to prove that
    the six-part demo can be exercised without real provider credentials or the
    actual day-30 waiting period.
    """
    notes = tuple(
        DemoNote(
            note_id=f"note-{index:02d}",
            topic=f"Topic {index:02d}",
            stable_locator=f"docs/demo/minimum-demo.md#topic-{index:02d}",
        )
        for index in range(1, 11)
    )
    actions = ("recall", "explain", "apply")
    prompts = tuple(
        DemoPrompt(
            prompt_id=f"prompt-{note_index:02d}-{action}",
            note_id=note.note_id,
            cognitive_action=action,
            source_locator=note.stable_locator,
        )
        for note_index, note in enumerate(notes, start=1)
        for action in actions
    )
    attempts = tuple(
        DemoAttempt(
            attempt_id=f"attempt-{index:02d}",
            prompt_id=prompt.prompt_id,
            confidence_rating=(index % 5) + 1,
            elapsed_seconds=35 + index,
        )
        for index, prompt in enumerate(prompts, start=1)
    )
    reason_cycle = ("due-review", "remediation", "mixed-practice", "new-instruction")
    evidence = tuple(
        DemoEvidence(
            evidence_id=f"evidence-{index:02d}",
            attempt_id=attempt.attempt_id,
            normalized_score=0.55 + ((index % 5) * 0.08),
            review_reason_code=reason_cycle[(index - 1) % len(reason_cycle)],
        )
        for index, attempt in enumerate(attempts, start=1)
    )
    inspect_rows = tuple(
        DemoInspectRow(
            topic=note.topic,
            mastery_score=0.50 + (index * 0.035),
            reason_code=reason_cycle[(index - 1) % len(reason_cycle)],
        )
        for index, note in enumerate(notes, start=1)
    )
    llm_sessions = tuple(
        DemoLLMSession(
            session_id=f"llm-session-{index:02d}",
            topic=note.topic,
            mode="study-coach",
            trace_class="formative",
            cost_micro_usd=125 + index,
        )
        for index, note in enumerate(notes, start=1)
    )
    coverage_evidence = (
        "seeded DemoNote records with stable source locators",
        "three source-cited prompts per note",
        "one confidence-rated attempt and evidence row per prompt",
        "due-review, remediation, mixed-practice, new-instruction",
        "one Inspect mastery row per topic",
        "one fake-provider formative session per topic",
    )
    coverage_matrix = tuple(zip(DEMO_REQUIREMENTS, coverage_evidence, strict=True))
    return DemoSmokeSummary(
        notes=notes,
        prompts=prompts,
        attempts=attempts,
        evidence=evidence,
        inspect_rows=inspect_rows,
        llm_sessions=llm_sessions,
        coverage_matrix=coverage_matrix,
    )


def render_minimum_demo_smoke(summary: DemoSmokeSummary) -> str:
    """Render the Minimum Demo smoke summary for CLI output."""
    lines = [
        "minimum demo smoke: ok",
        f"notes={len(summary.notes)}",
        f"prompts={len(summary.prompts)}",
        f"attempts={len(summary.attempts)}",
        f"evidence_rows={len(summary.evidence)}",
        f"review_queue_reason_codes={','.join(summary.review_reason_codes)}",
        f"inspect_rows={len(summary.inspect_rows)}",
        f"study_coach_sessions={len(summary.llm_sessions)}",
        f"daily_cost_micro_usd={summary.daily_cost_micro_usd}",
        "coverage_matrix:",
    ]
    lines.extend(
        f"- {requirement}: {evidence}" for requirement, evidence in summary.coverage_matrix
    )
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# Live-query path (issue #181): the same coverage shape, sourced from DB rows.
# ----------------------------------------------------------------------------


@dataclass(frozen=True)
class DemoLiveSummary:
    """Aggregate counts derived from real DB rows after ``demo run`` seeds them.

    Every field comes from a ``select(...)`` query against the live session;
    nothing is fixture-derived. This is the type the ``lms demo run`` CLI
    prints, and it's the contract the persistence-wiring test asserts on.
    """

    source_reference_count: int
    prompt_count: int
    attempt_count: int
    evidence_record_count: int
    review_reason_codes: tuple[str, ...]
    inspect_row_count: int
    study_coach_session_count: int
    daily_cost_micro_usd: int


def compute_live_demo_summary(session: Session) -> DemoLiveSummary:
    """Return a :class:`DemoLiveSummary` aggregated from real DB rows.

    Run this AFTER seeding (via ``lms.demo_seed.seed_minimum_demo``). Every
    count is a fresh ``select(count(...))`` so the renderer can never disagree
    with what is actually in the database — there's no intermediate fixture.

    The ``inspect_row_count`` is the number of distinct knowledge nodes that
    have at least one EvidenceRecord — i.e., topics the Inspect mastery view
    has data for. This mirrors the smoke fixture's ``inspect_rows`` (one per
    topic) but derives it from real attempts rather than a hard-coded loop.

    The ``daily_cost_micro_usd`` is the sum of ``LLMSession.cost_micro_usd``
    across all rows tagged with the study-coach mode — matching the smoke
    output's "daily cost summary" line.
    """
    source_reference_count = _scalar_count(session, select(func.count(SourceReference.id)))
    prompt_count = _scalar_count(session, select(func.count(Prompt.id)))
    attempt_count = _scalar_count(session, select(func.count(Attempt.id)))
    evidence_record_count = _scalar_count(session, select(func.count(EvidenceRecord.id)))

    reason_code_rows = session.execute(
        select(ReviewQueueItem.reason_code).distinct().order_by(ReviewQueueItem.reason_code)
    ).all()
    review_reason_codes = tuple(row[0] for row in reason_code_rows)

    # Inspect mastery row count: distinct knowledge nodes with ≥1 evidence row.
    inspect_row_count = _scalar_count(
        session,
        select(func.count(func.distinct(EvidenceRecord.knowledge_node_id))),
    )

    study_coach_session_count = _scalar_count(
        session,
        select(func.count(LLMSession.id)).where(LLMSession.mode == "study-coach"),
    )

    daily_cost = session.scalar(
        select(func.coalesce(func.sum(LLMSession.cost_micro_usd), 0)).where(
            LLMSession.mode == "study-coach"
        )
    )

    return DemoLiveSummary(
        source_reference_count=source_reference_count,
        prompt_count=prompt_count,
        attempt_count=attempt_count,
        evidence_record_count=evidence_record_count,
        review_reason_codes=review_reason_codes,
        inspect_row_count=inspect_row_count,
        study_coach_session_count=study_coach_session_count,
        daily_cost_micro_usd=int(daily_cost or 0),
    )


def render_live_demo_summary(summary: DemoLiveSummary) -> str:
    """Render :class:`DemoLiveSummary` in the same line format as the smoke renderer.

    Keeping the line shape identical means observers can diff smoke vs. run
    output and reason about persistence-wiring gaps directly. The header line
    is ``minimum demo run: ok`` (vs. ``smoke: ok``) so log scrapers can tell
    the two apart.
    """
    lines = [
        "minimum demo run: ok",
        f"notes={summary.source_reference_count}",
        f"prompts={summary.prompt_count}",
        f"attempts={summary.attempt_count}",
        f"evidence_rows={summary.evidence_record_count}",
        f"review_queue_reason_codes={','.join(summary.review_reason_codes)}",
        f"inspect_rows={summary.inspect_row_count}",
        f"study_coach_sessions={summary.study_coach_session_count}",
        f"daily_cost_micro_usd={summary.daily_cost_micro_usd}",
    ]
    return "\n".join(lines)


DEMO_OWNER_SLICE_CRITERIA: tuple[str, ...] = (
    "1_import_notes",
    "2_retrieval_prompts",
    "3_attempts_and_evidence",
    "4_review_queue_and_inspect",
    "5_study_coach_sessions",
)


@dataclass(frozen=True)
class DemoOwnerSliceSelection:
    """Explicit owner/topic/source scope for ``lms demo status`` (issue #913)."""

    owner_username: str
    topic_ids: tuple[str, ...]
    source_reference_ids: tuple[str, ...]


@dataclass(frozen=True)
class DemoOwnerSliceCriterion:
    """Attributable progress for one Minimum Demo criterion (1–5)."""

    key: str
    verified_count: int
    selected_count: int
    missing_ids: tuple[str, ...]
    ambiguous_ids: tuple[str, ...]
    excluded_seed_count: int


@dataclass(frozen=True)
class DemoOwnerSliceStatus:
    """Read-only Minimum Demo evidence for a selected personal owner slice."""

    owner_username: str
    learner_id: str
    selected_topic_ids: tuple[str, ...]
    selected_source_reference_ids: tuple[str, ...]
    criteria: tuple[DemoOwnerSliceCriterion, ...]
    retention_protocol: str


def compute_owner_slice_demo_status(
    session: Session,
    selection: DemoOwnerSliceSelection,
) -> DemoOwnerSliceStatus:
    """Aggregate verifiable evidence for criteria 1–5 without writing rows.

    Missing published-prompt and review topic IDs follow attributable-topic
    selection order. The study-coach row accounts for every distinct selected topic.
    """
    user = get_user_by_username(session, selection.owner_username)
    if user is None:
        raise ValueError(f"unknown owner username: {selection.owner_username}")

    learners = list_learners_for_user(session, user_id=user.id)
    if not learners:
        raise ValueError(f"owner {selection.owner_username} has no learner profile")
    learner = learners[0]
    learner_id = learner.id

    topic_ids = tuple(dict.fromkeys(selection.topic_ids))
    source_ids = tuple(dict.fromkeys(selection.source_reference_ids))

    owned_topic_ids = _knowledge_node_ids_in_learner_goals(session, learner_id=learner_id)
    owned_source_ids = _source_reference_ids_for_learner_goal_nodes(session, learner_id=learner_id)

    topics = {
        row.id: row
        for row in session.scalars(
            select(KnowledgeNode).where(KnowledgeNode.id.in_(topic_ids))
        ).all()
    }
    missing_topics = tuple(topic_id for topic_id in topic_ids if topic_id not in topics)
    not_owned_topics = tuple(
        topic_id for topic_id in topic_ids if topic_id in topics and topic_id not in owned_topic_ids
    )
    owned_selected_topic_ids = tuple(
        topic_id for topic_id in topic_ids if topic_id in topics and topic_id in owned_topic_ids
    )

    sources = {
        row.id: row
        for row in session.scalars(
            select(SourceReference).where(SourceReference.id.in_(source_ids))
        ).all()
    }
    missing_sources = tuple(source_id for source_id in source_ids if source_id not in sources)
    not_owned_sources = tuple(
        source_id
        for source_id in source_ids
        if source_id in sources and source_id not in owned_source_ids
    )
    owned_selected_source_ids = tuple(
        source_id
        for source_id in source_ids
        if source_id in sources and source_id in owned_source_ids
    )

    topic_verified: list[str] = []
    topic_ambiguous: list[str] = []
    topic_missing_link: list[str] = []
    excluded_seed_topics = 0

    for topic_id in owned_selected_topic_ids:
        node = topics.get(topic_id)
        if node is None:
            continue
        linked_source_id = node.source_reference_id
        if linked_source_id is None or linked_source_id not in owned_selected_source_ids:
            topic_missing_link.append(topic_id)
            continue
        source = sources[linked_source_id]
        excluded_seed, ambiguous = source_attribution_flags(session, source_reference=source)
        if excluded_seed:
            excluded_seed_topics += 1
            continue
        if ambiguous:
            topic_ambiguous.append(topic_id)
            continue
        topic_verified.append(topic_id)

    source_verified: list[str] = []
    source_ambiguous: list[str] = []
    source_excluded_seed = 0
    for source_id in owned_selected_source_ids:
        source_row = sources.get(source_id)
        if source_row is None:
            continue
        excluded_seed, ambiguous = source_attribution_flags(session, source_reference=source_row)
        if excluded_seed or is_synthetic_demo_seed_source_reference(source_row):
            source_excluded_seed += 1
            continue
        if ambiguous:
            source_ambiguous.append(source_id)
            continue
        if any(
            topics.get(topic_id) is not None and topics[topic_id].source_reference_id == source_id
            for topic_id in owned_selected_topic_ids
        ):
            source_verified.append(source_id)

    verified_topic_set = frozenset(topic_verified)

    learner_goal_ids = select(LearningGoal.id).where(LearningGoal.learner_id == learner_id)
    prompt_rows = list(
        session.scalars(
            select(Prompt)
            .where(Prompt.target_node_id.in_(owned_selected_topic_ids))
            .where(Prompt.learning_goal_id.in_(learner_goal_ids))
            .where(Prompt.status == "published")
        ).all()
    )
    prompt_by_id = {prompt.id: prompt for prompt in prompt_rows}
    attributable_prompt_ids: list[str] = []
    for prompt in prompt_rows:
        if prompt.target_node_id not in verified_topic_set:
            continue
        topic_node = topics.get(prompt.target_node_id)
        if topic_node is None or topic_node.source_reference_id is None:
            continue
        cited = [
            row[0]
            for row in session.execute(
                select(prompt_source_references.c.source_reference_id).where(
                    prompt_source_references.c.prompt_id == prompt.id
                )
            ).all()
        ]
        if topic_node.source_reference_id not in cited:
            continue
        attributable_prompt_ids.append(prompt.id)

    if attributable_prompt_ids:
        attempt_rows = list(
            session.scalars(
                select(Attempt)
                .where(Attempt.learner_id == learner_id)
                .where(Attempt.prompt_id.in_(attributable_prompt_ids))
            ).all()
        )
    else:
        attempt_rows = []
    attempt_ids = [row.id for row in attempt_rows]

    if attempt_ids:
        evidence_rows = list(
            session.scalars(
                select(EvidenceRecord)
                .where(EvidenceRecord.learner_id == learner_id)
                .where(EvidenceRecord.attempt_id.in_(attempt_ids))
            ).all()
        )
    else:
        evidence_rows = []
    attempt_prompt_by_attempt_id = {
        attempt.id: prompt_by_id[attempt.prompt_id]
        for attempt in attempt_rows
        if attempt.prompt_id is not None and attempt.prompt_id in prompt_by_id
    }
    prompts_with_qualifying_evidence: set[str] = set()
    verbose_evidence_node_ids: set[str] = set()
    for record in evidence_rows:
        attempt_id = record.attempt_id
        if attempt_id is None:
            continue
        if attempt_id not in attempt_prompt_by_attempt_id:
            continue
        prompt = attempt_prompt_by_attempt_id[attempt_id]
        if record.knowledge_node_id != prompt.target_node_id:
            continue
        if prompt.target_node_id not in verified_topic_set:
            continue
        if not _evidence_record_is_verbose(record):
            continue
        prompts_with_qualifying_evidence.add(prompt.id)
        verbose_evidence_node_ids.add(record.knowledge_node_id)

    verified_topics_without_published_prompt = tuple(
        topic_id
        for topic_id in topic_verified
        if not any(
            prompt.target_node_id == topic_id
            for prompt in prompt_rows
            if prompt.status == "published"
        )
    )

    review_rows = session.scalars(
        select(ReviewQueueItem)
        .where(ReviewQueueItem.learner_id == learner_id)
        .where(ReviewQueueItem.knowledge_node_id.in_(owned_selected_topic_ids))
    ).all()
    review_verified_nodes = {
        row.knowledge_node_id for row in review_rows if row.knowledge_node_id in verified_topic_set
    }

    source_unattributed = tuple(
        source_id
        for source_id in owned_selected_source_ids
        if source_id in sources
        and source_id not in source_verified
        and source_id not in source_ambiguous
        and not is_synthetic_demo_seed_source_reference(sources[source_id])
    )

    criteria = (
        DemoOwnerSliceCriterion(
            key=DEMO_OWNER_SLICE_CRITERIA[0],
            verified_count=len(source_verified),
            selected_count=len(source_ids),
            missing_ids=missing_sources + not_owned_sources + source_unattributed,
            ambiguous_ids=tuple(source_ambiguous),
            excluded_seed_count=source_excluded_seed,
        ),
        DemoOwnerSliceCriterion(
            key=DEMO_OWNER_SLICE_CRITERIA[1],
            verified_count=len(attributable_prompt_ids),
            selected_count=len(verified_topic_set) * 3,
            missing_ids=(
                missing_topics
                + not_owned_topics
                + tuple(topic_missing_link)
                + verified_topics_without_published_prompt
            ),
            ambiguous_ids=tuple(topic_ambiguous),
            excluded_seed_count=excluded_seed_topics,
        ),
        DemoOwnerSliceCriterion(
            key=DEMO_OWNER_SLICE_CRITERIA[2],
            verified_count=len(prompts_with_qualifying_evidence),
            selected_count=len(attributable_prompt_ids),
            missing_ids=tuple(
                prompt_id
                for prompt_id in attributable_prompt_ids
                if prompt_id not in prompts_with_qualifying_evidence
            ),
            ambiguous_ids=(),
            excluded_seed_count=0,
        ),
        DemoOwnerSliceCriterion(
            key=DEMO_OWNER_SLICE_CRITERIA[3],
            verified_count=len(review_verified_nodes.union(verbose_evidence_node_ids)),
            selected_count=len(verified_topic_set),
            missing_ids=tuple(
                topic_id
                for topic_id in topic_verified
                if topic_id not in review_verified_nodes
                and topic_id not in verbose_evidence_node_ids
            ),
            ambiguous_ids=tuple(topic_ambiguous),
            excluded_seed_count=excluded_seed_topics,
        ),
        DemoOwnerSliceCriterion(
            key=DEMO_OWNER_SLICE_CRITERIA[4],
            verified_count=0,
            selected_count=len(topic_ids),
            missing_ids=topic_ids,
            ambiguous_ids=(),
            excluded_seed_count=0,
        ),
    )

    return DemoOwnerSliceStatus(
        owner_username=selection.owner_username,
        learner_id=learner_id,
        selected_topic_ids=topic_ids,
        selected_source_reference_ids=source_ids,
        criteria=criteria,
        retention_protocol="manual — criterion 6 defers to docs/handoff/demo-retention-protocol.md",
    )


def render_owner_slice_demo_status(status: DemoOwnerSliceStatus) -> str:
    """Render :class:`DemoOwnerSliceStatus` for CLI output (read-only)."""
    lines = [
        "minimum demo status: ok",
        f"owner={status.owner_username}",
        f"learner_id={status.learner_id}",
        f"topics_selected={len(status.selected_topic_ids)}",
        f"sources_selected={len(status.selected_source_reference_ids)}",
        "manual_viewing=owner checks review queue reason codes and Inspect mastery",
        f"retention_protocol={status.retention_protocol}",
        "criteria:",
    ]
    for row in status.criteria:
        lines.append(
            f"- {row.key}: verified={row.verified_count}/{row.selected_count} "
            f"excluded_seed={row.excluded_seed_count} "
            f"missing={','.join(row.missing_ids) or '-'} "
            f"ambiguous={','.join(row.ambiguous_ids) or '-'}"
        )
        if row.key == DEMO_OWNER_SLICE_CRITERIA[4]:
            lines.append(
                "- 5_study_coach_sessions_note: learner-scoped sessions are not "
                "attributable to selected topics"
            )
    return "\n".join(lines)


def _knowledge_node_ids_in_learner_goals(session: Session, *, learner_id: str) -> frozenset[str]:
    """Return knowledge node ids targeted by the learner's goals (owner slice)."""
    rows = session.scalars(
        select(learning_goal_nodes.c.knowledge_node_id)
        .join(LearningGoal, LearningGoal.id == learning_goal_nodes.c.learning_goal_id)
        .join(KnowledgeNode, KnowledgeNode.id == learning_goal_nodes.c.knowledge_node_id)
        .where(LearningGoal.learner_id == learner_id)
        .where(KnowledgeNode.ownership_scope == "personal")
    ).all()
    return frozenset(rows)


def _source_reference_ids_for_learner_goal_nodes(
    session: Session,
    *,
    learner_id: str,
) -> frozenset[str]:
    """Return source ids linked from nodes in the learner's goals."""
    node_ids = _knowledge_node_ids_in_learner_goals(session, learner_id=learner_id)
    if not node_ids:
        return frozenset()
    rows = session.scalars(
        select(KnowledgeNode.source_reference_id)
        .where(KnowledgeNode.id.in_(node_ids))
        .where(KnowledgeNode.source_reference_id.is_not(None))
    ).all()
    return frozenset(row for row in rows if row is not None)


def _evidence_record_is_verbose(record: EvidenceRecord) -> bool:
    """True when the row carries the Minimum Demo verbose evidence signals."""
    return bool(
        record.evidence_kind
        and record.knowledge_node_id
        and record.knowledge_type
        and record.demand_level
        and (record.normalized_score is not None or record.correctness is not None)
    )


def _scalar_count(session: Session, stmt: Select[Any]) -> int:
    """Run a ``select(func.count(...))`` and return the result as a plain int.

    SQLAlchemy returns ``int | None`` from ``scalar()``. Coercing to int with
    a 0 fallback keeps callers' type annotations clean and avoids an
    ``Optional[int]`` leaking into the summary dataclass.
    """
    result = session.scalar(stmt)
    if isinstance(result, tuple):
        result = result[0]
    return int(result or 0)
