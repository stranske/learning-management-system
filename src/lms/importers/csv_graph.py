"""CSV graph importer for KnowledgeNode and prerequisite edge bootstrap."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from sqlalchemy import select
from sqlalchemy.orm import Session

from lms.graphs.models import KNOWLEDGE_TYPES, NODE_STATUSES, OWNERSHIP_SCOPES, KnowledgeNode
from lms.graphs.repository import create_knowledge_edge, create_knowledge_node
from lms.sources.models import SourceReference
from lms.sources.repository import NoteResolver, UnresolvedNote, create_source_reference

REQUIRED_COLUMNS: tuple[str, ...] = (
    "title",
    "knowledge_type",
    "prerequisites",
    "ownership_scope",
    "status",
    "source_locator",
)
OPTIONAL_COLUMNS: tuple[str, ...] = ("source_range", "description")
PREREQUISITE_SEPARATORS: tuple[str, ...] = ("|", ";")


@dataclass(frozen=True)
class CsvGraphImportSummary:
    """Counts produced by one CSV graph import pass."""

    nodes: int
    edges: int
    source_references: int
    dry_run: bool


@dataclass(frozen=True)
class CsvGraphRow:
    """Validated CSV graph row."""

    row_number: int
    title: str
    knowledge_type: str
    prerequisites: tuple[str, ...]
    ownership_scope: str
    status: str
    source_locator: str
    source_range: str | None
    description: str | None
    raw: dict[str, str]


class CsvGraphImportError(ValueError):
    """Raised when a CSV graph file cannot be imported safely."""


def import_csv_graph(
    session: Session,
    csv_path: str | Path,
    *,
    dry_run: bool = False,
    actor_id: str = "system:csv-graph-importer",
) -> CsvGraphImportSummary:
    """Import KnowledgeNode rows and prerequisite edges from a CSV file."""
    path = Path(csv_path)
    try:
        with path.open(newline="", encoding="utf-8") as csv_file:
            rows = _load_rows(csv_file)
    except UnicodeDecodeError as exc:
        raise CsvGraphImportError(
            f"CSV graph import could not decode {path}: expected UTF-8 text"
        ) from exc
    edge_count = sum(len(row.prerequisites) for row in rows)
    if dry_run:
        _validate_prerequisite_cycles(rows)
        return CsvGraphImportSummary(
            nodes=len(rows),
            edges=edge_count,
            source_references=len(rows),
            dry_run=True,
        )

    nodes_by_key: dict[tuple[str, str], str] = {}
    for row in rows:
        source_reference = create_source_reference(
            session,
            source_type="internal-note",
            stable_locator=row.source_locator,
            passage_range=row.source_range,
            content=_row_content(row),
            actor_id=actor_id,
            source_subsystem="csv-graph-importer",
        )
        node = create_knowledge_node(
            session,
            title=row.title,
            description=row.description,
            knowledge_type=row.knowledge_type,
            scope=row.ownership_scope,
            status=row.status,
            provenance="imported",
            imported_from=str(path),
            source_reference_id=source_reference.id,
            actor_id=actor_id,
            source_subsystem="csv-graph-importer",
        )
        nodes_by_key[_node_key(row.ownership_scope, row.title)] = node.id

    # Canonical prerequisite direction is source -> target meaning "source has
    # prerequisite target" (see KnowledgeEdge): the row's node is the source and
    # each listed prerequisite is the target the learner must cover first.
    for row in rows:
        source_node_id = nodes_by_key[_node_key(row.ownership_scope, row.title)]
        for prerequisite_title in row.prerequisites:
            target_node_id = nodes_by_key[_node_key(row.ownership_scope, prerequisite_title)]
            try:
                create_knowledge_edge(
                    session,
                    source_node_id=source_node_id,
                    target_node_id=target_node_id,
                    edge_type="prerequisite",
                    scope=row.ownership_scope,
                    actor_id=actor_id,
                    status="draft",
                    source_subsystem="csv-graph-importer",
                )
            except ValueError as exc:
                raise CsvGraphImportError(f"Row {row.row_number}: {exc}") from exc

    return CsvGraphImportSummary(
        nodes=len(rows),
        edges=edge_count,
        source_references=len(rows),
        dry_run=False,
    )


def _validate_prerequisite_cycles(rows: list[CsvGraphRow]) -> None:
    """Check prospective edges in import order without writing dry-run records."""
    adjacency: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for row in rows:
        source = _node_key(row.ownership_scope, row.title)
        for title in row.prerequisites:
            target = _node_key(row.ownership_scope, title)
            # Match the repository's source -> prerequisite direction and report
            # the row whose new edge closes the cycle. Scope is part of each key.
            stack = [target]
            visited: set[tuple[str, str]] = set()
            while stack:
                node = stack.pop()
                if node == source:
                    raise CsvGraphImportError(
                        f"Row {row.row_number}: edge would create a prerequisite cycle"
                    )
                if node in visited:
                    continue
                visited.add(node)
                stack.extend(adjacency.get(node, ()))
            adjacency.setdefault(source, set()).add(target)


def _load_rows(csv_file: TextIO) -> list[CsvGraphRow]:
    reader = csv.DictReader(csv_file)
    fieldnames = tuple(reader.fieldnames or ())
    missing_columns = [column for column in REQUIRED_COLUMNS if column not in fieldnames]
    if missing_columns:
        raise CsvGraphImportError(
            "CSV graph import missing required columns: " + ", ".join(missing_columns)
        )

    rows: list[CsvGraphRow] = []
    seen_keys: set[tuple[str, str]] = set()
    for row_number, raw_row in enumerate(reader, start=2):
        normalized = _normalize_row(raw_row)
        row = CsvGraphRow(
            row_number=row_number,
            title=_require_cell(normalized, "title", row_number),
            knowledge_type=_require_choice(
                normalized,
                "knowledge_type",
                row_number,
                KNOWLEDGE_TYPES,
                "knowledge type",
            ),
            prerequisites=_split_prerequisites(normalized.get("prerequisites", "")),
            ownership_scope=_require_choice(
                normalized,
                "ownership_scope",
                row_number,
                OWNERSHIP_SCOPES,
                "ownership scope",
            ),
            status=_require_choice(
                normalized,
                "status",
                row_number,
                NODE_STATUSES,
                "status",
            ),
            source_locator=_require_cell(normalized, "source_locator", row_number),
            source_range=normalized.get("source_range") or None,
            description=normalized.get("description") or None,
            raw=normalized,
        )
        key = _node_key(row.ownership_scope, row.title)
        if any(
            _node_key(row.ownership_scope, prerequisite) == key
            for prerequisite in row.prerequisites
        ):
            raise CsvGraphImportError(
                f"row {row_number}: {row.title!r} cannot list itself as a prerequisite"
            )
        if key in seen_keys:
            raise CsvGraphImportError(
                f"row {row_number}: duplicate title {row.title!r} in "
                f"ownership scope {row.ownership_scope!r}"
            )
        seen_keys.add(key)
        rows.append(row)

    if not rows:
        raise CsvGraphImportError("CSV graph import requires at least one data row")

    keys = {_node_key(row.ownership_scope, row.title) for row in rows}
    missing_references: list[str] = []
    for row in rows:
        for prerequisite_title in row.prerequisites:
            if _node_key(row.ownership_scope, prerequisite_title) not in keys:
                missing_references.append(
                    f"row {row.row_number}: {row.title!r} references unknown prerequisite "
                    f"{prerequisite_title!r} in scope {row.ownership_scope!r}"
                )
    if missing_references:
        raise CsvGraphImportError("; ".join(missing_references))
    return rows


def _require_cell(row: dict[str, str], column: str, row_number: int) -> str:
    value = row.get(column, "")
    if not value:
        raise CsvGraphImportError(f"row {row_number}: required column {column!r} is blank")
    return value


def _require_choice(
    row: dict[str, str],
    column: str,
    row_number: int,
    allowed: tuple[str, ...],
    label: str,
) -> str:
    value = _require_cell(row, column, row_number)
    if value not in allowed:
        raise CsvGraphImportError(
            f"row {row_number}: unknown {label} {value!r}; expected one of {allowed}"
        )
    return value


def _split_prerequisites(value: str) -> tuple[str, ...]:
    if not value.strip():
        return ()
    for separator in PREREQUISITE_SEPARATORS:
        if separator in value:
            return tuple(part.strip() for part in value.split(separator) if part.strip())
    return (value.strip(),)


def _node_key(scope: str, title: str) -> tuple[str, str]:
    return (scope.casefold(), title.casefold())


def _normalize_row(raw_row: dict[str, str | None]) -> dict[str, str]:
    return {key: (value or "").strip() for key, value in raw_row.items() if key}


def _row_content(row: CsvGraphRow) -> str:
    return _raw_row_content(row.raw)


def _raw_row_content(raw: dict[str, str]) -> str:
    return json.dumps(raw, sort_keys=True, separators=(",", ":"))


def build_csv_note_resolver(
    session: Session,
    *,
    base_path: str | Path | None = None,
) -> NoteResolver:
    """Return a drift-scan resolver that re-reads CSV-imported rows from disk.

    The reference's ``stable_locator`` is the row's citation (for example
    ``outline.csv``), not the import file, so the row is found through the
    ``KnowledgeNode`` the importer created: ``imported_from`` names the file and
    ``(ownership_scope, title)`` -- the importer's ``_node_key`` -- names the row.
    The resolver returns ``_row_content`` of the current row so the hash contract
    matches import time. Missing files, missing rows, duplicate matches and
    references with no imported node return ``UnresolvedNote``.
    """
    rows_by_path: dict[
        Path, dict[tuple[str, str], list[dict[str, str]]] | UnresolvedNote
    ] = {}

    def _rows(path: Path) -> dict[tuple[str, str], list[dict[str, str]]] | UnresolvedNote:
        if path not in rows_by_path:
            try:
                with path.open(newline="", encoding="utf-8") as csv_file:
                    index: dict[tuple[str, str], list[dict[str, str]]] = {}
                    for raw_row in csv.DictReader(csv_file):
                        raw = _normalize_row(raw_row)
                        key = _node_key(raw.get("ownership_scope", ""), raw.get("title", ""))
                        index.setdefault(key, []).append(raw)
                    rows_by_path[path] = index
            except FileNotFoundError:
                rows_by_path[path] = UnresolvedNote(f"import file not found: {path}")
            except (OSError, UnicodeDecodeError, csv.Error) as exc:
                rows_by_path[path] = UnresolvedNote(f"import file unreadable: {path}: {exc}")
        return rows_by_path[path]

    def resolve(reference: SourceReference) -> str | UnresolvedNote:
        nodes = list(
            session.scalars(
                select(KnowledgeNode).where(
                    KnowledgeNode.source_reference_id == reference.id,
                    KnowledgeNode.imported_from.is_not(None),
                )
            )
        )
        identities = {
            (node.imported_from, _node_key(node.ownership_scope, node.title)) for node in nodes
        }
        if not identities:
            return UnresolvedNote("no CSV-imported node references this source")
        if len(identities) > 1:
            return UnresolvedNote("source is linked to more than one imported row")
        ((imported_from, key),) = identities
        path = Path(imported_from or "")
        if not path.is_absolute() and base_path is not None:
            path = Path(base_path) / path
        rows = _rows(path)
        if isinstance(rows, UnresolvedNote):
            return rows
        matches = rows.get(key, [])
        if not matches:
            return UnresolvedNote(f"row {key!r} not found in {path}")
        if len(matches) > 1:
            return UnresolvedNote(f"row {key!r} matches {len(matches)} rows in {path}")
        return _raw_row_content(matches[0])

    return resolve
