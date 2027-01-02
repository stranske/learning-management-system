"""Tests for the LLM client wrapper's budget preflight kill-switch."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from lms.llm.budgets import DailyBudgetTracker, DailyUsage, ModeUsage
from lms.llm.client import LLMClient
from lms.llm.config import LLMConfig, load_llm_config_from_env
from lms.llm.exceptions import BudgetExceeded, ProviderCallError
from lms.llm.models import LLM_MODES, LLMFeedbackEvent, LLMSession
from lms.llm.providers import AnthropicProvider, FakeProvider, ProviderResponse


def _client(*, global_cap_micro_usd: int, mode_caps: dict[str, int] | None = None) -> LLMClient:
    provider = FakeProvider()
    config = LLMConfig(
        mode_models={
            "study-coach": "fake-haiku",
            "practice": "fake-haiku",
            "transfer": "fake-sonnet",
            "authoring-assist": "fake-sonnet",
        },
        global_daily_cap_micro_usd=global_cap_micro_usd,
        per_mode_daily_cap_micro_usd=mode_caps or {},
        default_provider="fake",
    )
    budget = DailyBudgetTracker(
        mode_caps_micro_usd=mode_caps or {},
        global_cap_micro_usd=global_cap_micro_usd,
    )
    return LLMClient(config=config, providers={"fake": provider}, budget=budget)


def test_budget_preflight_blocks_over_cap_call() -> None:
    """A call whose projected cost exceeds the daily cap is hard-killed."""
    client = _client(global_cap_micro_usd=10)

    with pytest.raises(BudgetExceeded):
        client.complete(
            mode="study-coach",
            prompt="explain compound interest with a worked example",
            trace_class="formative",
        )

    assert client.budget.spent_micro_usd() == 0


def test_budget_preflight_allows_under_cap_call_and_records_actual_spend() -> None:
    """Calls under the cap go through and accumulate per-mode and global spend."""
    client = _client(global_cap_micro_usd=10_000)

    response = client.complete(
        mode="practice",
        prompt="three quick recall items on cell respiration",
        trace_class="formative",
    )

    assert response.session.cost_micro_usd > 0
    assert client.budget.spent_micro_usd() == response.session.cost_micro_usd
    assert client.budget.spent_micro_usd("practice") == response.session.cost_micro_usd


def test_daily_usage_reconciles_citation_fallback(
    api_client: tuple[TestClient, sessionmaker[Session]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from lms.llm import api

    http, factory = api_client
    client = _client(global_cap_micro_usd=30_000, mode_caps={"study-coach": 10_000})
    now = [datetime.now(UTC)]
    monkeypatch.setattr(client.budget, "_clock", lambda: now[0])
    monkeypatch.setattr(api, "_default_client", lambda: client)
    calls: list[ProviderResponse] = []
    cited_text = "Consider source:algebra before explaining the step."

    def complete(
        *, model: str, prompt: str, max_tokens: int | None, timeout_seconds: float | None
    ) -> ProviderResponse:
        text = cited_text if prompt.startswith("Mode: practice\n") else "An uncited claim."
        response = ProviderResponse(
            text=text,
            provider="fake",
            model=model,
            input_tokens=15,
            output_tokens=8,
            cost_micro_usd=47,
        )
        calls.append(response)
        return response

    monkeypatch.setattr(client.providers["fake"], "complete", complete)
    fallback_text = (
        "I couldn't verify a response against the required sources. "
        "Review the source material and try again."
    )
    for mode, expected_text in [("study-coach", fallback_text), ("practice", cited_text)]:
        calls_before = len(calls)
        response = http.post(
            "/llm/sessions",
            json={
                "learner_id": "learner-1",
                "mode": mode,
                "user_message": "Explain the algebra step.",
                "source_constraints": ["source:algebra"],
            },
        )
        assert response.status_code == 200
        body = response.json()
        with factory() as db:
            stored = db.get(LLMSession, body["session_id"])
            event = db.get(LLMFeedbackEvent, body["feedback_event_id"])
        assert stored is not None and event is not None
        attempts = calls[calls_before:]
        actual_calls = len(attempts)
        actual_cost = sum(call.cost_micro_usd for call in attempts)
        observed = (actual_calls, client.budget.spent_micro_usd(mode), stored.cost_micro_usd)
        assert observed == (1, 47, 47)
        rejected = mode == "study-coach"
        assert body["flags"] == (["unverified"] if rejected else [])
        assert body["response_text"] == stored.response_summary == expected_text
        assert (stored.provider, stored.model) == (attempts[0].provider, attempts[0].model)
        assert (stored.input_tokens, stored.output_tokens) == (15, 8)
        assert event.unverified is rejected
        assert event.source_reference_ids == ["source:algebra"]
        receipt = {
            "input_tokens": 15,
            "output_tokens": 8,
            "provider_calls": actual_calls,
            "cost_micro_usd": actual_cost,
        }
        assert body["cost_summary"] == receipt
        assert event.cost_metadata == {**receipt, "mode": mode}
        usage = client.budget.daily_usage()
        assert usage.day == stored.created_at.date() == now[0].date()
        assert usage.by_mode[mode].provider_calls == actual_calls
        assert usage.by_mode[mode].cost_micro_usd == actual_cost == body["cost_micro_usd"]

    assert set(usage.by_mode) == {"study-coach", "practice"}
    assert sum(item.provider_calls for item in usage.by_mode.values()) == len(calls) == 2
    assert sum(item.cost_micro_usd for item in usage.by_mode.values()) == 94
    assert client.budget.spent_micro_usd() == 94
    now[0] += timedelta(days=1)
    assert client.budget.daily_usage().day == now[0].date()
    assert client.budget.daily_usage().by_mode == {}


def test_citation_fallback_receipt_uses_provider_completion_day(
    api_client: tuple[TestClient, sessionmaker[Session]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from lms.llm import api

    http, factory = api_client
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    provider_completed_at = midnight - timedelta(seconds=1)
    now = provider_completed_at
    client = _client(global_cap_micro_usd=30_000)
    client.budget = DailyBudgetTracker({}, 30_000, _clock=lambda: now)
    client.providers["fake"] = FakeProvider(responder=lambda _model, _prompt: "An uncited claim.")
    monkeypatch.setattr(api, "_default_client", lambda: client)

    snapshots: list[DailyUsage] = []

    def cross_midnight(_session: LLMSession, _text: str) -> None:
        nonlocal now
        snapshots.append(client.budget.daily_usage())
        now = midnight

    # Trace export runs after provider settlement and before the route persists the receipt.
    client.trace_exporter = cross_midnight
    response = http.post(
        "/llm/sessions",
        json={
            "learner_id": "learner-1",
            "mode": "study-coach",
            "user_message": "Explain the algebra step.",
            "source_constraints": ["source:algebra"],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["flags"] == ["unverified"]
    with factory() as db:
        stored = db.get(LLMSession, body["session_id"])
    assert stored is not None
    assert stored.created_at.date() == provider_completed_at.date()
    assert snapshots == [
        DailyUsage(
            day=stored.created_at.date(),
            by_mode={
                "study-coach": ModeUsage(provider_calls=1, cost_micro_usd=stored.cost_micro_usd)
            },
        )
    ]
    assert client.budget.daily_usage() == DailyUsage(day=midnight.date(), by_mode={})


def test_per_mode_cap_blocks_even_when_global_cap_has_room() -> None:
    """The tighter of global and per-mode caps wins."""
    client = _client(
        global_cap_micro_usd=10_000,
        mode_caps={"study-coach": 5},
    )

    with pytest.raises(BudgetExceeded):
        client.complete(
            mode="study-coach",
            prompt="walk me through the proof",
            trace_class="formative",
        )

    assert client.budget.spent_micro_usd() == 0


def test_per_mode_cap_loaded_from_env_blocks_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise environment loading through the runtime client's real tracker."""
    from lms.llm import api

    monkeypatch.setenv("LLM_MODE_DAILY_CAPS_MICRO_USD", '{"study-coach": 5, "transfer": 0}')
    monkeypatch.setenv("LLM_DAILY_CAP_MICRO_USD", "100")
    monkeypatch.setenv("LLM_DEFAULT_PROVIDER", "fake")
    monkeypatch.setattr(api, "get_settings", lambda: SimpleNamespace(anthropic_api_key=None))
    api._default_client.cache_clear()
    try:
        client = api._default_client()
        client.budget.reserve("study-coach", 3)
        with pytest.raises(BudgetExceeded, match="mode 'study-coach' daily cap 5"):
            client.budget.reserve("study-coach", 3)
        assert client.budget.spent_micro_usd("study-coach") == 3
        assert client.budget.spent_micro_usd() == 3
        assert client.budget.remaining_micro_usd("study-coach") == 2
        with pytest.raises(BudgetExceeded, match="mode 'transfer' daily cap 0"):
            client.budget.reserve("transfer", 1)
        assert client.budget.spent_micro_usd("transfer") == 0
        client.budget.reserve("practice", 3)
        assert client.budget.spent_micro_usd() == 6
        assert client.budget.remaining_micro_usd() == 94
        client.budget.reserve("study-coach", 2)
        assert client.budget.remaining_micro_usd("study-coach") == 0
        with pytest.raises(BudgetExceeded, match="mode 'study-coach' daily cap 5"):
            client.budget.reserve("study-coach", 1)
        assert client.budget.spent_micro_usd("study-coach") == 5
        assert client.budget.spent_micro_usd() == 8
    finally:
        api._default_client.cache_clear()


@pytest.mark.parametrize("mode", LLM_MODES)
def test_environment_mode_cap_stops_completion_before_provider(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runtime caps block provider calls without preventing other modes' work."""
    from lms.llm import api

    calls: list[str] = []

    def respond(_model: str, prompt: str) -> str:
        calls.append(prompt)
        return "ok"

    monkeypatch.setenv("LLM_MODE_DAILY_CAPS_MICRO_USD", json.dumps({mode: 5}))
    monkeypatch.setenv("LLM_DAILY_CAP_MICRO_USD", "100")
    monkeypatch.setenv("LLM_DEFAULT_PROVIDER", "fake")
    monkeypatch.setattr(api, "get_settings", lambda: SimpleNamespace(anthropic_api_key=None))
    monkeypatch.setattr(api, "_fake_learning_policy_responder", respond)
    api._default_client.cache_clear()
    try:
        client = api._default_client()
        response = client.complete(mode=mode, prompt="first", trace_class="formative", max_tokens=1)
        assert response.session.cost_micro_usd == 5
        assert client.budget.spent_micro_usd(mode) == 5
        with pytest.raises(BudgetExceeded, match=f"mode '{mode}' daily cap 5"):
            client.complete(mode=mode, prompt="blocked", trace_class="formative", max_tokens=1)
        assert calls == ["first"]
        assert client.budget.spent_micro_usd() == 5
        assert client.budget.remaining_micro_usd() == 95

        uncapped_mode = next(other for other in LLM_MODES if other != mode)
        client.complete(
            mode=uncapped_mode, prompt="uncapped", trace_class="formative", max_tokens=1
        )
        assert calls == ["first", "uncapped"]
        assert client.budget.spent_micro_usd(uncapped_mode) == 5
        assert client.budget.spent_micro_usd() == 10
    finally:
        api._default_client.cache_clear()


@pytest.mark.parametrize("raw", [None, "{}"])
def test_unconfigured_mode_caps_preserve_global_budget(raw: str | None) -> None:
    env = {"LLM_DAILY_CAP_MICRO_USD": "100"}
    if raw is not None:
        env["LLM_MODE_DAILY_CAPS_MICRO_USD"] = raw
    config = load_llm_config_from_env(env)
    assert config.per_mode_daily_cap_micro_usd == {}
    assert config.global_daily_cap_micro_usd == 100


@pytest.mark.parametrize("mode", LLM_MODES)
@pytest.mark.parametrize("cap", [0, 1, 2**63])
def test_environment_mode_caps_preserve_integer_values(mode: str, cap: int) -> None:
    """Every supported mode accepts zero and positive caps without coercion."""
    config = load_llm_config_from_env(
        {
            "LLM_MODE_DAILY_CAPS_MICRO_USD": json.dumps({mode: cap}),
            "LLM_DAILY_CAP_MICRO_USD": "100",
        }
    )

    assert config.per_mode_daily_cap_micro_usd == {mode: cap}
    assert type(config.per_mode_daily_cap_micro_usd[mode]) is int
    assert config.global_daily_cap_micro_usd == 100


def test_environment_mode_caps_keep_distinct_limits_for_all_modes() -> None:
    """Loading all caps preserves each limit and does not change model routing."""
    caps = {mode: cap for cap, mode in enumerate(LLM_MODES)}
    config = load_llm_config_from_env({"LLM_MODE_DAILY_CAPS_MICRO_USD": json.dumps(caps)})
    defaults = load_llm_config_from_env({})

    assert config.per_mode_daily_cap_micro_usd == caps
    assert config.mode_models == defaults.mode_models
    assert config.global_daily_cap_micro_usd == defaults.global_daily_cap_micro_usd


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not-json",
        "null",
        "[]",
        "5",
        '{"unknown-mode": 5}',
        '{"study-coach": -1}',
        '{"study-coach": true}',
        '{"study-coach": false}',
        '{"study-coach": null}',
        '{"study-coach": "5"}',
        '{"study-coach": 0.5}',
        '{"study-coach": 1.0}',
        '{"study-coach": 1e3}',
        '{"study-coach": NaN}',
        '{"study-coach": Infinity}',
        '{"study-coach": -Infinity}',
        '{"study-coach": 1e309}',
        '{"study-coach": []}',
        '{"study-coach": {}}',
        '{"practice": 5, "study-coach": -1}',
    ],
)
def test_invalid_environment_mode_caps_fail_closed(raw: str) -> None:
    with pytest.raises(ValueError, match="LLM_MODE_DAILY_CAPS_MICRO_USD"):
        load_llm_config_from_env({"LLM_MODE_DAILY_CAPS_MICRO_USD": raw})


class _UnpricedProvider:
    name = "unpriced"

    def complete(
        self,
        *,
        model: str,
        prompt: str,
        max_tokens: int | None,
        timeout_seconds: float | None,
    ) -> ProviderResponse:
        return ProviderResponse(
            text="ok",
            model=model,
            provider=self.name,
            input_tokens=max(1, len(prompt.split())),
            output_tokens=1,
            cost_micro_usd=1,
            raw_metadata={"timeout_seconds": timeout_seconds},
        )


def test_unpriced_provider_uses_fail_closed_preflight_estimate() -> None:
    provider = _UnpricedProvider()
    config = LLMConfig(
        mode_models={
            "study-coach": "unpriced-model",
            "practice": "unpriced-model",
            "transfer": "unpriced-model",
            "authoring-assist": "unpriced-model",
        },
        global_daily_cap_micro_usd=10_000,
        default_provider="unpriced",
    )
    budget = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=10_000)
    client = LLMClient(config=config, providers={"unpriced": provider}, budget=budget)

    with pytest.raises(BudgetExceeded):
        client.complete(
            mode="study-coach",
            prompt="short prompt",
            trace_class="formative",
        )

    assert client.budget.spent_micro_usd() == 0


# --- preflight output-cost projection (issue #196) --------------------------


def test_estimate_cost_projects_output_from_default_max_tokens_when_none() -> None:
    """With ``max_tokens=None`` the preflight projects the provider's
    ``default_max_tokens`` worth of output, not a 64-token floor."""
    provider = AnthropicProvider(api_key="k", client_factory=lambda _k: object())
    # AnthropicProvider: input rate 3, output rate 15, default_max_tokens 1024.
    cost = LLMClient._estimate_cost(provider, prompt="one two three", max_tokens=None)

    assert cost == 3 * 3 + 1024 * 15
    # Strictly larger than the prior max(64, input) floor would have produced.
    assert cost > 3 * 3 + 64 * 15


def test_estimate_cost_fallback_rates_on_micro_usd_scale() -> None:
    """An adapter lacking explicit cost attrs estimates on the 3/15 scale,
    not the old ~300x-inflated (1_000, 4_000)."""

    class _Bare:
        name = "bare"

    cost = LLMClient._estimate_cost(_Bare(), prompt="a b", max_tokens=10)
    # input_tokens=2 * 3 + output 10 * 15 = 6 + 150 = 156
    assert cost == 2 * 3 + 10 * 15


# --- atomic budget reservation (issue #196) ---------------------------------


def test_commit_reconciles_reservation_to_actual_cost() -> None:
    tracker = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=1_000)
    reservation = tracker.reserve("practice", 500)
    # Optimistic debit is visible while the call is in flight.
    assert tracker.spent_micro_usd() == 500
    tracker.commit(reservation, 120)
    assert tracker.spent_micro_usd() == 120
    assert tracker.spent_micro_usd("practice") == 120


def test_release_refunds_reservation_and_is_idempotent() -> None:
    tracker = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=1_000)
    reservation = tracker.reserve("practice", 500)
    tracker.release(reservation)
    assert tracker.spent_micro_usd() == 0
    # A second settle (release or commit) on the same reservation is a no-op.
    tracker.release(reservation)
    tracker.commit(reservation, 999)
    assert tracker.spent_micro_usd() == 0


def test_daily_cap_resets_on_utc_day_boundary() -> None:
    now = [datetime(2026, 9, 20, 23, 59, tzinfo=UTC)]
    tracker = DailyBudgetTracker(
        mode_caps_micro_usd={},
        global_cap_micro_usd=100,
        _clock=lambda: now[0],
    )
    tracker.reserve("practice", 100)
    with pytest.raises(BudgetExceeded, match="2026-09-21 UTC"):
        tracker.reserve("practice", 1)

    now[0] += timedelta(days=1)
    tracker.reserve("practice", 1)
    assert tracker.spent_micro_usd() == 1
    assert tracker.spent_micro_usd("practice") == 1


def test_remaining_micro_usd_reports_drainable_headroom() -> None:
    now = [datetime(2026, 9, 20, 12, tzinfo=UTC)]
    tracker = DailyBudgetTracker(
        mode_caps_micro_usd={"practice": 70},
        global_cap_micro_usd=100,
        _clock=lambda: now[0],
    )
    tracker.reserve("practice", 70)
    assert tracker.remaining_micro_usd("practice") == 0
    assert tracker.remaining_micro_usd() == 30
    tracker.reserve("study-coach", 30)
    assert tracker.remaining_micro_usd() == 0
    assert tracker.remaining_micro_usd("practice") == 0

    now[0] += timedelta(days=1)
    assert tracker.remaining_micro_usd() == 100
    assert tracker.remaining_micro_usd("practice") == 70
    assert tracker.spent_micro_usd() == 0


def test_preflight_record_and_spend_reads_each_roll_daily_spend() -> None:
    now = [datetime(2026, 9, 20, tzinfo=UTC)]
    tracker = DailyBudgetTracker({}, 100, _clock=lambda: now[0])
    tracker.record("practice", 100)
    with pytest.raises(BudgetExceeded):
        tracker.preflight("practice", 1)

    # Each operation is the first one to observe a new day. This prevents one
    # rollover-capable method from masking a missing rollover in another.
    now[0] += timedelta(days=1)
    tracker.record("practice", 20)
    assert tracker.spent_micro_usd("practice") == 20

    now[0] += timedelta(days=1)
    tracker.preflight("practice", 100)
    tracker.record("practice", 100)

    now[0] += timedelta(days=1)
    assert tracker.spent_micro_usd("practice") == 0


@pytest.mark.parametrize("actual_cost", [120, 500, 700])
def test_stale_reservation_commit_does_not_change_new_day_spend(actual_cost: int) -> None:
    now = [datetime(2026, 9, 20, tzinfo=UTC)]
    tracker = DailyBudgetTracker({}, 1_000, _clock=lambda: now[0])
    stale = tracker.reserve("practice", 500)
    now[0] += timedelta(days=1)
    tracker.reserve("practice", 200)

    tracker.commit(stale, actual_cost)
    assert stale.settled
    assert tracker.spent_micro_usd("practice") == 200
    assert tracker.remaining_micro_usd() == 800
    tracker.release(stale)
    assert tracker.spent_micro_usd() == 200


def test_stale_reservation_release_rolls_period_without_negative_spend() -> None:
    now = [datetime(2026, 9, 20, tzinfo=UTC)]
    tracker = DailyBudgetTracker({}, 1_000, _clock=lambda: now[0])
    stale = tracker.reserve("practice", 500)
    now[0] += timedelta(days=1)

    tracker.release(stale)
    assert stale.settled
    assert tracker.spent_micro_usd() == 0
    tracker.reserve("practice", 200)
    assert tracker.spent_micro_usd() == 200


def test_stale_reservation_commit_rolls_period_before_reconciliation() -> None:
    now = [datetime(2026, 9, 20, tzinfo=UTC)]
    tracker = DailyBudgetTracker({}, 1_000, _clock=lambda: now[0])
    stale = tracker.reserve("practice", 500)
    now[0] += timedelta(days=1)

    tracker.commit(stale, 120)
    assert stale.settled
    assert tracker.spent_micro_usd() == 0


def test_concurrent_reservations_cannot_both_pass_against_stale_spend() -> None:
    """Two threads racing to reserve cannot both pass preflight and overspend.

    With a 100 cap and two 60 reservations, 60+60=120 would breach the cap;
    the lock must let exactly one succeed. Without holding the lock across the
    check-and-debit, both could read 0 and both reserve.
    """
    tracker = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=100)
    barrier = threading.Barrier(2)
    results: list[str] = []
    results_lock = threading.Lock()

    def worker() -> None:
        barrier.wait()  # release both threads simultaneously to maximize contention
        try:
            tracker.reserve("study-coach", 60)
            outcome = "ok"
        except BudgetExceeded:
            outcome = "blocked"
        with results_lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == ["blocked", "ok"]
    assert tracker.spent_micro_usd() == 60


def test_failed_provider_call_refunds_budget_reservation() -> None:
    """If the provider call raises, the reservation is released, not retained."""

    class _FailingProvider:
        name = "failing"
        input_token_cost_micro_usd = 3
        output_token_cost_micro_usd = 15
        default_max_tokens = 1024

        def complete(
            self,
            *,
            model: str,
            prompt: str,
            max_tokens: int | None,
            timeout_seconds: float | None,
        ) -> ProviderResponse:
            raise ProviderCallError("boom")

    config = LLMConfig(
        mode_models={
            "study-coach": "failing-model",
            "practice": "failing-model",
            "transfer": "failing-model",
            "authoring-assist": "failing-model",
        },
        global_daily_cap_micro_usd=10_000_000,
        default_provider="failing",
    )
    budget = DailyBudgetTracker(mode_caps_micro_usd={}, global_cap_micro_usd=10_000_000)
    client = LLMClient(config=config, providers={"failing": _FailingProvider()}, budget=budget)

    with pytest.raises(ProviderCallError):
        client.complete(mode="practice", prompt="hello", trace_class="formative")

    assert client.budget.spent_micro_usd() == 0


def test_estimate_cost_does_not_underprice_whitespace_free_or_multibyte_prompts() -> None:
    """Preflight token estimates must account for character/byte length, not only spaces."""
    provider = AnthropicProvider(api_key="k", client_factory=lambda _k: object())

    long_no_space = "x" * 40_000
    no_space_cost = LLMClient._estimate_cost(provider, prompt=long_no_space, max_tokens=1)
    assert no_space_cost >= (len(long_no_space) // 4) * 3 + 15

    # Each '{"k":1},' repetition produces 8 regex chunks ({, ", k, ", :, 1, }, ,)
    # across 500 repetitions = 4,000 chunks, exceeding the 1,000-token byte floor.
    dense_json = '{"k":1},' * 500
    json_cost = LLMClient._estimate_cost(provider, prompt=dense_json, max_tokens=1)
    assert json_cost >= 4_000 * 3 + 15

    cjk_prompt = "学習" * 4_000
    cjk_cost = LLMClient._estimate_cost(provider, prompt=cjk_prompt, max_tokens=1)
    assert cjk_cost >= (len(cjk_prompt.encode("utf-8")) // 4) * 3 + 15


def test_budget_preflight_blocks_long_whitespace_free_prompt() -> None:
    """A huge single-token prompt must trip budget preflight instead of pricing as 1 word."""
    client = _client(global_cap_micro_usd=5_000)

    with pytest.raises(BudgetExceeded):
        client.complete(
            mode="study-coach",
            prompt="a" * 40_000,
            trace_class="formative",
            max_tokens=1,
        )

    assert client.budget.spent_micro_usd() == 0
