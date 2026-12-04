"""Dev-tool pins and CI callers stay aligned with autofix-versions.env (Maint 52)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import yaml
from scripts.sync_dev_dependencies import parse_env_file

ROOT = Path(__file__).resolve().parents[1]
PIN_FILE = ROOT / ".github/workflows/autofix-versions.env"
WORKFLOWS = ROOT / ".github/workflows"
CI_CALLERS = (
    ("ci.yml", "python"),
    ("pr-00-gate.yml", "python-ci"),
)


def test_sync_dev_dependencies_check_passes() -> None:
    from scripts import sync_dev_dependencies as sdd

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
    for lock_name in ("requirements.lock", "requirements-dev.lock"):
        lock_path = ROOT / lock_name
        line = next(
            stripped
            for raw in lock_path.read_text(encoding="utf-8").splitlines()
            if (stripped := raw.strip()).startswith("coverage==")
        )
        assert line == f"coverage=={expected}", lock_name
