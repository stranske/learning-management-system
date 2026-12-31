"""Resolve study-coach prompt wording and source excerpts for provider prompts."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from lms.graphs.models import KnowledgeNode
from lms.prompts.models import AUTHORING_METHODS, Prompt
from lms.sources.models import SOURCE_VISIBILITIES, SourceReference

_IMPORTED_EXCERPT_PROVENANCES = frozenset({"imported", "llm-proposed"})
_SOURCE_DERIVED_AUTHORING = frozenset({"imported", "llm-generated"})


class StudyCoachContextError(ValueError):
    """Raised when linked source metadata cannot be assembled safely."""


@dataclass(frozen=True)
class ResolvedStudyCoachPrompt:
    """Permitted prompt and source text for one study-coach turn."""

    retrieval_question: str | None
    authoring_method: str | None
    source_passages: tuple[tuple[str, str], ...]


def resolve_study_coach_prompt_context(
    session: Session,
    prompt: Prompt,
) -> ResolvedStudyCoachPrompt:
    """Load prompt wording and linked excerpts allowed to leave the local boundary."""
    for reference in prompt.source_references:
        if reference.source_visibility not in SOURCE_VISIBILITIES:
            raise StudyCoachContextError(
                f"unknown source visibility: {reference.source_visibility!r}"
            )

    authoring_method = prompt.authoring_method
    retrieval_question = None
    if authoring_method == "human-authored" or (
        authoring_method in _SOURCE_DERIVED_AUTHORING
        and not _requires_source_redaction(prompt.source_references)
    ):
        retrieval_question = _latest_prompt_body(prompt)

    passages: list[tuple[str, str]] = []
    for reference in sorted(prompt.source_references, key=lambda item: item.stable_locator):
        if reference.source_visibility != "public":
            continue
        excerpt = _excerpt_for_reference(session, prompt, reference)
        if excerpt:
            passages.append((reference.stable_locator, excerpt))

    return ResolvedStudyCoachPrompt(
        retrieval_question=retrieval_question,
        authoring_method=authoring_method if authoring_method in AUTHORING_METHODS else None,
        source_passages=tuple(passages),
    )


def _latest_prompt_body(prompt: Prompt) -> str | None:
    if not prompt.versions:
        return None
    body = prompt.versions[-1].body.strip()
    return body or None


def _requires_source_redaction(references: list[SourceReference]) -> bool:
    """Mirror export redaction: withhold source-derived text when any link is not public."""
    if not references:
        return True
    return any(reference.source_visibility != "public" for reference in references)


def _excerpt_for_reference(
    session: Session,
    prompt: Prompt,
    reference: SourceReference,
) -> str | None:
    """Return an imported knowledge-node description tied to a public source reference."""
    target = prompt.target_node
    if (
        target.source_reference_id == reference.id
        and target.provenance in _IMPORTED_EXCERPT_PROVENANCES
        and target.description
    ):
        return target.description.strip()

    goal_node_ids = {node.id for node in prompt.learning_goal.target_nodes}
    if not goal_node_ids:
        return None

    node = session.scalars(
        select(KnowledgeNode)
        .where(
            KnowledgeNode.id.in_(goal_node_ids),
            KnowledgeNode.source_reference_id == reference.id,
            KnowledgeNode.provenance.in_(tuple(_IMPORTED_EXCERPT_PROVENANCES)),
            KnowledgeNode.description.is_not(None),
        )
        .order_by(KnowledgeNode.id)
        .limit(1)
    ).first()
    if node is None or not node.description:
        return None
    return node.description.strip()
