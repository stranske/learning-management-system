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
