"""Offline unit checks for scripts/ci_local_parity.py gate matchers."""

from __future__ import annotations

from scripts.ci_local_parity import (
    BLACK_EXCLUDE_GLOB,
    BLACK_LINE_LENGTH,
    makefile_matches_reusable_ci_gates,
    reusable_workflow_gate_mismatches,
)

_SAMPLE_WORKFLOW = f"""
      - name: Black
        run: |
          black --check --line-length {BLACK_LINE_LENGTH} --exclude '{BLACK_EXCLUDE_GLOB}' .
      - name: Ruff
        run: ruff check --extend-exclude .workflows-lib .
      - name: Mypy
        run: |
          args=()
          args+=("--config-file" "pyproject.toml")
          args+=("--exclude" ".workflows-lib")
          mypy "${{INPUT_TYPECHECK_PATHS:-src}}"
"""

_SAMPLE_MAKEFILE = f"""
BLACK_EXCLUDES := --exclude '{BLACK_EXCLUDE_GLOB}'
RUFF_EXCLUDES := --extend-exclude .workflows-lib
format-check:
\tblack --check --line-length {BLACK_LINE_LENGTH} $(BLACK_EXCLUDES) .
lint:
\truff check $(RUFF_EXCLUDES) .
typecheck:
\tmypy --config-file pyproject.toml --exclude .workflows-lib src
"""


def test_reusable_workflow_gate_mismatches_accepts_canonical_sample() -> None:
    assert not reusable_workflow_gate_mismatches(_SAMPLE_WORKFLOW)


def test_reusable_workflow_gate_mismatches_flags_black_drift() -> None:
    broken = _SAMPLE_WORKFLOW.replace(
        f"--line-length {BLACK_LINE_LENGTH}",
        "--line-length 88",
    )
    mismatches = reusable_workflow_gate_mismatches(broken)
    assert any("line-length" in item for item in mismatches)


def test_makefile_matches_reusable_ci_gates_accepts_canonical_sample() -> None:
    assert not makefile_matches_reusable_ci_gates(_SAMPLE_MAKEFILE)


def test_makefile_matches_reusable_ci_gates_flags_missing_black_excludes() -> None:
    broken = _SAMPLE_MAKEFILE.replace("$(BLACK_EXCLUDES)", ".")
    mismatches = makefile_matches_reusable_ci_gates(broken)
    assert any("BLACK_EXCLUDES" in item for item in mismatches)
