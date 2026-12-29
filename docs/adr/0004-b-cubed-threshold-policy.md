# ADR 0004: B-cubed threshold policy for identity auto-link (U4)

- Status: accepted
- Date: 2026-12-29

## Context

Pairwise precision on sampled pairs overstates identity accuracy. Auto-link
needs a statistical lower bound before it can be enabled.

## Decision

- Evaluation is entity-centric. Gold rows hold clusters of mentions with
  ground-truth and predicted entity IDs.
- Report B-cubed precision, recall and F1 macro-averaged over clusters, with
  mention-level values as secondary, plus one-sided 95% bootstrap lower bounds
  resampled over sampled clusters.
- Auto-link precision claims require at least 313 auto-linked labels. The
  threshold comes from the precision-recall curve: choose the lowest threshold
  whose exact one-sided 95% Clopper-Pearson lower bound is at least 98%.
- Fail closed: if the gold set is smaller than 313 or no threshold reaches the
  lower bound, auto-link is disabled and all non-exact matches route to review.
- Worked check: 98/100 has 95% interval 93.0%-99.8%; one-sided 95% lower bound
  reaches 98% at 149 labels with 0 errors, 236 with 1 error, or 313 with 2
  errors.
