# Deletion Runbook

## Scope rules

- **Person deletion** (`subject_type='person'`): destroys the person's subject
  key, deletes their encrypted raw objects, their person-private claims,
  person embeddings, and cache entries. The person row is kept for history but
  its name, email, role and CRM ID are redacted, and person aliases are
  deleted. Other people's claims are untouched.
- **Account deletion** (`subject_type='account'`): deletes every claim,
  profile, signal, embedding, identity link, raw object and cache key that
  belongs to the account, and redacts and archives every linked person row.
- **Email deletion** (`subject_type='email'`): resolves matching persons and
  applies person deletion rules.
- **Legacy v1 objects** (no `subject_key_id`) cannot be crypto-shredded. They
  are deleted directly and counted as `legacy_objects_deleted`.

## How to run deletion

Use a privileged database connection (admin role), never `app_user`.
The role must bypass row-level security (`BYPASSRLS` or superuser) and must
not be `app_user`; the function does not set `app.tenant_id`. If the role
cannot bypass RLS, set `app.tenant_id` to the target tenant for the
transaction and give the role the required table privileges first.

```python
from memory.deletion import delete_subject
delete_subject(conn, tenant_id=tid, subject_type="person", subject_id=person_id)
```

The caller must hold the `delete_subject` role attributes above. Table
grants alone are not sufficient because the new tables use `FORCE ROW LEVEL
SECURITY`.

The function:

1. Creates a `deletion_manifest` row (`requested_at`).
2. Sets `wrapped_key = NULL` and `destroyed_at = now()` on the subject's
   `subject_keys` rows (crypto-shredding).
3. Deletes raw objects (or marks them unrecoverable), claims, embeddings,
   account profiles, signals, identity links, person aliases, Redis keys and
   traces. Failed S3 deletes keep the URI and are listed in
   `result.failed_objects`; `result.verified` is false and the manifest is not
   marked completed.
4. Redacts linked `persons` rows (name, email, role, CRM ID) and archives
   them.
5. Writes `audit_log` and the `result` counts on the manifest.
6. Adds the subject to `suppression_list`. If any object delete failed, the
   suppression entry is queued for re-deletion.

## How to verify

- `deletion_manifest.completed_at` is set and `result.verified` is true.
- `result.failed_objects` is empty. If it is not empty, pass an object store
  and rerun `process_re_deletions(conn, store=store)`.
- `subject_keys.wrapped_key IS NULL` for the subject's keys.
- `decrypt_payload` with the old key raises `KeyDestroyedError`.
- `audit_log` has a `subject_deleted` row with the manifest id.

## Backup restore re-deletion

`suppression_list` and `deletion_manifest` are inside the database, so a
restore resets them to the backup time. Deleted subjects can then reappear
without a suppression entry. Keep a deletion ledger outside the restored
database:

1. Before the restore, export `deletion_manifest` and `suppression_list` from
   the live database to storage outside the restored database.
2. Restore the backup.
3. Re-insert the exported `deletion_manifest` and `suppression_list` rows into
   the restored database (for example with `ON CONFLICT DO NOTHING`).
4. For each restored suppression entry, call
   `request_re_deletion(conn, tenant_id=..., subject_type=..., subject_id=...)`.
5. Call `process_re_deletions(conn, store=store)` to delete the restored rows
   and objects again. Retry while any entry reports `verified=false`.

## Retention

Set `raw_items.retention_expires_at` at write time from per-source retention
configuration. Run `expire_raw_items(conn, store=store)` on a schedule. It
deletes each expired S3 object before marking the row deleted, skips rows
whose delete fails, and writes an audit row per tenant for deleted items.
Never run it without a store: rows then remain pending instead of being
marked deleted.

## Not covered

- Cloud KMS rotation and audit (the interface exists, the local adapter is used
  in dev).
- Third-party trace vendors: a `trace_recorder.delete_subject()` hook is
  called when supplied; without it trace deletion is reported as 0.
