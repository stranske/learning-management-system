"""Shared construction of persisted LLM clients for web and CLI entry points."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime

from lms.llm.budgets import DailyBudgetTracker
from lms.llm.client import LLMClient
from lms.llm.config import LLMConfig
from lms.llm.providers import ProviderAdapter
from lms.llm.usage_accounting import log_closed_day_summary, make_settlement_recorder


def build_daily_budget_tracker(
    *,
    mode_caps_micro_usd: Mapping[str, int],
    global_cap_micro_usd: int,
    _clock: Callable[[], datetime] | None = None,
) -> DailyBudgetTracker:
    if _clock is None:
        return DailyBudgetTracker(
            mode_caps_micro_usd=mode_caps_micro_usd,
            global_cap_micro_usd=global_cap_micro_usd,
            on_previous_day_closed=log_closed_day_summary,
        )
    return DailyBudgetTracker(
        mode_caps_micro_usd=mode_caps_micro_usd,
        global_cap_micro_usd=global_cap_micro_usd,
        on_previous_day_closed=log_closed_day_summary,
        _clock=_clock,
    )


def build_persisted_llm_client(
    *,
    config: LLMConfig,
    providers: dict[str, ProviderAdapter],
    budget: DailyBudgetTracker | None = None,
) -> LLMClient:
    tracker = budget or build_daily_budget_tracker(
        mode_caps_micro_usd=config.per_mode_daily_cap_micro_usd,
        global_cap_micro_usd=config.global_daily_cap_micro_usd,
    )
    return LLMClient(
        config=config,
        providers=providers,
        budget=tracker,
        usage_recorder=make_settlement_recorder(),
    )
