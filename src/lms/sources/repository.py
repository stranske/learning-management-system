"""Repository helpers for SourceReference CRUD and drift scanning."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from lms.audit.repository import record_audit_event
from lms.prompts.models import prompt_source_references
from lms.sources.models import (
    DRIFT_STATUSES,
    MULTI_SOURCE_ROLES,
    SOURCE_TYPES,
    SOURCE_VISIBILITIES,
    SourceReference,
)

DEFAULT_HASH_ALGORITHM = "sha256"
_LINE_RANGE_PATTERN = re.compile(r"^(?:L|lines?:)?(?P<start>\d+)(?:[-:](?:L)?(?P<end>\d+))?$")

# Resolvers let the drift scan re-derive current content for source types whose
# content is not persisted on ``SourceReference`` (only the hash is stored).
# Mirrors the hermetic, opt-in posture the issue calls for: a ``url`` fetcher is
# only consulted when ``allow_network`` is set, and an ``internal-note`` resolver
# is injected by the caller (default: none -> reported as an explicit reason
# rather than silently skipped).
UrlFetcher = Callable[[str], "str | bytes"]
NoteResolver = Callable[[SourceReference], "str | bytes | UnresolvedNote | None"]


@dataclass(frozen=True)
class UnresolvedNote:
    """Marker a ``NoteResolver`` returns when it cannot re-derive a note.

    Distinct from content so the scan counts the reference as ``unresolved``
    (missing backing file, missing row, ambiguous match, no backing record)
    instead of marking it current or folding it into ``skipped``.
    """

    reason: str


class SourceReferenceInUseError(ValueError):
    """Raised when deleting a source would sever a prompt's provenance."""


@dataclass(frozen=True)
class DriftScanSummary:
    """Summary of one drift-scan pass.

    The non-scanned references are split into explicit reasons so an operator can
    tell a genuine coverage gap (``unsupported_pdf`` / ``unsupported_kindle``)
    from a deferred-this-run no-op (``skipped`` for ``internal-note`` references
    when no resolver is wired in, ``network_skipped`` for ``url`` references when
    network is off). ``unresolved`` counts ``internal-note`` references a wired
    resolver could not re-derive; their stored drift status is left untouched.
    """

    scanned: int
    current: int
    stale: int
    missing: int
    skipped: int
    unsupported_pdf: int = 0
    unsupported_kindle: int = 0
    network_skipped: int = 0
    unresolved: int = 0


def compute_source_hash(
    content: str | bytes | None = None,
    *,
    markdown_path: str | Path | None = None,
    passage_range: str | None = None,
    hash_algorithm: str = DEFAULT_HASH_ALGORITHM,
    base_path: str | Path | None = None,
) -> str:
    """Compute a hash for explicit content or a markdown file passage."""
    hasher = hashlib.new(hash_algorithm)
    payload = _source_payload(
        content,
        markdown_path=markdown_path,
        passage_range=passage_range,
        base_path=base_path,
    )
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    hasher.update(payload)
    return hasher.hexdigest()


def _validate_source_enums(changes: Mapping[str, Any]) -> None:
    """Validate all supplied enums before mutating a reference or its audit log."""
    for field, allowed in (
        ("source_type", SOURCE_TYPES),
        ("source_visibility", SOURCE_VISIBILITIES),
        ("drift_status", DRIFT_STATUSES),
        ("multi_source_role", MULTI_SOURCE_ROLES),
    ):
        if field not in changes:
            continue
        value = changes[field]
        if field == "multi_source_role" and value is None:
            continue
        if value not in allowed:
            raise ValueError(f"unknown {field} {value!r}; expected one of {allowed}")


def create_source_reference(
    session: Session,
    *,
    source_type: str,
    stable_locator: str,
    actor_id: str,
    passage_range: str | None = None,
    content: str | bytes | None = None,
    content_hash: str | None = None,
    hash_algorithm: str = DEFAULT_HASH_ALGORITHM,
    source_visibility: str = "public",
    multi_source_role: str | None = None,
    source_subsystem: str = "api",
) -> SourceReference:
    """Create a source reference and record the authoring audit event."""
    _validate_source_enums(
        {
            "source_type": source_type,
            "source_visibility": source_visibility,
            "multi_source_role": multi_source_role,
        }
    )
    resolved_hash = content_hash or compute_source_hash_for_reference(
        source_type=source_type,
        stable_locator=stable_locator,
        passage_range=passage_range,
        content=content,
        hash_algorithm=hash_algorithm,
    )
    reference = SourceReference(
        source_type=source_type,
        stable_locator=stable_locator,
        passage_range=passage_range,
        content_hash=resolved_hash,
        hash_algorithm=hash_algorithm,
        source_visibility=source_visibility,
        multi_source_role=multi_source_role,
    )
    session.add(reference)
    session.flush()
    record_audit_event(
        session,
        actor_id=actor_id,
        action="create",
        entity_type="SourceReference",
        entity_id=reference.id,
        source_subsystem=source_subsystem,
        after_summary=_reference_summary(reference),
    )
    return reference


def get_source_reference(session: Session, reference_id: str) -> SourceReference | None:
    """Return a source reference by stable id."""
    return session.get(SourceReference, reference_id)


def list_source_references(
    session: Session,
    *,
    source_type: str | None = None,
    drift_status: str | None = None,
    limit: int = 100,
) -> Sequence[SourceReference]:
    """List source references with optional type/status filters."""
    statement = select(SourceReference)
    if source_type is not None:
        statement = statement.where(SourceReference.source_type == source_type)
    if drift_status is not None:
        statement = statement.where(SourceReference.drift_status == drift_status)
    statement = statement.order_by(SourceReference.captured_at.desc(), SourceReference.id).limit(
        limit
    )
    return list(session.scalars(statement))


def update_source_reference(
    session: Session,
    reference: SourceReference,
    *,
    actor_id: str,
    source_subsystem: str = "api",
    content: str | bytes | None = None,
    **changes: Any,
) -> SourceReference:
    """Update mutable source-reference fields and record one audit event."""
    # None is an existing update no-op; validate only values that will be assigned.
    _validate_source_enums({field: value for field, value in changes.items() if value is not None})
    before = _reference_summary(reference)
    for field, value in changes.items():
        if value is not None:
            setattr(reference, field, value)
    if content is not None and "content_hash" not in changes:
        reference.content_hash = compute_source_hash_for_reference(
            source_type=reference.source_type,
            stable_locator=reference.stable_locator,
            passage_range=reference.passage_range,
            content=content,
            hash_algorithm=reference.hash_algorithm,
        )
    session.flush()
    record_audit_event(
        session,
        actor_id=actor_id,
        action="update",
        entity_type="SourceReference",
        entity_id=reference.id,
        source_subsystem=source_subsystem,
        before_summary=before,
        after_summary=_reference_summary(reference),
    )
    return reference


def delete_source_reference(
    session: Session,
    reference: SourceReference,
    *,
    actor_id: str,
    source_subsystem: str = "api",
) -> None:
    """Delete a source reference and record the authoring audit event."""
    linked_prompt_id = session.scalar(
        select(prompt_source_references.c.prompt_id)
        .where(prompt_source_references.c.source_reference_id == reference.id)
        .limit(1)
    )
    if linked_prompt_id is not None:
        raise SourceReferenceInUseError("Source reference is linked to a prompt.")
    before = _reference_summary(reference)
    entity_id = reference.id
    session.delete(reference)
    try:
        session.flush()
    except IntegrityError as exc:
        raise SourceReferenceInUseError("Source reference is still in use.") from exc
    record_audit_event(
        session,
        actor_id=actor_id,
        action="delete",
        entity_type="SourceReference",
        entity_id=entity_id,
        source_subsystem=source_subsystem,
        before_summary=before,
    )


def compute_source_hash_for_reference(
    *,
    source_type: str,
    stable_locator: str,
    passage_range: str | None,
    content: str | bytes | None,
    hash_algorithm: str,
    base_path: str | Path | None = None,
) -> str:
    """Compute the hash for a reference from content or its locator."""
    if source_type == "markdown-file":
        try:
            return compute_source_hash(
                markdown_path=stable_locator,
                passage_range=passage_range,
                hash_algorithm=hash_algorithm,
                base_path=base_path,
            )
        except FileNotFoundError:
            # The markdown file takes precedence so create-time and scan-time hash
            # the same bytes (free-text passage ranges otherwise false-positive as
            # stale). But a local-only source may not be present on every machine
            # (CI, another author's checkout): fall back to the cached content so
            # the reference stays creatable. ``scan_source_references`` re-reads
            # with ``content=None``, so a still-missing file re-raises here and is
            # recorded as "missing" rather than masked.
            if content is None:
                raise
    if content is not None:
        return compute_source_hash(content, hash_algorithm=hash_algorithm)
    if source_type in ("internal-note", "url"):
        raise ValueError(f"{source_type!r} references require resolved content to compute a hash")
    raise ValueError("content or content_hash is required for non-file source references")


def rehash_source_reference(
    session: Session,
    reference: SourceReference,
    *,
    actor_id: str,
    content: str | bytes | None = None,
    base_path: str | Path | None = None,
    source_subsystem: str = "drift-scan",
) -> SourceReference:
    """Recompute and store the current source hash, clearing drift_status to current."""
    new_hash = compute_source_hash_for_reference(
        source_type=reference.source_type,
        stable_locator=reference.stable_locator,
        passage_range=reference.passage_range,
        content=content,
        hash_algorithm=reference.hash_algorithm,
        base_path=base_path,
    )
    return update_source_reference(
        session,
        reference,
        actor_id=actor_id,
        content_hash=new_hash,
        drift_status="current",
        source_subsystem=source_subsystem,
    )


def scan_source_references(
    session: Session,
    *,
    base_path: str | Path | None = None,
    actor_id: str = "system:drift-scan",
    allow_network: bool = False,
    url_fetcher: UrlFetcher | None = None,
    note_resolver: NoteResolver | None = None,
) -> DriftScanSummary:
    """Refresh drift status across source-reference types.

    ``markdown-file`` references are re-hashed from disk. ``internal-note``
    references are re-hashed when a ``note_resolver`` is supplied (their content
    is not persisted on the model); a resolver returning ``UnresolvedNote`` (or
    ``None``) counts the reference as ``unresolved`` and never as current. ``url`` references are fetched and re-hashed
    only when ``allow_network`` is true and a ``url_fetcher`` is provided, keeping
    the default scan hermetic. ``pdf-passage`` and ``kindle-highlight`` are
    reported as explicitly unsupported rather than silently skipped.
    """
    scanned = current = stale = missing = skipped = 0
    unsupported_pdf = unsupported_kindle = network_skipped = unresolved = 0
    references = list(session.scalars(select(SourceReference).order_by(SourceReference.id)))
    for reference in references:
        source_type = reference.source_type
        new_status: str | None = None

        if source_type == "markdown-file":
            try:
                new_hash = compute_source_hash_for_reference(
                    source_type=source_type,
                    stable_locator=reference.stable_locator,
                    passage_range=reference.passage_range,
                    content=None,
                    hash_algorithm=reference.hash_algorithm,
                    base_path=base_path,
                )
            except FileNotFoundError:
                new_status = "missing"
            else:
                new_status = "current" if new_hash == reference.content_hash else "stale"
        elif source_type == "internal-note":
            if note_resolver is None:
                # No resolver wired in: an explicit, reportable reason -- not a
                # silent skip.
                skipped += 1
                continue
            content = note_resolver(reference)
            if content is None or isinstance(content, UnresolvedNote):
                # The resolver could not re-derive the note. The hash stored at
                # import is not current content, so leave drift_status alone.
                unresolved += 1
                continue
            new_hash = compute_source_hash_for_reference(
                source_type=source_type,
                stable_locator=reference.stable_locator,
                passage_range=reference.passage_range,
                content=content,
                hash_algorithm=reference.hash_algorithm,
            )
            new_status = "current" if new_hash == reference.content_hash else "stale"
        elif source_type == "url":
            if not allow_network or url_fetcher is None:
                network_skipped += 1
                continue
            try:
                fetched = url_fetcher(reference.stable_locator)
            except Exception:
                # An unreachable/removed URL surfaces as a missing source rather
                # than crashing the whole scan pass.
                new_status = "missing"
            else:
                new_hash = compute_source_hash_for_reference(
                    source_type=source_type,
                    stable_locator=reference.stable_locator,
                    passage_range=reference.passage_range,
                    content=fetched,
                    hash_algorithm=reference.hash_algorithm,
                )
                new_status = "current" if new_hash == reference.content_hash else "stale"
        elif source_type == "pdf-passage":
            unsupported_pdf += 1
            continue
        elif source_type == "kindle-highlight":
            unsupported_kindle += 1
            continue
        else:
            skipped += 1
            continue

        scanned += 1
        if new_status == "current":
            current += 1
        elif new_status == "stale":
            stale += 1
        else:
            missing += 1

        before = _reference_summary(reference)
        if reference.drift_status == new_status:
            continue
        reference.drift_status = new_status
        session.flush()
        record_audit_event(
            session,
            actor_id=actor_id,
            action="drift-status",
            entity_type="SourceReference",
            entity_id=reference.id,
            source_subsystem="drift-scan",
            before_summary=before,
            after_summary=_reference_summary(reference),
        )
    return DriftScanSummary(
        scanned=scanned,
        current=current,
        stale=stale,
        missing=missing,
        skipped=skipped,
        unsupported_pdf=unsupported_pdf,
        unsupported_kindle=unsupported_kindle,
        network_skipped=network_skipped,
        unresolved=unresolved,
    )


def _source_payload(
    content: str | bytes | None,
    *,
    markdown_path: str | Path | None,
    passage_range: str | None,
    base_path: str | Path | None,
) -> str | bytes:
    if content is not None:
        return content
    if markdown_path is None:
        raise ValueError("content or markdown_path is required to compute a source hash")
    path = Path(markdown_path)
    if not path.is_absolute() and base_path is not None:
        path = Path(base_path) / path
    text = path.read_text(encoding="utf-8")
    return _select_passage(text, passage_range)


def _select_passage(text: str, passage_range: str | None) -> str:
    if not passage_range:
        return text
    match = _LINE_RANGE_PATTERN.match(passage_range.strip())
    if match is None:
        return text
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    if end < start:
        start, end = end, start
    start = max(start, 1)
    end = max(end, 1)
    lines = text.splitlines(keepends=True)
    return "".join(lines[start - 1 : end])


def _reference_summary(reference: SourceReference) -> Mapping[str, Any]:
    return {
        "id": reference.id,
        "source_type": reference.source_type,
        "stable_locator": reference.stable_locator,
        "passage_range": reference.passage_range,
        "content_hash": reference.content_hash,
        "hash_algorithm": reference.hash_algorithm,
        "source_visibility": reference.source_visibility,
        "drift_status": reference.drift_status,
        "multi_source_role": reference.multi_source_role,
    }
