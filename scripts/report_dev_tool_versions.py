#!/usr/bin/env python3
"""Print canonical dev-tool pins and installed versions for local debugging."""

from __future__ import annotations

import argparse
import importlib.metadata
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.sync_dev_dependencies import PIN_FILE, parse_env_file, pinned_dev_tools  # noqa: E402


def _installed_version(package: str) -> str:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return "not installed"


def format_report(pins: dict[str, str]) -> str:
    tools = pinned_dev_tools(pins)
    lines = ["Canonical pins (.github/workflows/autofix-versions.env):", ""]
    width = max(len(pkg) for pkg in tools.values()) if tools else 0
    for env_key in sorted(tools):
        package = tools[env_key]
        pinned = pins[env_key]
        installed = _installed_version(package)
        flag = "" if installed == pinned or installed == "not installed" else "  <-- drift"
        lines.append(f"  {package.ljust(width)}  pin={pinned}  installed={installed}{flag}")
    lines.append("")
    lines.append("Run `python scripts/sync_dev_dependencies.py --check` when pins drift.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pin-file",
        type=Path,
        default=PIN_FILE,
        help="Path to autofix-versions.env",
    )
    args = parser.parse_args(argv)
    pins = parse_env_file(args.pin_file)
    if not pins:
        print(f"Error: no pins found in {args.pin_file}", file=sys.stderr)
        return 2
    print(format_report(pins))
    return 0


if __name__ == "__main__":
    sys.exit(main())
