# ADR 0002: Crypto-shredding keys and deletion (U2)

- Status: accepted
- Date: 2026-12-29

## Context

Raw objects must be immutable but erasable, with proof of deletion.

## Decision

- `memory.keys` defines the `KeyService` interface. `LocalKeyService` wraps
  per-subject AES-GCM data keys with a local master key (`LOCAL_KMS_MASTER_KEY`)
  and stores wrapped keys in `subject_keys`. A cloud KMS adapter uses the same
  interface.
- Raw objects encrypted at write time carry `subject_key_id` in S3 metadata and
  on `raw_items`. Destroying a subject key (setting `wrapped_key = NULL`)
  makes objects unrecoverable (`KeyDestroyedError`). Legacy objects without a
  key are deleted directly and counted as `legacy_objects_deleted`.
- `memory.deletion.delete_subject` runs on a privileged connection and records
  counts and verification in `deletion_manifest`, writes `audit_log`, and adds
  the subject to `suppression_list`.
- Backup restore re-deletion uses `request_re_deletion` and
  `process_re_deletions`.
- `expire_raw_items` deletes expired raw objects and audits per tenant.
- See `docs/deletion-runbook.md` for scope rules and gaps.
