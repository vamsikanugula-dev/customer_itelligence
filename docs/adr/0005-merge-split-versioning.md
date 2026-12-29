# ADR 0005: Merge/split versioning and undo (U4)

- Status: accepted
- Date: 2026-12-29

## Context

Account merges must be reversible with no silent data loss.

## Decision

- Identity links are already versioned (`version`, `valid_from`, `valid_to`).
  Merge and split create new versions; old links are closed, never deleted.
- `merge_accounts` records affected deal, person, signal and claim IDs, source
  alias IDs, created target alias IDs and evidence IDs in the
  `identity_merge_events.metadata` payload.
- `undo_account_merge` reverses a recorded merge inside one transaction:
  restores claims, deals, persons and signals to the source account, restores
  source aliases, closes target aliases created by the merge, unarchives the
  source account, and creates new link versions pointing back to the source.
- Each action writes an `audit_log` row and a reversal event. The original
  event is marked `reversed_at` and `reversal_of`. A second undo returns the
  existing reversal, so undo is idempotent.
- Claims re-pointing uses a controlled trigger path that allows only
  `account_id`/`person_id` changes; all content fields stay append-only.
