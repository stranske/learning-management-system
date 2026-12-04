"""Canonical local-check gate fragments mirrored from reusable-10-ci-python.yml.

The Makefile and Maint 52 parity tests import these constants so ``make check``
and CI stay aligned without copying shell snippets by hand.
"""

from __future__ import annotations

import re

# reusable-10-ci-python.yml — Black format check step
BLACK_LINE_LENGTH = "100"
BLACK_EXCLUDE_GLOB = r"(\.venv|\.workflows-lib|node_modules)"

# reusable-10-ci-python.yml — Ruff lint step (output-format is CI-only)
RUFF_EXTEND_EXCLUDE = ".workflows-lib"

# reusable-10-ci-python.yml — Mypy typecheck step (default typecheck-paths: src)
MYPY_CONFIG_FILE = "pyproject.toml"
MYPY_EXCLUDE = ".workflows-lib"
MYPY_TARGETS = ("src",)

# reusable-10-ci-python.yml gate step order within the lint/format/typecheck job.
MAKEFILE_CHECK_DEPS = ("format-check", "lint", "typecheck", "test")

WORKFLOWS_REUSABLE_CI_YAML = (
    "https://raw.githubusercontent.com/stranske/Workflows/main/"
    ".github/workflows/reusable-10-ci-python.yml"
)


def reusable_workflow_gate_mismatches(workflow_text: str) -> list[str]:
    """Return drift between canonical constants and stranske/Workflows reusable CI gates."""
    errors: list[str] = []

    black_matches = re.findall(
        r"black --check --line-length (\d+) --exclude '([^']+)' \.",
        workflow_text,
    )
    if not black_matches:
        errors.append("reusable workflow missing expected black --check invocation")
    else:
        line_length, exclude = black_matches[0]
        if line_length != BLACK_LINE_LENGTH:
            errors.append(
                "reusable Black line-length drift "
                f"(local {BLACK_LINE_LENGTH!r}, workflow {line_length!r})"
            )
        if exclude != BLACK_EXCLUDE_GLOB:
            errors.append(
                "reusable Black exclude drift "
                f"(local {BLACK_EXCLUDE_GLOB!r}, workflow {exclude!r})"
            )

    ruff_marker = f"--extend-exclude {RUFF_EXTEND_EXCLUDE}"
    if ruff_marker not in workflow_text:
        errors.append(f"reusable workflow missing ruff invocation with {ruff_marker!r}")

    mypy_fragments = (
        'args+=("--config-file" "pyproject.toml")',
        'args+=("--exclude" ".workflows-lib")',
        f"${{INPUT_TYPECHECK_PATHS:-{MYPY_TARGETS[0]}}}",
    )
    for fragment in mypy_fragments:
        if fragment not in workflow_text:
            errors.append(f"reusable workflow mypy step missing {fragment!r}")

    return errors


def makefile_check_order_mismatches(makefile_text: str) -> list[str]:
    """Return mismatches between ``check:`` prerequisites and reusable CI gate order."""
    match = re.search(r"^check:\s*(.+)$", makefile_text, flags=re.MULTILINE)
    if not match:
        return ["Makefile missing check: target"]
    deps = tuple(match.group(1).split())
    if deps == MAKEFILE_CHECK_DEPS:
        return []
    return [
        "make check prerequisites must match reusable CI gate order "
        f"{MAKEFILE_CHECK_DEPS!r} (found {deps!r})"
    ]


def makefile_matches_reusable_ci_gates(makefile_text: str) -> list[str]:
    """Return human-readable mismatches between Makefile recipes and CI gates."""
    errors: list[str] = []

    black_exclude = re.search(
        r"^BLACK_EXCLUDES\s*:=\s*--exclude\s+'([^']+)'\s*$",
        makefile_text,
        flags=re.MULTILINE,
    )
    if not black_exclude:
        errors.append("Makefile must define BLACK_EXCLUDES with a single-quoted --exclude pattern")
    elif black_exclude.group(1) != BLACK_EXCLUDE_GLOB:
        errors.append(
            "BLACK_EXCLUDES pattern does not match reusable CI "
            f"(expected {BLACK_EXCLUDE_GLOB!r}, found {black_exclude.group(1)!r})"
        )

    format_check = re.search(r"^format-check:\n\t(.+)$", makefile_text, flags=re.MULTILINE)
    if not format_check:
        errors.append("format-check target recipe missing")
    else:
        recipe = format_check.group(1)
        if f"--line-length {BLACK_LINE_LENGTH}" not in recipe:
            errors.append("format-check must pass --line-length 100 to match reusable CI")
        if "$(BLACK_EXCLUDES)" not in recipe:
            errors.append("format-check must use BLACK_EXCLUDES to match reusable CI excludes")

    ruff_excludes = re.search(
        r"^RUFF_EXCLUDES\s*:=\s*(--extend-exclude\s+\S+)\s*$",
        makefile_text,
        flags=re.MULTILINE,
    )
    if not ruff_excludes:
        errors.append("Makefile must define RUFF_EXCLUDES with --extend-exclude")
    elif RUFF_EXTEND_EXCLUDE not in ruff_excludes.group(1):
        errors.append(
            "RUFF_EXCLUDES must exclude .workflows-lib to match reusable CI "
            f"(found {ruff_excludes.group(1)!r})"
        )

    lint = re.search(r"^lint:\n\t(.+)$", makefile_text, flags=re.MULTILINE)
    if not lint:
        errors.append("lint target recipe missing")
    elif "$(RUFF_EXCLUDES)" not in lint.group(1):
        errors.append("lint must use RUFF_EXCLUDES to match reusable CI ruff invocation")

    typecheck = re.search(r"^typecheck:\n\t(.+)$", makefile_text, flags=re.MULTILINE)
    if not typecheck:
        errors.append("typecheck target recipe missing")
    else:
        recipe = typecheck.group(1)
        for fragment in (
            f"--config-file {MYPY_CONFIG_FILE}",
            f"--exclude {MYPY_EXCLUDE}",
            MYPY_TARGETS[0],
        ):
            if fragment not in recipe:
                errors.append(f"typecheck recipe missing {fragment!r} (reusable CI parity)")

    return errors
