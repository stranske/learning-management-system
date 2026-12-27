"""Keep execution runtimes current without changing the supported Python floor."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Hashable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
ISSUE_927_FORMAT_SCOPE = (
    REPO_ROOT / "src/lms/demo.py",
    REPO_ROOT / "src/lms/demo_seed.py",
    REPO_ROOT / "tests/demo/test_minimum_demo_run.py",
)
RUNTIME_KEYS = {
    "python-version",
    "python-versions",
    "primary-python-version",
    "coverage-python-version",
    "PYTHON_VERSION",
    "COVERAGE_REFERENCE_RUNTIME",
}
OLD_RUNTIME = re.compile(r"(?<![\w.])3\.12(?:\.\d+)?(?![\w.])")


class WorkflowLoader(yaml.BaseLoader):
    """Preserve version spelling and reject mappings that hide duplicate pins."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        mapping: dict[Hashable, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ValueError(f"duplicate workflow key: {key}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def runtime_pins(value: object) -> Iterator[tuple[str, object]]:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in RUNTIME_KEYS:
                yield key, child
            yield from runtime_pins(child)
    elif isinstance(value, list):
        for child in value:
            yield from runtime_pins(child)


def old_runtime_pins(text: str) -> list[tuple[str, object]]:
    workflow = yaml.load(text, Loader=WorkflowLoader)
    return [(key, value) for key, value in runtime_pins(workflow) if OLD_RUNTIME.search(str(value))]


def test_workflow_python_pins_follow_standard() -> None:
    paths = sorted({*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")})
    assert paths, "no workflows were inspected"
    offenders = [(path.name, old_runtime_pins(path.read_text())) for path in paths]
    assert not [(path, pins) for path, pins in offenders if pins]

    for filename, job in [("ci.yml", "python"), ("pr-00-gate.yml", "python-ci")]:
        workflow = yaml.load((WORKFLOWS / filename).read_text(), Loader=WorkflowLoader)
        inputs = workflow["jobs"][job]["with"]
        assert json.loads(inputs["python-versions"]) == ["3.13", "3.14", "3.15"]
        assert inputs["primary-python-version"] == "3.14"
        assert inputs["coverage-python-version"] == "3.14"

    gate = yaml.load((WORKFLOWS / "pr-00-gate.yml").read_text(), Loader=WorkflowLoader)
    for job in ("compose-smoke", "fork-status-replay"):
        setup_steps = [
            step
            for step in gate["jobs"][job]["steps"]
            if step.get("uses", "").startswith("actions/setup-python@")
        ]
        assert setup_steps, f"{job}: missing setup-python step"
        for step in setup_steps:
            assert step["with"]["python-version"] == "3.14", job


def test_gate_standalone_pins_match_managed_primary_runtime() -> None:
    """Regression for the 3.15 Gate bump (#900) that broke Python CI (#903).

    Renovate raised the standalone ``setup-python`` pins in the Gate's
    compose-smoke and fork-status-replay jobs to 3.15 while the managed
    standard (``ci-python-versions.env``) stayed on 3.14. That made
    ``Python CI / python 3.13`` (and 3.14) fail on main and on the sync
    PR #902. The standalone pins must always equal the managed primary
    runtime, whatever that runtime is, so a future bump is caught here
    by name instead of only as a hard-coded 3.14 mismatch.
    """
    versions_env = (WORKFLOWS / "ci-python-versions.env").read_text()
    managed = dict(
        line.split("=", 1)
        for line in versions_env.splitlines()
        if "=" in line and not line.startswith("#")
    )
    primary = managed["CI_PYTHON_VERSION"]
    assert primary in managed["CI_PYTHON_VERSIONS"].split(",")

    ci = yaml.load((WORKFLOWS / "ci.yml").read_text(), Loader=WorkflowLoader)
    assert ci["jobs"]["python"]["with"]["primary-python-version"] == primary

    gate = yaml.load((WORKFLOWS / "pr-00-gate.yml").read_text(), Loader=WorkflowLoader)
    for job in ("compose-smoke", "fork-status-replay"):
        setup_steps = [
            step
            for step in gate["jobs"][job]["steps"]
            if step.get("uses", "").startswith("actions/setup-python@")
        ]
        assert setup_steps, f"{job}: missing setup-python step"
        for step in setup_steps:
            assert step["with"]["python-version"] == primary, job


@pytest.mark.parametrize("key", sorted(RUNTIME_KEYS))
@pytest.mark.parametrize(
    "value", ['"3.12"', "3.12", "3.12.9", '\'["3.12", "3.14"]\'', "[3.12, '3.14']"]
)
def test_guard_detects_quoted_numeric_and_matrix_pins(key: str, value: str) -> None:
    assert old_runtime_pins(f"jobs:\n  test:\n    with:\n      {key}: {value}\n")


def test_guard_preserves_distinct_versions_and_lock_generation_floor() -> None:
    assert not old_runtime_pins(
        "jobs:\n  lock:\n    with:\n      python-version: 3.120\n"
        "    steps:\n      - run: uv pip compile --universal --python-version 3.12\n"
    )


def test_duplicate_runtime_mapping_cannot_hide_a_pin() -> None:
    with pytest.raises(ValueError, match="duplicate workflow key: with"):
        old_runtime_pins(
            "jobs:\n  test:\n    with:\n      python-version: '3.12'\n"
            "    with:\n      python-version: '3.14'\n"
        )


@pytest.mark.parametrize("job", ["compose-smoke", "fork-status-replay"])
@pytest.mark.parametrize("version", ["3.12", "3.13", "3.15"])
def test_named_guard_rejects_standalone_runtime_regression(
    workflow_copy: Path, job: str, version: str
) -> None:
    gate_path = workflow_copy / "pr-00-gate.yml"
    gate = yaml.load(gate_path.read_text(), Loader=WorkflowLoader)
    setup_step = next(
        step
        for step in gate["jobs"][job]["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    )
    setup_step["with"]["python-version"] = version
    gate_path.write_text(yaml.safe_dump(gate))

    with pytest.raises(AssertionError):
        test_workflow_python_pins_follow_standard()


@pytest.fixture
def workflow_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Mutate temporary copies so the repository workflows remain untouched.
    for path in {*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")}:
        (tmp_path / path.name).write_bytes(path.read_bytes())
    monkeypatch.setattr(__name__ + ".WORKFLOWS", tmp_path)
    return tmp_path


def test_gate_python_ci_runs_format_check_and_enforces_coverage_floor() -> None:
    gate = yaml.load((WORKFLOWS / "pr-00-gate.yml").read_text(), Loader=WorkflowLoader)
    gate_inputs = gate["jobs"]["python-ci"]["with"]
    assert gate_inputs["format_check"] in (True, "true")
    pytest_args = gate_inputs.get("pytest_args", "")
    assert (
        "--cov-fail-under" not in pytest_args
    ), "Gate pytest_args must not duplicate the reusable workflow coverage floor"
    assert gate_inputs["coverage-min"] == "80"

    ci = yaml.load((WORKFLOWS / "ci.yml").read_text(), Loader=WorkflowLoader)
    ci_inputs = ci["jobs"]["python"]["with"]
    assert (
        "pytest_args" not in ci_inputs
    ), "main CI relies on pyproject coverage defaults and coverage-min, not pytest_args"
    assert ci_inputs["coverage-min"] == "80"


def test_issue_927_format_scope_passes_black() -> None:
    """Mirror Python CI / lint-format on the PR-scoped Python files."""
    for path in ISSUE_927_FORMAT_SCOPE:
        assert path.is_file(), f"missing scoped format path: {path}"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "black",
            "--check",
            "--line-length",
            "100",
            *(str(path) for path in ISSUE_927_FORMAT_SCOPE),
        ],
        check=True,
        cwd=REPO_ROOT,
    )


@pytest.mark.parametrize("filename, job", [("ci.yml", "python"), ("pr-00-gate.yml", "python-ci")])
def test_named_guard_rejects_retired_matrix_and_accepts_restoration(
    workflow_copy: Path, filename: str, job: str
) -> None:
    path = workflow_copy / filename
    original = path.read_bytes()
    workflow = yaml.load(original, Loader=WorkflowLoader)
    workflow["jobs"][job]["with"]["python-versions"] = '["3.12", "3.14"]'
    path.write_text(yaml.safe_dump(workflow))

    try:
        with pytest.raises(AssertionError):
            test_workflow_python_pins_follow_standard()
    finally:
        path.write_bytes(original)

    test_workflow_python_pins_follow_standard()
