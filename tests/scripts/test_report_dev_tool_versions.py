"""Smoke checks for the dev-tool version report used by make tool-versions."""

from __future__ import annotations

from pathlib import Path

from scripts.report_dev_tool_versions import format_report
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
