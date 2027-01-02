"""JSONL export and import contract for v1 LMS records."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Column, Table, inspect, select, text
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.types import TypeEngine

import lms.audit.models  # noqa: F401  # register metadata
import lms.capability.models  # noqa: F401  # register metadata
import lms.cases.models  # noqa: F401  # register metadata
import lms.competencies.models  # noqa: F401  # register metadata
import lms.evidence.models  # noqa: F401  # register metadata
import lms.feedback.models  # noqa: F401  # register metadata
import lms.graphs.models  # noqa: F401  # register metadata
import lms.learners.models  # noqa: F401  # register metadata
import lms.llm.models  # noqa: F401  # register metadata
import lms.llm.proposals  # noqa: F401  # register metadata
import lms.maintenance.models  # noqa: F401  # register metadata
import lms.prompts.models  # noqa: F401  # register metadata
import lms.scheduling.models  # noqa: F401  # register metadata
import lms.sources.models  # noqa: F401  # register metadata
from lms.audit.models import AuditLog
from lms.auth.models import User
from lms.capability.models import (
    CapabilityEstimate,
    CapabilityTarget,
    GapAnalysis,
    MaintenancePlan,
    capability_target_competencies,
    capability_target_nodes,
)
from lms.cases.models import Case, CaseStep, DecisionPoint, EvidencePacket, WorkProduct
from lms.competencies.models import Competency, CompetencyEvidence
from lms.evidence.models import Attempt, EvidenceRecord
from lms.feedback.models import (
    FeedbackAction,
    FeedbackRecord,
    FeedbackTemplate,
    Hint,
    HintReveal,
    MisconceptionPattern,
    ModelAnswer,
    ModelAnswerReveal,
    RevisionRequest,
    Rubric,
    RubricCriterion,
    RubricScore,
)
from lms.graphs.models import KnowledgeEdge, KnowledgeNode
from lms.learners.models import Learner, LearnerReflection, LearningGoal, learning_goal_nodes
from lms.llm.models import (
    LearningInteractionSkill,
    LLMFeedbackEvent,
    LLMSession,
    LLMUsageReceipt,
)
from lms.llm.proposals import LLMProposal
from lms.maintenance.models import DraftRejection, GradeDispute, MaintenanceItem
from lms.prompts.models import (
    Prompt,
    PromptDriftAcknowledgement,
    PromptVersion,
    PromptVersionSourceSnapshot,
    prompt_source_references,
)
from lms.scheduling.models import (
    RemediationTrigger,
    ReviewCardState,
    ReviewPolicy,
    ReviewQueueItem,
    ReviewSchedule,
    SchedulerDecision,
)
from lms.sources.models import SourceReference

SCHEMA_VERSION = 1

MODEL_BY_TYPE = {
    "User": User,
    "Learner": Learner,
    "SourceReference": SourceReference,
    "KnowledgeNode": KnowledgeNode,
    "KnowledgeEdge": KnowledgeEdge,
    "LearningGoal": LearningGoal,
    "Prompt": Prompt,
    "PromptVersion": PromptVersion,
    "PromptVersionSourceSnapshot": PromptVersionSourceSnapshot,
    "PromptDriftAcknowledgement": PromptDriftAcknowledgement,
    "LLMSession": LLMSession,
    "LLMUsageReceipt": LLMUsageReceipt,
    "Attempt": Attempt,
    "EvidenceRecord": EvidenceRecord,
    "Competency": Competency,
    "CompetencyEvidence": CompetencyEvidence,
    "FeedbackRecord": FeedbackRecord,
    "FeedbackAction": FeedbackAction,
    "MisconceptionPattern": MisconceptionPattern,
    "Rubric": Rubric,
    "RubricCriterion": RubricCriterion,
    "RubricScore": RubricScore,
    "Case": Case,
    "CaseStep": CaseStep,
    "EvidencePacket": EvidencePacket,
    "DecisionPoint": DecisionPoint,
    "ReviewQueueItem": ReviewQueueItem,
    "ReviewPolicy": ReviewPolicy,
    "ReviewSchedule": ReviewSchedule,
    "RemediationTrigger": RemediationTrigger,
    "SchedulerDecision": SchedulerDecision,
    "CapabilityTarget": CapabilityTarget,
    "CapabilityEstimate": CapabilityEstimate,
    "GapAnalysis": GapAnalysis,
    "MaintenancePlan": MaintenancePlan,
    "FeedbackTemplate": FeedbackTemplate,
    "Hint": Hint,
    "HintReveal": HintReveal,
    "ModelAnswer": ModelAnswer,
    "ModelAnswerReveal": ModelAnswerReveal,
    "RevisionRequest": RevisionRequest,
    "WorkProduct": WorkProduct,
    "LearnerReflection": LearnerReflection,
    "LearningInteractionSkill": LearningInteractionSkill,
    "AuditLog": AuditLog,
    "MaintenanceItem": MaintenanceItem,
    "GradeDispute": GradeDispute,
    "DraftRejection": DraftRejection,
    "ReviewCardState": ReviewCardState,
    "LLMFeedbackEvent": LLMFeedbackEvent,
    "LLMProposal": LLMProposal,
}


def _column_python_type(column: Column[Any]) -> type[Any] | None:
    """Resolve a column's Python type, unwrapping ``TypeDecorator`` layers.

    ``TypeDecorator`` does not implement ``python_type``, so a decorated column
    such as the audit log's ``UTCDateTime`` would otherwise look untyped and skip
    the datetime coercion an import needs.
    """
    column_type: TypeEngine[Any] = column.type
    while True:
        try:
            python_type = column_type.python_type
        except NotImplementedError:
            python_type = None
        if python_type is not None and python_type is not object:
            return python_type
        impl = getattr(column_type, "impl", None)
        if not isinstance(impl, TypeEngine):
            return None
        column_type = impl


def _has_integer_primary_key(model: type[Any]) -> bool:
    """Return True when ``model`` is keyed by a single integer column."""
    columns = list(model.__table__.primary_key.columns)
    if len(columns) != 1:
        return False
    return _column_python_type(columns[0]) is int


def _column_has_import_default(column: Column[Any]) -> bool:
    """Return True when SQLAlchemy would populate the column without import data."""
    return column.default is not None or column.server_default is not None


def _table_required_import_fields(model: type[Any]) -> frozenset[str]:
    """Columns an import must supply: NOT NULL, no defaults, not autoincrement PK."""
    table = model.__table__
    autoincrement_column = table.autoincrement_column
    required: set[str] = set()
    for column in table.columns:
        if column.nullable:
            continue
        if _column_has_import_default(column):
            continue
        if column is autoincrement_column:
            continue
        required.add(column.key)
    return frozenset(required)


REQUIRED_IMPORT_FIELDS_BY_TYPE = {
    record_type: _table_required_import_fields(model)
    for record_type, model in MODEL_BY_TYPE.items()
}

# ``_apply_pii_import_defaults`` fills these when redacted exports omit identity fields.
PII_IMPORT_OPTIONAL_FIELDS: dict[str, frozenset[str]] = {
    "User": frozenset({"username", "display_name"}),
    "Learner": frozenset({"display_name"}),
}


def _required_import_fields(record_type: str, record: dict[str, Any]) -> frozenset[str]:
    """Allow omission of identity fields that receive privacy-preserving import defaults."""
    fields = REQUIRED_IMPORT_FIELDS_BY_TYPE[record_type]
    optional = PII_IMPORT_OPTIONAL_FIELDS.get(record_type, frozenset())
    return fields - optional.difference(record)


# Almost every entity is keyed by a UUID string, but the audit log uses an
# autoincrementing integer, so ``record.id`` validation is keyed by model
# rather than assuming ``str`` for every type.
INTEGER_ID_TYPES: frozenset[str] = frozenset(
    record_type for record_type, model in MODEL_BY_TYPE.items() if _has_integer_primary_key(model)
)

EXPORT_ORDER = (
    User,
    Learner,
    SourceReference,
    KnowledgeNode,
    KnowledgeEdge,
    LearningGoal,
    Prompt,
    PromptVersion,
    PromptVersionSourceSnapshot,
    PromptDriftAcknowledgement,
    LLMSession,
    LLMUsageReceipt,
    Attempt,
    EvidenceRecord,
    Competency,
    CompetencyEvidence,
    FeedbackRecord,
    FeedbackAction,
    MisconceptionPattern,
    Rubric,
    RubricCriterion,
    RubricScore,
    Case,
    CaseStep,
    EvidencePacket,
    DecisionPoint,
    ReviewQueueItem,
    ReviewPolicy,
    ReviewSchedule,
    RemediationTrigger,
    SchedulerDecision,
    CapabilityTarget,
    CapabilityEstimate,
    GapAnalysis,
    MaintenancePlan,
    FeedbackTemplate,
    Hint,
    HintReveal,
    ModelAnswer,
    ModelAnswerReveal,
    RevisionRequest,
    WorkProduct,
    LearnerReflection,
    LearningInteractionSkill,
    AuditLog,
    MaintenanceItem,
    GradeDispute,
    DraftRejection,
    ReviewCardState,
    LLMFeedbackEvent,
    LLMProposal,
)

DEPENDENCIES = {
    "FeedbackTemplate": {
        "misconception_pattern_id": "MisconceptionPattern",
        "feedback_action_id": "FeedbackAction",
    },
    "Hint": {"prompt_id": "Prompt"},
    "HintReveal": {
        "hint_id": "Hint",
        "learner_id": "Learner",
        "prompt_id": "Prompt",
        "attempt_id": "Attempt",
    },
    "ModelAnswer": {"prompt_id": "Prompt", "rubric_id": "Rubric"},
    "ModelAnswerReveal": {
        "model_answer_id": "ModelAnswer",
        "learner_id": "Learner",
        "prompt_id": "Prompt",
        "attempt_id": "Attempt",
    },
    "RevisionRequest": {
        "learner_id": "Learner",
        "feedback_record_id": "FeedbackRecord",
        "feedback_action_id": "FeedbackAction",
        "prompt_id": "Prompt",
        "original_attempt_id": "Attempt",
        "revised_attempt_id": "Attempt",
        "work_product_id": "WorkProduct",
    },
    "WorkProduct": {
        "case_id": "Case",
        "case_step_id": "CaseStep",
        "learner_id": "Learner",
        "rubric_id": "Rubric",
        "prompt_id": "Prompt",
        "rubric_score_id": "RubricScore",
        "revision_request_id": "RevisionRequest",
    },
    "LearnerReflection": {
        "learner_id": "Learner",
        "knowledge_node_id": "KnowledgeNode",
    },
    "Learner": {"user_id": "User"},
    "KnowledgeNode": {"source_reference_id": "SourceReference"},
    "KnowledgeEdge": {
        "source_node_id": "KnowledgeNode",
        "target_node_id": "KnowledgeNode",
    },
    "LearningGoal": {"learner_id": "Learner"},
    "Prompt": {
        "target_node_id": "KnowledgeNode",
        "learning_goal_id": "LearningGoal",
    },
    "PromptVersion": {"prompt_id": "Prompt"},
    "PromptVersionSourceSnapshot": {
        "prompt_version_id": "PromptVersion",
        "source_reference_id": "SourceReference",
    },
    "PromptDriftAcknowledgement": {
        "prompt_id": "Prompt",
        "prompt_version_id": "PromptVersion",
    },
    "Attempt": {
        "learner_id": "Learner",
        "prompt_id": "Prompt",
        "llm_session_id": "LLMSession",
    },
    "EvidenceRecord": {
        "attempt_id": "Attempt",
        "learner_id": "Learner",
        "knowledge_node_id": "KnowledgeNode",
        "prompt_id": "Prompt",
        "prompt_version_id": "PromptVersion",
    },
    "LLMSession": {
        "learner_id": "Learner",
        "parent_session_id": "LLMSession",
    },
    "CompetencyEvidence": {
        "competency_id": "Competency",
        "knowledge_node_id": "KnowledgeNode",
        "evidence_record_id": "EvidenceRecord",
        "learner_id": "Learner",
    },
    "FeedbackRecord": {
        "learner_id": "Learner",
        "attempt_id": "Attempt",
        "prompt_id": "Prompt",
        "evidence_record_id": "EvidenceRecord",
    },
    "FeedbackAction": {
        "feedback_record_id": "FeedbackRecord",
        "learner_id": "Learner",
        "attempt_id": "Attempt",
        "prompt_id": "Prompt",
    },
    "MisconceptionPattern": {"target_knowledge_node_id": "KnowledgeNode"},
    "Rubric": {
        "prompt_id": "Prompt",
        "knowledge_node_id": "KnowledgeNode",
    },
    "RubricCriterion": {"rubric_id": "Rubric"},
    "RubricScore": {
        "rubric_id": "Rubric",
        "attempt_id": "Attempt",
        "learner_id": "Learner",
        "evidence_record_id": "EvidenceRecord",
        "feedback_record_id": "FeedbackRecord",
    },
    "Case": {
        "rubric_id": "Rubric",
        "knowledge_node_id": "KnowledgeNode",
    },
    "CaseStep": {"case_id": "Case"},
    "EvidencePacket": {
        "case_id": "Case",
        "source_reference_id": "SourceReference",
    },
    "DecisionPoint": {
        "case_step_id": "CaseStep",
        "evidence_packet_id": "EvidencePacket",
    },
    "ReviewQueueItem": {
        "learner_id": "Learner",
        "knowledge_node_id": "KnowledgeNode",
        "source_attempt_id": "Attempt",
        "source_evidence_record_id": "EvidenceRecord",
    },
    "ReviewSchedule": {
        "learner_id": "Learner",
        "knowledge_node_id": "KnowledgeNode",
        "review_policy_id": "ReviewPolicy",
        "review_queue_item_id": "ReviewQueueItem",
        "source_evidence_record_id": "EvidenceRecord",
    },
    "RemediationTrigger": {
        "pattern_id": "MisconceptionPattern",
        "knowledge_node_id": "KnowledgeNode",
    },
    "SchedulerDecision": {
        "learner_id": "Learner",
        "knowledge_node_id": "KnowledgeNode",
        "review_policy_id": "ReviewPolicy",
        "review_schedule_id": "ReviewSchedule",
        "review_queue_item_id": "ReviewQueueItem",
        "source_evidence_record_id": "EvidenceRecord",
    },
    "CapabilityTarget": {
        "learner_id": "Learner",
        "learning_goal_id": "LearningGoal",
    },
    "CapabilityEstimate": {
        "target_id": "CapabilityTarget",
        "learner_id": "Learner",
    },
    "GapAnalysis": {
        "target_id": "CapabilityTarget",
        "estimate_id": "CapabilityEstimate",
        "learner_id": "Learner",
    },
    "MaintenancePlan": {
        "target_id": "CapabilityTarget",
        "gap_analysis_id": "GapAnalysis",
        "learner_id": "Learner",
    },
    "MaintenanceItem": {
        "learner_id": "Learner",
        "source_reference_id": "SourceReference",
    },
    "GradeDispute": {
        "learner_id": "Learner",
        "maintenance_item_id": "MaintenanceItem",
        "evidence_record_id": "EvidenceRecord",
    },
    "DraftRejection": {"learner_id": "Learner"},
    # ``subject_id`` is polymorphic (knowledge node or maintenance item), so it has no
    # single dependency type; _validate_import resolves and validates its target.
    "ReviewCardState": {"learner_id": "Learner"},
    "LLMFeedbackEvent": {
        "llm_session_id": "LLMSession",
        "learner_id": "Learner",
        "skill_id": "LearningInteractionSkill",
        "feedback_record_id": "FeedbackRecord",
        "evidence_record_id": "EvidenceRecord",
    },
    "LLMProposal": {
        "llm_session_id": "LLMSession",
        "knowledge_node_id": "KnowledgeNode",
        "knowledge_edge_id": "KnowledgeEdge",
        "prompt_id": "Prompt",
        "source_reference_id": "SourceReference",
    },
}

RELATIONSHIP_KEYS = {
    "FeedbackTemplate": ("knowledge_node_ids",),
    "LearningGoal": ("target_node_ids",),
    "Prompt": ("source_reference_ids",),
    "CapabilityTarget": ("target_node_ids", "target_competency_ids"),
    "LLMFeedbackEvent": ("source_reference_ids",),
}

PERSISTED_RELATIONSHIP_KEYS = {
    ("FeedbackTemplate", "knowledge_node_ids"),
    ("LLMFeedbackEvent", "source_reference_ids"),
}

# Privacy-preserving exports omit these columns unless include_pii="all" with confirm_all.
# User.email, User.username, User.display_name, and Learner.display_name are PII.
PII_FIELDS = {
    "User": {"email", "username", "display_name"},
    "Learner": {"display_name"},
}
# Credentials never belong in portable exports, even when all PII is requested.
EXCLUDED_EXPORT_FIELDS = {"User": {"password_hash"}}
SOURCE_CONTENT_FIELDS = {"body", "content", "raw_content", "source_content", "text"}
DEFAULT_REDACTED_FIELDS = {
    "CapabilityEstimate": {"commentary"},
    "EvidencePacket": {"packet_metadata"},
}
REDACTED_FIELD_VALUES: dict[tuple[str, str], Any] = {
    ("CapabilityEstimate", "commentary"): "[redacted: inferred capability commentary]",
    ("EvidencePacket", "packet_metadata"): {},
    ("KnowledgeNode", "description"): None,
    ("PromptVersion", "body"): "[redacted: source-derived prompt body]",
}
ALL_VALUE = "all"


class ExportImportError(ValueError):
    """Raised when a JSONL import/export contract is invalid."""


@dataclass(frozen=True)
class ImportSummary:
    """Counts returned by dry-run and apply imports."""

    dry_run: bool
    counts: dict[str, int]


def export_jsonl(
    session: Session,
    *,
    include_llm_traces: str = "evidence-grade-only",
    include_source_content: str = "public-only",
    include_pii: str = "never",
    confirm_all: bool = False,
) -> Iterator[str]:
    """Yield typed JSONL records in dependency order, always excluding credentials."""
    _validate_redaction_flags(
        include_llm_traces=include_llm_traces,
        include_source_content=include_source_content,
        include_pii=include_pii,
        confirm_all=confirm_all,
    )
    exported_llm_session_ids = {
        session_id
        for session_id, trace_class, allowed in session.execute(
            select(LLMSession.id, LLMSession.trace_class, LLMSession.external_export_allowed)
        )
        if _export_llm_session(trace_class, allowed, include_llm_traces=include_llm_traces)
    }
    for model in EXPORT_ORDER:
        statement = _export_statement(model)
        for row in session.scalars(statement):
            record_type = model.__name__
            if isinstance(row, LLMSession) and row.id not in exported_llm_session_ids:
                continue
            if (
                isinstance(row, (LLMFeedbackEvent, LLMProposal))
                and row.llm_session_id not in exported_llm_session_ids
            ):
                continue
            payload = _model_to_record(
                row,
                session=session,
                include_pii=include_pii,
                include_source_content=include_source_content,
            )
            # Keep learning evidence and eligible traces, but do not retain optional
            # links to a private trace that was omitted from the portable export.
            if isinstance(row, Attempt) and row.llm_session_id not in exported_llm_session_ids:
                payload["llm_session_id"] = None
            if (
                isinstance(row, LLMSession)
                and row.parent_session_id not in exported_llm_session_ids
            ):
                payload["parent_session_id"] = None
            yield json.dumps(
                {
                    "type": record_type,
                    "schema_version": SCHEMA_VERSION,
                    "record": payload,
                },
                sort_keys=True,
            )


def export_to_path(session: Session, path: Path, **kwargs: Any) -> int:
    """Write export JSONL to ``path`` and return the number of records."""
    count = 0
    with path.open("w", encoding="utf-8") as handle:
        for line in export_jsonl(session, **kwargs):
            handle.write(f"{line}\n")
            count += 1
    return count


def import_jsonl(
    session: Session,
    path: Path,
    *,
    dry_run: bool,
) -> ImportSummary:
    """Validate or apply a JSONL import file."""
    entries = _load_entries(path)
    _validate_import(session, entries)
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry["type"]] = counts.get(entry["type"], 0) + 1
    if dry_run:
        return ImportSummary(dry_run=True, counts=counts)
    try:
        reseed_audit = (
            counts.get("AuditLog", 0) > 0 and session.get_bind().dialect.name == "postgresql"
        )
        if reseed_audit:
            # Serialize imports with normal INSERTs before allocating explicit IDs.
            session.execute(text("LOCK TABLE audit_events IN SHARE ROW EXCLUSIVE MODE"))
        _apply_entries(session, entries)
        session.flush()
        if reseed_audit:
            # Explicit PostgreSQL IDs do not advance SERIAL. Never rewind a sequence
            # already ahead of the rows (e.g. deleted records or rolled-back writes).
            session.execute(
                text(
                    "SELECT setval(pg_get_serial_sequence('audit_events', 'id'), "
                    "GREATEST((SELECT MAX(id) FROM audit_events), "
                    "nextval(pg_get_serial_sequence('audit_events', 'id'))), true)"
                )
            )
    except Exception:
        session.rollback()
        raise
    return ImportSummary(dry_run=False, counts=counts)


def _validate_redaction_flags(
    *,
    include_llm_traces: str,
    include_source_content: str,
    include_pii: str,
    confirm_all: bool,
) -> None:
    values = (include_llm_traces, include_source_content, include_pii)
    if ALL_VALUE in values and not confirm_all:
        raise ExportImportError("redaction value 'all' requires --yes-i-mean-it")


def _export_llm_session(
    trace_class: str, external_export_allowed: bool, *, include_llm_traces: str
) -> bool:
    if include_llm_traces == ALL_VALUE:
        return True
    if include_llm_traces == "none":
        return False
    return trace_class == "evidence-grade" and external_export_allowed


def _export_statement(model: type[Any]) -> Any:
    statement = select(model).order_by(model.id)
    if model is LearningGoal:
        return statement.options(selectinload(LearningGoal.target_nodes))
    if model is Prompt:
        return statement.options(selectinload(Prompt.source_references))
    if model is PromptVersion:
        return statement.options(
            selectinload(PromptVersion.prompt).selectinload(Prompt.source_references)
        )
    if model is CapabilityTarget:
        return statement.options(
            selectinload(CapabilityTarget.target_nodes),
            selectinload(CapabilityTarget.target_competencies),
        )
    return statement


def _withhold_source_derived_export_text(
    include_source_content: str,
    source_reference_ids: list[str],
    *,
    session: Session,
) -> bool:
    """Return True when source-derived text must be redacted for this export mode."""
    if include_source_content == ALL_VALUE:
        return False
    if include_source_content == "none":
        return True
    if not source_reference_ids:
        return True
    for source_reference_id in source_reference_ids:
        source = session.get(SourceReference, source_reference_id)
        if source is None or source.source_visibility != "public":
            return True
    return False


def _model_to_record(
    row: Any, *, session: Session, include_pii: str, include_source_content: str
) -> dict[str, Any]:
    mapper = inspect(row).mapper
    record_type = row.__class__.__name__
    record: dict[str, Any] = {}
    excluded_fields = EXCLUDED_EXPORT_FIELDS.get(record_type, set())
    pii_fields = set(PII_FIELDS.get(record_type, set()))
    redacted_fields = set()
    if include_source_content != ALL_VALUE:
        redacted_fields.update(DEFAULT_REDACTED_FIELDS.get(record_type, set()))
    # Imported excerpts and generated descriptions inherit source visibility.
    # Unknown visibility fails closed unless the export explicitly opts into all content.
    if isinstance(row, KnowledgeNode) and row.provenance in {"imported", "llm-proposed"}:
        source_ids = [row.source_reference_id] if row.source_reference_id else []
        if _withhold_source_derived_export_text(
            include_source_content, source_ids, session=session
        ):
            redacted_fields.add("description")
    if isinstance(row, PromptVersion) and include_source_content != ALL_VALUE:
        prompt = row.prompt if row.prompt is not None else session.get(Prompt, row.prompt_id)
        if prompt is None:
            redacted_fields.add("body")
        elif prompt.authoring_method in {"imported", "llm-generated"}:
            source_ids = [reference.id for reference in prompt.source_references]
            if _withhold_source_derived_export_text(
                include_source_content, source_ids, session=session
            ):
                redacted_fields.add("body")
    source_content_fields = set()
    if record_type == "SourceReference" and include_source_content != ALL_VALUE:
        source_content_fields = SOURCE_CONTENT_FIELDS
    for column in mapper.columns:
        if column.key in excluded_fields:
            continue
        if include_pii != ALL_VALUE and column.key in pii_fields:
            continue
        if column.key in source_content_fields:
            continue
        if column.key in redacted_fields:
            record[column.key] = REDACTED_FIELD_VALUES[(record_type, column.key)]
            continue
        record[column.key] = _dump_value(getattr(row, column.key))
    if isinstance(row, LearningGoal):
        record["target_node_ids"] = [node.id for node in row.target_nodes]
    if isinstance(row, Prompt):
        record["source_reference_ids"] = [reference.id for reference in row.source_references]
    if isinstance(row, CapabilityTarget):
        record["target_node_ids"] = [node.id for node in row.target_nodes]
        record["target_competency_ids"] = [competency.id for competency in row.target_competencies]
    return record


def _dump_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _load_entries(path: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ExportImportError(f"line {line_number}: invalid JSON") from exc
            _validate_entry_shape(entry, line_number=line_number)
            entries.append(entry)
    return entries


def _validate_entry_shape(entry: Any, *, line_number: int) -> None:
    if not isinstance(entry, dict):
        raise ExportImportError(f"line {line_number}: entry must be an object")
    record_type = entry.get("type")
    if record_type not in MODEL_BY_TYPE:
        raise ExportImportError(f"line {line_number}: unknown type {record_type!r}")
    if entry.get("schema_version") != SCHEMA_VERSION:
        raise ExportImportError(f"line {line_number}: unsupported schema_version")
    record = entry.get("record")
    if not isinstance(record, dict):
        raise ExportImportError(f"line {line_number}: record must be an object")
    record_id = record.get("id")
    if record_type in INTEGER_ID_TYPES:
        if not isinstance(record_id, int) or isinstance(record_id, bool):
            raise ExportImportError(f"line {line_number}: record.id must be an integer")
    elif not isinstance(record_id, str):
        raise ExportImportError(f"line {line_number}: record.id must be a string")


def _validate_import(session: Session, entries: Sequence[dict[str, Any]]) -> None:
    # Reject malformed records before any lookup can autoflush pending session changes.
    seen: dict[str, set[Any]] = {record_type: set() for record_type in MODEL_BY_TYPE}
    for entry in entries:
        record_type = entry["type"]
        record = entry["record"]
        record_id = record["id"]
        if record_id in seen[record_type]:
            raise ExportImportError(f"duplicate import record {record_type}:{record_id}")
        seen[record_type].add(record_id)
        for field in _required_import_fields(record_type, record):
            if field not in record or record[field] is None:
                raise ExportImportError(f"{record_type}:{record_id} missing required field {field}")

    for entry in entries:
        record_type = entry["type"]
        record_id = entry["record"]["id"]
        model = MODEL_BY_TYPE[record_type]
        if session.get(model, record_id) is not None:
            raise ExportImportError(f"{record_type}:{record_id} already exists")

    imported_node_scopes = _imported_knowledge_node_scopes(entries)

    for entry in entries:
        record_type = entry["type"]
        record = entry["record"]
        if record_type == "ReviewCardState":
            subject_type = record.get("subject_type", "knowledge_node")
            if subject_type not in ("knowledge_node", "maintenance_item"):
                raise ExportImportError(f"ReviewCardState:{record['id']} invalid subject_type")
            dependency_type = (
                "KnowledgeNode" if subject_type == "knowledge_node" else "MaintenanceItem"
            )
            subject_id = record.get("subject_id")
            if not isinstance(subject_id, str) or not _id_exists(
                session, dependency_type, subject_id, seen
            ):
                raise ExportImportError(
                    f"ReviewCardState:{record['id']} references missing "
                    f"{dependency_type}:{subject_id}"
                )
        for field, dependency_type in DEPENDENCIES.get(record_type, {}).items():
            dependency_id = record.get(field)
            if dependency_id is None:
                continue
            if not _id_exists(session, dependency_type, dependency_id, seen):
                raise ExportImportError(
                    f"{record_type}:{record['id']} references missing "
                    f"{dependency_type}:{dependency_id}"
                )
        for key in RELATIONSHIP_KEYS.get(record_type, ()):
            values = record.get(key, [])
            if not isinstance(values, list):
                raise ExportImportError(f"{record_type}:{record['id']} {key} must be a list")
            dependency_type = _relationship_dependency_type(key)
            for dependency_id in values:
                if not isinstance(dependency_id, str) or not _id_exists(
                    session, dependency_type, dependency_id, seen
                ):
                    raise ExportImportError(
                        f"{record_type}:{record['id']} references missing "
                        f"{dependency_type}:{dependency_id}"
                    )
        if record_type == "KnowledgeEdge":
            _validate_import_knowledge_edge(session, record, imported_node_scopes)


def _imported_knowledge_node_scopes(entries: Sequence[dict[str, Any]]) -> dict[str, str]:
    scopes: dict[str, str] = {}
    for entry in entries:
        if entry["type"] != "KnowledgeNode":
            continue
        record = entry["record"]
        node_id = record["id"]
        ownership_scope = record.get("ownership_scope")
        if isinstance(ownership_scope, str):
            scopes[node_id] = ownership_scope
    return scopes


def _knowledge_node_ownership_scope(
    session: Session,
    node_id: str,
    imported_node_scopes: dict[str, str],
) -> str | None:
    if node_id in imported_node_scopes:
        return imported_node_scopes[node_id]
    node = session.get(KnowledgeNode, node_id)
    if node is None:
        return None
    return node.ownership_scope


def _validate_import_knowledge_edge(
    session: Session,
    record: dict[str, Any],
    imported_node_scopes: dict[str, str],
) -> None:
    edge_id = record["id"]
    source_node_id = record.get("source_node_id")
    target_node_id = record.get("target_node_id")
    if not isinstance(source_node_id, str) or not isinstance(target_node_id, str):
        return
    source_scope = record.get("source_scope")
    target_scope = record.get("target_scope")
    if target_scope is None:
        target_scope = source_scope
    is_graph_reference = bool(record.get("is_graph_reference", False))
    source_node_scope = _knowledge_node_ownership_scope(
        session, source_node_id, imported_node_scopes
    )
    target_node_scope = _knowledge_node_ownership_scope(
        session, target_node_id, imported_node_scopes
    )
    if source_node_scope is None or target_node_scope is None:
        return
    if source_node_scope != source_scope:
        raise ExportImportError(
            f"KnowledgeEdge:{edge_id} source endpoint {source_node_id!r} scope "
            f"{source_node_scope!r} does not match requested edge scope {source_scope!r}"
        )
    if target_node_scope != target_scope:
        raise ExportImportError(
            f"KnowledgeEdge:{edge_id} target endpoint {target_node_id!r} scope "
            f"{target_node_scope!r} does not match requested target_scope {target_scope!r}"
        )
    if source_scope != target_scope and not is_graph_reference:
        raise ExportImportError(
            f"KnowledgeEdge:{edge_id} cross-scope edges require is_graph_reference=True "
            "for personal/institutional linkage"
        )


def _id_exists(
    session: Session,
    record_type: str,
    record_id: Any,
    imported: dict[str, set[Any]],
) -> bool:
    if record_id in imported[record_type]:
        return True
    return session.get(MODEL_BY_TYPE[record_type], record_id) is not None


def _relationship_dependency_type(key: str) -> str:
    if key in {"target_node_ids", "knowledge_node_ids"}:
        return "KnowledgeNode"
    if key == "target_competency_ids":
        return "Competency"
    if key == "source_reference_ids":
        return "SourceReference"
    raise ExportImportError(f"unsupported relationship key {key!r}")


def _apply_pii_import_defaults(record_type: str, record: dict[str, Any]) -> None:
    """Fill required identity columns omitted from privacy-preserving exports."""
    if record_type == "User":
        if "username" not in record:
            record["username"] = f"imported-{record['id']}"
        if "display_name" not in record:
            record["display_name"] = "Imported user"
    elif record_type == "Learner" and "display_name" not in record:
        record["display_name"] = "Imported learner"


def _apply_entries(session: Session, entries: Iterable[dict[str, Any]]) -> None:
    pending_relationships: list[tuple[str, str, str, list[str]]] = []
    pending_session_parents: list[tuple[LLMSession, str]] = []
    type_order = {model.__name__: index for index, model in enumerate(EXPORT_ORDER)}
    current_model: type[Any] | None = None
    for entry in sorted(entries, key=lambda entry: type_order[entry["type"]]):
        model = MODEL_BY_TYPE[entry["type"]]
        if model is not current_model:
            # Column-only foreign keys do not establish ORM flush ordering.
            # Persist each dependency type before adding its dependent rows.
            session.flush()
            current_model = model
        record = dict(entry["record"])
        _apply_pii_import_defaults(entry["type"], record)
        for key in RELATIONSHIP_KEYS.get(entry["type"], ()):
            if (entry["type"], key) in PERSISTED_RELATIONSHIP_KEYS:
                continue  # Validate persisted JSON links without removing their values.
            pending_relationships.append(
                (entry["type"], key, record["id"], list(record.pop(key, [])))
            )
        table = model.__table__
        if not isinstance(table, Table):
            raise ExportImportError(f"{entry['type']} does not map to a concrete table")
        values = _coerce_record(table, record)
        # JSONL is ordered by ID within each type, so a child may precede its
        # parent. Insert sessions without the nullable self-reference first,
        # then restore the validated links after all referenced rows exist.
        parent_id = values.pop("parent_session_id", None) if model is LLMSession else None
        row = model(**values)
        session.add(row)
        if isinstance(row, LLMSession) and parent_id is not None:
            pending_session_parents.append((row, parent_id))
    session.flush()
    for child, parent_id in pending_session_parents:
        child.parent_session_id = parent_id
    session.flush()
    for record_type, key, record_id, related_ids in pending_relationships:
        if record_type == "LearningGoal":
            _insert_associations(
                session,
                learning_goal_nodes,
                left_column="learning_goal_id",
                right_column="knowledge_node_id",
                left_id=record_id,
                right_ids=related_ids,
            )
        elif record_type == "Prompt":
            _insert_associations(
                session,
                prompt_source_references,
                left_column="prompt_id",
                right_column="source_reference_id",
                left_id=record_id,
                right_ids=related_ids,
            )
        elif record_type == "CapabilityTarget" and key == "target_node_ids":
            _insert_associations(
                session,
                capability_target_nodes,
                left_column="capability_target_id",
                right_column="knowledge_node_id",
                left_id=record_id,
                right_ids=related_ids,
            )
        elif record_type == "CapabilityTarget" and key == "target_competency_ids":
            _insert_associations(
                session,
                capability_target_competencies,
                left_column="capability_target_id",
                right_column="competency_id",
                left_id=record_id,
                right_ids=related_ids,
            )
        else:
            raise ExportImportError(f"unsupported relationship key {key!r} for {record_type}")


def _coerce_record(table: Table, record: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    columns = {column.key: column for column in table.columns}
    for key, value in record.items():
        column = columns.get(key)
        if column is None:
            continue
        values[key] = _coerce_value(column, value)
    return values


def _coerce_value(column: Column[Any], value: Any) -> Any:
    if value is None:
        return None
    if _column_python_type(column) is datetime and isinstance(value, str):
        return datetime.fromisoformat(value)
    return value


def _insert_associations(
    session: Session,
    table: Table,
    *,
    left_column: str,
    right_column: str,
    left_id: str,
    right_ids: Sequence[str],
) -> None:
    for right_id in right_ids:
        session.execute(
            table.insert().values(
                {
                    left_column: left_id,
                    right_column: right_id,
                }
            )
        )
