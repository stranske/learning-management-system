"""Shared construction of persisted LLM clients for web and CLI entry points."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime

from lms.llm.budgets import DailyBudgetTracker
from lms.llm.client import LLMClient
from lms.llm.config import LLMConfig
from lms.llm.providers import ProviderAdapter
from lms.llm.usage_accounting import make_settlement_recorder


def emit_previous_day_usage_summary(closed_day: date) -> None:
    """Log persisted receipts for ``closed_day`` (resolved at call time for test stubs)."""
    from lms.llm.usage_accounting import log_closed_day_summary

    log_closed_day_summary(closed_day)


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
            on_previous_day_closed=emit_previous_day_usage_summary,
        )
    return DailyBudgetTracker(
        mode_caps_micro_usd=mode_caps_micro_usd,
        global_cap_micro_usd=global_cap_micro_usd,
        on_previous_day_closed=emit_previous_day_usage_summary,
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
