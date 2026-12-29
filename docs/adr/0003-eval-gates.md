# ADR 0003: Evaluation gates and gold-set upgrade (U3)

- Status: accepted
- Date: 2026-12-29

## Context

Evals must block regressions and must not pass silently on missing labels.

## Decision

- Versioned datasets require a `manifest.json` with version, description,
  label date, normalisation policy version and item count.
- `NORMALISATION_POLICY_VERSION = "nfkc_ws_punct_v1"` is recorded in reports.
- Paired comparisons use the same items, report the paired difference with a
  Newcombe interval, and include exact McNemar p-values.
- Exact-quote rate is code-computed; fuzzy alignment and mismatched offsets
  score 0.
- Judge calibration requires at least 100 labels, reports sensitivity and
  specificity, and gives the Rogan-Gladen corrected pass rate. Uncorrected
  judge output is diagnostic only.
- `evaluate_gates` fails closed with
  `insufficient gold set: n < minimum` (500 extraction/support, 313 identity,
  30 smoke). It fails on support lower bound < 90%, paired drop < -2 points,
  exact-quote < 100%, faithfulness < 95%, citation precision < 95%, citation
  recall < 100%.

## Gaps

No 500-item labelled extraction/support gold set exists yet. Gates therefore
report FAIL for those components instead of passing; only smoke sets run green.
