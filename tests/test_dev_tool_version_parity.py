"""Dev-tool pins and CI callers stay aligned with autofix-versions.env (Maint 52)."""

from __future__ import annotations

import json
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml
from scripts.ci_local_parity import (
    BLACK_LINE_LENGTH,
    RUFF_EXTEND_EXCLUDE,
    WORKFLOWS_REUSABLE_CI_YAML,
    makefile_check_order_mismatches,
    makefile_matches_reusable_ci_gates,
    reusable_workflow_gate_mismatches,
)
from scripts.sync_dev_dependencies import parse_env_file, pinned_dev_tools

ROOT = Path(__file__).resolve().parents[1]
PIN_FILE = ROOT / ".github/workflows/autofix-versions.env"
CI_PYTHON_VERSIONS = ROOT / ".github/workflows/ci-python-versions.env"
WORKFLOWS = ROOT / ".github/workflows"
MAKEFILE = ROOT / "Makefile"
CI_CALLERS = (
    ("ci.yml", "python"),
    ("pr-00-gate.yml", "python-ci"),
)
LOCKFILES = ("requirements.lock", "requirements-dev.lock")
WORKFLOWS_CI_TEMPLATE_YAML = (
    "https://raw.githubusercontent.com/stranske/Workflows/main/"
    "templates/consumer-repo/.github/workflows/ci.yml"
)
SHARED_CI_TEMPLATE_WITH_KEYS = (
    "python-versions",
    "typecheck",
    "coverage",
    "coverage-python-version",
    "coverage-min",
)


def test_sync_dev_dependencies_check_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import sync_dev_dependencies as sdd

    monkeypatch.chdir(ROOT)
    assert sdd.main(["--check", "--pin-file", str(PIN_FILE)]) == 0


def test_ci_callers_share_python_matrix_and_coverage_floor() -> None:
    loader = yaml.SafeLoader
    payloads = []
    for filename, job in CI_CALLERS:
        workflow = yaml.load((WORKFLOWS / filename).read_text(encoding="utf-8"), Loader=loader)
        payloads.append(workflow["jobs"][job]["with"])

    python_versions = [json.loads(item["python-versions"]) for item in payloads]
    assert len({tuple(versions) for versions in python_versions}) == 1
    assert python_versions[0] == ["3.13", "3.14"]

    for key in ("primary-python-version", "coverage-python-version"):
        values = {item[key] for item in payloads}
        assert len(values) == 1
        assert values.pop() == "3.14"

    coverage_mins = {item["coverage-min"] for item in payloads}
    assert coverage_mins == {"80"}

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    fail_under = pyproject["tool"]["coverage"]["report"]["fail_under"]
    assert str(fail_under) == next(iter(coverage_mins))


def test_lockfiles_pin_coverage_at_autofix_version() -> None:
    pins = parse_env_file(PIN_FILE)
    expected = pins["COVERAGE_VERSION"]
    for lock_name in LOCKFILES:
        lock_path = ROOT / lock_name
        line = next(
            stripped
            for raw in lock_path.read_text(encoding="utf-8").splitlines()
            if (stripped := raw.strip()).startswith("coverage==")
        )
        assert line == f"coverage=={expected}", lock_name


def test_ci_python_versions_env_matches_reusable_callers() -> None:
    managed = parse_env_file(CI_PYTHON_VERSIONS)
    matrix = managed["CI_PYTHON_VERSIONS"].split(",")
    assert matrix == ["3.13", "3.14"]
    assert managed["CI_PYTHON_VERSION"] == "3.14"

    loader = yaml.SafeLoader
    workflow = yaml.load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"), Loader=loader)
    inputs = workflow["jobs"]["python"]["with"]
    assert json.loads(inputs["python-versions"]) == matrix
    assert inputs["primary-python-version"] == managed["CI_PYTHON_VERSION"]


def test_lockfiles_pin_synced_dev_tools_at_autofix_versions() -> None:
    from scripts.sync_dev_dependencies import DEV_TOOL_PACKAGES

    pins = parse_env_file(PIN_FILE)
    synced_packages = {
        DEV_TOOL_PACKAGES[key]: pins[key]
        for key in pins
        if key.endswith("_VERSION") and key in DEV_TOOL_PACKAGES
    }
    # isort/docformatter are governed by autofix pins but not always emitted into uv locks.
    lockfile_packages = (
        "black",
        "ruff",
        "mypy",
        "pytest",
        "pytest-cov",
        "pytest-xdist",
        "coverage",
    )
    for package in lockfile_packages:
        version = synced_packages[package]
        for lock_name in LOCKFILES:
            lock_text = (ROOT / lock_name).read_text(encoding="utf-8")
            assert f"{package}=={version}" in lock_text, lock_name


def test_reusable_ci_effective_tool_pins_match_autofix_versions() -> None:
    """reusable-10-ci-python sources ci-python-versions.env then autofix-versions.env."""
    ci = parse_env_file(CI_PYTHON_VERSIONS)
    pins = parse_env_file(PIN_FILE)
    effective = dict(ci)
    effective.update(pins)
    for env_key in pinned_dev_tools(pins):
        assert effective[env_key] == pins[env_key]


def test_makefile_recipes_match_reusable_ci_gates() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    mismatches = makefile_matches_reusable_ci_gates(makefile)
    assert not mismatches, "Makefile/CI drift:\n" + "\n".join(f"  - {m}" for m in mismatches)


def test_makefile_check_order_matches_reusable_ci_gates() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    mismatches = makefile_check_order_mismatches(makefile)
    assert not mismatches, "Makefile check order drift:\n" + "\n".join(
        f"  - {m}" for m in mismatches
    )


@pytest.fixture(scope="module")
def workflows_ci_template_yaml() -> str:
    request = urllib.request.Request(
        WORKFLOWS_CI_TEMPLATE_YAML,
        headers={"User-Agent": "lms-dev-tool-parity-test"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode("utf-8")
    except urllib.error.URLError as exc:
        pytest.skip(f"Workflows CI template unavailable: {exc}")


def test_ci_yml_shared_inputs_match_workflows_template(workflows_ci_template_yaml: str) -> None:
    loader = yaml.SafeLoader
    local = yaml.load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"), Loader=loader)
    template = yaml.load(workflows_ci_template_yaml, Loader=loader)
    local_with = local["jobs"]["python"]["with"]
    template_with = template["jobs"]["python"]["with"]
    for key in SHARED_CI_TEMPLATE_WITH_KEYS:
        assert local_with[key] == template_with[key]


@pytest.fixture(scope="module")
def workflows_reusable_ci_yaml() -> str:
    request = urllib.request.Request(
        WORKFLOWS_REUSABLE_CI_YAML,
        headers={"User-Agent": "lms-dev-tool-parity-test"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode("utf-8")
    except urllib.error.URLError as exc:
        pytest.skip(f"Workflows reusable CI workflow unavailable: {exc}")


def test_workflows_reusable_ci_gates_match_local_parity_constants(
    workflows_reusable_ci_yaml: str,
) -> None:
    mismatches = reusable_workflow_gate_mismatches(workflows_reusable_ci_yaml)
    assert not mismatches, "Workflows/consumer CI drift:\n" + "\n".join(
        f"  - {m}" for m in mismatches
    )


def test_makefile_invocations_match_tool_line_length() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected = pyproject["tool"]["black"]["line-length"]
    assert pyproject["tool"]["ruff"]["line-length"] == expected

    makefile = MAKEFILE.read_text(encoding="utf-8")
    assert f"--line-length {expected}" in makefile
    assert "--extend-exclude .workflows-lib" in makefile
    assert "--exclude .workflows-lib" in makefile


def test_local_checks_doc_matches_ci_python_matrix() -> None:
    """Developer docs must describe the same Python matrix as ci-python-versions.env."""
    doc_path = ROOT / "docs/development/local-checks.md"
    doc = doc_path.read_text(encoding="utf-8")
    managed = parse_env_file(CI_PYTHON_VERSIONS)
    for version in managed["CI_PYTHON_VERSIONS"].split(","):
        assert version in doc, f"missing CI Python {version!r} in {doc_path}"
    assert managed["CI_PYTHON_VERSION"] in doc
    assert "3.12" not in doc, "local-checks.md still documents a retired CI Python version"


def test_pyproject_linter_config_matches_reusable_ci_gates() -> None:
    """Bare ``ruff check`` / editor integrations use pyproject, not only the Makefile."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    black_cfg = pyproject["tool"]["black"]
    ruff_cfg = pyproject["tool"]["ruff"]
    assert black_cfg["line-length"] == int(BLACK_LINE_LENGTH)
    assert ruff_cfg["line-length"] == int(BLACK_LINE_LENGTH)
    extend = ruff_cfg.get("extend-exclude", [])
    if isinstance(extend, str):
        extend = [extend]
    assert RUFF_EXTEND_EXCLUDE in extend
