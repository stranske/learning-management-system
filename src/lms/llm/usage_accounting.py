"""Persist and report per-mode LLM settlement receipts across process restarts."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lms.db.session import session_scope
from lms.llm.models import LLM_MODES, LLMUsageReceipt

_LOGGER = logging.getLogger("lms.llm.usage")


@dataclass(frozen=True)
class ModeDailyReceiptSummary:
    """Aggregated settlement receipts for one mode on one UTC day."""

    provider_calls: int
    cost_micro_usd: int
    synthetic_cost_micro_usd: int
    actual_cost_micro_usd: int


def utc_day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


def summarize_receipts_for_day(session: Session, day: date) -> dict[str, ModeDailyReceiptSummary]:
    """Aggregate persisted receipts for ``day``; unused modes report explicit zeros."""
    start, end = utc_day_bounds(day)
    rows = session.execute(
        select(
            LLMUsageReceipt.mode,
            func.count(LLMUsageReceipt.id),
            func.coalesce(func.sum(LLMUsageReceipt.cost_micro_usd), 0),
            func.coalesce(
                func.sum(LLMUsageReceipt.cost_micro_usd).filter(
                    LLMUsageReceipt.is_synthetic.is_(True)
                ),
                0,
            ),
            func.coalesce(
                func.sum(LLMUsageReceipt.cost_micro_usd).filter(
                    LLMUsageReceipt.is_synthetic.is_(False)
                ),
                0,
            ),
        )
        .where(LLMUsageReceipt.settled_at >= start)
        .where(LLMUsageReceipt.settled_at < end)
        .group_by(LLMUsageReceipt.mode)
    ).all()
    by_mode = {
        mode: ModeDailyReceiptSummary(
            provider_calls=int(calls),
            cost_micro_usd=int(total_cost),
            synthetic_cost_micro_usd=int(synthetic_cost),
            actual_cost_micro_usd=int(actual_cost),
        )
        for mode, calls, total_cost, synthetic_cost, actual_cost in rows
    }
    return {
        mode: by_mode.get(
            mode,
            ModeDailyReceiptSummary(
                provider_calls=0,
                cost_micro_usd=0,
                synthetic_cost_micro_usd=0,
                actual_cost_micro_usd=0,
            ),
        )
        for mode in LLM_MODES
    }


def format_mode_daily_summary(day: date, mode: str, summary: ModeDailyReceiptSummary) -> str:
    return (
        f"llm-daily-usage day={day.isoformat()} mode={mode} "
        f"provider_calls={summary.provider_calls} "
        f"cost_micro_usd={summary.cost_micro_usd} "
        f"synthetic_cost_micro_usd={summary.synthetic_cost_micro_usd} "
        f"actual_cost_micro_usd={summary.actual_cost_micro_usd}"
    )


def format_daily_summary_lines(
    day: date, by_mode: Mapping[str, ModeDailyReceiptSummary]
) -> list[str]:
    return [format_mode_daily_summary(day, mode, by_mode[mode]) for mode in LLM_MODES]


def log_daily_summary(day: date, by_mode: Mapping[str, ModeDailyReceiptSummary]) -> None:
    for line in format_daily_summary_lines(day, by_mode):
        _LOGGER.info(line)


def log_closed_day_summary(closed_day: date) -> None:
    with session_scope() as session:
        by_mode = summarize_receipts_for_day(session, closed_day)
    log_daily_summary(closed_day, by_mode)


def persist_settlement_receipt(
    *,
    mode: str,
    settled_at: datetime,
    cost_micro_usd: int,
    is_synthetic: bool,
) -> None:
    """Write one usage receipt in its own transaction (survives request rollbacks)."""
    with session_scope() as session:
        session.add(
            LLMUsageReceipt(
                mode=mode,
                settled_at=settled_at,
                cost_micro_usd=cost_micro_usd,
                is_synthetic=is_synthetic,
            )
        )


def make_settlement_recorder() -> Callable[[str, datetime, int, bool], None]:
    def record(mode: str, settled_at: datetime, cost_micro_usd: int, is_synthetic: bool) -> None:
        persist_settlement_receipt(
            mode=mode,
            settled_at=settled_at,
            cost_micro_usd=cost_micro_usd,
            is_synthetic=is_synthetic,
        )

    return record


__all__ = [
    "ModeDailyReceiptSummary",
    "format_daily_summary_lines",
    "log_closed_day_summary",
    "make_settlement_recorder",
    "persist_settlement_receipt",
    "summarize_receipts_for_day",
]
