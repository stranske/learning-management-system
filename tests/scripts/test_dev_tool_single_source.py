"""autofix-versions.env keys resolve only through sync_dev_dependencies.DEV_TOOL_PACKAGES."""

from __future__ import annotations

from pathlib import Path

from scripts.sync_dev_dependencies import DEV_TOOL_PACKAGES, parse_env_file, pinned_dev_tools

ROOT = Path(__file__).resolve().parents[2]
PIN_FILE = ROOT / ".github/workflows/autofix-versions.env"


def test_autofix_version_keys_map_to_packages() -> None:
    pins = parse_env_file(PIN_FILE)
    tools = pinned_dev_tools(pins)
    version_keys = {key for key in pins if key.endswith("_VERSION")}
    assert version_keys == set(tools)


def test_dev_tool_packages_declares_only_version_keys() -> None:
    assert DEV_TOOL_PACKAGES
    assert all(key.endswith("_VERSION") for key in DEV_TOOL_PACKAGES)


def test_hypothesis_remains_optional_in_pin_file() -> None:
    pins = parse_env_file(PIN_FILE)
    assert "HYPOTHESIS_VERSION" not in pins
