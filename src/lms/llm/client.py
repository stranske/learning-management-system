"""Single client wrapper for every LLM call in the system.

The wrapper is the enforcement point for budgets, traces, redaction, source
constraints, and structured-output validation. Per the project plan, any LLM
call site MUST go through this client; provider routing, cost accounting, and
LangSmith export decisions are all centralized here so model decisions remain a
one-line change.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from lms.llm.budgets import DailyBudgetTracker
from lms.llm.config import LLMConfig
from lms.llm.exceptions import (
    BudgetExceeded,
    LLMError,
    ProviderCallError,
    SourceConstraintViolation,
    StructuredOutputValidationError,
)
from lms.llm.interaction_policy import CoachingIntensity, citation_present
from lms.llm.models import COACHING_INTENSITIES, LLM_MODES, TRACE_CLASSES, LLMSession
from lms.llm.providers import ProviderAdapter, ProviderResponse
from lms.llm.redaction import RedactionResult, redact_pii

_LOGGER = logging.getLogger(__name__)

_EPHEMERAL_DEMOTION_THRESHOLD = 0.5


@runtime_checkable
class StructuredOutputSchema(Protocol):
    """Pydantic-style schema with a ``model_validate_json`` classmethod."""

    @classmethod
    def model_validate_json(cls, payload: str) -> Any: ...


@dataclass
class GoldSetEntry:
    """A stored eval input/expected pair for :meth:`LLMClient.replay`."""

    entry_id: str
    mode: str
    prompt: str
    trace_class: str = "ephemeral"
    expected_text: str | None = None
    source_constraints: Sequence[str] = field(default_factory=tuple)


@dataclass
class LLMResponse:
    """Result returned to callers of :meth:`LLMClient.complete`."""

    text: str
    session: LLMSession
    provider_response: ProviderResponse
    structured_output: Any | None = None
    redaction: RedactionResult | None = None
    citation_fallback_used: bool = False


@dataclass
class LLMClient:
    """The single entry point for outbound LLM calls."""

    config: LLMConfig
    providers: dict[str, ProviderAdapter]
    budget: DailyBudgetTracker
    redactor: Callable[[str], RedactionResult] = redact_pii
    trace_exporter: Callable[[LLMSession, str], None] | None = None
    usage_recorder: Callable[[str, datetime, int, bool], None] | None = None

    def complete(
        self,
        *,
        mode: str,
        prompt: str,
        trace_class: str,
        structured_output_schema: type[StructuredOutputSchema] | None = None,
        source_constraints: Sequence[str] | None = None,
        max_tokens: int | None = None,
        learner_id: str | None = None,
        coaching_intensity: CoachingIntensity = "full",
        prompt_template_version: str | None = None,
        provider_name: str | None = None,
        citation_fallback: str | None = None,
    ) -> LLMResponse:
        """Issue a completion call with full enforcement pre/post.

        Order of operations:

        1. Validate ``mode`` and ``trace_class``.
        2. Resolve the provider/model via config.
        3. Budget preflight (per-mode + global). Raises :class:`BudgetExceeded`
           before issuing the provider request.
        4. Provider call.
        5. Token/cost normalization and accounting.
        6. Structured-output validation.
        7. Source-constraint enforcement, with an optional local plain-text
           fallback for callers that can respond without source claims.
        8. Local PII redaction on the trace payload.
        9. Trace-class demotion if redaction loses too much signal.
        10. Optional external trace export (skipped when the trace is held
            locally as ``ephemeral`` or when ``external_export_allowed`` is
            false).
        """
        self._validate_mode(mode)
        self._validate_trace_class(trace_class)
        self._validate_coaching_intensity(coaching_intensity)

        derived_provider, model = self.config.provider_and_model_for(mode)
        provider = self._resolve_provider(self._provider_name(provider_name, derived_provider))

        projected_cost = self._estimate_cost(provider, prompt=prompt, max_tokens=max_tokens)
        # Reserve atomically (check-and-debit in one critical section) so two
        # concurrent calls cannot both pass preflight against a stale spend.
        reservation = self.budget.reserve(mode, projected_cost)
        try:
            provider_response = provider.complete(
                model=model,
                prompt=prompt,
                max_tokens=max_tokens,
                timeout_seconds=self.config.default_timeout_seconds,
            )
        except BaseException:
            # The adapter reported no charge. Count the attempt and refund the
            # reservation so the failure does not consume the cap.
            settled_at = self.budget.release(reservation, provider_called=True)
            self._record_usage_settlement(
                mode=mode,
                settled_at=settled_at,
                cost_micro_usd=0,
                provider_name=provider.name,
            )
            raise
        # Reconcile the optimistic reservation down (or up) to actual cost.
        settled_at = self.budget.commit(
            reservation, provider_response.cost_micro_usd, provider_called=True
        )
        self._record_usage_settlement(
            mode=mode,
            settled_at=settled_at,
            cost_micro_usd=provider_response.cost_micro_usd,
            provider_name=provider_response.provider,
        )

        text = provider_response.text
        structured_output: Any | None = None
        if structured_output_schema is not None:
            try:
                structured_output = structured_output_schema.model_validate_json(text)
            except Exception as exc:  # noqa: BLE001 - re-raised as wrapper error
                raise StructuredOutputValidationError(
                    f"structured output for mode '{mode}' failed validation: {exc}"
                ) from exc

        missing = [
            citation
            for citation in source_constraints or ()
            if not citation_present(text, citation)
        ]
        if missing:
            if citation_fallback is None or structured_output_schema is not None:
                raise SourceConstraintViolation(
                    f"mode '{mode}' requires citations {list(source_constraints or ())}; "
                    f"missing: {missing}"
                )
            text = citation_fallback

        redaction = self.redactor(text)
        external_export_allowed = trace_class != "ephemeral"
        effective_trace_class = trace_class
        if redaction.applied and redaction.signal_loss_ratio >= _EPHEMERAL_DEMOTION_THRESHOLD:
            effective_trace_class = "ephemeral"
            external_export_allowed = False

        session = LLMSession(
            mode=mode,
            trace_class=effective_trace_class,
            provider=provider_response.provider,
            model=provider_response.model,
            prompt_template_version=prompt_template_version,
            learner_id=learner_id,
            coaching_intensity=coaching_intensity,
            input_tokens=provider_response.input_tokens,
            output_tokens=provider_response.output_tokens,
            cost_micro_usd=provider_response.cost_micro_usd,
            redaction_applied=redaction.applied,
            redacted_span_count=redaction.redacted_count,
            external_export_allowed=external_export_allowed,
            response_summary=_summarize(redaction.text),
            is_replay=False,
            # Keep the receipt on the usage day even if persistence crosses midnight.
            created_at=settled_at,
        )

        if external_export_allowed and self.trace_exporter is not None:
            self.trace_exporter(session, redaction.text)

        return LLMResponse(
            text=text,
            session=session,
            provider_response=provider_response,
            structured_output=structured_output,
            redaction=redaction,
            citation_fallback_used=bool(missing),
        )

    def replay(
        self,
        gold_set_entry: GoldSetEntry,
        *,
        mode_override: str | None = None,
        provider_name: str | None = None,
    ) -> LLMResponse:
        """Re-run a gold-set entry without writing to production accounting.

        Replay isolates eval traffic from the production budget tracker so a
        regression sweep does not exhaust the daily cap, and never writes
        traces to LangSmith. Provider/model routing follows completion: an
        explicit provider override wins over the configured model prefix.
        """
        mode = mode_override or gold_set_entry.mode
        self._validate_mode(mode)
        self._validate_trace_class(gold_set_entry.trace_class)

        derived_provider, model = self.config.provider_and_model_for(mode)
        provider = self._resolve_provider(self._provider_name(provider_name, derived_provider))
        provider_response = provider.complete(
            model=model,
            prompt=gold_set_entry.prompt,
            max_tokens=None,
            timeout_seconds=self.config.default_timeout_seconds,
        )
        redaction = self.redactor(provider_response.text)

        session = LLMSession(
            mode=mode,
            trace_class=gold_set_entry.trace_class,
            provider=provider_response.provider,
            model=provider_response.model,
            input_tokens=provider_response.input_tokens,
            output_tokens=provider_response.output_tokens,
            cost_micro_usd=provider_response.cost_micro_usd,
            redaction_applied=redaction.applied,
            redacted_span_count=redaction.redacted_count,
            external_export_allowed=False,
            response_summary=_summarize(redaction.text),
            is_replay=True,
        )

        return LLMResponse(
            text=provider_response.text,
            session=session,
            provider_response=provider_response,
            redaction=redaction,
        )

    @staticmethod
    def _validate_mode(mode: str) -> None:
        if mode not in LLM_MODES:
            raise LLMError(f"unknown mode '{mode}'; valid modes: {LLM_MODES}")

    @staticmethod
    def _validate_trace_class(trace_class: str) -> None:
        if trace_class not in TRACE_CLASSES:
            raise LLMError(f"unknown trace_class '{trace_class}'; valid: {TRACE_CLASSES}")

    @staticmethod
    def _validate_coaching_intensity(coaching_intensity: str) -> None:
        if coaching_intensity not in COACHING_INTENSITIES:
            raise LLMError(
                f"unknown coaching_intensity '{coaching_intensity}'; "
                f"valid: {COACHING_INTENSITIES}"
            )

    def _resolve_provider(self, provider_name: str | None) -> ProviderAdapter:
        name = provider_name or self.config.default_provider
        try:
            return self.providers[name]
        except KeyError as exc:
            raise LLMError(f"no provider adapter registered for '{name}'") from exc

    def _provider_name(self, per_call: str | None, model_provider: str | None) -> str | None:
        # An explicit per-call choice remains highest priority. The operator's
        # fake switch must suppress live calls even for provider-qualified models.
        if per_call is not None:
            return per_call
        if self.config.force_fake_provider:
            return "fake"
        return model_provider

    def _record_usage_settlement(
        self,
        *,
        mode: str,
        settled_at: datetime,
        cost_micro_usd: int,
        provider_name: str,
    ) -> None:
        if self.usage_recorder is None:
            return
        is_synthetic = self.config.force_fake_provider or provider_name == "fake"
        try:
            self.usage_recorder(mode, settled_at, cost_micro_usd, is_synthetic)
        except Exception:
            _LOGGER.exception("failed to persist LLM usage settlement receipt")

    @staticmethod
    def _estimate_cost(provider: ProviderAdapter, *, prompt: str, max_tokens: int | None) -> int:
        """Conservative preflight cost estimate used for budget preflight.

        Falls back to a length-based heuristic so the preflight is meaningful
        even when the adapter does not expose a structured pricing model.
        """
        input_tokens = max(1, len(prompt.split()))
        # When the caller does not cap output, the provider sends its own
        # ``default_max_tokens`` (1024 for Anthropic), so preflight must project
        # that many output tokens — not a 64-token floor that would let a
        # full-length completion slip under the cap.
        if max_tokens is not None:
            output_tokens = max_tokens
        else:
            output_tokens = int(getattr(provider, "default_max_tokens", 1024))
        # Fallback rates are on the module's real micro-USD-per-token scale
        # (~3 in / 15 out, matching providers.py pricing) rather than the prior
        # ~300x-inflated (1_000, 4_000) that mis-estimated any adapter lacking
        # explicit cost attributes.
        input_rate = getattr(provider, "input_token_cost_micro_usd", 3)
        output_rate = getattr(provider, "output_token_cost_micro_usd", 15)
        return input_tokens * input_rate + output_tokens * output_rate


def _summarize(text: str, *, limit: int = 400) -> str | None:
    if not text:
        return None
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


__all__ = [
    "BudgetExceeded",
    "GoldSetEntry",
    "LLMClient",
    "LLMResponse",
    "ProviderCallError",
    "SourceConstraintViolation",
    "StructuredOutputValidationError",
]
