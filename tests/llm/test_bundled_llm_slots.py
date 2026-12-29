"""Verify the consumer's bundled LLM slot configuration."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lms.llm.config import DEFAULT_MODE_MODELS

REPO_ROOT = Path(__file__).resolve().parents[2]

_RUNTIME_MODEL_PIN_PATHS = (
    REPO_ROOT / "config" / "llm_slots.json",
    REPO_ROOT / "src" / "lms" / "llm" / "config.py",
)
_STALE_CLAUDE_SONNET = "claude-sonnet-5-5"
_NOT_A_PIN_MARKER = "model-pin: not-a-pin"


def test_runtime_pins_do_not_reference_stale_claude_sonnet_5_5() -> None:
    """Gate check_model_pins remediation: no unmarked stale sonnet-5-5 in runtime pins."""
    violations: list[str] = []
    for path in _RUNTIME_MODEL_PIN_PATHS:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _STALE_CLAUDE_SONNET in line and _NOT_A_PIN_MARKER not in line:
                violations.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}")
    assert not violations, "stale model pin references:\n" + "\n".join(violations)


def test_bundled_openai_slot_pins_gpt_5_5() -> None:
    slots_path = REPO_ROOT / "config" / "llm_slots.json"
    with slots_path.open(encoding="utf-8") as config:
        openai_slot = json.load(config)["slots"][0]

    assert openai_slot["provider"] == "openai"
    assert openai_slot["model"] == "gpt-5.5"


def test_bundled_anthropic_slot_pins_claude_sonnet_5_6() -> None:
    slots_path = REPO_ROOT / "config" / "llm_slots.json"
    with slots_path.open(encoding="utf-8") as config:
        anthropic_slot = json.load(config)["slots"][1]

    assert anthropic_slot["provider"] == "anthropic"
    assert anthropic_slot["model"] == "claude-sonnet-5-6"


def test_default_mode_models_pin_transfer_and_authoring_to_claude_sonnet_5_6() -> None:
    assert DEFAULT_MODE_MODELS["transfer"] == "claude-sonnet-5-6"
    assert DEFAULT_MODE_MODELS["authoring-assist"] == "claude-sonnet-5-6"


def test_bundled_openai_slot_resolves_to_native_verifier_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fleet tooling lives at the repository root, outside the installed LMS package.
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    from tools.llm_registry import (
        ENV_MODEL_REGISTRY_CONFIG,
        ENV_SLOT_CONFIG,
        SlotDefinition,
        native_capacity_facts_for,
        resolve_slots,
        select_model_for_profile,
    )

    for setting in (
        ENV_SLOT_CONFIG,
        ENV_MODEL_REGISTRY_CONFIG,
        "LANGCHAIN_MODEL",
        "LANGCHAIN_SLOT1_MODEL",
        "LANGCHAIN_SLOT1_PROVIDER",
    ):
        monkeypatch.delenv(setting, raising=False)
    reviewed_model = select_model_for_profile(provider="openai", profile="verifier-balanced")

    assert reviewed_model
    openai_slot = resolve_slots()[0]
    assert openai_slot == SlotDefinition("slot1", "openai", reviewed_model)
    capacity = native_capacity_facts_for(openai_slot.provider, openai_slot.model)
    assert capacity.transport == "openai-responses"
