"""Per-mode model routing and budget configuration for the LLM client wrapper.

Per project-plan ``LLM client wrapper interface (v1)`` and Segment 10, mode
routing is config-driven (env vars) so a model decision is a one-line change.
The JSON files in ``config/`` are agent-fleet/CI metadata, not application
runtime policy; the running client reads environment variables here.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation

from lms.llm.models import LLM_MODES

DEFAULT_MODE_MODELS: Mapping[str, str] = {
    "study-coach": "claude-haiku-4-5",
    "practice": "claude-haiku-4-5",
    "transfer": "claude-sonnet-5-5",
    "authoring-assist": "claude-sonnet-5-5",
}


@dataclass
class LLMConfig:
    """Resolved per-mode routing and budget settings for the wrapper."""

    mode_models: Mapping[str, str]
    global_daily_cap_micro_usd: int = 200_000  # 0.20 USD/day default kill-switch
    per_mode_daily_cap_micro_usd: Mapping[str, int] = field(default_factory=dict)
    ephemeral_retention_days: int = 7
    formative_retention_days: int = 90
    default_provider: str = "fake"
    default_timeout_seconds: float = 30.0
    force_fake_provider: bool = False

    def model_for(self, mode: str) -> str:
        if mode not in LLM_MODES:
            raise ValueError(f"unknown mode '{mode}'; valid modes: {LLM_MODES}")
        if mode in self.mode_models:
            return self.mode_models[mode]
        raise KeyError(f"no model configured for mode '{mode}'")

    def provider_and_model_for(self, mode: str) -> tuple[str | None, str]:
        """Return ``(provider_name_or_None, model_name)`` for the given mode.

        When the model string uses ``provider:model`` notation (e.g.
        ``anthropic:claude-sonnet-4-5``), the provider prefix is split out and
        returned as the first element. A bare model string (e.g.
        ``claude-haiku-4-5``) returns ``None`` as the provider so the caller
        falls back to ``config.default_provider``.
        """
        raw = self.model_for(mode)
        if ":" in raw:
            provider, _, model = raw.partition(":")
            return provider, model
        return None, raw


def _env_var_for(mode: str) -> str:
    return f"LLM_MODEL_{mode.upper().replace('-', '_')}"


def _positive_int_from_env(
    env: Mapping[str, str],
    key: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if key not in env:
        return default
    raw = env[key]
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be a positive integer number of days") from exc
    if type(value) is not int or value <= 0:
        raise ValueError(f"{key} must be a positive integer number of days")
    if minimum is not None and value < minimum:
        raise ValueError(f"{key} must be between {minimum} and {maximum} days inclusive")
    if maximum is not None and value > maximum:
        raise ValueError(f"{key} must be between {minimum} and {maximum} days inclusive")
    return value


def _mode_caps_from_env(env: Mapping[str, str]) -> dict[str, int]:
    key = "LLM_MODE_DAILY_CAPS_MICRO_USD"
    if key not in env:
        return {}
    try:
        caps = json.loads(env[key])
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{key} must be a JSON object of non-negative integer caps") from exc
    if not isinstance(caps, dict):
        raise ValueError(f"{key} must be a JSON object of non-negative integer caps")
    for mode, cap in caps.items():
        if mode not in LLM_MODES:
            raise ValueError(f"{key} contains unknown mode {mode!r}; valid modes: {LLM_MODES}")
        # Reject bools, fractions and non-finite JSON numbers rather than
        # silently disabling or truncating the configured kill switch.
        if type(cap) is not int or cap < 0:
            raise ValueError(f"{key}[{mode!r}] must be a non-negative integer in micro-USD")
    return caps


def load_llm_config_from_env(
    environ: Mapping[str, str] | None = None,
    *,
    defaults: Mapping[str, str] = DEFAULT_MODE_MODELS,
) -> LLMConfig:
    """Build an :class:`LLMConfig` from environment variables.

    Resolves per-mode model overrides via ``LLM_MODEL_STUDY_COACH`` and friends,
    falling back to ``defaults`` per Segment 10. Substantive per-mode model
    choices are deferred until empirical evaluation data exists; the defaults
    are intentionally sensible-but-revisable.
    """
    # The legacy micro-USD override takes precedence over Render's USD secret.
    env = dict(environ) if environ is not None else dict(os.environ)
    mode_models = {mode: env.get(_env_var_for(mode), defaults[mode]) for mode in LLM_MODES}
    cap_str = env.get("LLM_DAILY_CAP_MICRO_USD")
    if cap_str:
        cap = int(cap_str)
    elif "LLM_DAILY_BUDGET_USD" in env:
        try:
            budget_usd = Decimal(env["LLM_DAILY_BUDGET_USD"])
        except InvalidOperation as exc:
            raise ValueError("LLM_DAILY_BUDGET_USD must be a finite non-negative decimal") from exc
        if not budget_usd.is_finite() or budget_usd < 0:
            raise ValueError("LLM_DAILY_BUDGET_USD must be a finite non-negative decimal")
        cap = int(budget_usd * 1_000_000)
    else:
        cap = 200_000
    provider = env.get("LLM_DEFAULT_PROVIDER", "fake")
    ephemeral_days = _positive_int_from_env(env, "LLM_EPHEMERAL_RETENTION_DAYS", 7)
    formative_days = _positive_int_from_env(
        env,
        "LLM_FORMATIVE_RETENTION_DAYS",
        90,
        minimum=60,
        maximum=90,
    )
    return LLMConfig(
        mode_models=mode_models,
        global_daily_cap_micro_usd=cap,
        per_mode_daily_cap_micro_usd=_mode_caps_from_env(env),
        ephemeral_retention_days=ephemeral_days,
        formative_retention_days=formative_days,
        default_provider=provider,
    )


def load_runtime_llm_config(
    *,
    default_provider: str,
    providers: Mapping[str, object],
    defaults: Mapping[str, str] = DEFAULT_MODE_MODELS,
) -> LLMConfig:
    """Resolve environment policy against the initialized provider registry.

    Web and CLI callers select a real or fake provider from available credentials
    before resolving model and budget overrides. An explicit override may select
    any registered provider, including ``fake`` when a real key is configured.
    Without an override, retain the credential-derived choice for offline use.
    """
    override = os.environ.get("LLM_DEFAULT_PROVIDER")
    if override is not None and override not in providers:
        available = ", ".join(sorted(providers))
        raise ValueError(
            f"LLM_DEFAULT_PROVIDER={override!r} is not registered; "
            f"available providers: {available}"
        )
    return replace(
        load_llm_config_from_env(defaults=defaults),
        default_provider=override if override is not None else default_provider,
        force_fake_provider=override == "fake",
    )
