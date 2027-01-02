"""Coverage manifest -- which flat output metric keys are exercised; emit and verify report.

Uses the generic ``baseline_kit.CoverageManifest``. The app supplies the output
metric space (every scalar ``adapter.run_scenario`` produces across all
scenarios) and the touched set (metric keys referenced by at least one
directional check).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
from baseline_kit import CoverageManifest, load_catalog

from . import adapter
from .conftest import CATALOG_PATH, REPO_ROOT

REPORT_PATH = REPO_ROOT / "docs" / "reports" / "baseline-coverage.md"
REPORT_REFRESH_COMMAND = (
    "BASELINE_REFRESH_REPORT=1 pytest tests/baseline/test_coverage_manifest.py --no-cov"
)


@dataclass(frozen=True)
class _LmsCoverageManifest:
    """Thin wrapper over ``CoverageManifest`` adding output-metric measurement notes."""

    manifest: CoverageManifest

    @property
    def unknown_catalog_keys(self) -> set[str]:
        return {str(key) for key in self.manifest.unknown_catalog_keys}

    @property
    def priority_gaps(self) -> list[str]:
        return [str(param) for param in self.manifest.priority_gaps]

    def to_markdown(self) -> str:
        base = str(self.manifest.to_markdown())
        all_keys = {str(key) for key in self.manifest.all_keys}
        touched_keys = {str(key) for key in self.manifest.touched_keys}
        read_keys = {str(key) for key in self.manifest.read_keys}
        total = len(all_keys)
        covered = len(touched_keys & all_keys)
        coverage_pct = float(self.manifest.coverage_pct)
        uncovered = sorted(all_keys - touched_keys)
        uncovered_list = ", ".join(f"`{key}`" for key in uncovered) or "none"
        notes = [
            "## Measurement basis and notes",
            "",
            (
                "- **Directional coverage of output metrics:** Although the generic "
                "`baseline_kit.CoverageManifest` headings above say *Input parameters* "
                "and *Exercised by a scenario*, this report measures directional-check "
                f"coverage across the **{total}** flat scalar output metrics emitted by "
                f"`tests/baseline/adapter.py` (`METRIC_NAMES`): **{covered}** directional "
                f"metrics out of **{total}** outputs ({coverage_pct:.1f}%)."
            ),
            (
                "- **Runtime-read field vs. test coverage:** "
                f"`Observed read at runtime: {len(read_keys)}` comes from the "
                "optional `read_keys` hook in `baseline_kit.CoverageManifest` for "
                "adapters that instrument runtime configuration-key reads. The LMS "
                "scheduler adapter does not populate `read_keys`, so `0` reflects "
                "disabled runtime-read instrumentation rather than unexercised inputs "
                "or missing test coverage."
            ),
            (
                f"- **Non-directional output metrics ({uncovered_list}):** "
                "`is_remediation` and `is_due_review` are intentionally omitted from "
                "`priority_metrics` and standalone directional checks because they are "
                "covered by the `reason_flags_one_hot` policy invariant in "
                "`tests/baseline/invariants.py` (`is_remediation + is_due_review == 1` "
                "for FSRS-included outcomes, paired with `reset_iff_remediation` and "
                "`excluded_has_no_due`)."
            ),
            f"- **Refreshing this report:** Run `{REPORT_REFRESH_COMMAND}`.",
        ]
        return base + "\n" + "\n".join(notes) + "\n"


def _all_metric_keys(catalog: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for scenario in catalog["scenarios"]:
        keys.update(adapter.run_scenario(scenario).keys())
    return keys


def _build_manifest() -> _LmsCoverageManifest:
    catalog = load_catalog(CATALOG_PATH)
    touched = {d["metric"] for d in catalog.get("directionals", [])}
    return _LmsCoverageManifest(
        manifest=CoverageManifest(
            all_keys=_all_metric_keys(catalog),
            touched_keys=touched,
            priority_params=list(catalog.get("priority_metrics", [])),
            title="LMS scheduler baseline coverage manifest",
        )
    )


def test_directional_metrics_exist() -> None:
    m = _build_manifest()
    assert not m.unknown_catalog_keys, (
        "Directional checks reference metric keys the adapter never produces: "
        f"{sorted(m.unknown_catalog_keys)}"
    )


def test_priority_metrics_covered() -> None:
    m = _build_manifest()
    assert not m.priority_gaps, "Priority metrics with no directional check: " + ", ".join(
        m.priority_gaps
    )


def test_transfer_metrics_are_prioritized() -> None:
    catalog = load_catalog(CATALOG_PATH)
    transfer_metrics = {"fsrs_card_mutated", "fsrs_due_assigned"}
    missing = transfer_metrics.difference(catalog.get("priority_metrics", []))
    assert not missing, f"Transfer metrics missing from priority_metrics: {sorted(missing)}"


@pytest.fixture(scope="module")
def report_markdown() -> str:
    """Refresh the committed report on request before any report checks run."""
    expected = _build_manifest().to_markdown()
    if os.environ.get("BASELINE_REFRESH_REPORT") == "1":
        REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Publish the complete file in one step so parallel workers can read it.
        with TemporaryDirectory(dir=REPORT_PATH.parent) as directory:
            staged_report = Path(directory) / REPORT_PATH.name
            staged_report.write_text(expected, encoding="utf-8")
            staged_report.replace(REPORT_PATH)
    return expected


def test_emit_coverage_report(tmp_path: Path, report_markdown: str) -> None:
    report_path = tmp_path / REPORT_PATH.name
    report_path.write_text(report_markdown, encoding="utf-8")
    assert report_path.read_text(encoding="utf-8") == report_markdown


def test_committed_coverage_report_matches_manifest(report_markdown: str) -> None:
    assert REPORT_PATH.exists(), (
        f"Committed coverage report is missing: {REPORT_PATH}. "
        f"Refresh it with {REPORT_REFRESH_COMMAND}"
    )
    actual = REPORT_PATH.read_text(encoding="utf-8")
    assert actual == report_markdown, (
        f"{REPORT_PATH} is out of date with the current baseline manifest.\n"
        f"Refresh it with {REPORT_REFRESH_COMMAND}"
    )
