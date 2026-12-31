"""Per-mode and global daily budget accounting for the LLM client wrapper.

The tracker is process-local rather than persistent; v1 ships a hard
kill-switch posture (Segment 10) so the value lies in fail-closed preflight
before a call is issued, not in cross-process spend reconciliation.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from lms.llm.exceptions import BudgetExceeded

_LOGGER = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ModeUsage:
    provider_calls: int = 0
    cost_micro_usd: int = 0


@dataclass(frozen=True)
class DailyUsage:
    day: date
    by_mode: Mapping[str, ModeUsage]


@dataclass
class BudgetReservation:
    """Handle for spend reserved by :meth:`DailyBudgetTracker.reserve`.

    A reservation optimistically debits the tracker so concurrent calls see
    the in-flight spend during their own cap check. It is later reconciled to
    the actual cost via :meth:`DailyBudgetTracker.commit` or fully refunded via
    :meth:`DailyBudgetTracker.release`. ``settled`` guards against a
    reservation being committed/released more than once.
    """

    mode: str
    projected_cost_micro_usd: int
    settled: bool = False
    period_generation: int = 0


@dataclass
class DailyBudgetTracker:
    """Track per-mode and global daily spend in micro-USD.

    The LLM routes run on FastAPI's sync threadpool and share a single
    ``@lru_cache``-d tracker, so the cap check and the spend update must be
    atomic: a plain read-then-update lets two concurrent calls both pass
    preflight against a stale spend and overshoot the cap. All mutations are
    serialized under ``_lock``, and the reserve/commit API makes the
    check-and-debit a single critical section.
    """

    mode_caps_micro_usd: Mapping[str, int]
    global_cap_micro_usd: int
    _mode_spend: dict[str, int] = field(default_factory=dict)
    _global_spend: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _clock: Callable[[], datetime] = field(default=_utc_now, repr=False)
    _period_start: date = field(init=False)
    _period_generation: int = field(default=0, init=False)
    _mode_usage: dict[str, ModeUsage] = field(default_factory=dict, init=False)
    _pending_closed_day: date | None = field(default=None, init=False, repr=False)
    on_previous_day_closed: Callable[[date], None] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._period_start = self._utc_today()

    def _utc_today(self) -> date:
        return self._clock().astimezone(UTC).date()

    def _roll_period_locked(self, today: date) -> None:
        """Drain the previous UTC day's spend before a read or write."""
        if today > self._period_start:
            self._pending_closed_day = self._period_start
            self._global_spend = 0
            self._mode_spend.clear()
            self._mode_usage.clear()
            self._period_start = today
            self._period_generation += 1

    def _notify_pending_day_closed(self) -> None:
        """Invoke the previous-day callback outside the budget lock (best-effort)."""
        closed_day = self._pending_closed_day
        if closed_day is None:
            return
        self._pending_closed_day = None
        callback = self.on_previous_day_closed
        if callback is None:
            return
        try:
            callback(closed_day)
        except Exception:
            _LOGGER.exception(
                "LLM budget previous-day summary failed for %s", closed_day.isoformat()
            )

    def _check_caps_locked(self, mode: str, projected_cost_micro_usd: int) -> None:
        """Raise :class:`BudgetExceeded` if the projected cost breaches a cap.

        Caller MUST hold ``_lock``. Uses current spend (which already includes
        any in-flight reservations) so concurrent reservations stack correctly.
        """
        projected_global = self._global_spend + projected_cost_micro_usd
        if projected_global > self.global_cap_micro_usd:
            raise BudgetExceeded(
                f"global daily cap {self.global_cap_micro_usd} micro-USD "
                f"would be exceeded by {projected_cost_micro_usd} micro-USD "
                f"call (already spent {self._global_spend}); "
                f"resets {(self._period_start + timedelta(days=1)).isoformat()} UTC"
            )

        mode_cap = self.mode_caps_micro_usd.get(mode)
        if mode_cap is None:
            return
        projected_mode = self._mode_spend.get(mode, 0) + projected_cost_micro_usd
        if projected_mode > mode_cap:
            raise BudgetExceeded(
                f"mode '{mode}' daily cap {mode_cap} micro-USD would be "
                f"exceeded by {projected_cost_micro_usd} micro-USD call "
                f"(already spent {self._mode_spend.get(mode, 0)}); "
                f"resets {(self._period_start + timedelta(days=1)).isoformat()} UTC"
            )

    def _add_spend_locked(self, mode: str, delta_micro_usd: int) -> None:
        """Apply a (possibly negative) spend delta. Caller MUST hold ``_lock``."""
        self._global_spend += delta_micro_usd
        self._mode_spend[mode] = self._mode_spend.get(mode, 0) + delta_micro_usd

    def reserve(self, mode: str, projected_cost_micro_usd: int) -> BudgetReservation:
        """Atomically preflight and reserve projected spend before a call.

        The cap check and the optimistic debit happen in a single locked
        critical section, so two concurrent reservations cannot both pass
        against a stale spend. Raises :class:`BudgetExceeded` (reserving
        nothing) when the cap would be breached. Reconcile the reservation with
        :meth:`commit` on success or :meth:`release` on failure.
        """
        if projected_cost_micro_usd < 0:
            raise ValueError("projected_cost_micro_usd must be non-negative")
        with self._lock:
            self._roll_period_locked(self._utc_today())
            self._check_caps_locked(mode, projected_cost_micro_usd)
            self._add_spend_locked(mode, projected_cost_micro_usd)
            reservation = BudgetReservation(
                mode=mode,
                projected_cost_micro_usd=projected_cost_micro_usd,
                period_generation=self._period_generation,
            )
        self._notify_pending_day_closed()
        return reservation

    def commit(
        self,
        reservation: BudgetReservation,
        actual_cost_micro_usd: int,
        *,
        provider_called: bool = False,
    ) -> datetime:
        """Reconcile spend and return the UTC timestamp used for daily accounting."""
        if actual_cost_micro_usd < 0:
            raise ValueError("actual_cost_micro_usd must be non-negative")
        with self._lock:
            settled_at = self._clock().astimezone(UTC)
            self._roll_period_locked(settled_at.date())
            if reservation.settled:
                result = settled_at
            else:
                if reservation.period_generation == self._period_generation:
                    delta = actual_cost_micro_usd - reservation.projected_cost_micro_usd
                    self._add_spend_locked(reservation.mode, delta)
                if provider_called:
                    usage = self._mode_usage.get(reservation.mode, ModeUsage())
                    self._mode_usage[reservation.mode] = ModeUsage(
                        provider_calls=usage.provider_calls + 1,
                        cost_micro_usd=usage.cost_micro_usd + actual_cost_micro_usd,
                    )
                reservation.settled = True
                result = settled_at
        self._notify_pending_day_closed()
        return result

    def release(self, reservation: BudgetReservation, *, provider_called: bool = False) -> datetime:
        """Refund a reservation in full when no cost was reported."""
        return self.commit(reservation, 0, provider_called=provider_called)

    def preflight(self, mode: str, projected_cost_micro_usd: int) -> None:
        """Raise :class:`BudgetExceeded` if a call would breach a cap.

        Read-only check retained for callers that account spend out-of-band via
        :meth:`record`. Concurrent callers should prefer :meth:`reserve` /
        :meth:`commit`, which make the check-and-debit atomic.
        """
        if projected_cost_micro_usd < 0:
            raise ValueError("projected_cost_micro_usd must be non-negative")
        with self._lock:
            self._roll_period_locked(self._utc_today())
            self._check_caps_locked(mode, projected_cost_micro_usd)
        self._notify_pending_day_closed()

    def record(self, mode: str, cost_micro_usd: int) -> None:
        """Record actual cost after a successful call."""
        if cost_micro_usd < 0:
            raise ValueError("cost_micro_usd must be non-negative")
        with self._lock:
            self._roll_period_locked(self._utc_today())
            self._add_spend_locked(mode, cost_micro_usd)
        self._notify_pending_day_closed()

    def spent_micro_usd(self, mode: str | None = None) -> int:
        with self._lock:
            self._roll_period_locked(self._utc_today())
            amount = self._global_spend if mode is None else self._mode_spend.get(mode, 0)
        self._notify_pending_day_closed()
        return amount

    def daily_usage(self) -> DailyUsage:
        """Return settled adapter calls and reported costs for today's UTC completion day.

        This process-local snapshot excludes in-flight reservations. A failed
        adapter call counts as a call with zero reported cost.
        """
        with self._lock:
            self._roll_period_locked(self._utc_today())
            usage = DailyUsage(day=self._period_start, by_mode=self._mode_usage.copy())
        self._notify_pending_day_closed()
        return usage

    def remaining_micro_usd(self, mode: str | None = None) -> int:
        """Return current UTC day's global or tighter per-mode headroom."""
        with self._lock:
            self._roll_period_locked(self._utc_today())
            remaining = self.global_cap_micro_usd - self._global_spend
            if mode is not None and mode in self.mode_caps_micro_usd:
                remaining = min(
                    remaining,
                    self.mode_caps_micro_usd[mode] - self._mode_spend.get(mode, 0),
                )
            headroom = max(0, remaining)
        self._notify_pending_day_closed()
        return headroom
