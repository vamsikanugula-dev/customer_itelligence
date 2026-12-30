# ADR 0006: Task 0-7 research alignment from PM research IDs

- Status: accepted
- Date: 2026-12-30

## Context

The v2 architecture cites PM research pages and sources for Tasks 0-7. This
ADR records the code changes made to follow those citations.

## Decision

- P-803: `evidence.claim.v2` carries the template descriptions for
  `statement`, `impact_value`, `need_ref` and `abstained`.
- P-305: `ClaimsRepo.insert` defaults `asserted_by` to `unknown`, never
  `customer`. Stored claims keep explicit unresolved identity provenance.
  Raw items with more than five stored claims get a `claim_flag` review task.
- P-306: failure events now also log ERR-02 (support judge returned
  unsupported), ERR-07 (ambiguous directory candidates) and ERR-10 (missing
  `occurred_at`).
- P-307: ticket evaluation reports worst slices by source, language, segment
  and text length; claim recall has a 3-point drop gate and cost has a +15%
  gate when a baseline exists.
- P-804: the Task 7 Markdown report follows the evaluation report template
  (data, results with interval and gate, slices, judge check, error counts,
  decision).
- P-311 / Task 4: the LLM gateway applies a PII redaction hook before every
  provider invocation.

## Notes

Per-tenant LLM cost budgets, Langfuse/OTel tracing and a prompt/model version
registry remain open; the gateway records usage and traces deletion hooks
already exist in `memory.deletion`.
