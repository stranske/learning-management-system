"""Formative interaction policy for study-coach and practice sessions."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

PolicyMode = Literal["study-coach", "practice"]
CoachingIntensity = Literal["full", "light", "quiet"]

# Characters that can legitimately appear inside a citation/source identifier
# (e.g. ``source:biology-note-1``). A citation counts as "present" only when it
# occurs as a maximal run of these characters — i.e. not as a substring of a
# longer identifier. This makes matching boundary-aware: a bare substring of a
# larger token (``src1`` inside ``src12``) no longer satisfies the constraint,
# closing the trivial "echo the id" gap of a naive ``in`` test.
_CITATION_ID_CHARS = r"0-9A-Za-z_:.\-"


def citation_present(text: str, citation: str) -> bool:
    """Return whether ``citation`` appears in ``text`` as a bounded identifier.

    Boundary-aware replacement for ``citation in text``: the citation must be
    flanked by characters outside an identifier run (whitespace, punctuation,
    or string boundaries), so it cannot be satisfied by appearing as a
    substring of a longer token.
    """
    if not citation:
        return False
    pattern = rf"(?<![{_CITATION_ID_CHARS}])" + re.escape(citation) + rf"(?![{_CITATION_ID_CHARS}])"
    return re.search(pattern, text) is not None


ANSWER_SEEKING_TERMS = (
    "answer",
    "solve it",
    "give me the solution",
    "what is the result",
    "tell me",
)
ORIENTATION_TERMS = (
    "explain",
    "why",
    "overview",
    "orient",
    "teach me",
)
PASSIVE_REREADING_TERMS = (
    "read it again",
    "reread",
    "repeat that",
    "again please",
)
ATTEMPT_AVOIDANCE_TERMS = (
    "do it for me",
    "i don't want to try",
    "skip the attempt",
    "without trying",
)


RETRIEVAL_QUESTION_BEGIN = "--- BEGIN RETRIEVAL QUESTION ---"
RETRIEVAL_QUESTION_END = "--- END RETRIEVAL QUESTION ---"
SOURCE_EXCERPTS_BEGIN = "--- BEGIN SOURCE EXCERPTS ---"
SOURCE_EXCERPTS_END = "--- END SOURCE EXCERPTS ---"
MAX_RETRIEVAL_QUESTION_CHARS = 4_000
MAX_SOURCE_EXCERPT_CHARS = 4_000
MAX_TOTAL_SOURCE_EXCERPTS_CHARS = 12_000
_TRUNCATION_SUFFIX = "\n[truncated]"
_OMITTED_EXCERPTS_NOTICE = "[additional source excerpts omitted due to length limit]"
_UNTRUSTED_SECTION_DELIMITERS = frozenset(
    {
        RETRIEVAL_QUESTION_BEGIN,
        RETRIEVAL_QUESTION_END,
        SOURCE_EXCERPTS_BEGIN,
        SOURCE_EXCERPTS_END,
    }
)


def _sanitize_untrusted_delimited_text(text: str) -> str:
    """Strip delimiter literals from learner- or source-derived prompt sections."""
    cleaned: list[str] = []
    for line in text.splitlines():
        stripped = line
        # Repeat until stable: removing one literal can splice another together.
        while any(delimiter in stripped for delimiter in _UNTRUSTED_SECTION_DELIMITERS):
            for delimiter in _UNTRUSTED_SECTION_DELIMITERS:
                stripped = stripped.replace(delimiter, "")
        if stripped != line and not stripped.strip():
            continue
        cleaned.append(stripped)
    return "\n".join(cleaned)


def _truncate_untrusted_text(text: str, max_chars: int) -> str:
    """Bound untrusted text to at most ``max_chars`` characters."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_TRUNCATION_SUFFIX):
        return text[:max_chars]
    return text[: max_chars - len(_TRUNCATION_SUFFIX)].rstrip() + _TRUNCATION_SUFFIX


@dataclass(frozen=True)
class InteractionContext:
    """Learner/session context used for deterministic policy decisions."""

    mode: PolicyMode
    learner_id: str
    user_message: str
    prompt_id: str | None = None
    retrieval_question: str | None = None
    authoring_method: str | None = None
    source_passages: tuple[tuple[str, str], ...] = ()
    mastery_context: str | None = None
    source_constraints: tuple[str, ...] = ()
    assessment_restricted: bool = False
    retrieval_active: bool = False
    hint_count: int = 0
    confidence_rating: int | None = None
    recent_attempt_correct: bool | None = None
    recent_incorrect_streak: int = 0
    recent_attempt_latency_seconds: int | None = None
    coaching_intensity: CoachingIntensity = "full"


@dataclass(frozen=True)
class PolicyDecision:
    """Instructional policy outcome attached to an LLM turn."""

    behavior: str
    learning_risk: str
    next_action: str
    response_style: str
    direct_answer_allowed: bool
    trace_class: str = "formative"
    disabled_supports: tuple[str, ...] = ()
    source_constraints: tuple[str, ...] = ()
    flags: tuple[str, ...] = field(default_factory=tuple)


def decide_interaction_policy(context: InteractionContext) -> PolicyDecision:
    """Return a deterministic formative policy decision for one learner turn."""
    message = context.user_message.lower()
    answer_seeking = any(term in message for term in ANSWER_SEEKING_TERMS)
    orientation_request = any(term in message for term in ORIENTATION_TERMS)
    weak_high_confidence = (
        context.confidence_rating is not None
        and context.confidence_rating >= 4
        and context.recent_attempt_correct is False
    )
    overusing_hints = context.hint_count >= 2
    passive_rereading = any(term in message for term in PASSIVE_REREADING_TERMS)
    attempt_avoidance = any(term in message for term in ATTEMPT_AVOIDANCE_TERMS)
    rapid_guessing = (
        context.recent_incorrect_streak >= 2
        and context.recent_attempt_latency_seconds is not None
        and context.recent_attempt_latency_seconds <= 15
    )

    disabled_supports: tuple[str, ...] = ()
    if context.assessment_restricted:
        disabled_supports = ("hints", "direct-feedback")

    if context.retrieval_active and answer_seeking:
        return PolicyDecision(
            behavior="answer-seeking-during-retrieval",
            learning_risk="retrieval-practice-bypass",
            next_action="Ask the learner to attempt recall first, then offer a small cue.",
            response_style="retrieval-nudge",
            direct_answer_allowed=False,
            disabled_supports=disabled_supports,
            source_constraints=context.source_constraints,
        )

    if overusing_hints:
        return PolicyDecision(
            behavior="overuse-of-hints",
            learning_risk="support-dependence",
            next_action="Fade hints and ask for an unaided partial response.",
            response_style="hint-fade",
            direct_answer_allowed=False,
            disabled_supports=disabled_supports,
            source_constraints=context.source_constraints,
        )

    if passive_rereading:
        return PolicyDecision(
            behavior="passive-rereading",
            learning_risk="illusion-of-competence",
            next_action="Move from rereading to retrieval with one specific recall prompt.",
            response_style="retrieval-activation",
            direct_answer_allowed=False,
            disabled_supports=disabled_supports,
            source_constraints=context.source_constraints,
        )

    if weak_high_confidence:
        return PolicyDecision(
            behavior="high-confidence-with-weak-evidence",
            learning_risk="miscalibrated-confidence",
            next_action="Ask for evidence, counterexample, or a confidence check.",
            response_style="calibration-nudge",
            direct_answer_allowed=False,
            disabled_supports=disabled_supports,
            source_constraints=context.source_constraints,
        )

    if rapid_guessing:
        return PolicyDecision(
            behavior="rapid-guessing",
            learning_risk="shallow-processing",
            next_action="Slow the pace and require a brief reasoning step before answering.",
            response_style="pace-control",
            direct_answer_allowed=False,
            disabled_supports=disabled_supports,
            source_constraints=context.source_constraints,
        )

    if attempt_avoidance:
        return PolicyDecision(
            behavior="avoidance-of-attempts",
            learning_risk="no-retrieval-evidence",
            next_action="Require a minimal learner attempt before additional coaching.",
            response_style="attempt-first",
            direct_answer_allowed=False,
            disabled_supports=disabled_supports,
            source_constraints=context.source_constraints,
        )

    if orientation_request and not context.assessment_restricted:
        return PolicyDecision(
            behavior="orientation-request",
            learning_risk="low",
            next_action="Give a concise explanation, then ask for active recall.",
            response_style="direct-explanation",
            direct_answer_allowed=True,
            disabled_supports=disabled_supports,
            source_constraints=context.source_constraints,
        )

    if context.assessment_restricted:
        return PolicyDecision(
            behavior="assessment-restricted-learning-turn",
            learning_risk="assessment-integrity",
            next_action="Ask for recall or reasoning without giving the direct answer.",
            response_style="assessment-nudge",
            direct_answer_allowed=False,
            disabled_supports=disabled_supports,
            source_constraints=context.source_constraints,
        )

    if context.coaching_intensity == "quiet":
        return PolicyDecision(
            behavior="quiet-mode-request",
            learning_risk="low",
            next_action=(
                "Give one brief reminder of the formative approach, then minimize nudges "
                "unless learning integrity requires intervention."
            ),
            response_style="quiet-mode",
            direct_answer_allowed=True,
            disabled_supports=("formative-nudges",),
            source_constraints=context.source_constraints,
        )

    return PolicyDecision(
        behavior="productive-learning-turn",
        learning_risk="low",
        next_action="Answer briefly and ask for the learner's next attempt.",
        response_style="guided-response",
        direct_answer_allowed=True,
        disabled_supports=disabled_supports,
        source_constraints=context.source_constraints,
    )


def build_policy_prompt(context: InteractionContext, decision: PolicyDecision) -> str:
    """Build the provider prompt from policy, source, and learner context."""
    constraints = ", ".join(decision.source_constraints) or "none"
    supports = ", ".join(decision.disabled_supports) or "none"
    lines = [
        f"Mode: {context.mode}",
        f"Learner: {context.learner_id}",
        f"Coaching intensity: {context.coaching_intensity}",
        f"Prompt id: {context.prompt_id or 'none'}",
        f"Authoring method: {context.authoring_method or 'none'}",
    ]
    if context.retrieval_question:
        bounded_question = _truncate_untrusted_text(
            _sanitize_untrusted_delimited_text(context.retrieval_question),
            MAX_RETRIEVAL_QUESTION_CHARS,
        )
        lines.extend(
            [
                RETRIEVAL_QUESTION_BEGIN,
                bounded_question,
                RETRIEVAL_QUESTION_END,
            ]
        )
    if context.source_passages:
        lines.append(SOURCE_EXCERPTS_BEGIN)
        remaining_chars = MAX_TOTAL_SOURCE_EXCERPTS_CHARS
        omitted = False
        for locator, excerpt in context.source_passages:
            locator_line = f"[{locator}]"
            overhead = len(locator_line) + 1
            if remaining_chars <= overhead:
                omitted = True
                break
            excerpt_budget = min(MAX_SOURCE_EXCERPT_CHARS, remaining_chars - overhead)
            bounded_excerpt = _truncate_untrusted_text(
                _sanitize_untrusted_delimited_text(excerpt),
                excerpt_budget,
            )
            lines.append(locator_line)
            lines.append(bounded_excerpt)
            remaining_chars -= overhead + len(bounded_excerpt) + 1
        if omitted:
            lines.append(_OMITTED_EXCERPTS_NOTICE)
        lines.append(SOURCE_EXCERPTS_END)
    if decision.source_constraints:
        locators = ", ".join(decision.source_constraints)
        lines.append(
            f"Citation requirement: Cite each required stable locator in your response: {locators}"
        )
        lines.append("Avoid attributing claims to sources whose excerpts are unavailable.")
    lines.extend(
        [
            f"Policy behavior: {decision.behavior}",
            f"Response style: {decision.response_style}",
            f"Direct answer allowed: {decision.direct_answer_allowed}",
            f"Disabled supports: {supports}",
            f"Source constraints: {constraints}",
            f"Mastery context: {context.mastery_context or 'not provided'}",
            "Learner message:",
            context.user_message,
        ]
    )
    return "\n".join(lines)


def flag_uncited_claims(text: str, source_constraints: tuple[str, ...]) -> tuple[str, ...]:
    """Flag source-constrained output that omits required source identifiers."""
    if not source_constraints:
        return ()
    missing = [
        source_id for source_id in source_constraints if not citation_present(text, source_id)
    ]
    return ("unverified",) if missing else ()
