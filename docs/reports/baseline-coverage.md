# LMS scheduler baseline coverage manifest

- Input parameters: **11**
- Exercised by a scenario: **9** (81.8%)
- Observed read at runtime: **0**

## Priority parameters

- [x] `next_interval_days`
- [x] `repetition_count`
- [x] `fsrs_rating_value`
- [x] `signal_severity`
- [x] `priority`
- [x] `is_reset`
- [x] `fsrs_scheduling_included`
- [x] `fsrs_card_mutated`
- [x] `fsrs_due_assigned`

## Measurement basis and notes

- **Directional coverage of output metrics:** Although the generic `baseline_kit.CoverageManifest` headings above say *Input parameters* and *Exercised by a scenario*, this report measures directional-check coverage across the **11** flat scalar output metrics emitted by `tests/baseline/adapter.py` (`METRIC_NAMES`): **9** directional metrics out of **11** outputs (81.8%).
- **Runtime-read field vs. test coverage:** `Observed read at runtime: 0` comes from the optional `read_keys` hook in `baseline_kit.CoverageManifest` for adapters that instrument runtime configuration-key reads. The LMS scheduler adapter does not populate `read_keys`, so `0` reflects disabled runtime-read instrumentation rather than unexercised inputs or missing test coverage.
- **Non-directional output metrics (`is_due_review`, `is_remediation`):** `is_remediation` and `is_due_review` are intentionally omitted from `priority_metrics` and standalone directional checks because they are covered by the `reason_flags_one_hot` policy invariant in `tests/baseline/invariants.py` (`is_remediation + is_due_review == 1` for FSRS-included outcomes, paired with `reset_iff_remediation` and `excluded_has_no_due`).
- **Refreshing this report:** Run `BASELINE_REFRESH_REPORT=1 pytest tests/baseline/test_coverage_manifest.py --no-cov`.
