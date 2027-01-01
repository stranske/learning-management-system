"""Apply-mode tests for typed JSONL imports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from lms.auth.models import User
from lms.export_import import SCHEMA_VERSION, export_jsonl, import_jsonl
from lms.graphs.models import KnowledgeNode
from lms.learners.models import Learner
from lms.prompts.models import Prompt, PromptVersion, PromptVersionSourceSnapshot


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")


def test_apply_writes_after_dry_run_validation_passes(tmp_path: Path, db_session: Session) -> None:
    path = tmp_path / "valid.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "User",
                "schema_version": 1,
                "record": {
                    "id": "user-1",
                    "username": "ada",
                    "display_name": "Ada",
                    "is_local": True,
                },
            },
            {
                "type": "Learner",
                "schema_version": 1,
                "record": {
                    "id": "learner-1",
                    "user_id": "user-1",
                    "display_name": "Ada",
                    "timezone": "UTC",
                    "locale": "en-US",
                },
            },
        ],
    )

    summary = import_jsonl(db_session, path, dry_run=False)
    db_session.commit()

    assert summary.counts == {"User": 1, "Learner": 1}
    assert db_session.get(User, "user-1") is not None
    assert db_session.get(Learner, "learner-1") is not None


def test_apply_accepts_user_without_withheld_pii_fields(
    tmp_path: Path, db_session: Session
) -> None:
    path = tmp_path / "privacy-preserving-user.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "User",
                "schema_version": 1,
                "record": {
                    "id": "user-1",
                    "is_local": True,
                },
            },
            {
                "type": "Learner",
                "schema_version": 1,
                "record": {
                    "id": "learner-1",
                    "user_id": "user-1",
                    "timezone": "UTC",
                    "locale": "en-US",
                },
            },
        ],
    )

    summary = import_jsonl(db_session, path, dry_run=False)
    db_session.commit()

    assert summary.counts == {"User": 1, "Learner": 1}
    user = db_session.get(User, "user-1")
    learner = db_session.get(Learner, "learner-1")
    assert user is not None
    assert learner is not None
    assert user.username.startswith("imported-")
    assert user.display_name == "Imported user"
    assert learner.display_name == "Imported learner"


def test_dry_run_accepts_privacy_preserving_user_without_pii_names(
    tmp_path: Path, db_session: Session
) -> None:
    path = tmp_path / "privacy-preserving-user-dry-run.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "User",
                "schema_version": 1,
                "record": {"id": "user-1", "is_local": True},
            },
            {
                "type": "Learner",
                "schema_version": 1,
                "record": {
                    "id": "learner-1",
                    "user_id": "user-1",
                    "timezone": "UTC",
                    "locale": "en-US",
                },
            },
        ],
    )

    summary = import_jsonl(db_session, path, dry_run=True)

    assert summary.counts == {"User": 1, "Learner": 1}


def test_apply_accepts_knowledge_node_with_database_defaults_omitted(
    tmp_path: Path, db_session: Session
) -> None:
    node_id = "node-defaulted-columns"
    path = tmp_path / "knowledge-node-defaults.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "KnowledgeNode",
                "schema_version": SCHEMA_VERSION,
                "record": {
                    "id": node_id,
                    "title": "Defaults omitted",
                    "knowledge_type": "conceptual",
                    "ownership_scope": "personal",
                },
            }
        ],
    )

    dry_run = import_jsonl(db_session, path, dry_run=True)
    summary = import_jsonl(db_session, path, dry_run=False)
    db_session.commit()

    assert dry_run.counts == {"KnowledgeNode": 1}
    assert summary.counts == {"KnowledgeNode": 1}
    node = db_session.get(KnowledgeNode, node_id)
    assert node is not None
    assert node.status == "draft"
    assert node.provenance == "manual"


@pytest.mark.parametrize("omit_node_status", [False, True], ids=["as_exported", "omitted_default"])
def test_default_export_round_trip_preserves_entity_ids(
    tmp_path: Path, db_session: Session, omit_node_status: bool
) -> None:
    from sqlalchemy import create_engine

    from lms.db.base import Base

    user_id = "user-export-roundtrip"
    learner_id = "learner-export-roundtrip"
    node_id = "node-export-roundtrip"
    db_session.add(
        User(
            id=user_id,
            email="roundtrip@example.test",
            username="roundtrip",
            display_name="Roundtrip User",
        )
    )
    db_session.flush()
    db_session.add(
        Learner(
            id=learner_id,
            user_id=user_id,
            display_name="Roundtrip Learner",
            timezone="UTC",
            locale="en-US",
        )
    )
    db_session.add(
        KnowledgeNode(
            id=node_id,
            title="Roundtrip node",
            knowledge_type="conceptual",
            ownership_scope="personal",
            status="published",
        )
    )
    db_session.commit()

    exported_lines = [json.loads(line) for line in export_jsonl(db_session)]
    records = {line["type"]: line["record"] for line in exported_lines}
    assert {"email", "username", "display_name"}.isdisjoint(records["User"])
    assert "display_name" not in records["Learner"]
    if omit_node_status:
        del records["KnowledgeNode"]["status"]
    bundle = tmp_path / "default-export.jsonl"
    _write_jsonl(bundle, exported_lines)

    engine = create_engine("sqlite+pysqlite:///:memory:")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as destination:
            dry_summary = import_jsonl(destination, bundle, dry_run=True)
            assert dry_summary.dry_run is True
            assert dry_summary.counts == {"User": 1, "Learner": 1, "KnowledgeNode": 1}
            apply_summary = import_jsonl(destination, bundle, dry_run=False)
            destination.commit()
            assert apply_summary.dry_run is False
            assert apply_summary.counts == dry_summary.counts
            assert destination.get(User, user_id) is not None
            learner = destination.get(Learner, learner_id)
            assert learner is not None
            assert learner.user_id == user_id
            node = destination.get(KnowledgeNode, node_id)
            assert node is not None
            assert node.status == ("draft" if omit_node_status else "published")
    finally:
        engine.dispose()


def test_apply_generates_unique_usernames_for_ids_with_shared_prefix(
    tmp_path: Path, db_session: Session
) -> None:
    first_id = "aaaaaaaa-aaaa-4000-8000-000000000001"
    second_id = "aaaaaaaa-aaaa-4000-8000-000000000002"
    path = tmp_path / "privacy-preserving-users.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "User",
                "schema_version": 1,
                "record": {"id": user_id, "is_local": True},
            }
            for user_id in (first_id, second_id)
        ],
    )

    summary = import_jsonl(db_session, path, dry_run=False)
    db_session.commit()

    assert summary.counts == {"User": 2}
    first = db_session.get(User, first_id)
    second = db_session.get(User, second_id)
    assert first is not None
    assert second is not None
    assert first.username == f"imported-{first_id}"
    assert second.username == f"imported-{second_id}"
    assert first.username != second.username


def test_apply_rolls_back_on_partial_failure(tmp_path: Path, db_session: Session) -> None:
    path = tmp_path / "invalid.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "User",
                "schema_version": 1,
                "record": {
                    "id": "user-1",
                    "username": "ada",
                    "display_name": "Ada",
                    "is_local": True,
                },
            },
            {
                "type": "User",
                "schema_version": 1,
                "record": {
                    "id": "user-2",
                    "username": "ada",
                    "display_name": "Duplicate username",
                    "is_local": True,
                },
            },
        ],
    )

    with pytest.raises(IntegrityError):
        import_jsonl(db_session, path, dry_run=False)

    assert db_session.query(User).count() == 0


def test_default_authoring_assist_bundle_imports_prompt_version_and_source_links(
    tmp_path: Path, db_session: Session
) -> None:
    from sqlalchemy import create_engine

    from lms.auth.models import User
    from lms.db.base import Base
    from lms.graphs.repository import create_knowledge_node
    from lms.learners.repository import create_learner_for_user, create_learning_goal
    from lms.llm.authoring_assist import ProposalDraft, propose_authoring_drafts
    from lms.llm.budgets import DailyBudgetTracker
    from lms.llm.client import LLMClient
    from lms.llm.config import DEFAULT_MODE_MODELS, LLMConfig
    from lms.llm.providers import FakeProvider
    from lms.sources.repository import create_source_reference

    user = User(
        id="user-import", email="i@example.test", username="importer", display_name="Importer"
    )
    db_session.add(user)
    db_session.flush()
    node = create_knowledge_node(
        db_session,
        title="Import target",
        knowledge_type="conceptual",
        scope="personal",
        status="published",
        actor_id="user:importer",
    )
    learner = create_learner_for_user(db_session, user_id=user.id, display_name="Importer")
    goal = create_learning_goal(
        db_session,
        learner_id=learner.id,
        title="Import goal",
        knowledge_type="conceptual",
        target_node_ids=[node.id],
        ownership_scope="personal",
    )
    source = create_source_reference(
        db_session,
        source_type="url",
        stable_locator="https://example.test/import-source",
        content="imported source body",
        actor_id="user:importer",
        source_visibility="local-only",
    )
    db_session.commit()
    provider = FakeProvider(
        responder=lambda _model, _prompt: (
            "generated prompt for import test\nhttps://example.test/import-source"
        )
    )
    config = LLMConfig(
        mode_models={**DEFAULT_MODE_MODELS, "authoring-assist": "fake-authoring-model"},
        global_daily_cap_micro_usd=1_000_000,
        default_provider="fake",
    )
    budget = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=1_000_000)
    client = LLMClient(config=config, providers={"fake": provider}, budget=budget)
    draft = ProposalDraft(
        related_node_title="Imported proposal node",
        related_node_knowledge_type="conceptual",
        related_node_description="Detail",
        prompt_body="Input",
        prompt_knowledge_type="conceptual",
        prompt_intended_cognitive_action="explain",
        prompt_demand_level="medium",
        prompt_expected_answer_form="short-text",
        edge_type=None,
    )
    result = propose_authoring_drafts(
        db_session,
        client=client,
        source_reference_id=source.id,
        target_node_id=node.id,
        learning_goal_id=goal.id,
        actor_id="user:importer",
        draft=draft,
        learner_id=learner.id,
    )
    db_session.commit()
    prompt_id = result.prompt.id
    version_id = result.prompt.versions[0].id
    source_ids = [reference.id for reference in result.prompt.source_references]
    original_snapshots = sorted(
        (
            (
                snapshot.id,
                snapshot.prompt_version_id,
                snapshot.source_reference_id,
                snapshot.content_hash,
                snapshot.hash_algorithm,
            )
            for snapshot in result.prompt.versions[0].source_snapshots
        ),
        key=lambda fields: fields[0],
    )

    bundle = tmp_path / "authoring-default.jsonl"
    bundle.write_text("\n".join(export_jsonl(db_session)) + "\n", encoding="utf-8")

    engine = create_engine("sqlite+pysqlite:///:memory:")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as destination:
            dry_run = import_jsonl(destination, bundle, dry_run=True)
            assert dry_run.counts.get("Prompt", 0) >= 1
            assert dry_run.counts.get("PromptVersion", 0) >= 1
            apply_summary = import_jsonl(destination, bundle, dry_run=False)
            destination.commit()
            assert apply_summary.counts.get("Prompt", 0) >= 1
            assert apply_summary.counts.get("PromptVersion", 0) >= 1
            prompt = destination.get(Prompt, prompt_id)
            version = destination.get(PromptVersion, version_id)
            assert prompt is not None
            assert version is not None
            assert version.prompt_id == prompt_id
            assert version.body == "[redacted: source-derived prompt body]"
            assert [reference.id for reference in prompt.source_references] == source_ids
            snapshots = destination.query(PromptVersionSourceSnapshot).all()
            assert snapshots
            assert {snapshot.source_reference_id for snapshot in snapshots} == set(source_ids)
            imported_snapshots = sorted(
                (
                    (
                        snapshot.id,
                        snapshot.prompt_version_id,
                        snapshot.source_reference_id,
                        snapshot.content_hash,
                        snapshot.hash_algorithm,
                    )
                    for snapshot in snapshots
                ),
                key=lambda fields: fields[0],
            )
            assert imported_snapshots == original_snapshots
    finally:
        engine.dispose()


def test_apply_rejects_invalid_knowledge_edge_bundle_without_side_effects(
    tmp_path: Path, db_session: Session
) -> None:
    from lms.export_import import ExportImportError
    from lms.graphs.models import KnowledgeEdge, KnowledgeNode

    path = tmp_path / "bad-edge.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "KnowledgeNode",
                "schema_version": 1,
                "record": {
                    "id": "node-src",
                    "title": "Source",
                    "knowledge_type": "conceptual",
                    "ownership_scope": "personal",
                    "status": "published",
                    "provenance": "manual",
                },
            },
            {
                "type": "KnowledgeNode",
                "schema_version": 1,
                "record": {
                    "id": "node-tgt",
                    "title": "Target",
                    "knowledge_type": "conceptual",
                    "ownership_scope": "institutional",
                    "status": "published",
                    "provenance": "manual",
                },
            },
            {
                "type": "KnowledgeEdge",
                "schema_version": 1,
                "record": {
                    "id": "edge-bad",
                    "source_node_id": "node-src",
                    "target_node_id": "node-tgt",
                    "edge_type": "prerequisite",
                    "source_scope": "personal",
                    "target_scope": "personal",
                    "is_graph_reference": False,
                    "status": "published",
                },
            },
        ],
    )

    with pytest.raises(ExportImportError):
        import_jsonl(db_session, path, dry_run=False)

    assert db_session.query(KnowledgeNode).count() == 0
    assert db_session.query(KnowledgeEdge).count() == 0


def test_import_round_trips_same_scope_prerequisite_and_graph_reference(
    tmp_path: Path, db_session: Session
) -> None:
    from sqlalchemy import create_engine

    from lms.db.base import Base
    from lms.graphs.models import KnowledgeEdge, KnowledgeNode
    from lms.graphs.repository import list_knowledge_edges

    path = tmp_path / "graph-edges.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "KnowledgeNode",
                "schema_version": 1,
                "record": {
                    "id": "node-parent",
                    "title": "Parent",
                    "knowledge_type": "conceptual",
                    "ownership_scope": "personal",
                    "status": "published",
                    "provenance": "manual",
                },
            },
            {
                "type": "KnowledgeNode",
                "schema_version": 1,
                "record": {
                    "id": "node-child",
                    "title": "Child",
                    "knowledge_type": "conceptual",
                    "ownership_scope": "personal",
                    "status": "published",
                    "provenance": "manual",
                },
            },
            {
                "type": "KnowledgeNode",
                "schema_version": 1,
                "record": {
                    "id": "node-inst",
                    "title": "Institutional",
                    "knowledge_type": "conceptual",
                    "ownership_scope": "institutional",
                    "status": "published",
                    "provenance": "manual",
                },
            },
            {
                "type": "KnowledgeEdge",
                "schema_version": 1,
                "record": {
                    "id": "edge-prereq",
                    "source_node_id": "node-parent",
                    "target_node_id": "node-child",
                    "edge_type": "prerequisite",
                    "source_scope": "personal",
                    "target_scope": "personal",
                    "is_graph_reference": False,
                    "status": "published",
                },
            },
            {
                "type": "KnowledgeEdge",
                "schema_version": 1,
                "record": {
                    "id": "edge-ref",
                    "source_node_id": "node-child",
                    "target_node_id": "node-inst",
                    "edge_type": "prerequisite",
                    "source_scope": "personal",
                    "target_scope": "institutional",
                    "is_graph_reference": True,
                    "status": "published",
                },
            },
        ],
    )

    import_jsonl(db_session, path, dry_run=True)
    import_jsonl(db_session, path, dry_run=False)
    db_session.commit()

    prereq = db_session.get(KnowledgeEdge, "edge-prereq")
    reference = db_session.get(KnowledgeEdge, "edge-ref")
    assert prereq is not None
    assert reference is not None
    assert prereq.is_graph_reference is False
    assert reference.is_graph_reference is True

    personal_edges = list_knowledge_edges(db_session, scope="personal")
    assert {edge.id for edge in personal_edges} == {"edge-prereq", "edge-ref"}
    assert db_session.get(KnowledgeNode, "node-inst") is not None

    engine = create_engine("sqlite+pysqlite:///:memory:")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as destination:
            bundle = tmp_path / "exported-graph.jsonl"
            bundle.write_text("\n".join(export_jsonl(db_session)) + "\n", encoding="utf-8")
            summary = import_jsonl(destination, bundle, dry_run=False)
            destination.commit()

            assert summary.counts["KnowledgeEdge"] == 2
            round_trip = list_knowledge_edges(destination, scope="personal")
            assert {edge.id for edge in round_trip} == {"edge-prereq", "edge-ref"}
    finally:
        engine.dispose()
