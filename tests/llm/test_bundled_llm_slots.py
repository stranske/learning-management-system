"""Verify the consumer's bundled LLM slot configuration."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_bundled_openai_slot_pins_gpt_5_5() -> None:
    slots_path = REPO_ROOT / "config" / "llm_slots.json"
    with slots_path.open(encoding="utf-8") as config:
        openai_slot = json.load(config)["slots"][0]

    assert openai_slot["provider"] == "openai"
    assert openai_slot["model"] == "gpt-5.5"


def test_bundled_openai_slot_keeps_reviewed_verifier_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fleet tooling lives at the repository root, outside the installed LMS package.
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    from tools.llm_registry import (
        ENV_MODEL_REGISTRY_CONFIG,
        ENV_SLOT_CONFIG,
        SlotDefinition,
        load_slot_config,
        select_model_for_profile,
    )

    monkeypatch.delenv(ENV_SLOT_CONFIG, raising=False)
    monkeypatch.delenv(ENV_MODEL_REGISTRY_CONFIG, raising=False)
    reviewed_model = select_model_for_profile(provider="openai", profile="verifier-balanced")

    assert reviewed_model
    assert load_slot_config()[0] == SlotDefinition("slot1", "openai", reviewed_model)
