"""Crypto-shredding deletion, retention and suppression (U2).

These functions take a privileged connection (admin role) because the app
role deliberately has no DELETE grant on raw/claim tables. Run them through
a CLI or worker, never from a request handler.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from .keys import record_audit
from .storage import S3RawStore


def _redis_escape(value: str) -> str:
    """Escape Redis glob metacharacters before building a scan pattern."""
    return re.sub(r"([\\*?\[\]])", r"\\\1", value)


def _person_ids_for_subject(
    conn: Any,
    tenant_id: UUID,
    subject_type: str,
    subject_id: str,
) -> list[str]:
    if subject_type == "person":
        return [str(subject_id)]
    if subject_type == "account":
        rows = conn.execute(
            """
            SELECT id FROM persons
            WHERE tenant_id = %s AND account_id = %s::uuid
            """,
            (str(tenant_id), str(subject_id)),
        ).fetchall()
        return [str(row["id"]) for row in rows]
    if subject_type == "email":
        rows = conn.execute(
            """
            SELECT id FROM persons
            WHERE tenant_id = %s AND lower(trim(email)) = %s
            """,
            (str(tenant_id), str(subject_id).strip().casefold()),
        ).fetchall()
        return [str(row["id"]) for row in rows]
    return []


def _delete_claims_for_subject(
    conn: Any,
    tenant_id: UUID,
    subject_type: str,
    subject_id: str,
    person_ids: list[str],
) -> tuple[int, list[str]]:
    if subject_type == "account":
        conn.execute(
            """
            UPDATE understanding_failure_events
            SET claim_id = NULL
            WHERE tenant_id = %s
              AND claim_id IN (
                  SELECT id FROM claims
                  WHERE tenant_id = %s
                    AND (
                        account_id = %s::uuid
                        OR person_id = ANY(%s::uuid[])
                    )
              )
            """,
            (str(tenant_id), str(tenant_id), str(subject_id), person_ids),
        )
        rows = conn.execute(
            """
            DELETE FROM claims
            WHERE tenant_id = %s
              AND (
                  account_id = %s::uuid
                  OR person_id = ANY(%s::uuid[])
              )
            RETURNING id
            """,
            (str(tenant_id), str(subject_id), person_ids),
        ).fetchall()
    elif person_ids:
        conn.execute(
            """
            UPDATE understanding_failure_events
            SET claim_id = NULL
            WHERE tenant_id = %s
              AND claim_id IN (
                  SELECT id FROM claims
                  WHERE tenant_id = %s
                    AND person_id = ANY(%s::uuid[])
              )
            """,
            (str(tenant_id), str(tenant_id), person_ids),
        )
        rows = conn.execute(
            """
            DELETE FROM claims
            WHERE tenant_id = %s
              AND person_id = ANY(%s::uuid[])
            RETURNING id
            """,
            (str(tenant_id), person_ids),
        ).fetchall()
    else:
        rows = []
    return len(rows), [str(row["id"]) for row in rows]


def delete_subject(
    conn: Any,
    *,
    tenant_id: UUID,
    subject_type: str,
    subject_id: str,
    store: S3RawStore | None = None,
    redis_client: Any | None = None,
    trace_recorder: Any | None = None,
    actor_id: UUID | None = None,
) -> dict[str, Any]:
    """Delete one subject end to end and record proof in the manifest."""
    if subject_type not in ("person", "account", "email"):
        raise ValueError("subject_type must be person, account or email")

    tenant = str(tenant_id)
    now = datetime.now(UTC)
    conn.execute("SET LOCAL app.deletion_mode = 'on'")
    manifest = conn.execute(
        """
        INSERT INTO deletion_manifest (
            tenant_id, subject_type, subject_id, requested_at, scope
        )
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            tenant,
            subject_type,
            str(subject_id),
            now,
            Jsonb(
                {
                    "claims": True,
                    "raw_items": True,
                    "embeddings": True,
                    "profiles": True,
                    "signals": True,
                    "caches": True,
                    "traces": True,
                }
            ),
        ),
    ).fetchone()
    if manifest is None:
        raise RuntimeError("Failed to create deletion manifest")
    manifest_id = manifest["id"]

    # Resolve related people before deleting claims or account links.
    person_ids = _person_ids_for_subject(conn, tenant_id, subject_type, subject_id)
    account_ids = [str(subject_id)] if subject_type == "account" else []

    # 1. Collect subject keys and destroy them (crypto-shredding).
    if subject_type == "account":
        subject_filter_ids = [str(subject_id), *person_ids]
    elif subject_type == "email":
        subject_filter_ids = person_ids
    else:
        subject_filter_ids = [str(subject_id)]
    key_rows = conn.execute(
        """
        SELECT id, wrapped_key
        FROM subject_keys
        WHERE tenant_id = %s
          AND (
              (subject_type = %s AND subject_id = %s)
              OR (subject_type IN ('person','account')
                  AND subject_id = ANY(%s))
          )
        """,
        (
            tenant,
            subject_type,
            str(subject_id),
            subject_filter_ids,
        ),
    ).fetchall()
    key_ids = [row["id"] for row in key_rows]
    shredded = 0
    if key_ids:
        destroyed_rows = conn.execute(
            """
            UPDATE subject_keys
            SET wrapped_key = NULL, destroyed_at = now()
            WHERE tenant_id = %s
              AND id = ANY(%s)
              AND wrapped_key IS NOT NULL
            RETURNING id
            """,
            (tenant, key_ids),
        ).fetchall()
        shredded = len(destroyed_rows)

    # 2. Raw objects: encrypted objects are unrecoverable; legacy objects are
    # deleted directly and marked as legacy in the manifest. A failed object
    # delete keeps its URI and marks the manifest unverified for retry.
    raw_rows = conn.execute(
        """
        SELECT id, s3_uri, subject_key_id, deleted_at
        FROM raw_items
        WHERE tenant_id = %s
          AND deleted_at IS NULL
          AND subject_key_id = ANY(%s)
        """,
        (tenant, key_ids),
    ).fetchall()
    legacy_rows: list[Any] = []
    if subject_type == "account":
        legacy_rows = conn.execute(
            """
            SELECT r.id, r.s3_uri, r.subject_key_id
            FROM raw_items r
            WHERE r.tenant_id = %s
              AND r.deleted_at IS NULL
              AND r.subject_key_id IS NULL
              AND (
                  EXISTS (
                      SELECT 1 FROM claims c
                      WHERE c.tenant_id = r.tenant_id
                        AND c.raw_item_id = r.id
                        AND (
                            c.account_id = %s::uuid
                            OR c.person_id = ANY(%s::uuid[])
                        )
                  )
                  OR EXISTS (
                      SELECT 1 FROM evidence e
                      WHERE e.tenant_id = r.tenant_id
                        AND e.raw_item_id = r.id
                        AND (
                            e.account_id = %s::uuid
                            OR e.person_id = ANY(%s::uuid[])
                        )
                  )
              )
            """,
            (tenant, str(subject_id), person_ids, str(subject_id), person_ids),
        ).fetchall()
    elif person_ids:
        legacy_rows = conn.execute(
            """
            SELECT r.id, r.s3_uri, r.subject_key_id
            FROM raw_items r
            WHERE r.tenant_id = %s
              AND r.deleted_at IS NULL
              AND r.subject_key_id IS NULL
              AND (
                  EXISTS (
                      SELECT 1 FROM claims c
                      WHERE c.tenant_id = r.tenant_id
                        AND c.raw_item_id = r.id
                        AND c.person_id = ANY(%s::uuid[])
                  )
                  OR EXISTS (
                      SELECT 1 FROM evidence e
                      WHERE e.tenant_id = r.tenant_id
                        AND e.raw_item_id = r.id
                        AND e.person_id = ANY(%s::uuid[])
                  )
              )
            """,
            (tenant, person_ids, person_ids),
        ).fetchall()
    deleted_objects = 0
    legacy_deleted = 0
    failed_objects: list[dict[str, str]] = []
    for row in [*raw_rows, *legacy_rows]:
        uri = row["s3_uri"]
        is_legacy = row["subject_key_id"] is None
        if store is not None and uri:
            try:
                store.delete(uri)
            except Exception as exc:
                failed_objects.append(
                    {
                        "raw_item_id": str(row["id"]),
                        "s3_uri": str(uri),
                        "error": str(exc),
                    }
                )
                continue
        elif store is None and is_legacy:
            failed_objects.append(
                {
                    "raw_item_id": str(row["id"]),
                    "s3_uri": str(uri),
                    "error": "object store is required for legacy raw items",
                }
            )
            continue
        deleted_objects += 1
        if is_legacy:
            legacy_deleted += 1
        conn.execute(
            """
            UPDATE raw_items
            SET deleted_at = now(),
                s3_uri = 'redacted://deleted/' || id::text
            WHERE tenant_id = %s AND id = %s
            """,
            (tenant, row["id"]),
        )

    # 3. Claims, embeddings, profiles, signals, identity links.
    claims_deleted, claim_ids = _delete_claims_for_subject(
        conn, tenant_id, subject_type, subject_id, person_ids
    )

    embeddings_deleted = 0
    if claim_ids:
        result = conn.execute(
            """
            DELETE FROM embeddings
            WHERE tenant_id = %s
              AND owner_type = 'claim'
              AND owner_id = ANY(%s::uuid[])
            """,
            (tenant, claim_ids),
        )
        embeddings_deleted += result.rowcount or 0
    for owner_ids, owner_type in (
        (person_ids, "person"),
        (account_ids, "account"),
    ):
        if owner_ids:
            result = conn.execute(
                """
                DELETE FROM embeddings
                WHERE tenant_id = %s
                  AND owner_type = %s
                  AND owner_id = ANY(%s::uuid[])
                """,
                (tenant, owner_type, owner_ids),
            )
            embeddings_deleted += result.rowcount or 0

    profiles_deleted = 0
    signals_deleted = 0
    if account_ids:
        profiles_deleted = (
            conn.execute(
                "DELETE FROM account_profiles WHERE tenant_id = %s "
                "AND account_id = ANY(%s::uuid[])",
                (tenant, account_ids),
            ).rowcount
            or 0
        )
        signals_deleted = (
            conn.execute(
                "DELETE FROM signals WHERE tenant_id = %s "
                "AND account_id = ANY(%s::uuid[])",
                (tenant, account_ids),
            ).rowcount
            or 0
        )
    identity_links_deleted = 0
    if account_ids:
        identity_links_deleted += (
            conn.execute(
                "DELETE FROM identity_links WHERE tenant_id = %s "
                "AND account_id = ANY(%s::uuid[])",
                (tenant, account_ids),
            ).rowcount
            or 0
        )
    if person_ids:
        identity_links_deleted += (
            conn.execute(
                "DELETE FROM identity_links WHERE tenant_id = %s "
                "AND person_id = ANY(%s::uuid[])",
                (tenant, person_ids),
            ).rowcount
            or 0
        )

    # People rows hold plaintext identity data. Redact them and drop person
    # aliases rather than deleting the row, because historical records can
    # still reference the person id.
    persons_redacted = 0
    person_aliases_deleted = 0
    if person_ids:
        redacted_rows = conn.execute(
            """
            UPDATE persons
            SET name = NULL,
                email = NULL,
                role = NULL,
                crm_id = NULL,
                archived_at = COALESCE(archived_at, now()),
                updated_at = now()
            WHERE tenant_id = %s
              AND id = ANY(%s::uuid[])
            RETURNING id
            """,
            (tenant, person_ids),
        ).fetchall()
        persons_redacted = len(redacted_rows)
        person_aliases_deleted = (
            conn.execute(
                """
                DELETE FROM person_aliases
                WHERE tenant_id = %s
                  AND person_id = ANY(%s::uuid[])
                """,
                (tenant, person_ids),
            ).rowcount
            or 0
        )

    # 4. Redis cache keys scoped to the tenant and matching this subject.
    caches_deleted = 0
    if redis_client is not None:
        pattern = f"tenant:{_redis_escape(tenant)}:*{_redis_escape(str(subject_id))}*"
        for key in redis_client.scan_iter(pattern):
            redis_client.delete(key)
            caches_deleted += 1

    # 5. Trace deletion hook.
    traces_deleted = 0
    if trace_recorder is not None:
        traces_deleted = int(trace_recorder.delete_subject(tenant, subject_id))

    # 6. Suppression list, audit log and manifest proof. Failed object deletes
    # keep the subject queued for re-deletion until a retry succeeds.
    conn.execute(
        """
        INSERT INTO suppression_list (tenant_id, subject_type, subject_id, reason)
        VALUES (%s, %s, %s, 'deletion_request')
        ON CONFLICT (tenant_id, subject_type, subject_id)
        DO UPDATE SET re_delete_requested_at = CASE
            WHEN %s THEN now() ELSE NULL END
        """,
        (tenant, subject_type, str(subject_id), bool(failed_objects)),
    )
    verified = not failed_objects
    result = {
        "keys_shredded": shredded,
        "raw_objects_deleted": deleted_objects,
        "legacy_objects_deleted": legacy_deleted,
        "failed_objects": failed_objects,
        "claims_deleted": claims_deleted,
        "embeddings_deleted": embeddings_deleted,
        "profiles_deleted": profiles_deleted,
        "signals_deleted": signals_deleted,
        "identity_links_deleted": identity_links_deleted,
        "persons_redacted": persons_redacted,
        "person_aliases_deleted": person_aliases_deleted,
        "caches_deleted": caches_deleted,
        "traces_deleted": traces_deleted,
        "verified": verified,
    }
    conn.execute(
        """
        UPDATE deletion_manifest
        SET completed_at = CASE WHEN %s THEN now() ELSE completed_at END,
            result = %s
        WHERE tenant_id = %s AND id = %s
        """,
        (verified, Jsonb(result), tenant, manifest_id),
    )
    record_audit(
        conn,
        tenant_id,
        action="subject_deleted",
        target_type=subject_type,
        target_id=str(subject_id),
        actor_id=actor_id,
        detail={"manifest_id": str(manifest_id), **result},
    )
    return {"manifest_id": str(manifest_id), **result}


def request_re_deletion(
    conn: Any, *, tenant_id: UUID, subject_type: str, subject_id: str
) -> bool:
    """Mark a suppressed subject for deletion after a backup restore."""
    row = conn.execute(
        """
        UPDATE suppression_list
        SET re_delete_requested_at = now()
        WHERE tenant_id = %s AND subject_type = %s AND subject_id = %s
        RETURNING id
        """,
        (str(tenant_id), subject_type, str(subject_id)),
    ).fetchone()
    return row is not None


def process_re_deletions(
    conn: Any, *, store: S3RawStore | None = None
) -> list[dict[str, Any]]:
    """Re-delete every restored subject marked in the suppression list."""
    rows = conn.execute(
        """
        SELECT tenant_id, subject_type, subject_id
        FROM suppression_list
        WHERE re_delete_requested_at IS NOT NULL
        ORDER BY created_at
        """
    ).fetchall()
    results = []
    for row in rows:
        results.append(
            delete_subject(
                conn,
                tenant_id=row["tenant_id"],
                subject_type=row["subject_type"],
                subject_id=row["subject_id"],
                store=store,
            )
        )
    return results


def expire_raw_items(
    conn: Any, *, store: S3RawStore | None = None
) -> list[dict[str, Any]]:
    """Delete expired raw objects and mark their rows deleted."""
    rows = conn.execute(
        """
        SELECT id, tenant_id, s3_uri
        FROM raw_items
        WHERE retention_expires_at IS NOT NULL
          AND retention_expires_at <= now()
          AND deleted_at IS NULL
        ORDER BY tenant_id, id
        """
    ).fetchall()
    deleted_by_tenant: dict[str, list[str]] = {}
    failed_by_tenant: dict[str, int] = {}
    for row in rows:
        tenant = str(row["tenant_id"])
        uri = row["s3_uri"]
        if store is None:
            failed_by_tenant[tenant] = failed_by_tenant.get(tenant, 0) + 1
            continue
        try:
            store.delete(uri)
        except Exception:
            failed_by_tenant[tenant] = failed_by_tenant.get(tenant, 0) + 1
            continue
        deleted_by_tenant.setdefault(tenant, []).append(str(row["id"]))

    results: list[dict[str, Any]] = []
    tenants = sorted(set(deleted_by_tenant) | set(failed_by_tenant))
    for tenant in tenants:
        ids = deleted_by_tenant.get(tenant, [])
        deleted = 0
        if ids:
            updated = conn.execute(
                """
                UPDATE raw_items
                SET deleted_at = now(),
                    s3_uri = 'redacted://expired/' || id::text
                WHERE tenant_id = %s
                  AND id = ANY(%s::uuid[])
                  AND deleted_at IS NULL
                RETURNING id
                """,
                (tenant, ids),
            ).fetchall()
            deleted = len(updated)
            if deleted:
                record_audit(
                    conn,
                    tenant,
                    action="retention_expired",
                    target_type="raw_items",
                    detail={"deleted": deleted},
                )
        results.append(
            {
                "tenant_id": tenant,
                "deleted": deleted,
                "failed": failed_by_tenant.get(tenant, 0),
            }
        )
    return results
