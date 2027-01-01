"""Unit tests for import-time required column derivation."""

from __future__ import annotations

from sqlalchemy import Column, Integer, MetaData, String, Table

from lms.audit.models import AuditLog
from lms.auth.models import User
from lms.export_import import (
    REQUIRED_IMPORT_FIELDS_BY_TYPE,
    _required_import_fields,
    _table_required_import_fields,
)
from lms.graphs.models import KnowledgeNode
from lms.learners.models import Learner


def test_knowledge_node_table_requires_title_not_defaulted_columns() -> None:
    required = _table_required_import_fields(KnowledgeNode)

    assert "title" in required
    assert "knowledge_type" in required
    assert "ownership_scope" in required
    assert "status" not in required
    assert "provenance" not in required
    assert "created_at" not in required


def test_table_requires_primary_keys_without_generation() -> None:
    class AssignedKeys:
        __table__ = Table(
            "assigned_keys",
            MetaData(),
            Column("string_id", String, primary_key=True),
            Column("integer_id", Integer, primary_key=True),
        )

    assert _table_required_import_fields(AssignedKeys) == {"string_id", "integer_id"}
    assert "id" not in _table_required_import_fields(AuditLog)


def test_pii_identity_fields_optional_at_validate_import_time() -> None:
    user_table = REQUIRED_IMPORT_FIELDS_BY_TYPE["User"]
    learner_table = REQUIRED_IMPORT_FIELDS_BY_TYPE["Learner"]

    assert "username" in user_table
    assert "display_name" in user_table
    assert "display_name" in learner_table

    assert "username" not in _required_import_fields("User", {})
    assert "display_name" not in _required_import_fields("User", {})
    assert "display_name" not in _required_import_fields("Learner", {})


def test_required_import_fields_match_derived_registry_for_sample_models() -> None:
    for record_type, model in (
        ("User", User),
        ("Learner", Learner),
        ("KnowledgeNode", KnowledgeNode),
    ):
        assert REQUIRED_IMPORT_FIELDS_BY_TYPE[record_type] == _table_required_import_fields(model)
        assert _required_import_fields(record_type, {}).issubset(
            REQUIRED_IMPORT_FIELDS_BY_TYPE[record_type]
        )
