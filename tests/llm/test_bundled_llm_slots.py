"""Verify the consumer's bundled LLM slot configuration."""

from __future__ import annotations

import json
from pathlib import Path


def test_bundled_openai_slot_pins_gpt_5_5() -> None:
    slots_path = Path(__file__).resolve().parents[2] / "config" / "llm_slots.json"
    with slots_path.open(encoding="utf-8") as config:
        openai_slot = json.load(config)["slots"][0]

    assert openai_slot["provider"] == "openai"
    assert openai_slot["model"] == "gpt-5.5"
