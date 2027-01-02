"""Command line entry point for LMS development utilities."""

from __future__ import annotations

import argparse
import urllib.request
from collections.abc import Callable
from http.client import HTTPMessage
from pathlib import Path
from typing import IO
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.exc import SQLAlchemyError

from lms.auth.models import utc_now
from lms.db.session import session_scope
from lms.demo import (
    DemoOwnerSliceSelection,
    build_minimum_demo_smoke_summary,
    compute_live_demo_summary,
    compute_owner_slice_demo_status,
    render_live_demo_summary,
    render_minimum_demo_smoke,
    render_owner_slice_demo_status,
)
from lms.demo_seed import seed_minimum_demo
from lms.export_import import ExportImportError, export_jsonl, export_to_path, import_jsonl
from lms.importers.csv_graph import (
    CsvGraphImportError,
    build_csv_note_resolver,
    import_csv_graph,
)
from lms.importers.markdown import import_markdown_notes
from lms.llm.authoring_assist import ProposalDraft, propose_authoring_drafts
from lms.llm.config import DEFAULT_MODE_MODELS, load_llm_config_from_env, load_runtime_llm_config
from lms.llm.eval_sets import EvalSetError, load_eval_set, replay_eval_set
from lms.llm.models import TRACE_CLASSES
from lms.llm.providers import build_default_providers
from lms.llm.runtime import build_persisted_llm_client
from lms.llm.trace_retention import sweep_expired_traces
from lms.llm.usage_accounting import format_daily_summary_lines, summarize_receipts_for_day
from lms.research_registry import ResearchRegistryError, load_registry
from lms.settings import get_settings
from lms.sources.repository import scan_source_references

URL_FETCH_TIMEOUT_SECONDS = 30

_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})


def _positive_int_at_least(minimum: int) -> Callable[[str], int]:
    """Argparse type factory for integers with a lower bound."""

    def convert(value: str) -> int:
        try:
            parsed = int(value, 10)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from exc
        if parsed < minimum:
            raise argparse.ArgumentTypeError(f"must be at least {minimum}")
        return parsed

    return convert


class _HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urlparse(newurl).scheme.lower() not in _ALLOWED_URL_SCHEMES:
            raise ValueError(f"unsupported url scheme for drift scan redirect: {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_url(url: str) -> bytes:
    """Fetch a url reference body for drift scanning (only with --allow-network)."""
    if urlparse(url).scheme.lower() not in _ALLOWED_URL_SCHEMES:
        raise ValueError(f"unsupported url scheme for drift scan: {url!r}")
    opener = urllib.request.build_opener(
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _HttpOnlyRedirectHandler(),
    )
    with opener.open(url, timeout=URL_FETCH_TIMEOUT_SECONDS) as response:  # noqa: S310
        body: bytes = response.read()
        return body


def main() -> None:
    """Run an LMS CLI command."""
    parser = argparse.ArgumentParser(prog="lms")
    subparsers = parser.add_subparsers(dest="command")

    validate_parser = subparsers.add_parser(
        "validate-research-registry",
        help="validate docs/research/registry YAML files",
    )
    validate_parser.add_argument(
        "--registry-dir",
        type=Path,
        default=None,
        help=(
            "directory containing principles.yml, claims.yml, evidence-sources.yml, "
            "and optional research-scans.yml / evidence-reviews.yml"
        ),
    )
    source_parser = subparsers.add_parser(
        "source-references",
        help="manage source reference records",
    )
    source_subparsers = source_parser.add_subparsers(dest="source_references_command")
    scan_parser = source_subparsers.add_parser(
        "scan-drift",
        help=(
            "refresh drift status for markdown-file and CSV-imported internal-note "
            "references (url references with --allow-network) as current/stale/missing, "
            "and report per-type coverage for the rest"
        ),
    )
    scan_parser.add_argument(
        "--base-path",
        type=Path,
        default=Path.cwd(),
        help="base path used to resolve relative markdown stable locators",
    )
    scan_parser.add_argument(
        "--actor-id",
        default="system:drift-scan",
        help="actor id recorded in audit events created by the scan",
    )
    scan_parser.add_argument(
        "--allow-network",
        action="store_true",
        help="fetch url references over the network to re-hash them (off by default)",
    )
    authoring_assist_parser = subparsers.add_parser(
        "authoring-assist",
        help="LLM-assisted authoring operations",
    )
    authoring_assist_subparsers = authoring_assist_parser.add_subparsers(
        dest="authoring_assist_command"
    )
    propose_parser = authoring_assist_subparsers.add_parser(
        "propose",
        help="create a draft node, edge, and prompt from a source reference",
    )
    propose_parser.add_argument(
        "--source-reference",
        required=True,
        metavar="ID",
        help="stable id of the SourceReference to anchor the proposal",
    )
    propose_parser.add_argument(
        "--target-node",
        required=True,
        metavar="ID",
        help="published KnowledgeNode id to link the proposed node to",
    )
    propose_parser.add_argument(
        "--learning-goal",
        required=True,
        metavar="ID",
        help="LearningGoal id that determines the ownership scope",
    )
    propose_parser.add_argument(
        "--actor-id",
        required=True,
        help="actor id recorded in audit events",
    )
    propose_parser.add_argument(
        "--related-node-title",
        required=True,
        help="title for the proposed KnowledgeNode",
    )
    propose_parser.add_argument(
        "--related-node-knowledge-type",
        required=True,
        help="knowledge type for the proposed node (e.g. conceptual)",
    )
    propose_parser.add_argument(
        "--prompt-body",
        required=True,
        help="body text for the proposed Prompt",
    )
    propose_parser.add_argument(
        "--prompt-knowledge-type",
        required=True,
        help="knowledge type for the proposed prompt",
    )
    propose_parser.add_argument(
        "--prompt-cognitive-action",
        required=True,
        help="intended cognitive action (e.g. explain, recall)",
    )
    propose_parser.add_argument(
        "--prompt-demand-level",
        required=True,
        help="demand level (e.g. low, medium, high)",
    )
    propose_parser.add_argument(
        "--prompt-answer-form",
        required=True,
        help="expected answer form (e.g. short-text)",
    )
    propose_parser.add_argument(
        "--related-node-description",
        default=None,
        help="optional description for the proposed node",
    )
    propose_parser.add_argument(
        "--edge-type",
        default=None,
        help="optional edge type linking the proposed node to the target",
    )
    propose_parser.add_argument(
        "--learner-id",
        default=None,
        help="optional learner id for LLMSession tracking",
    )
    llm_parser = subparsers.add_parser(
        "llm",
        help="LLM client operations (eval replays, etc.)",
    )
    llm_subparsers = llm_parser.add_subparsers(dest="llm_command")
    replay_eval_parser = llm_subparsers.add_parser(
        "replay-eval",
        help="validate a gold-set JSONL file and (optionally) replay it",
    )
    replay_eval_parser.add_argument(
        "path",
        type=Path,
        help="path to the JSONL gold set (e.g. docs/llm/eval-sets/study-coach-v1.jsonl)",
    )
    replay_eval_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate schema and print a per-scenario summary without provider calls",
    )
    llm_subparsers.add_parser(
        "sweep-traces",
        help="expire ephemeral/formative LLM trace summaries past their retention window",
    )
    usage_parser = llm_subparsers.add_parser(
        "usage",
        help="read persisted per-mode LLM settlement totals (includes sessionless charges)",
    )
    usage_parser.add_argument(
        "--day",
        default=None,
        help="UTC completion day to report (YYYY-MM-DD; default: today)",
    )

    import_parser = subparsers.add_parser(
        "import-notes",
        help="import Markdown notes into draft knowledge graph records",
    )
    import_parser.add_argument("path", type=Path, help="Markdown file or directory to import")
    import_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum number of heading sections to import",
    )
    import_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print planned creates without writing records",
    )
    import_parser.add_argument(
        "--scope",
        choices=("personal", "institutional"),
        default="personal",
        help="ownership scope assigned to imported nodes and edges",
    )
    import_parser.add_argument(
        "--source-visibility",
        choices=("public", "local-only"),
        default="local-only",
        help="visibility assigned to heading-level source references",
    )
    import_parser.add_argument(
        "--actor-id",
        default="system:import-notes",
        help="actor id recorded in import audit events",
    )
    import_graph_parser = subparsers.add_parser(
        "import-graph",
        help="import knowledge graph nodes and prerequisite edges from CSV",
    )
    import_graph_parser.add_argument("path", type=Path, help="CSV graph file to import")
    import_graph_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and report counts without writing records",
    )
    import_graph_parser.add_argument(
        "--actor-id",
        default="system:csv-graph-importer",
        help="actor id recorded in audit events created by the import",
    )
    export_parser = subparsers.add_parser(
        "export",
        help="export v1 LMS records as typed JSONL",
    )
    export_parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="JSONL output file; stdout is used when omitted",
    )
    export_parser.add_argument(
        "--include-llm-traces",
        choices=("evidence-grade-only", "none", "all"),
        default="evidence-grade-only",
        help="which LLM session records to include",
    )
    export_parser.add_argument(
        "--include-source-content",
        choices=("public-only", "none", "all"),
        default="public-only",
        help="source content inclusion policy, including source-derived node descriptions",
    )
    export_parser.add_argument(
        "--include-pii",
        choices=("never", "all"),
        default="never",
        help="PII inclusion policy",
    )
    export_parser.add_argument(
        "--yes-i-mean-it",
        action="store_true",
        help="required with any redaction option set to all",
    )
    v1_import_parser = subparsers.add_parser(
        "import",
        help="validate or apply a typed JSONL LMS import",
    )
    v1_import_parser.add_argument("path", type=Path, help="JSONL file to import")
    apply_group = v1_import_parser.add_mutually_exclusive_group(required=True)
    apply_group.add_argument(
        "--dry-run",
        action="store_true",
        help="validate without writing records",
    )
    apply_group.add_argument(
        "--apply",
        action="store_true",
        help="write records after dry-run validation passes",
    )
    demo_parser = subparsers.add_parser(
        "demo",
        help="run Minimum Demo smoke utilities",
    )
    demo_subparsers = demo_parser.add_subparsers(dest="demo_command")
    demo_subparsers.add_parser(
        "smoke",
        help="exercise the M4 Minimum Demo path with CI-safe fake-provider data",
    )
    demo_run_parser = demo_subparsers.add_parser(
        "run",
        help=(
            "seed and summarize the Minimum Demo via the real repository writers; "
            "counts come from select() queries, not the smoke fixtures (issue #181)"
        ),
    )
    demo_run_parser.add_argument(
        "--actor-id",
        default="system:demo-run",
        help="actor id recorded in audit events written by the seeder",
    )
    demo_status_parser = demo_subparsers.add_parser(
        "status",
        help=(
            "report read-only Minimum Demo evidence for an explicit owner "
            "topic/source slice (issue #913); writes no rows"
        ),
    )
    demo_status_parser.add_argument(
        "--owner",
        required=True,
        help="username for the personal-learning owner whose slice is reported",
    )
    demo_status_parser.add_argument(
        "--topic",
        action="append",
        dest="topic_ids",
        required=True,
        metavar="KNOWLEDGE_NODE_ID",
        help="knowledge node id to include (repeat for multiple topics)",
    )
    demo_status_parser.add_argument(
        "--source",
        action="append",
        dest="source_reference_ids",
        required=True,
        metavar="SOURCE_REFERENCE_ID",
        help="source reference id to include (repeat for multiple sources)",
    )

    review_queue_parser = subparsers.add_parser(
        "review-queue", help="review queue maintenance for learners"
    )
    review_queue_sub = review_queue_parser.add_subparsers(dest="review_queue_command")
    mark_stale_parser = review_queue_sub.add_parser(
        "mark-stale",
        help="classify overdue pending items as stale for one learner (idempotent)",
    )
    mark_stale_parser.add_argument("--learner-id", required=True, metavar="ID")
    mark_stale_parser.add_argument(
        "--stale-after-days",
        type=_positive_int_at_least(1),
        default=None,
        help="override stale threshold days (default: scheduler policy default)",
    )

    # auth subcommands — bootstrap users for the deployed (AUTH_REQUIRED=true)
    # instance. See docs/architecture/auth.md.
    maintenance_parser = subparsers.add_parser(
        "maintenance", help="manage workplace knowledge-maintenance items"
    )
    maintenance_sub = maintenance_parser.add_subparsers(dest="maintenance_command")
    load_seed_parser = maintenance_sub.add_parser(
        "load-seed", help="load a bundled seed set of maintenance items"
    )
    load_seed_parser.add_argument(
        "--seed", default="ipo_surge_2026", help="seed module name (default: ipo_surge_2026)"
    )
    load_seed_parser.add_argument(
        "--username", required=True, help="owner of the items (their learner profile is used)"
    )
    load_seed_parser.add_argument(
        "--activate",
        action="store_true",
        help="mark items active immediately instead of leaving them as drafts to approve",
    )

    auth_parser = subparsers.add_parser("auth", help="manage local auth users")
    auth_sub = auth_parser.add_subparsers(dest="auth_command")
    create_user_parser = auth_sub.add_parser(
        "create-user",
        help="create a local user with an Argon2-hashed password",
    )
    create_user_parser.add_argument("--username", required=True)
    create_user_parser.add_argument("--display-name", required=True)
    create_user_parser.add_argument("--email", default=None)
    create_user_parser.add_argument(
        "--timezone",
        default="UTC",
        help=(
            "IANA timezone for the learner profile (e.g. America/Chicago). "
            "Review due dates render in this zone; defaults to UTC."
        ),
    )
    create_user_parser.add_argument(
        "--password",
        nargs="?",
        const="__PROMPT__",
        default=None,
        help=(
            "password literal (insecure: visible in shell history); pass --password "
            "with no value to be prompted interactively."
        ),
    )
    set_password_parser = auth_sub.add_parser(
        "set-password",
        help="rotate an existing user's password",
    )
    set_password_parser.add_argument("--username", required=True)
    set_password_parser.add_argument(
        "--password",
        nargs="?",
        const="__PROMPT__",
        default=None,
        help=(
            "password literal (insecure: visible in shell history); pass --password "
            "with no value to be prompted interactively."
        ),
    )

    args = parser.parse_args()
    if args.command == "validate-research-registry":
        try:
            registry = load_registry(args.registry_dir)
        except ResearchRegistryError as exc:
            raise SystemExit(f"research registry validation failed: {exc}") from exc
        print(
            "research registry valid: "
            f"{len(registry.principles)} principles, "
            f"{len(registry.claims)} claims, "
            f"{len(registry.evidence_sources)} evidence sources, "
            f"{len(registry.research_scans)} research scans, "
            f"{len(registry.evidence_reviews)} evidence reviews"
        )
        return
    if args.command == "source-references":
        if args.source_references_command == "scan-drift":
            with session_scope() as session:
                drift_summary = scan_source_references(
                    session,
                    base_path=args.base_path,
                    actor_id=args.actor_id,
                    allow_network=args.allow_network,
                    url_fetcher=_fetch_url if args.allow_network else None,
                    note_resolver=build_csv_note_resolver(session, base_path=args.base_path),
                )
            print(
                "source reference drift scan: "
                f"scanned={drift_summary.scanned} "
                f"current={drift_summary.current} "
                f"stale={drift_summary.stale} "
                f"missing={drift_summary.missing} "
                f"skipped={drift_summary.skipped} "
                f"unresolved={drift_summary.unresolved} "
                f"unsupported_pdf={drift_summary.unsupported_pdf} "
                f"unsupported_kindle={drift_summary.unsupported_kindle} "
                f"network_skipped={drift_summary.network_skipped}"
            )
            return
        parser.error("source-references requires a subcommand")
    if args.command == "authoring-assist":
        if args.authoring_assist_command == "propose":
            # Build providers from settings: real Anthropic provider if a key
            # is configured, otherwise the deterministic fake. The
            # authoring-assist mode keeps a domain-specific model name so the
            # cost/budget accounting and proposal records read cleanly.
            api_key = get_settings().anthropic_api_key
            providers, default_provider = build_default_providers(anthropic_api_key=api_key)
            authoring_model = (
                "claude-haiku-5-5" if default_provider == "anthropic" else "fake-authoring-model"
            )
            config = load_runtime_llm_config(
                default_provider=default_provider,
                providers=providers,
                defaults={**DEFAULT_MODE_MODELS, "authoring-assist": authoring_model},
            )
            client = build_persisted_llm_client(config=config, providers=providers)
            draft = ProposalDraft(
                related_node_title=args.related_node_title,
                related_node_knowledge_type=args.related_node_knowledge_type,
                related_node_description=args.related_node_description,
                prompt_body=args.prompt_body,
                prompt_knowledge_type=args.prompt_knowledge_type,
                prompt_intended_cognitive_action=args.prompt_cognitive_action,
                prompt_demand_level=args.prompt_demand_level,
                prompt_expected_answer_form=args.prompt_answer_form,
                edge_type=args.edge_type,
            )
            with session_scope() as session:
                result = propose_authoring_drafts(
                    session,
                    client=client,
                    source_reference_id=args.source_reference,
                    target_node_id=args.target_node,
                    learning_goal_id=args.learning_goal,
                    actor_id=args.actor_id,
                    draft=draft,
                    learner_id=args.learner_id,
                )
                print(
                    "authoring-assist proposal complete: "
                    f"proposal={result.llm_proposal.id} "
                    f"node={result.knowledge_node.id} "
                    f"prompt={result.prompt.id} "
                    f"model={result.llm_proposal.llm_model}"
                )
            return
        authoring_assist_parser.error("authoring-assist requires a subcommand")
    if args.command == "llm":
        if args.llm_command == "replay-eval":
            try:
                entries = load_eval_set(args.path)
            except EvalSetError as exc:
                raise SystemExit(f"replay-eval validation failed: {exc}") from exc
            scenario_counts: dict[str, int] = {}
            for entry in entries:
                scenario_counts[entry.scenario] = scenario_counts.get(entry.scenario, 0) + 1
            print(f"eval set: {args.path}")
            print(f"entries: {len(entries)}")
            for scenario in sorted(scenario_counts):
                print(f"  {scenario}: {scenario_counts[scenario]}")
            if args.dry_run:
                print("dry run: no provider calls issued")
                return
            # Build providers from settings for the real replay path. With an
            # Anthropic key configured, eval replays exercise the live model;
            # without one, the fake provider keeps replays runnable offline.
            api_key = get_settings().anthropic_api_key
            providers, default_provider = build_default_providers(anthropic_api_key=api_key)
            config = load_runtime_llm_config(default_provider=default_provider, providers=providers)
            client = build_persisted_llm_client(config=config, providers=providers)
            outcomes = replay_eval_set(client, entries)
            passed = sum(1 for outcome in outcomes if outcome.passed)
            print(f"replayed: {len(outcomes)} entries, {passed} passed")
            for outcome in outcomes:
                status = "PASS" if outcome.passed else "MISS"
                missing = (
                    f" missing={list(outcome.missing_labels)}" if outcome.missing_labels else ""
                )
                print(f"  [{status}] {outcome.entry.entry_id} {outcome.entry.scenario}{missing}")
            return
        if args.llm_command == "sweep-traces":
            config = load_llm_config_from_env()
            now = utc_now()
            with session_scope() as session:
                counts = sweep_expired_traces(session, now=now, config=config)
            for trace_class in TRACE_CLASSES:
                class_counts = counts.get(trace_class, None)
                swept = 0 if class_counts is None else class_counts.swept
                kept = 0 if class_counts is None else class_counts.kept
                print(f"{trace_class}: swept={swept} kept={kept}")
            return
        if args.llm_command == "usage":
            from datetime import date

            day = date.fromisoformat(args.day) if args.day is not None else utc_now().date()
            with session_scope() as session:
                by_mode = summarize_receipts_for_day(session, day)
            for line in format_daily_summary_lines(day, by_mode):
                print(line)
            return
        llm_parser.error("llm requires a subcommand")
    if args.command == "import-notes":
        if args.dry_run:
            import_summary = import_markdown_notes(
                None,
                args.path,
                limit=args.limit,
                dry_run=True,
                scope=args.scope,
                source_visibility=args.source_visibility,
                actor_id=args.actor_id,
            )
        else:
            with session_scope() as session:
                import_summary = import_markdown_notes(
                    session,
                    args.path,
                    limit=args.limit,
                    scope=args.scope,
                    source_visibility=args.source_visibility,
                    actor_id=args.actor_id,
                )
        for line in import_summary.to_cli_summary_lines():
            print(line)
        return
    if args.command == "import-graph":
        try:
            with session_scope() as session:
                csv_summary = import_csv_graph(
                    session,
                    args.path,
                    dry_run=args.dry_run,
                    actor_id=args.actor_id,
                )
        except CsvGraphImportError as exc:
            raise SystemExit(f"CSV graph import failed: {exc}") from exc
        print(
            "CSV graph import "
            f"{'dry run' if csv_summary.dry_run else 'complete'}: "
            f"nodes={csv_summary.nodes} "
            f"edges={csv_summary.edges} "
            f"source_references={csv_summary.source_references}"
        )
        return
    if args.command == "export":
        try:
            with session_scope() as session:
                if args.out is None:
                    for line in export_jsonl(
                        session,
                        include_llm_traces=args.include_llm_traces,
                        include_source_content=args.include_source_content,
                        include_pii=args.include_pii,
                        confirm_all=args.yes_i_mean_it,
                    ):
                        print(line)
                else:
                    count = export_to_path(
                        session,
                        args.out,
                        include_llm_traces=args.include_llm_traces,
                        include_source_content=args.include_source_content,
                        include_pii=args.include_pii,
                        confirm_all=args.yes_i_mean_it,
                    )
                    print(f"export complete: records={count} out={args.out}")
        except ExportImportError as exc:
            raise SystemExit(f"export failed: {exc}") from exc
        return
    if args.command == "import":
        try:
            with session_scope() as session:
                summary = import_jsonl(session, args.path, dry_run=args.dry_run)
        except (ExportImportError, SQLAlchemyError) as exc:
            raise SystemExit(f"import failed: {exc}") from exc
        mode = "dry run" if summary.dry_run else "apply"
        import_counts = " ".join(f"{key}={value}" for key, value in sorted(summary.counts.items()))
        print(f"import {mode} complete: {import_counts}")
        return
    if args.command == "demo":
        if args.demo_command == "smoke":
            print(render_minimum_demo_smoke(build_minimum_demo_smoke_summary()))
            return
        if args.demo_command == "run":
            with session_scope() as session:
                seed_minimum_demo(session, actor_id=args.actor_id)
                # Recompute counts AFTER the seed flush so the renderer reads
                # what was actually persisted. We do this inside the same
                # session_scope so the commit happens on a clean exit.
                live_summary = compute_live_demo_summary(session)
            print(render_live_demo_summary(live_summary))
            return
        if args.demo_command == "status":
            selection = DemoOwnerSliceSelection(
                owner_username=args.owner,
                topic_ids=tuple(args.topic_ids),
                source_reference_ids=tuple(args.source_reference_ids),
            )
            try:
                with session_scope() as session:
                    owner_slice_status = compute_owner_slice_demo_status(session, selection)
            except ValueError as exc:
                raise SystemExit(f"demo status failed: {exc}") from exc
            print(render_owner_slice_demo_status(owner_slice_status))
            return
        parser.error("demo requires a subcommand")

    if args.command == "maintenance":
        _dispatch_maintenance(args, parser=maintenance_parser)
        return

    if args.command == "review-queue":
        _dispatch_review_queue(args, parser=review_queue_parser)
        return

    if args.command == "auth":
        _dispatch_auth(args, parser=auth_parser)
        return

    _run_dev_server()


def _resolve_password(value: str | None) -> str:
    """Resolve a ``--password`` argument that may be a literal or a prompt sentinel."""
    import getpass

    if value is None:
        raise SystemExit(
            "password is required: pass --password VALUE (insecure) or --password "
            "with no value to be prompted"
        )
    if value == "__PROMPT__":
        first = getpass.getpass("Password: ")
        second = getpass.getpass("Confirm: ")
        if first != second:
            raise SystemExit("passwords did not match")
        if not first:
            raise SystemExit("password cannot be empty")
        return first
    return value


def _dispatch_review_queue(args: argparse.Namespace, *, parser: argparse.ArgumentParser) -> None:
    """Dispatch ``lms review-queue ...`` subcommands."""
    from lms.scheduling.service import DEFAULT_STALE_AFTER_DAYS, classify_stale_review_queue_items

    if args.review_queue_command != "mark-stale":
        parser.error("review-queue requires a subcommand")
    stale_after_days = (
        DEFAULT_STALE_AFTER_DAYS if args.stale_after_days is None else args.stale_after_days
    )
    with session_scope() as session:
        marked = classify_stale_review_queue_items(
            session,
            learner_id=args.learner_id,
            stale_after_days=stale_after_days,
        )
    print(f"marked_stale={marked} learner_id={args.learner_id}")


def _dispatch_maintenance(args: argparse.Namespace, *, parser: argparse.ArgumentParser) -> None:
    """Dispatch ``lms maintenance ...`` subcommands."""
    import importlib

    from lms.auth.repository import get_user_by_username
    from lms.learners.repository import list_learners_for_user

    if args.maintenance_command != "load-seed":
        parser.error("maintenance requires a subcommand")

    try:
        seed = importlib.import_module(f"lms.maintenance.seeds.{args.seed}")
    except ModuleNotFoundError as exc:
        raise SystemExit(f"unknown seed: {args.seed}") from exc

    with session_scope() as session:
        user = get_user_by_username(session, args.username)
        if user is None:
            raise SystemExit(f"user not found: {args.username}")
        learners = list_learners_for_user(session, user_id=user.id)
        if not learners:
            raise SystemExit(f"user {args.username} has no learner profile yet")
        learner_id = learners[0].id

        from lms.maintenance.drafts import prepare_draft, reserve_draft_capacity

        specs = seed.all_items()
        if not args.activate and not reserve_draft_capacity(
            session, learner_id=learner_id, wanted=len(specs)
        ):
            raise SystemExit(
                "draft queue is full; approve or clear pending drafts before loading more"
            )
        created = 0
        for spec in specs:
            item = prepare_draft(spec, learner_id=learner_id)
            if args.activate:
                item.status = "active"
                item.draft_expires_at = None
                item.approved_at = utc_now()
            session.add(item)
            created += 1
        state = "active" if args.activate else "draft"
        print(f"loaded {created} {state} maintenance item(s) from {args.seed}")


def _dispatch_auth(args: argparse.Namespace, *, parser: argparse.ArgumentParser) -> None:
    """Dispatch ``lms auth ...`` subcommands."""
    from lms.auth.repository import (
        create_local_user,
        get_user_by_username,
        set_password,
    )
    from lms.learners.repository import get_or_create_learner_for_user

    if args.auth_command == "create-user":
        password = _resolve_password(args.password)
        with session_scope() as session:
            if get_user_by_username(session, args.username) is not None:
                raise SystemExit(f"user already exists: {args.username}")
            try:
                user = create_local_user(
                    session,
                    username=args.username,
                    display_name=args.display_name,
                    email=args.email,
                    password=password,
                )
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
            try:
                ZoneInfo(args.timezone)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise SystemExit(f"unknown timezone: {args.timezone}") from exc
            learner, _created = get_or_create_learner_for_user(
                session,
                user_id=user.id,
                display_name=args.display_name,
                timezone=args.timezone,
            )
            print(f"created user: id={user.id} username={user.username} " f"learner={learner.id}")
        return
    if args.auth_command == "set-password":
        password = _resolve_password(args.password)
        with session_scope() as session:
            found_user = get_user_by_username(session, args.username)
            if found_user is None:
                raise SystemExit(f"user not found: {args.username}")
            try:
                set_password(session, found_user, password=password)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
            print(f"password updated: username={found_user.username}")
        return
    parser.error("auth requires a subcommand")


def _run_dev_server() -> None:
    """Run the FastAPI app under uvicorn for local development."""
    import uvicorn

    uvicorn.run(
        "lms.main:app",
        host="127.0.0.1",
        port=8000,
        reload=True,
    )


if __name__ == "__main__":
    main()
