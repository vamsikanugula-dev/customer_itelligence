# ADR 0001: Claim-level evidence schema (U1)

- Status: accepted
- Date: 2026-12-29

## Context

Evidence v1 stored several statements in flat columns on one row. Offsets were
not provenance-checked, and model confidence mixed with calibrated scores.

## Decision

- New writes go to `claims`, one claim per row, with `asserted_by`,
  `polarity`, `modality`, `spans`, `supersedes`, support fields and version
  metadata.
- Character offsets are computed in code in `memory.claims.build_span`; legacy
  spans with null offsets are marked `legacy: true`.
- `claims` is append-only. A trigger allows only the support verifier path to
  update support fields, and a controlled merge/split path to re-point
  `account_id`/`person_id`.
- The legacy `evidence` table is read-only for the app role and exposed via
  the `evidence_v1` compatibility view together with mapped claims.
- A deterministic migration backfill maps non-empty legacy fields with
  `extraction_version='legacy_v1'`; it never fabricates offsets.
- Distinct customer-account counts use `claims` and exclude
  `our_staff_about_customer` and `unknown` attribution.

## Contract deviation

The prompt requested Pydantic for generated Python types. Pydantic is not a
project dependency, so the generator emits validated dataclasses using
`jsonschema` (`packages/contracts/generated/python`). The TS output uses Zod.
`scripts/generate_contracts.py --check` fails CI when output is stale.
