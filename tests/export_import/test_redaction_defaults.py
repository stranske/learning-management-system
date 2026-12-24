"""Redaction defaults for export/import transport."""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from lms.auth.models import User
from lms.capability.models import CapabilityEstimate
from lms.cases.models import EvidencePacket
from lms.export_import import ExportImportError, export_jsonl
from lms.llm.models import LLMSession
from lms.sources.models import SourceReference


def test_default_export_excludes_local_only_source_body_and_pii(db_session: Session) -> None:
    db_session.add_all(
        [
            User(id="user-1", email="ada@example.com", username="ada", display_name="Ada"),
            SourceReference(
                id="source-1",
                source_type="markdown-file",
                stable_locator="/private/notes.md#one",
                content_hash="hash",
                source_visibility="local-only",
            ),
            LLMSession(
                id="llm-1",
                mode="study-coach",
                trace_class="formative",
                provider="fake",
                model="fake-model",
                response_summary="private coaching trace",
                external_export_allowed=True,
            ),
            LLMSession(
                id="llm-2",
                mode="practice",
                trace_class="evidence-grade",
                provider="fake",
                model="fake-model",
                response_summary="evidence summary",
                external_export_allowed=True,
            ),
        ]
    )
    db_session.commit()

    records = [json.loads(line) for line in export_jsonl(db_session)]
    by_type = {record["type"]: record for record in records if record["type"] != "LLMSession"}
    llm_ids = [record["record"]["id"] for record in records if record["type"] == "LLMSession"]

    assert "email" not in by_type["User"]["record"]
    assert by_type["SourceReference"]["record"]["source_visibility"] == "local-only"
    assert "body" not in by_type["SourceReference"]["record"]
    assert llm_ids == ["llm-2"]


def test_m5_redaction_excludes_inferred_capability_and_formative_llm_bodies(
    db_session: Session,
) -> None:
    db_session.add_all(
        [
            CapabilityEstimate(
                id="capability-estimate-1",
                target_id="capability-target-1",
                learner_id="learner-1",
                estimator_version="test",
                current_score=0.45,
                confidence=0.7,
                validity_scope="local demo",
                evidence_breakdown={"evidence-1": "weak"},
                commentary="Private inferred capability commentary.",
                commentary_redaction_class="internal-inferred-mastery",
            ),
            EvidencePacket(
                id="evidence-packet-1",
                case_id="case-1",
                title="Packet",
                source_reference_id="source-1",
                packet_metadata={"local_body": "private packet detail"},
            ),
            LLMSession(
                id="llm-formative",
                mode="study-coach",
                trace_class="formative",
                provider="fake",
                model="fake-model",
                response_summary="verbatim formative coaching trace",
                external_export_allowed=True,
            ),
            LLMSession(
                id="llm-evidence",
                mode="practice",
                trace_class="evidence-grade",
                provider="fake",
                model="fake-model",
                response_summary="evidence summary",
                external_export_allowed=True,
            ),
        ]
    )
    db_session.commit()

    records = [json.loads(line) for line in export_jsonl(db_session)]
    by_type = {record["type"]: record["record"] for record in records}
    llm_ids = [record["record"]["id"] for record in records if record["type"] == "LLMSession"]

    assert by_type["CapabilityEstimate"]["commentary"] == (
        "[redacted: inferred capability commentary]"
    )
    assert by_type["EvidencePacket"]["packet_metadata"] == {}
    assert llm_ids == ["llm-evidence"]
    assert "verbatim formative coaching trace" not in "\n".join(
        json.dumps(record) for record in records
    )


@pytest.mark.parametrize("heading_style", ["atx", "setext"])
@pytest.mark.parametrize("reverse_records", [False, True])
@pytest.mark.parametrize("nested_directory", [False, True])
def test_markdown_note_body_redacted_across_whole_default_export(
    db_session: Session,
    tmp_path: Path,
    heading_style: str,
    reverse_records: bool,
    nested_directory: bool,
) -> None:
    from lms.graphs.models import KnowledgeNode
    from lms.importers.markdown import import_markdown_notes

    note = tmp_path / "private.md"
    sentinels = ("SENTINEL_PRIVATE_PARENT_BODY_757", "SENTINEL_PRIVATE_CHILD_BODY_757")
    headings = (
        ("# Public heading", "## Child heading")
        if heading_style == "atx"
        else ("Public heading\n==============", "Child heading\n-------------")
    )
    notes = [note]
    if nested_directory:
        nested = tmp_path / "nested"
        nested.mkdir()
        notes.append(nested / "second-private.md")
    for path in notes:
        path.write_text(
            f"{headings[0]}\n{sentinels[0]}\n\n{headings[1]}\n{sentinels[1]}\n", encoding="utf-8"
        )
    import_markdown_notes(db_session, tmp_path if nested_directory else note)
    db_session.commit()
    nodes = db_session.query(KnowledgeNode).all()
    assert len(nodes) == 2 * len(notes)
    for node in nodes:
        source = db_session.get(SourceReference, node.source_reference_id)
        assert source is not None
        assert source.stable_locator == node.imported_from
        assert Path(source.stable_locator) in notes
    descriptions = {node.id: node.description for node in nodes}
    expected_sentinels = dict(zip(("Public heading", "Child heading"), sentinels, strict=True))
    assert all(expected_sentinels[node.title] in (node.description or "") for node in nodes)
    for options in ({}, {"include_source_content": "none"}):
        lines = list(export_jsonl(db_session, **options))
        assert all(sentinel not in "\n".join(lines) for sentinel in sentinels)
        exported = [json.loads(line) for line in lines]
        exported_nodes = [r["record"] for r in exported if r["type"] == "KnowledgeNode"]
        assert {r["id"] for r in exported_nodes} == {n.id for n in nodes}
        assert all(r["description"] is None for r in exported_nodes)
        assert all(r["source_reference_id"] for r in exported_nodes)
        assert sum(r["type"] == "KnowledgeEdge" for r in exported) == len(notes)
        assert all(r["record"]["content_hash"] for r in exported if r["type"] == "SourceReference")
    opted_in = [
        json.loads(line)
        for line in export_jsonl(db_session, include_source_content="all", confirm_all=True)
    ]
    assert {
        entry["record"]["id"]: entry["record"]["description"]
        for entry in opted_in
        if entry["type"] == "KnowledgeNode"
    } == descriptions
    assert {node.id: node.description for node in nodes} == descriptions
    from sqlalchemy import create_engine

    from lms.db.base import Base
    from lms.export_import import import_jsonl
    from lms.graphs.models import KnowledgeEdge

    source_ids = {node.id: node.source_reference_id for node in nodes}
    source_hashes = {source.id: source.content_hash for source in db_session.query(SourceReference)}
    graph_links = {
        edge.id: (edge.source_node_id, edge.target_node_id, edge.edge_type)
        for edge in db_session.query(KnowledgeEdge)
    }
    for mode in ("public-only", "none"):
        path = tmp_path / f"redacted-{mode}.jsonl"
        with patch.object(db_session, "get", wraps=db_session.get) as session_get:
            lines = list(export_jsonl(db_session, include_source_content=mode))
        if mode == "none":
            assert all(call.args[0] is not SourceReference for call in session_get.call_args_list)
        if reverse_records:
            lines.reverse()
        path.write_text(
            "\n".join(lines) + "\n",
            encoding="utf-8",
        )
        engine = create_engine("sqlite+pysqlite:///:memory:")
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")
                assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
                Base.metadata.create_all(connection)
            with Session(engine) as destination:
                import_jsonl(destination, path, dry_run=False)
                destination.commit()
                destination.expunge_all()
                restored = destination.query(KnowledgeNode).all()
                assert {node.id: node.source_reference_id for node in restored} == source_ids
                assert all(node.description is None for node in restored)
                assert {
                    source.id: source.content_hash for source in destination.query(SourceReference)
                } == source_hashes
                assert {
                    edge.id: (edge.source_node_id, edge.target_node_id, edge.edge_type)
                    for edge in destination.query(KnowledgeEdge)
                } == graph_links
                # Source locators survive the round-trip, but they must not
                # recover withheld bodies, even when the next export opts in.
                restored_stream = "\n".join(
                    export_jsonl(destination, include_source_content="all", confirm_all=True)
                )
                assert all(sentinel not in restored_stream for sentinel in sentinels)
        finally:
            engine.dispose()


@pytest.mark.parametrize("content_mode", ["public-only", "none"])
def test_redacted_export_preserves_persisted_excerpt_for_later_opt_in(
    db_session: Session, tmp_path: Path, content_mode: str
) -> None:
    from lms.graphs.models import KnowledgeNode
    from lms.importers.markdown import import_markdown_notes

    sentinel = "SENTINEL_PERSISTED_PRIVATE_BODY_757"
    note = tmp_path / "persisted.md"
    content = f"# Persisted excerpt\n{sentinel}\n"
    note.write_text(content, encoding="utf-8")
    import_markdown_notes(db_session, note)
    db_session.commit()
    db_session.expunge_all()

    redacted_stream = "\n".join(export_jsonl(db_session, include_source_content=content_mode))
    assert sentinel not in redacted_stream
    # A caller may commit other work after exporting. Redaction must not dirty
    # the source-derived description and erase the retained local excerpt.
    db_session.commit()
    db_session.expunge_all()
    assert db_session.query(KnowledgeNode).one().description == sentinel
    assert note.read_text(encoding="utf-8") == content

    opted_in_stream = "\n".join(
        export_jsonl(db_session, include_source_content="all", confirm_all=True)
    )
    opted_in_node = next(
        entry["record"]
        for entry in map(json.loads, opted_in_stream.splitlines())
        if entry["type"] == "KnowledgeNode"
    )
    assert opted_in_node["description"] == sentinel


def test_public_imported_description_obeys_none_and_preserves_authored_text(db_session, tmp_path):
    from lms.graphs.models import KnowledgeNode
    from lms.importers.markdown import import_markdown_notes

    note = tmp_path / "public.md"
    sentinel = "SENTINEL_PUBLIC_BODY_757"
    note.write_text(f"# Heading\n{sentinel}\n")
    import_markdown_notes(db_session, note, source_visibility="public")
    db_session.add(
        KnowledgeNode(
            id="authored",
            title="Authored",
            description="Authored description",
            knowledge_type="factual",
            ownership_scope="personal",
            provenance="manual",
        )
    )
    db_session.add(
        KnowledgeNode(
            id="legacy",
            title="Legacy import",
            description="SENTINEL_UNBOUND_757",
            knowledge_type="factual",
            ownership_scope="personal",
            provenance="imported",
        )
    )
    db_session.commit()
    public = "\n".join(export_jsonl(db_session))
    assert sentinel in public
    assert "SENTINEL_UNBOUND_757" not in public
    none = "\n".join(export_jsonl(db_session, include_source_content="none"))
    assert sentinel not in none
    assert "Authored description" in none


@pytest.mark.parametrize("write_to_file", [False, True], ids=["stdout", "file"])
@pytest.mark.parametrize(
    ("source_mode", "trace_mode"),
    [
        pytest.param(None, None, id="default"),
        pytest.param(None, "none", id="trace-free"),
        pytest.param("public-only", None, id="public-only"),
        pytest.param("none", None, id="source-free"),
        pytest.param("all", None, id="confirmed-all"),
    ],
)
def test_generated_source_visibility_export(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source_mode: str | None,
    trace_mode: str | None,
    write_to_file: bool,
) -> None:
    from sqlalchemy import create_engine

    from lms.__main__ import main
    from lms.db.base import Base
    from lms.export_import import import_jsonl
    from lms.graphs.models import KnowledgeEdge, KnowledgeNode

    source_visibilities = {"local": "local-only", "public": "public", "unavailable": "public"}
    for source_id, visibility in source_visibilities.items():
        db_session.add(
            SourceReference(
                id=source_id,
                source_type="markdown-file",
                stable_locator=f"notes/{source_id}.md",
                content_hash=f"hash-{source_id}",
                source_visibility=visibility,
            )
        )
    db_session.flush()

    nodes = {
        "generated-local": ("llm-proposed", "local"),
        "generated-public": ("llm-proposed", "public"),
        "generated-unresolved": ("llm-proposed", "unavailable"),
        "generated-unlinked": ("llm-proposed", None),
        "imported-local": ("imported", "local"),
        "imported-public": ("imported", "public"),
        "manual": ("manual", "local"),
    }
    descriptions = {node_id: f"SENTINEL_850_{node_id}" for node_id in nodes}
    for node_id, (provenance, source_id) in nodes.items():
        db_session.add(
            KnowledgeNode(
                id=node_id,
                title=node_id,
                description=descriptions[node_id],
                knowledge_type="factual",
                ownership_scope="personal",
                provenance=provenance,
                source_reference_id=source_id,
            )
        )
    db_session.flush()
    db_session.add_all(
        [
            KnowledgeEdge(
                id="edge",
                source_node_id="generated-local",
                target_node_id="manual",
                source_scope="personal",
                target_scope="personal",
            ),
            LLMSession(
                id="trace",
                mode="authoring-assist",
                trace_class="evidence-grade",
                provider="fake",
                model="fake-model",
                external_export_allowed=True,
            ),
        ]
    )
    db_session.commit()

    get_record = db_session.get

    def get_with_unresolved_source(model, record_id, **kwargs):
        # Simulate an unavailable visibility lookup with valid persisted foreign keys.
        if model is SourceReference and record_id == "unavailable":
            return None
        return get_record(model, record_id, **kwargs)

    bundle = tmp_path / "generated-descriptions.jsonl"
    argv = ["lms", "export"]
    if write_to_file:
        argv.extend(["--out", str(bundle)])
    if trace_mode is not None:
        argv.extend(["--include-llm-traces", trace_mode])
    if source_mode is not None:
        argv.extend(["--include-source-content", source_mode])
    if source_mode == "all":
        argv.append("--yes-i-mean-it")
    monkeypatch.setattr("sys.argv", argv)
    with (
        patch("lms.__main__.session_scope", return_value=nullcontext(db_session)),
        patch.object(db_session, "get", side_effect=get_with_unresolved_source),
    ):
        main()
    stdout = capsys.readouterr().out
    if write_to_file:
        assert stdout.startswith("export complete: ")
        stream = bundle.read_text(encoding="utf-8")
    else:
        stream = stdout
        bundle.write_text(stream, encoding="utf-8")
    records = {
        (entry["type"], entry["record"]["id"]): entry["record"]
        for entry in map(json.loads, stream.splitlines())
    }

    assert (("LLMSession", "trace") in records) is (trace_mode != "none")
    for source_id, visibility in source_visibilities.items():
        source = records["SourceReference", source_id]
        assert source["content_hash"] == f"hash-{source_id}"
        assert source["source_visibility"] == visibility
    edge = records["KnowledgeEdge", "edge"]
    assert (edge["source_node_id"], edge["target_node_id"]) == ("generated-local", "manual")
    for node_id, (provenance, source_id) in nodes.items():
        node = records["KnowledgeNode", node_id]
        assert node["provenance"] == provenance
        assert node["source_reference_id"] == source_id

    visible = {"manual"}
    if source_mode == "all":
        visible = set(nodes)
    elif source_mode != "none":
        visible.update({"generated-public", "imported-public"})
    assert {node_id for node_id, text in descriptions.items() if text in stream} == visible
    expected_descriptions = {
        node_id: description if node_id in visible else None
        for node_id, description in descriptions.items()
    }
    assert {
        node_id: records["KnowledgeNode", node_id]["description"] for node_id in nodes
    } == expected_descriptions

    db_session.commit()
    db_session.expunge_all()
    assert {node.id: node.description for node in db_session.query(KnowledgeNode)} == descriptions

    engine = create_engine("sqlite+pysqlite:///:memory:")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            Base.metadata.create_all(connection)
        with Session(engine) as destination:
            import_jsonl(destination, bundle, dry_run=False)
            destination.commit()
            restored_nodes = destination.query(KnowledgeNode).all()
            assert {node.id: node.description for node in restored_nodes} == expected_descriptions
            assert {
                node.id: (node.provenance, node.source_reference_id) for node in restored_nodes
            } == nodes
            assert {
                source.id: (source.content_hash, source.source_visibility)
                for source in destination.query(SourceReference)
            } == {
                source_id: (f"hash-{source_id}", visibility)
                for source_id, visibility in source_visibilities.items()
            }
            restored_edge = destination.query(KnowledgeEdge).one()
            assert (
                restored_edge.id,
                restored_edge.source_node_id,
                restored_edge.target_node_id,
            ) == (
                "edge",
                "generated-local",
                "manual",
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("visibility", ["public", "local-only"])
@pytest.mark.parametrize("content_mode", ["public-only", "none", "all"])
def test_authored_description_citing_source_survives_excerpt_redaction(
    db_session: Session, tmp_path: Path, visibility: str, content_mode: str
) -> None:
    from lms.graphs.models import KnowledgeNode
    from lms.importers.markdown import import_markdown_notes

    sentinel = "SENTINEL_CITED_SOURCE_BODY_757"
    note = tmp_path / "cited.md"
    note.write_text(f"# Cited source\n{sentinel}\n", encoding="utf-8")
    import_markdown_notes(db_session, note, source_visibility=visibility)
    db_session.commit()
    imported = db_session.query(KnowledgeNode).one()
    imported_id, source_id = imported.id, imported.source_reference_id
    authored_description = "My independently authored explanation with a source citation."
    db_session.add(
        KnowledgeNode(
            id="authored-with-citation",
            title="Authored explanation",
            description=authored_description,
            knowledge_type="factual",
            ownership_scope="personal",
            provenance="manual",
            source_reference_id=source_id,
        )
    )
    db_session.commit()
    db_session.expunge_all()

    stream = "\n".join(
        export_jsonl(
            db_session, include_source_content=content_mode, confirm_all=content_mode == "all"
        )
    )
    nodes = {
        entry["record"]["id"]: entry["record"]
        for entry in map(json.loads, stream.splitlines())
        if entry["type"] == "KnowledgeNode"
    }
    visible = content_mode == "all" or (content_mode == "public-only" and visibility == "public")
    assert (sentinel in stream) is visible
    assert nodes[imported_id]["description"] == (sentinel if visible else None)
    assert nodes["authored-with-citation"]["description"] == authored_description
    assert {node["source_reference_id"] for node in nodes.values()} == {source_id}


def test_private_import_requires_confirmation_before_exporting_any_records(
    db_session: Session, tmp_path: Path
) -> None:
    from lms.graphs.models import KnowledgeNode
    from lms.importers.markdown import import_markdown_notes

    sentinel = "SENTINEL_UNCONFIRMED_PRIVATE_BODY_757"
    note = tmp_path / "confirmation.md"
    note.write_text(f"# Confirmation probe\n{sentinel}\n", encoding="utf-8")
    import_markdown_notes(db_session, note)
    db_session.commit()

    # Consume the generator inside the assertion: validation must precede even
    # the first metadata record, so a failed export cannot leave a partial bundle.
    emitted: list[str] = []
    with pytest.raises(ExportImportError, match="requires --yes-i-mean-it"):
        emitted.extend(export_jsonl(db_session, include_source_content="all"))
    assert emitted == []

    confirmed = "\n".join(export_jsonl(db_session, include_source_content="all", confirm_all=True))
    assert sentinel in confirmed
    # Consent applies to one export; later exports still use private defaults.
    assert sentinel not in "\n".join(export_jsonl(db_session))
    assert sentinel not in "\n".join(export_jsonl(db_session, include_source_content="none"))
    assert db_session.query(KnowledgeNode).one().description == sentinel


@pytest.mark.parametrize("source_reference_id", [None, "missing-source"])
@pytest.mark.parametrize("content_mode", ["public-only", "none", "all"])
def test_imported_excerpt_with_unresolved_source_requires_explicit_opt_in(
    db_session: Session,
    tmp_path: Path,
    source_reference_id: str | None,
    content_mode: str,
) -> None:
    from lms.graphs.models import KnowledgeNode
    from lms.importers.markdown import import_markdown_notes

    sentinel = "SENTINEL_UNRESOLVED_SOURCE_BODY_757"
    note = tmp_path / "unresolved.md"
    note.write_text(f"# Unresolved source\n{sentinel}\n", encoding="utf-8")
    import_markdown_notes(db_session, note)
    db_session.commit()
    node = db_session.query(KnowledgeNode).one()
    # Legacy data may lack its source link or point to an unavailable source.
    # Neither case supplies evidence that the excerpt is public.
    node.source_reference_id = source_reference_id
    db_session.commit()
    db_session.expunge_all()

    stream = "\n".join(
        export_jsonl(
            db_session,
            include_source_content=content_mode,
            confirm_all=content_mode == "all",
        )
    )
    exported_node = next(
        entry["record"]
        for entry in map(json.loads, stream.splitlines())
        if entry["type"] == "KnowledgeNode"
    )
    assert (sentinel in stream) is (content_mode == "all")
    assert exported_node["description"] == (sentinel if content_mode == "all" else None)
    assert exported_node["source_reference_id"] == source_reference_id
    assert db_session.query(KnowledgeNode).one().description == sentinel


@pytest.mark.parametrize(
    "initial_visibility,current_visibility", [("public", "local-only"), ("local-only", "public")]
)
@pytest.mark.parametrize("content_mode", ["public-only", "none", "all"])
def test_imported_excerpt_export_uses_current_source_visibility(
    db_session: Session,
    tmp_path: Path,
    initial_visibility: str,
    current_visibility: str,
    content_mode: str,
) -> None:
    from lms.graphs.models import KnowledgeNode
    from lms.importers.markdown import import_markdown_notes

    sentinel = "SENTINEL_RECLASSIFIED_SOURCE_BODY_757"
    note = tmp_path / "reclassified.md"
    note.write_text(f"# Reclassified source\n{sentinel}\n", encoding="utf-8")
    import_markdown_notes(db_session, note, source_visibility=initial_visibility)
    db_session.commit()
    node = db_session.query(KnowledgeNode).one()
    source = db_session.get(SourceReference, node.source_reference_id)
    assert source is not None
    source_id, content_hash = source.id, source.content_hash

    # An export before reclassification must not cache the original permission.
    initial_stream = "\n".join(export_jsonl(db_session))
    assert (sentinel in initial_stream) is (initial_visibility == "public")
    source.source_visibility = current_visibility
    db_session.commit()
    db_session.expunge_all()

    stream = "\n".join(
        export_jsonl(
            db_session,
            include_source_content=content_mode,
            confirm_all=content_mode == "all",
        )
    )
    records = {entry["type"]: entry["record"] for entry in map(json.loads, stream.splitlines())}
    visible = content_mode == "all" or (
        content_mode == "public-only" and current_visibility == "public"
    )
    assert (sentinel in stream) is visible
    assert records["KnowledgeNode"]["description"] == (sentinel if visible else None)
    assert records["KnowledgeNode"]["source_reference_id"] == source_id
    assert records["SourceReference"]["source_visibility"] == current_visibility
    assert records["SourceReference"]["content_hash"] == content_hash
    assert db_session.query(KnowledgeNode).one().description == sentinel


@pytest.mark.parametrize("content_mode", ["public-only", "none", "all"])
def test_mixed_visibility_round_trip_preserves_only_exported_excerpts(
    db_session: Session, tmp_path: Path, content_mode: str
) -> None:
    from sqlalchemy import create_engine

    from lms.db.base import Base
    from lms.export_import import import_jsonl
    from lms.graphs.models import KnowledgeNode
    from lms.importers.markdown import import_markdown_notes

    sentinels = {
        "public": "SENTINEL_ROUND_TRIP_PUBLIC_BODY_757",
        "local-only": "SENTINEL_ROUND_TRIP_PRIVATE_BODY_757",
    }
    for visibility, sentinel in sentinels.items():
        note = tmp_path / f"{visibility}.md"
        note.write_text(f"# {visibility}\n{sentinel}\n", encoding="utf-8")
        import_markdown_notes(db_session, note, source_visibility=visibility)
    db_session.commit()

    expected_descriptions = {
        node.id: (
            sentinels[node.title]
            if content_mode == "all" or (content_mode == "public-only" and node.title == "public")
            else None
        )
        for node in db_session.query(KnowledgeNode)
    }
    source_links = {node.id: node.source_reference_id for node in db_session.query(KnowledgeNode)}
    source_metadata = {
        source.id: (source.content_hash, source.source_visibility)
        for source in db_session.query(SourceReference)
    }
    stream = "\n".join(
        export_jsonl(
            db_session, include_source_content=content_mode, confirm_all=content_mode == "all"
        )
    )
    path = tmp_path / "mixed.jsonl"
    path.write_text(stream + "\n", encoding="utf-8")
    engine = create_engine("sqlite+pysqlite:///:memory:")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as destination:
            import_jsonl(destination, path, dry_run=False)
            destination.commit()
            destination.expunge_all()
            restored = destination.query(KnowledgeNode).all()
            assert {node.id: node.description for node in restored} == expected_descriptions
            assert {node.id: node.source_reference_id for node in restored} == source_links
            assert {
                source.id: (source.content_hash, source.source_visibility)
                for source in destination.query(SourceReference)
            } == source_metadata
            # Even a later opt-in can only emit the excerpts the bundle retained.
            restored_stream = "\n".join(
                export_jsonl(destination, include_source_content="all", confirm_all=True)
            )
            for visibility, sentinel in sentinels.items():
                visible = content_mode == "all" or (
                    content_mode == "public-only" and visibility == "public"
                )
                assert (sentinel in stream) is visible
                assert (sentinel in restored_stream) is visible
    finally:
        engine.dispose()


def _seed_authoring_assist_dependencies(
    db_session: Session, *, source_visibility: str
) -> dict[str, str]:
    from lms.auth.models import User
    from lms.graphs.repository import create_knowledge_node
    from lms.learners.repository import create_learner_for_user, create_learning_goal
    from lms.sources.repository import create_source_reference

    user = User(
        id="user-authoring", email="a@example.test", username="author", display_name="Author"
    )
    db_session.add(user)
    db_session.flush()
    node = create_knowledge_node(
        db_session,
        title="Target concept",
        knowledge_type="conceptual",
        scope="personal",
        status="published",
        actor_id="user:author",
    )
    learner = create_learner_for_user(db_session, user_id=user.id, display_name="Author")
    goal = create_learning_goal(
        db_session,
        learner_id=learner.id,
        title="Goal",
        knowledge_type="conceptual",
        target_node_ids=[node.id],
        ownership_scope="personal",
    )
    source = create_source_reference(
        db_session,
        source_type="url",
        stable_locator="https://example.test/private-source",
        content="local-only source excerpt",
        actor_id="user:author",
        source_visibility=source_visibility,
    )
    db_session.commit()
    return {
        "node_id": node.id,
        "goal_id": goal.id,
        "source_id": source.id,
        "learner_id": learner.id,
    }


@pytest.mark.parametrize(
    "export_options",
    [{}, {"include_source_content": "public-only"}, {"include_source_content": "none"}],
    ids=["default", "public-only", "none"],
)
def test_authoring_assist_local_only_source_redacts_prompt_version_body(
    db_session: Session, export_options: dict[str, str]
) -> None:
    from lms.llm.authoring_assist import ProposalDraft, propose_authoring_drafts
    from lms.llm.budgets import DailyBudgetTracker
    from lms.llm.client import LLMClient
    from lms.llm.config import DEFAULT_MODE_MODELS, LLMConfig
    from lms.llm.providers import FakeProvider

    sentinel = "SENTINEL_AUTHORING_PRIVATE_PROMPT_BODY_941"
    ids = _seed_authoring_assist_dependencies(db_session, source_visibility="local-only")
    provider = FakeProvider(
        responder=lambda _model, _prompt: f"{sentinel}\nhttps://example.test/private-source"
    )
    config = LLMConfig(
        mode_models={**DEFAULT_MODE_MODELS, "authoring-assist": "fake-authoring-model"},
        global_daily_cap_micro_usd=1_000_000,
        default_provider="fake",
    )
    budget = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=1_000_000)
    client = LLMClient(config=config, providers={"fake": provider}, budget=budget)
    draft = ProposalDraft(
        related_node_title="Derived node",
        related_node_knowledge_type="conceptual",
        related_node_description="Supporting detail",
        prompt_body="Draft prompt input",
        prompt_knowledge_type="conceptual",
        prompt_intended_cognitive_action="explain",
        prompt_demand_level="medium",
        prompt_expected_answer_form="short-text",
        edge_type=None,
    )
    result = propose_authoring_drafts(
        db_session,
        client=client,
        source_reference_id=ids["source_id"],
        target_node_id=ids["node_id"],
        learning_goal_id=ids["goal_id"],
        actor_id="user:author",
        draft=draft,
        learner_id=ids["learner_id"],
    )
    db_session.commit()
    assert sentinel in result.prompt.versions[0].body
    assert sentinel in result.knowledge_node.description

    lines = list(export_jsonl(db_session, **export_options))
    stream = "\n".join(lines)
    assert sentinel not in stream
    records = [json.loads(line) for line in lines]
    version_rows = [entry["record"] for entry in records if entry["type"] == "PromptVersion"]
    assert len(version_rows) == 1
    assert version_rows[0]["body"] == "[redacted: source-derived prompt body]"
    node_rows = [entry["record"] for entry in records if entry["type"] == "KnowledgeNode"]
    proposed = next(row for row in node_rows if row["id"] == result.knowledge_node.id)
    assert proposed["description"] is None


def test_authoring_assist_local_only_source_preserves_body_when_export_opts_in(
    db_session: Session,
) -> None:
    from lms.llm.authoring_assist import ProposalDraft, propose_authoring_drafts
    from lms.llm.budgets import DailyBudgetTracker
    from lms.llm.client import LLMClient
    from lms.llm.config import DEFAULT_MODE_MODELS, LLMConfig
    from lms.llm.providers import FakeProvider

    sentinel = "SENTINEL_AUTHORING_PRIVATE_OPT_IN_BODY_941"
    ids = _seed_authoring_assist_dependencies(db_session, source_visibility="local-only")
    provider = FakeProvider(
        responder=lambda _model, _prompt: f"{sentinel}\nhttps://example.test/private-source"
    )
    config = LLMConfig(
        mode_models={**DEFAULT_MODE_MODELS, "authoring-assist": "fake-authoring-model"},
        global_daily_cap_micro_usd=1_000_000,
        default_provider="fake",
    )
    budget = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=1_000_000)
    client = LLMClient(config=config, providers={"fake": provider}, budget=budget)
    draft = ProposalDraft(
        related_node_title="Derived node",
        related_node_knowledge_type="conceptual",
        related_node_description="Supporting detail",
        prompt_body="Draft prompt input",
        prompt_knowledge_type="conceptual",
        prompt_intended_cognitive_action="explain",
        prompt_demand_level="medium",
        prompt_expected_answer_form="short-text",
        edge_type=None,
    )
    propose_authoring_drafts(
        db_session,
        client=client,
        source_reference_id=ids["source_id"],
        target_node_id=ids["node_id"],
        learning_goal_id=ids["goal_id"],
        actor_id="user:author",
        draft=draft,
        learner_id=ids["learner_id"],
    )
    db_session.commit()

    stream = "\n".join(export_jsonl(db_session, include_source_content="all", confirm_all=True))
    assert sentinel in stream
    records = [json.loads(line) for line in stream.splitlines()]
    version = next(entry["record"] for entry in records if entry["type"] == "PromptVersion")
    assert sentinel in version["body"]


@pytest.mark.parametrize("authoring_method", ["llm-generated", "imported"])
@pytest.mark.parametrize(
    "content_mode",
    [
        pytest.param(None, id="default"),
        "public-only",
        "none",
        "all",
    ],
)
@pytest.mark.parametrize("source_visibility", ["public", "local-only"])
def test_llm_generated_prompt_version_body_matches_include_source_content_modes(
    db_session: Session, authoring_method: str, source_visibility: str, content_mode: str | None
) -> None:
    from lms.auth.models import User
    from lms.graphs.models import KnowledgeNode
    from lms.learners.models import Learner, LearningGoal
    from lms.prompts.models import Prompt, PromptVersion

    sentinel = (
        f"SENTINEL_PROMPT_VERSION_MODE_{authoring_method}_{source_visibility}_{content_mode}_941"
    )
    user = User(id="user-pv", email="pv@example.test", username="pv", display_name="PV")
    learner = Learner(id="learner-pv", user_id=user.id, display_name="PV")
    source = SourceReference(
        id="source-pv",
        source_type="markdown-file",
        stable_locator="notes/pv.md",
        content_hash="hash-pv",
        source_visibility=source_visibility,
    )
    node = KnowledgeNode(
        id="node-pv",
        title="Node",
        knowledge_type="conceptual",
        ownership_scope="personal",
        status="published",
        provenance="manual",
    )
    goal = LearningGoal(
        id="goal-pv",
        learner_id=learner.id,
        title="Goal",
        knowledge_type="conceptual",
        ownership_scope="personal",
    )
    goal.target_nodes.append(node)
    prompt = Prompt(
        id="prompt-pv",
        target_node_id=node.id,
        learning_goal_id=goal.id,
        knowledge_type="conceptual",
        intended_cognitive_action="explain",
        demand_level="medium",
        expected_answer_form="short-text",
        status="draft",
        authoring_method=authoring_method,
        authoring_actor="user:pv",
        llm_model="fake-model" if authoring_method == "llm-generated" else None,
    )
    prompt.source_references.append(source)
    version = PromptVersion(
        id="prompt-version-pv",
        prompt_id=prompt.id,
        version_number=1,
        body=sentinel,
        created_by="user:pv",
    )
    db_session.add_all([user, learner, source, node, goal, prompt, version])
    db_session.commit()
    db_session.expunge_all()

    export_kwargs: dict[str, str | bool] = {}
    if content_mode is not None:
        export_kwargs["include_source_content"] = content_mode
    if content_mode == "all":
        export_kwargs["confirm_all"] = True
    stream = "\n".join(export_jsonl(db_session, **export_kwargs))
    exported_version = next(
        entry["record"]
        for entry in map(json.loads, stream.splitlines())
        if entry["type"] == "PromptVersion"
    )
    effective_mode = content_mode or "public-only"
    visible = effective_mode == "all" or (
        effective_mode == "public-only" and source_visibility == "public"
    )
    assert (sentinel in stream) is visible
    if visible:
        assert exported_version["body"] == sentinel
    else:
        assert exported_version["body"] == "[redacted: source-derived prompt body]"
    assert db_session.get(PromptVersion, "prompt-version-pv").body == sentinel


@pytest.mark.parametrize("authoring_method", ["llm-generated", "imported"])
@pytest.mark.parametrize(
    "source_visibilities",
    [
        pytest.param(["public", "local-only"], id="public-then-local-only"),
        pytest.param(["local-only", "public"], id="local-only-then-public"),
        pytest.param([], id="no-source-links"),
    ],
)
def test_prompt_version_body_fail_closed_for_mixed_or_missing_sources(
    db_session: Session, authoring_method: str, source_visibilities: list[str]
) -> None:
    """Mixed-visibility or unlinked sources redact by default and under none; all retains."""
    from lms.auth.models import User
    from lms.graphs.models import KnowledgeNode
    from lms.learners.models import Learner, LearningGoal
    from lms.prompts.models import Prompt, PromptVersion

    sentinel = f"SENTINEL_PV_FAILCLOSED_{authoring_method}_{len(source_visibilities)}_941"
    user = User(id="user-pvfc", email="pvfc@example.test", username="pvfc", display_name="PVFC")
    learner = Learner(id="learner-pvfc", user_id=user.id, display_name="PVFC")
    sources = [
        SourceReference(
            id=f"source-pvfc-{index}",
            source_type="markdown-file",
            stable_locator=f"notes/pvfc-{index}.md",
            content_hash=f"hash-pvfc-{index}",
            source_visibility=visibility,
        )
        for index, visibility in enumerate(source_visibilities)
    ]
    node = KnowledgeNode(
        id="node-pvfc",
        title="Node",
        knowledge_type="conceptual",
        ownership_scope="personal",
        status="published",
        provenance="manual",
    )
    goal = LearningGoal(
        id="goal-pvfc",
        learner_id=learner.id,
        title="Goal",
        knowledge_type="conceptual",
        ownership_scope="personal",
    )
    goal.target_nodes.append(node)
    prompt = Prompt(
        id="prompt-pvfc",
        target_node_id=node.id,
        learning_goal_id=goal.id,
        knowledge_type="conceptual",
        intended_cognitive_action="explain",
        demand_level="medium",
        expected_answer_form="short-text",
        status="draft",
        authoring_method=authoring_method,
        authoring_actor="user:pvfc",
        llm_model="fake-model" if authoring_method == "llm-generated" else None,
    )
    prompt.source_references.extend(sources)
    version = PromptVersion(
        id="prompt-version-pvfc",
        prompt_id=prompt.id,
        version_number=1,
        body=sentinel,
        created_by="user:pvfc",
    )
    db_session.add_all([user, learner, *sources, node, goal, prompt, version])
    db_session.commit()
    db_session.expunge_all()

    for export_kwargs in (
        {},
        {"include_source_content": "none"},
    ):
        stream = "\n".join(export_jsonl(db_session, **export_kwargs))
        assert sentinel not in stream
        exported_version = next(
            entry["record"]
            for entry in map(json.loads, stream.splitlines())
            if entry["type"] == "PromptVersion"
        )
        assert exported_version["body"] == "[redacted: source-derived prompt body]"

    stream = "\n".join(export_jsonl(db_session, include_source_content="all", confirm_all=True))
    assert sentinel in stream
    exported_version = next(
        entry["record"]
        for entry in map(json.loads, stream.splitlines())
        if entry["type"] == "PromptVersion"
    )
    assert exported_version["body"] == sentinel
    assert db_session.get(PromptVersion, "prompt-version-pvfc").body == sentinel


@pytest.mark.parametrize("authoring_method", ["llm-generated", "imported"])
@pytest.mark.parametrize("source_visibility", ["public", "local-only"])
def test_prompt_version_default_export_matches_explicit_public_only(
    db_session: Session, authoring_method: str, source_visibility: str
) -> None:
    """Default export uses public-only semantics for source-derived prompt bodies."""
    from lms.auth.models import User
    from lms.graphs.models import KnowledgeNode
    from lms.learners.models import Learner, LearningGoal
    from lms.prompts.models import Prompt, PromptVersion

    sentinel = f"SENTINEL_DEFAULT_EQUALS_PUBLIC_ONLY_{authoring_method}_{source_visibility}_941"
    user = User(
        id=f"user-def-{authoring_method[:3]}",
        email="def@example.test",
        username="def",
        display_name="Def",
    )
    learner = Learner(id=f"learner-def-{authoring_method[:3]}", user_id=user.id, display_name="Def")
    source = SourceReference(
        id=f"source-def-{source_visibility}",
        source_type="markdown-file",
        stable_locator="notes/def.md",
        content_hash="hash-def",
        source_visibility=source_visibility,
    )
    node = KnowledgeNode(
        id=f"node-def-{authoring_method[:3]}",
        title="Node",
        knowledge_type="conceptual",
        ownership_scope="personal",
        status="published",
        provenance="manual",
    )
    goal = LearningGoal(
        id=f"goal-def-{authoring_method[:3]}",
        learner_id=learner.id,
        title="Goal",
        knowledge_type="conceptual",
        ownership_scope="personal",
    )
    goal.target_nodes.append(node)
    prompt = Prompt(
        id=f"prompt-def-{authoring_method[:3]}",
        target_node_id=node.id,
        learning_goal_id=goal.id,
        knowledge_type="conceptual",
        intended_cognitive_action="explain",
        demand_level="medium",
        expected_answer_form="short-text",
        status="draft",
        authoring_method=authoring_method,
        authoring_actor="user:def",
        llm_model="fake-model" if authoring_method == "llm-generated" else None,
    )
    prompt.source_references.append(source)
    version = PromptVersion(
        id=f"prompt-version-def-{authoring_method[:3]}",
        prompt_id=prompt.id,
        version_number=1,
        body=sentinel,
        created_by="user:def",
    )
    db_session.add_all([user, learner, source, node, goal, prompt, version])
    db_session.commit()
    db_session.expunge_all()

    def prompt_version_body(**export_options: str) -> str:
        stream = export_jsonl(db_session, **export_options)
        exported = next(
            entry["record"] for entry in map(json.loads, stream) if entry["type"] == "PromptVersion"
        )
        return exported["body"]

    assert prompt_version_body() == prompt_version_body(include_source_content="public-only")


@pytest.mark.parametrize("content_mode", ["public-only", "none", "all"])
def test_llm_generated_prompt_version_unresolved_source_requires_explicit_opt_in(
    db_session: Session, content_mode: str
) -> None:
    """Fail closed when a linked source row is unavailable during export."""
    from unittest.mock import patch

    from lms.auth.models import User
    from lms.graphs.models import KnowledgeNode
    from lms.learners.models import Learner, LearningGoal
    from lms.prompts.models import Prompt, PromptVersion

    sentinel = "SENTINEL_UNRESOLVED_PROMPT_VERSION_BODY_941"
    source_id = "missing-source-pv"
    user = User(id="user-unres", email="u@example.test", username="unres", display_name="U")
    learner = Learner(id="learner-unres", user_id=user.id, display_name="U")
    source = SourceReference(
        id=source_id,
        source_type="markdown-file",
        stable_locator="notes/missing.md",
        content_hash="hash-missing",
        source_visibility="public",
    )
    node = KnowledgeNode(
        id="node-unres",
        title="Node",
        knowledge_type="conceptual",
        ownership_scope="personal",
        status="published",
        provenance="manual",
    )
    goal = LearningGoal(
        id="goal-unres",
        learner_id=learner.id,
        title="Goal",
        knowledge_type="conceptual",
        ownership_scope="personal",
    )
    goal.target_nodes.append(node)
    prompt = Prompt(
        id="prompt-unres",
        target_node_id=node.id,
        learning_goal_id=goal.id,
        knowledge_type="conceptual",
        intended_cognitive_action="explain",
        demand_level="medium",
        expected_answer_form="short-text",
        status="draft",
        authoring_method="llm-generated",
        authoring_actor="user:unres",
        llm_model="fake-model",
    )
    prompt.source_references.append(source)
    version = PromptVersion(
        id="prompt-version-unres",
        prompt_id=prompt.id,
        version_number=1,
        body=sentinel,
        created_by="user:unres",
    )
    db_session.add_all([user, learner, source, node, goal, prompt, version])
    db_session.commit()
    db_session.expunge_all()

    get_record = db_session.get

    def get_with_missing_source(model, record_id, **kwargs):
        if model is SourceReference and record_id == source_id:
            return None
        return get_record(model, record_id, **kwargs)

    with patch.object(db_session, "get", side_effect=get_with_missing_source):
        stream = "\n".join(
            export_jsonl(
                db_session,
                include_source_content=content_mode,
                confirm_all=content_mode == "all",
            )
        )
    exported_version = next(
        entry["record"]
        for entry in map(json.loads, stream.splitlines())
        if entry["type"] == "PromptVersion"
    )
    visible = content_mode == "all"
    assert (sentinel in stream) is visible
    if visible:
        assert exported_version["body"] == sentinel
    else:
        assert exported_version["body"] == "[redacted: source-derived prompt body]"
    assert db_session.get(PromptVersion, "prompt-version-unres").body == sentinel


@pytest.mark.parametrize("content_mode", ["default", "none", "all"])
def test_prompt_version_with_missing_prompt_requires_explicit_opt_in(
    db_session: Session, content_mode: str
) -> None:
    from lms.prompts.models import PromptVersion

    sentinel = "SENTINEL_PROMPT_VERSION_MISSING_PARENT_941"
    db_session.add(
        PromptVersion(
            id="orphaned-version",
            prompt_id="missing-prompt",
            version_number=1,
            body=sentinel,
            created_by="user:author",
        )
    )
    db_session.commit()
    db_session.expunge_all()

    options = {} if content_mode == "default" else {"include_source_content": content_mode}
    lines = list(export_jsonl(db_session, confirm_all=content_mode == "all", **options))
    expected_body = sentinel if content_mode == "all" else "[redacted: source-derived prompt body]"
    version = next(
        entry["record"] for entry in map(json.loads, lines) if entry["type"] == "PromptVersion"
    )

    assert version["body"] == expected_body
    assert any(sentinel in line for line in lines) == (content_mode == "all")


def test_prompt_version_none_mode_skips_source_visibility_lookup(db_session: Session) -> None:
    """Source-derived prompt bodies redact on 'none' without resolving linked sources."""
    from lms.auth.models import User
    from lms.graphs.models import KnowledgeNode
    from lms.learners.models import Learner, LearningGoal
    from lms.prompts.models import Prompt, PromptVersion

    sentinel = "SENTINEL_PROMPT_VERSION_NONE_SKIP_LOOKUP_941"
    user = User(id="user-none", email="n@example.test", username="none", display_name="None")
    learner = Learner(id="learner-none", user_id=user.id, display_name="None")
    source = SourceReference(
        id="source-none",
        source_type="markdown-file",
        stable_locator="notes/none.md",
        content_hash="hash-none",
        source_visibility="local-only",
    )
    node = KnowledgeNode(
        id="node-none",
        title="Node",
        knowledge_type="conceptual",
        ownership_scope="personal",
        status="published",
        provenance="manual",
    )
    goal = LearningGoal(
        id="goal-none",
        learner_id=learner.id,
        title="Goal",
        knowledge_type="conceptual",
        ownership_scope="personal",
    )
    goal.target_nodes.append(node)
    prompt = Prompt(
        id="prompt-none",
        target_node_id=node.id,
        learning_goal_id=goal.id,
        knowledge_type="conceptual",
        intended_cognitive_action="explain",
        demand_level="medium",
        expected_answer_form="short-text",
        status="draft",
        authoring_method="llm-generated",
        authoring_actor="user:none",
        llm_model="fake-model",
    )
    prompt.source_references.append(source)
    version = PromptVersion(
        id="prompt-version-none",
        prompt_id=prompt.id,
        version_number=1,
        body=sentinel,
        created_by="user:none",
    )
    db_session.add_all([user, learner, source, node, goal, prompt, version])
    db_session.commit()
    db_session.expunge_all()

    with patch.object(db_session, "get", wraps=db_session.get) as session_get:
        stream = "\n".join(export_jsonl(db_session, include_source_content="none"))
    assert all(call.args[0] is not SourceReference for call in session_get.call_args_list)
    exported_version = next(
        entry["record"]
        for entry in map(json.loads, stream.splitlines())
        if entry["type"] == "PromptVersion"
    )
    assert sentinel not in stream
    assert exported_version["body"] == "[redacted: source-derived prompt body]"


def test_human_authored_prompt_version_body_not_redacted_for_local_source(
    db_session: Session,
) -> None:
    from lms.auth.models import User
    from lms.graphs.models import KnowledgeNode
    from lms.learners.models import Learner, LearningGoal
    from lms.prompts.models import Prompt, PromptVersion

    sentinel = "SENTINEL_HUMAN_AUTHORED_PROMPT_BODY_941"
    user = User(id="user-human", email="h@example.test", username="human", display_name="Human")
    learner = Learner(id="learner-human", user_id=user.id, display_name="Human")
    source = SourceReference(
        id="source-human",
        source_type="markdown-file",
        stable_locator="notes/human.md",
        content_hash="hash-human",
        source_visibility="local-only",
    )
    node = KnowledgeNode(
        id="node-human",
        title="Node",
        knowledge_type="conceptual",
        ownership_scope="personal",
        status="published",
        provenance="manual",
    )
    goal = LearningGoal(
        id="goal-human",
        learner_id=learner.id,
        title="Goal",
        knowledge_type="conceptual",
        ownership_scope="personal",
    )
    goal.target_nodes.append(node)
    prompt = Prompt(
        id="prompt-human",
        target_node_id=node.id,
        learning_goal_id=goal.id,
        knowledge_type="conceptual",
        intended_cognitive_action="explain",
        demand_level="medium",
        expected_answer_form="short-text",
        status="draft",
        authoring_method="human-authored",
        authoring_actor="user:human",
    )
    prompt.source_references.append(source)
    version = PromptVersion(
        id="prompt-version-human",
        prompt_id=prompt.id,
        version_number=1,
        body=sentinel,
        created_by="user:human",
    )
    db_session.add_all([user, learner, source, node, goal, prompt, version])
    db_session.commit()

    for options in ({}, {"include_source_content": "none"}):
        stream = "\n".join(export_jsonl(db_session, **options))
        exported = next(
            entry["record"]
            for entry in map(json.loads, stream.splitlines())
            if entry["type"] == "PromptVersion"
        )
        assert sentinel in stream
        assert exported["body"] == sentinel


def test_authoring_assist_public_source_keeps_prompt_version_body_in_default_export(
    db_session: Session,
) -> None:
    from lms.llm.authoring_assist import ProposalDraft, propose_authoring_drafts
    from lms.llm.budgets import DailyBudgetTracker
    from lms.llm.client import LLMClient
    from lms.llm.config import DEFAULT_MODE_MODELS, LLMConfig
    from lms.llm.providers import FakeProvider

    sentinel = "SENTINEL_AUTHORING_PUBLIC_PROMPT_BODY_941"
    ids = _seed_authoring_assist_dependencies(db_session, source_visibility="public")
    provider = FakeProvider(
        responder=lambda _model, _prompt: f"{sentinel}\nhttps://example.test/private-source"
    )
    config = LLMConfig(
        mode_models={**DEFAULT_MODE_MODELS, "authoring-assist": "fake-authoring-model"},
        global_daily_cap_micro_usd=1_000_000,
        default_provider="fake",
    )
    budget = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=1_000_000)
    client = LLMClient(config=config, providers={"fake": provider}, budget=budget)
    draft = ProposalDraft(
        related_node_title="Derived node",
        related_node_knowledge_type="conceptual",
        related_node_description="Supporting detail",
        prompt_body="Draft prompt input",
        prompt_knowledge_type="conceptual",
        prompt_intended_cognitive_action="explain",
        prompt_demand_level="medium",
        prompt_expected_answer_form="short-text",
        edge_type=None,
    )
    propose_authoring_drafts(
        db_session,
        client=client,
        source_reference_id=ids["source_id"],
        target_node_id=ids["node_id"],
        learning_goal_id=ids["goal_id"],
        actor_id="user:author",
        draft=draft,
        learner_id=ids["learner_id"],
    )
    db_session.commit()

    stream = "\n".join(export_jsonl(db_session))
    assert sentinel in stream
    version = next(
        entry["record"]
        for entry in map(json.loads, stream.splitlines())
        if entry["type"] == "PromptVersion"
    )
    assert sentinel in version["body"]


def _authoring_assist_echo_proposal(
    db_session: Session,
    *,
    user_suffix: str,
    source_visibility: str,
    sentinel: str,
) -> None:
    """Run propose_authoring_drafts with a fake provider that echoes ``sentinel``."""
    from lms.auth.models import User
    from lms.graphs.repository import create_knowledge_node
    from lms.learners.repository import create_learner_for_user, create_learning_goal
    from lms.llm.authoring_assist import ProposalDraft, propose_authoring_drafts
    from lms.llm.budgets import DailyBudgetTracker
    from lms.llm.client import LLMClient
    from lms.llm.config import DEFAULT_MODE_MODELS, LLMConfig
    from lms.llm.providers import FakeProvider
    from lms.sources.repository import create_source_reference

    actor = f"user:author-{user_suffix}"
    user = User(
        id=f"user-authoring-{user_suffix}",
        email=f"a-{user_suffix}@example.test",
        username=f"author-{user_suffix}",
        display_name="Author",
    )
    db_session.add(user)
    db_session.flush()
    node = create_knowledge_node(
        db_session,
        title=f"Target concept {user_suffix}",
        knowledge_type="conceptual",
        scope="personal",
        status="published",
        actor_id=actor,
    )
    learner = create_learner_for_user(
        db_session, user_id=user.id, display_name=f"Author {user_suffix}"
    )
    goal = create_learning_goal(
        db_session,
        learner_id=learner.id,
        title="Goal",
        knowledge_type="conceptual",
        target_node_ids=[node.id],
        ownership_scope="personal",
    )
    source = create_source_reference(
        db_session,
        source_type="url",
        stable_locator=f"https://example.test/source-{user_suffix}",
        content="source excerpt",
        actor_id=actor,
        source_visibility=source_visibility,
    )
    provider = FakeProvider(
        responder=lambda _model, _prompt: f"{sentinel}\n{source.stable_locator}"
    )
    config = LLMConfig(
        mode_models={**DEFAULT_MODE_MODELS, "authoring-assist": "fake-authoring-model"},
        global_daily_cap_micro_usd=1_000_000,
        default_provider="fake",
    )
    budget = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=1_000_000)
    client = LLMClient(config=config, providers={"fake": provider}, budget=budget)
    draft = ProposalDraft(
        related_node_title="Derived node",
        related_node_knowledge_type="conceptual",
        related_node_description="Supporting detail",
        prompt_body="Draft prompt input",
        prompt_knowledge_type="conceptual",
        prompt_intended_cognitive_action="explain",
        prompt_demand_level="medium",
        prompt_expected_answer_form="short-text",
        edge_type=None,
    )
    propose_authoring_drafts(
        db_session,
        client=client,
        source_reference_id=source.id,
        target_node_id=node.id,
        learning_goal_id=goal.id,
        actor_id=actor,
        draft=draft,
        learner_id=learner.id,
    )


def test_authoring_assist_mixed_visibility_public_default_private_all_export(
    db_session: Session,
) -> None:
    """Public prompts stay readable by default; local-only bodies require include_source_content=all."""
    public_sentinel = "SENTINEL_ACCEPTANCE_PUBLIC_PROMPT_941"
    private_sentinel = "SENTINEL_ACCEPTANCE_PRIVATE_PROMPT_941"
    _authoring_assist_echo_proposal(
        db_session, user_suffix="pub", source_visibility="public", sentinel=public_sentinel
    )
    _authoring_assist_echo_proposal(
        db_session, user_suffix="loc", source_visibility="local-only", sentinel=private_sentinel
    )
    db_session.commit()

    default_stream = "\n".join(export_jsonl(db_session))
    default_versions = [
        entry["record"]
        for entry in map(json.loads, default_stream.splitlines())
        if entry["type"] == "PromptVersion"
    ]
    assert public_sentinel in default_stream
    assert private_sentinel not in default_stream
    bodies = [row["body"] for row in default_versions]
    assert public_sentinel in bodies[0] or public_sentinel in bodies[1]
    assert "[redacted: source-derived prompt body]" in bodies

    all_stream = "\n".join(export_jsonl(db_session, include_source_content="all", confirm_all=True))
    assert public_sentinel in all_stream
    assert private_sentinel in all_stream
