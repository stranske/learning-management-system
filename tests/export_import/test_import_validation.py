"""What a malformed import file is told, and where.

`import_jsonl` refuses an import for a dozen distinct reasons, and every one of those messages
carries a LINE NUMBER or a record identity. That is the whole point: an import file is machine
output someone is re-feeding into a database, often thousands of lines long, and "invalid JSON" on
its own is not actionable.

None of those branches were reached. The tests below assert the message locates the problem, not
merely that an error was raised — a refusal that cannot be acted on is only marginally better than
a silent corruption.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from lms.auth.models import User
from lms.export_import import SCHEMA_VERSION, ExportImportError, import_jsonl
from lms.graphs.models import KnowledgeNode
from lms.graphs.repository import create_knowledge_node
from lms.learners.models import Learner


def _write(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "import.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _entry(record_type: str = "User", **record) -> str:
    payload = {"id": "user-1", "email": "a@example.test", "username": "a", "display_name": "A"}
    payload.update(record)
    return json.dumps({"type": record_type, "schema_version": SCHEMA_VERSION, "record": payload})


def _node_line(node_id: str, *, ownership_scope: str = "personal", **fields: object) -> str:
    payload: dict[str, object] = {
        "id": node_id,
        "title": f"Node {node_id}",
        "knowledge_type": "conceptual",
        "ownership_scope": ownership_scope,
        "status": "published",
        "provenance": "manual",
    }
    payload.update(fields)
    return json.dumps(
        {"type": "KnowledgeNode", "schema_version": SCHEMA_VERSION, "record": payload}
    )


def _edge_line(
    edge_id: str,
    *,
    source_node_id: str,
    target_node_id: str,
    source_scope: str = "personal",
    target_scope: str = "personal",
    is_graph_reference: bool = False,
    **fields: object,
) -> str:
    payload: dict[str, object] = {
        "id": edge_id,
        "source_node_id": source_node_id,
        "target_node_id": target_node_id,
        "edge_type": "prerequisite",
        "source_scope": source_scope,
        "target_scope": target_scope,
        "is_graph_reference": is_graph_reference,
        "status": "published",
    }
    payload.update(fields)
    return json.dumps(
        {"type": "KnowledgeEdge", "schema_version": SCHEMA_VERSION, "record": payload}
    )


# ---------------------------------------------------------------------------------------------
# A valid file, so every refusal below is shown to be a refusal of something specific.
# ---------------------------------------------------------------------------------------------


def test_a_valid_file_validates(db_session: Session, tmp_path: Path):
    summary = import_jsonl(db_session, _write(tmp_path, _entry()), dry_run=True)

    assert summary.dry_run is True
    assert summary.counts == {"User": 1}


def test_blank_lines_are_skipped_not_counted(db_session: Session, tmp_path: Path):
    """A trailing newline is not a record. Counting it would report an import of n+1 rows."""
    summary = import_jsonl(db_session, _write(tmp_path, _entry(), "", "   "), dry_run=True)

    assert summary.counts == {"User": 1}


def test_a_dry_run_writes_nothing(db_session: Session, tmp_path: Path):
    """The whole reason `--dry-run` exists: validate a file against this database without
    touching it."""
    import_jsonl(db_session, _write(tmp_path, _entry()), dry_run=True)

    assert db_session.get(User, "user-1") is None


# ---------------------------------------------------------------------------------------------
# Line-level failures, each of which names its line.
# ---------------------------------------------------------------------------------------------


def test_invalid_json_names_the_line(db_session: Session, tmp_path: Path):
    """Third line of a thousand. Without the number the operator bisects the file by hand."""
    path = _write(
        tmp_path, _entry(), _entry(id="user-2", email="b@e.test", username="b"), "{ not json"
    )

    with pytest.raises(ExportImportError, match="line 3"):
        import_jsonl(db_session, path, dry_run=True)

    with pytest.raises(ExportImportError, match="invalid JSON"):
        import_jsonl(db_session, path, dry_run=True)


@pytest.mark.parametrize("payload", ["[1, 2, 3]", '"a string"', "42", "null"])
def test_an_entry_that_is_not_an_object_names_the_line(db_session, tmp_path: Path, payload):
    """All of these parse. The failure would otherwise be an AttributeError somewhere downstream
    with no line to point at."""
    path = _write(tmp_path, _entry(), payload)

    with pytest.raises(ExportImportError, match="line 2: entry must be an object"):
        import_jsonl(db_session, path, dry_run=True)


def test_an_unknown_record_type_is_quoted_back_with_its_line(db_session, tmp_path: Path):
    """A type from a newer export, or a typo. Quoting it is what tells the two apart."""
    line = json.dumps({"type": "Sprocket", "schema_version": SCHEMA_VERSION, "record": {"id": "x"}})

    with pytest.raises(ExportImportError, match="line 1: unknown type 'Sprocket'"):
        import_jsonl(db_session, _write(tmp_path, line), dry_run=True)


def test_a_wrong_schema_version_is_refused_before_anything_is_read(db_session, tmp_path: Path):
    """A future export's fields would be silently dropped, or a past one's silently defaulted.
    Refusing the whole file is the only safe answer."""
    line = json.dumps(
        {"type": "User", "schema_version": SCHEMA_VERSION + 1, "record": {"id": "user-1"}}
    )

    with pytest.raises(ExportImportError, match="line 1: unsupported schema_version"):
        import_jsonl(db_session, _write(tmp_path, line), dry_run=True)


def test_a_missing_schema_version_is_refused(db_session, tmp_path: Path):
    line = json.dumps({"type": "User", "record": {"id": "user-1"}})

    with pytest.raises(ExportImportError, match="unsupported schema_version"):
        import_jsonl(db_session, _write(tmp_path, line), dry_run=True)


def test_a_record_that_is_not_an_object_names_the_line(db_session, tmp_path: Path):
    line = json.dumps({"type": "User", "schema_version": SCHEMA_VERSION, "record": "user-1"})

    with pytest.raises(ExportImportError, match="line 1: record must be an object"):
        import_jsonl(db_session, _write(tmp_path, line), dry_run=True)


@pytest.mark.parametrize("bad_id", [42, None, ["user-1"], {"id": "user-1"}])
def test_a_non_string_record_id_names_the_line(db_session, tmp_path: Path, bad_id):
    """The id is the primary key and the deduplication key. A non-string one would compare unequal
    to every existing row and import as a new record."""
    line = json.dumps({"type": "User", "schema_version": SCHEMA_VERSION, "record": {"id": bad_id}})

    with pytest.raises(ExportImportError, match="line 1: record.id must be a string"):
        import_jsonl(db_session, _write(tmp_path, line), dry_run=True)


# ---------------------------------------------------------------------------------------------
# File-level failures, which name the record instead of the line.
# ---------------------------------------------------------------------------------------------


def test_a_duplicate_record_in_one_file_is_refused_by_identity(db_session, tmp_path: Path):
    """Two rows with one id: whichever lands second silently wins, and the file's own history of
    which is correct is lost. The message names the type and id rather than a line, because BOTH
    lines are implicated."""
    path = _write(tmp_path, _entry(), _entry(username="duplicate"))

    with pytest.raises(ExportImportError, match="duplicate import record User:user-1"):
        import_jsonl(db_session, path, dry_run=True)


def test_the_same_id_under_different_types_is_not_a_duplicate(db_session, tmp_path: Path):
    """Ids are unique per type, not globally. Refusing this would make a legitimate export
    unimportable."""
    user = _entry()
    learner = json.dumps(
        {
            "type": "Learner",
            "schema_version": SCHEMA_VERSION,
            "record": {"id": "user-1", "user_id": "user-1", "display_name": "A"},
        }
    )

    summary = import_jsonl(db_session, _write(tmp_path, user, learner), dry_run=True)

    assert summary.counts == {"User": 1, "Learner": 1}


def test_an_existing_record_is_refused_rather_than_overwritten(db_session, tmp_path: Path):
    """Import is additive. Silently overwriting would let a stale export undo newer work with no
    record that it happened."""
    db_session.add(User(id="user-1", email="a@example.test", username="a", display_name="A"))
    db_session.flush()

    with pytest.raises(ExportImportError, match="User:user-1 already exists"):
        import_jsonl(db_session, _write(tmp_path, _entry()), dry_run=True)


def test_a_missing_dependency_is_refused(db_session, tmp_path: Path):
    """A learner whose user is neither in the file nor in the database would import as an orphan —
    a row nobody can log in as and nothing links to."""
    learner = json.dumps(
        {
            "type": "Learner",
            "schema_version": SCHEMA_VERSION,
            "record": {"id": "learner-1", "user_id": "nobody", "display_name": "A"},
        }
    )

    with pytest.raises(ExportImportError):
        import_jsonl(db_session, _write(tmp_path, learner), dry_run=True)


def test_a_dependency_satisfied_within_the_same_file_is_accepted(db_session, tmp_path: Path):
    """The counterweight: an export writes parents and children into one file, so the check has to
    consider the file as well as the database. Requiring the parent to pre-exist would make every
    full export unimportable."""
    learner = json.dumps(
        {
            "type": "Learner",
            "schema_version": SCHEMA_VERSION,
            "record": {"id": "learner-1", "user_id": "user-1", "display_name": "A"},
        }
    )

    summary = import_jsonl(db_session, _write(tmp_path, _entry(), learner), dry_run=True)

    assert summary.counts == {"User": 1, "Learner": 1}


def test_a_dependency_already_in_the_database_is_accepted(db_session, tmp_path: Path):
    """The other half: importing a child into a database that already holds its parent."""
    db_session.add(User(id="user-9", email="z@example.test", username="z", display_name="Z"))
    db_session.flush()
    learner = json.dumps(
        {
            "type": "Learner",
            "schema_version": SCHEMA_VERSION,
            "record": {"id": "learner-1", "user_id": "user-9", "display_name": "Z"},
        }
    )

    summary = import_jsonl(db_session, _write(tmp_path, learner), dry_run=True)

    assert summary.counts == {"Learner": 1}


# ---------------------------------------------------------------------------------------------
# Applying.
# ---------------------------------------------------------------------------------------------


def test_applying_writes_the_records(db_session: Session, tmp_path: Path):
    summary = import_jsonl(db_session, _write(tmp_path, _entry()), dry_run=False)

    assert summary.dry_run is False
    assert summary.counts == {"User": 1}
    assert db_session.get(User, "user-1") is not None


def test_titleless_knowledge_node_is_rejected_on_dry_run(db_session: Session, tmp_path: Path):
    node_id = "node-missing-title"
    line = json.dumps(
        {
            "type": "KnowledgeNode",
            "schema_version": SCHEMA_VERSION,
            "record": {
                "id": node_id,
                "knowledge_type": "conceptual",
                "ownership_scope": "personal",
            },
        }
    )

    with pytest.raises(
        ExportImportError,
        match=f"KnowledgeNode:{node_id} missing required field title",
    ):
        import_jsonl(db_session, _write(tmp_path, line), dry_run=True)

    assert db_session.get(KnowledgeNode, node_id) is None


_TITLE_ABSENT = object()


def test_titleless_knowledge_node_is_rejected_on_apply(db_session: Session, tmp_path: Path):
    node_id = "node-missing-title-apply"
    line = json.dumps(
        {
            "type": "KnowledgeNode",
            "schema_version": SCHEMA_VERSION,
            "record": {
                "id": node_id,
                "knowledge_type": "conceptual",
                "ownership_scope": "personal",
            },
        }
    )

    with pytest.raises(
        ExportImportError,
        match=f"KnowledgeNode:{node_id} missing required field title",
    ):
        import_jsonl(db_session, _write(tmp_path, line), dry_run=False)

    assert db_session.get(KnowledgeNode, node_id) is None


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
@pytest.mark.parametrize(
    "title_value",
    [pytest.param(None, id="null"), pytest.param(_TITLE_ABSENT, id="absent")],
)
def test_required_field_rejects_absent_and_explicit_null(
    db_session: Session, tmp_path: Path, title_value: object, dry_run: bool
):
    """Explicit JSON null must fail the same way as omitting the column."""
    node_id = "node-null-title"
    record: dict[str, object] = {
        "id": node_id,
        "knowledge_type": "conceptual",
        "ownership_scope": "personal",
    }
    if title_value is not _TITLE_ABSENT:
        record["title"] = title_value
    line = json.dumps({"type": "KnowledgeNode", "schema_version": SCHEMA_VERSION, "record": record})

    with pytest.raises(
        ExportImportError,
        match=f"KnowledgeNode:{node_id} missing required field title",
    ):
        import_jsonl(db_session, _write(tmp_path, line), dry_run=dry_run)

    assert db_session.get(KnowledgeNode, node_id) is None


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
@pytest.mark.parametrize(
    ("model", "field"), [(User, "username"), (User, "display_name"), (Learner, "display_name")]
)
def test_required_identity_fields_reject_explicit_null(
    db_session: Session,
    tmp_path: Path,
    model: type[User] | type[Learner],
    field: str,
    dry_run: bool,
) -> None:
    record: dict[str, object] = {"id": "null-identity", field: None}
    lines = []
    if model is Learner:
        lines.append(_entry())
        record["user_id"] = "user-1"
    record_type = model.__name__
    lines.append(
        json.dumps({"type": record_type, "schema_version": SCHEMA_VERSION, "record": record})
    )

    with pytest.raises(
        ExportImportError, match=f"{record_type}:null-identity missing required field {field}"
    ):
        import_jsonl(db_session, _write(tmp_path, *lines), dry_run=dry_run)

    assert db_session.get(model, "null-identity") is None
    assert db_session.get(User, "user-1") is None


def test_dry_run_rejects_wrong_source_scope_on_edge(db_session: Session, tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        _node_line("node-src", ownership_scope="personal"),
        _node_line("node-tgt", ownership_scope="personal"),
        _edge_line(
            "edge-bad",
            source_node_id="node-src",
            target_node_id="node-tgt",
            source_scope="institutional",
            target_scope="personal",
        ),
    )

    with pytest.raises(ExportImportError, match="requested edge scope 'institutional'"):
        import_jsonl(db_session, path, dry_run=True)


def test_dry_run_rejects_edge_whose_scopes_disagree_with_same_file_nodes(
    db_session: Session, tmp_path: Path
) -> None:
    path = _write(
        tmp_path,
        _node_line("node-src", ownership_scope="personal"),
        _node_line("node-tgt", ownership_scope="institutional"),
        _edge_line(
            "edge-bad",
            source_node_id="node-src",
            target_node_id="node-tgt",
            source_scope="personal",
            target_scope="personal",
        ),
    )

    with pytest.raises(ExportImportError, match="KnowledgeEdge:edge-bad"):
        import_jsonl(db_session, path, dry_run=True)


def test_dry_run_rejects_scope_mismatch_when_edge_precedes_its_nodes(
    db_session: Session, tmp_path: Path
) -> None:
    path = _write(
        tmp_path,
        _edge_line(
            "edge-bad",
            source_node_id="node-src",
            target_node_id="node-tgt",
            source_scope="personal",
            target_scope="personal",
        ),
        _node_line("node-src", ownership_scope="personal"),
        _node_line("node-tgt", ownership_scope="institutional"),
    )

    with pytest.raises(
        ExportImportError, match=r"target endpoint 'node-tgt' scope 'institutional'"
    ):
        import_jsonl(db_session, path, dry_run=True)


def test_dry_run_rejects_scope_mismatch_against_pre_existing_node(
    db_session: Session, tmp_path: Path
) -> None:
    institutional = create_knowledge_node(
        db_session,
        title="Institutional anchor",
        knowledge_type="conceptual",
        scope="institutional",
        actor_id="user:alice",
    )
    db_session.commit()

    path = _write(
        tmp_path,
        _node_line("node-src", ownership_scope="personal"),
        _edge_line(
            "edge-bad",
            source_node_id="node-src",
            target_node_id=institutional.id,
            source_scope="personal",
            target_scope="personal",
        ),
    )

    with pytest.raises(
        ExportImportError,
        match=rf"target endpoint '{institutional.id}' scope 'institutional'",
    ):
        import_jsonl(db_session, path, dry_run=True)

    assert db_session.get(KnowledgeNode, institutional.id) is not None


def test_dry_run_rejects_unflagged_cross_scope_edge_with_matching_node_scopes(
    db_session: Session, tmp_path: Path
) -> None:
    path = _write(
        tmp_path,
        _node_line("node-src", ownership_scope="personal"),
        _node_line("node-tgt", ownership_scope="institutional"),
        _edge_line(
            "edge-bad",
            source_node_id="node-src",
            target_node_id="node-tgt",
            source_scope="personal",
            target_scope="institutional",
            is_graph_reference=False,
        ),
    )

    with pytest.raises(ExportImportError, match="is_graph_reference=True"):
        import_jsonl(db_session, path, dry_run=True)


def test_dry_run_rejects_graph_reference_with_incorrect_endpoint_labels(
    db_session: Session, tmp_path: Path
) -> None:
    path = _write(
        tmp_path,
        _node_line("node-src", ownership_scope="personal"),
        _node_line("node-tgt", ownership_scope="institutional"),
        _edge_line(
            "edge-bad",
            source_node_id="node-src",
            target_node_id="node-tgt",
            source_scope="personal",
            target_scope="personal",
            is_graph_reference=True,
        ),
    )

    with pytest.raises(ExportImportError, match=r"target endpoint 'node-tgt'"):
        import_jsonl(db_session, path, dry_run=True)


@pytest.mark.parametrize("dry_run", [True, False])
def test_apply_rejects_scope_mismatch_without_writing_rows(
    db_session: Session, tmp_path: Path, dry_run: bool
) -> None:
    path = _write(
        tmp_path,
        _node_line("node-src", ownership_scope="personal"),
        _node_line("node-tgt", ownership_scope="institutional"),
        _edge_line(
            "edge-bad",
            source_node_id="node-src",
            target_node_id="node-tgt",
            source_scope="personal",
            target_scope="personal",
        ),
    )

    with pytest.raises(ExportImportError):
        import_jsonl(db_session, path, dry_run=dry_run)

    assert db_session.get(KnowledgeNode, "node-src") is None
    assert db_session.get(KnowledgeNode, "node-tgt") is None


def test_a_file_that_fails_validation_writes_nothing(db_session: Session, tmp_path: Path):
    """Validation runs over the WHOLE file before anything is applied, so a bad line at the end
    cannot leave the first half imported."""
    path = _write(tmp_path, _entry(), "{ not json")

    with pytest.raises(ExportImportError):
        import_jsonl(db_session, path, dry_run=False)

    assert db_session.get(User, "user-1") is None
