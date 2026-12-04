"""Smoke checks for the dev-tool version report used by make tool-versions."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.report_dev_tool_versions import drifted_packages, format_report, main
from scripts.sync_dev_dependencies import DEV_TOOL_PACKAGES, parse_env_file

ROOT = Path(__file__).resolve().parents[2]
PIN_FILE = ROOT / ".github/workflows/autofix-versions.env"


def test_format_report_lists_canonical_pins() -> None:
    pins = parse_env_file(PIN_FILE)
    report = format_report(pins)
    assert "Canonical pins" in report
    for env_key, package in DEV_TOOL_PACKAGES.items():
        if env_key not in pins:
            continue
        assert package in report
        assert f"pin={pins[env_key]}" in report


def test_drifted_packages_empty_when_pins_match_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pins = parse_env_file(PIN_FILE)
    package_to_pin = {DEV_TOOL_PACKAGES[k]: v for k, v in pins.items() if k in DEV_TOOL_PACKAGES}

    def fake_version(package: str) -> str:
        return package_to_pin.get(package, "not installed")

    monkeypatch.setattr(
        "scripts.report_dev_tool_versions._installed_version",
        fake_version,
    )
    assert not drifted_packages(pins)


def test_main_check_exits_nonzero_on_drift(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pins = parse_env_file(PIN_FILE)
    monkeypatch.setattr(
        "scripts.report_dev_tool_versions.parse_env_file",
        lambda _path: pins,
    )
    monkeypatch.setattr(
        "scripts.report_dev_tool_versions.drifted_packages",
        lambda _pins: [("black", pins["BLACK_VERSION"], "0.0.0")],
    )
    assert main(["--check"]) == 1
    assert "black" in capsys.readouterr().err
