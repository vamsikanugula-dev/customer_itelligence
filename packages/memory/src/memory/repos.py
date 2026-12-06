"""Repository layer: the only place SQL lives. Services never write raw SQL."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from psycopg.types.range import Range

Row = dict[str, Any]


class _Repo:
    def __init__(self, conn: psycopg.Connection, tenant_id: UUID | str) -> None:
        self.conn = conn
        self.tenant_id = str(tenant_id)


class AccountRepo(_Repo):
    def upsert_by_crm_id(
        self,
        crm_id: str,
        name: str,
        domain: str | None = None,
        segment_attrs: dict | None = None,
    ) -> Row:
        return self.conn.execute(
            """INSERT INTO accounts (tenant_id, crm_id, name, domain, segment_attrs)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (tenant_id, crm_id)
               DO UPDATE SET name = EXCLUDED.name, domain = EXCLUDED.domain,
                             segment_attrs = EXCLUDED.segment_attrs
               RETURNING *""",
            (self.tenant_id, crm_id, name, domain, Jsonb(segment_attrs or {})),
        ).fetchone()

    def get(self, account_id: UUID) -> Row | None:
        return self.conn.execute(
            "SELECT * FROM accounts WHERE id = %s", (account_id,)
        ).fetchone()

    def list(self, limit: int = 100) -> list[Row]:
        return self.conn.execute(
            "SELECT * FROM accounts ORDER BY created_at LIMIT %s", (limit,)
        ).fetchall()

    def add_alias(
        self,
        account_id: UUID,
        alias_type: str,
        alias_value: str,
        confidence: float,
        source: str,
    ) -> Row:
        return self.conn.execute(
            """INSERT INTO account_aliases
               (tenant_id, account_id, alias_type, alias_value, confidence, source)
               VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
            (self.tenant_id, account_id, alias_type, alias_value, confidence, source),
        ).fetchone()

    def find_by_alias(self, alias_type: str, alias_value: str) -> list[Row]:
        return self.conn.execute(
            """SELECT a.*, al.confidence FROM account_aliases al
               JOIN accounts a ON a.tenant_id = al.tenant_id AND a.id = al.account_id
               WHERE al.alias_type = %s AND al.alias_value = %s
                 AND al.valid_to IS NULL""",
            (alias_type, alias_value),
        ).fetchall()


class PersonRepo(_Repo):
    def create(
        self,
        account_id: UUID | None,
        name: str | None,
        email: str | None,
        role: str | None = None,
    ) -> Row:
        return self.conn.execute(
            """INSERT INTO persons (tenant_id, account_id, name, email, role)
               VALUES (%s,%s,%s,%s,%s) RETURNING *""",
            (self.tenant_id, account_id, name, email, role),
        ).fetchone()

    def find_by_email(self, email: str) -> list[Row]:
        return self.conn.execute(
            "SELECT * FROM persons WHERE email = %s", (email,)
        ).fetchall()

    def upsert_by_email(
        self,
        account_id: UUID | None,
        name: str | None,
        email: str,
        role: str | None = None,
    ) -> Row:
        """Create a person or return the existing person for this tenant/email."""
        return self.conn.execute(
            """
            INSERT INTO persons (tenant_id, account_id, name, email, role)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, email)
            WHERE email IS NOT NULL
            DO UPDATE SET email = EXCLUDED.email
            RETURNING *
            """,
            (self.tenant_id, account_id, name, email, role),
        ).fetchone()


class RawItemRepo(_Repo):
    def get_by_id(self, raw_item_id: UUID) -> Row | None:
        """Fetch a raw item belonging to this tenant."""
        return self.conn.execute(
            """
            SELECT *
            FROM raw_items
            WHERE tenant_id = %s
              AND id = %s
            """,
            (self.tenant_id, raw_item_id),
        ).fetchone()

    def register(
        self,
        source_type: str,
        source_id: str,
        content_hash: str,
        s3_uri: str,
        occurred_at,
    ) -> tuple[Row, bool]:
        """Idempotent. Same (source, id, hash) returns the same row."""

        row = self.conn.execute(
            """
            INSERT INTO raw_items (
                tenant_id,
                source_type,
                source_id,
                content_hash,
                s3_uri,
                occurred_at
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (
                tenant_id,
                source_type,
                source_id,
                content_hash
            )
            DO NOTHING
            RETURNING *
            """,
            (
                self.tenant_id,
                source_type,
                source_id,
                content_hash,
                s3_uri,
                occurred_at,
            ),
        ).fetchone()

        if row is not None:
            return row, True

        existing = self.conn.execute(
            """
            SELECT *
            FROM raw_items
            WHERE tenant_id = %s
              AND source_type = %s
              AND source_id = %s
              AND content_hash = %s
            """,
            (
                self.tenant_id,
                source_type,
                source_id,
                content_hash,
            ),
        ).fetchone()

        if existing is None:
            raise RuntimeError("Conflicting raw item could not be found")

        return existing, False

    def claim_for_processing(
        self,
        raw_item_id: UUID,
        workflow_id: str,
        workflow_run_id: str,
    ) -> Row:
        """Claim a raw item for one Temporal workflow execution.

        Idempotent for retries from the same workflow run.
        Rejects claims from competing workflow executions.
        """

        if not workflow_id or not workflow_run_id:
            raise ValueError("Workflow ID and run ID are required")

        row = self.conn.execute(
            """
            UPDATE raw_items
            SET
                status = 'processing',
                processing_workflow_id = %s,
                processing_workflow_run_id = %s
            WHERE tenant_id = %s
              AND id = %s
              AND status = 'registered'
            RETURNING *
            """,
            (
                workflow_id,
                workflow_run_id,
                self.tenant_id,
                raw_item_id,
            ),
        ).fetchone()

        if row is not None:
            return row

        existing = self.conn.execute(
            """
            SELECT *
            FROM raw_items
            WHERE tenant_id = %s
              AND id = %s
            FOR UPDATE
            """,
            (self.tenant_id, raw_item_id),
        ).fetchone()

        if existing is None:
            raise ValueError(f"Raw item {raw_item_id} does not exist")

        if (
            existing["status"] == "processing"
            and existing["processing_workflow_id"] == workflow_id
            and existing["processing_workflow_run_id"] == workflow_run_id
        ):
            return existing

        raise ValueError(
            f"Raw item {raw_item_id} cannot be claimed: "
            f"status='{existing['status']}', "
            "already owned or not available"
        )

    def complete_processing(
        self,
        raw_item_id: UUID,
        workflow_id: str,
        workflow_run_id: str,
    ) -> Row:
        """Complete processing only for the workflow execution that owns the item."""

        if not workflow_id or not workflow_run_id:
            raise ValueError("Workflow ID and run ID are required")

        row = self.conn.execute(
            """
            UPDATE raw_items
            SET
                status = 'processed',
                processing_workflow_id = NULL,
                processing_workflow_run_id = NULL
            WHERE tenant_id = %s
              AND id = %s
              AND status = 'processing'
              AND processing_workflow_id = %s
              AND processing_workflow_run_id = %s
            RETURNING *
            """,
            (
                self.tenant_id,
                raw_item_id,
                workflow_id,
                workflow_run_id,
            ),
        ).fetchone()

        if row is not None:
            return row

        existing = self.get_by_id(raw_item_id)

        if existing is None:
            raise ValueError(f"Raw item {raw_item_id} does not exist")

        raise ValueError(
            f"Raw item {raw_item_id} cannot be completed: "
            "not processing or workflow ownership does not match"
        )


class EvidenceRepo(_Repo):
    def insert(
        self,
        *,
        raw_item_id: UUID,
        source_type: str,
        occurred_at,
        quote: str,
        quote_span: tuple[int, int],
        extraction_version: str,
        account_id: UUID | None = None,
        person_id: UUID | None = None,
        confidence: float | None = None,
        model: str | None = None,
        identity_confidence: float | None = None,
        **fields: str | None,
    ) -> Row | None:
        """Append-only + idempotent on
        (raw_item_id, extraction_version, quote_span).

        fields = goal/pain/workaround/impact/frequency/requested_solution.
        """
        allowed = {
            "goal",
            "pain",
            "workaround",
            "impact",
            "frequency",
            "requested_solution",
        }
        bad = set(fields) - allowed

        if bad:
            raise ValueError(f"unknown evidence fields: {bad}")

        cols = [
            "tenant_id",
            "raw_item_id",
            "account_id",
            "person_id",
            "source_type",
            "occurred_at",
            "quote",
            "quote_span",
            "confidence",
            "extraction_version",
            "model",
            "identity_confidence",
            *fields,
        ]

        vals = [
            self.tenant_id,
            raw_item_id,
            account_id,
            person_id,
            source_type,
            occurred_at,
            quote,
            Range(*quote_span),
            confidence,
            extraction_version,
            model,
            identity_confidence,
            *fields.values(),
        ]

        placeholders = ",".join(["%s"] * len(cols))

        return self.conn.execute(
            f"""INSERT INTO evidence ({",".join(cols)})
                VALUES ({placeholders})
                ON CONFLICT
                (tenant_id, raw_item_id, extraction_version, quote_span)
                DO NOTHING
                RETURNING *""",
            vals,
        ).fetchone()

    def for_account(self, account_id: UUID, limit: int = 100) -> list[Row]:
        return self.conn.execute(
            """SELECT * FROM evidence
               WHERE account_id = %s
               ORDER BY occurred_at DESC
               LIMIT %s""",
            (account_id, limit),
        ).fetchall()


class DeadLetterRepo(_Repo):
    def record_failure(
        self,
        *,
        raw_item_id: UUID,
        workflow_id: str,
        workflow_run_id: str,
        failure_stage: str,
        failure_type: str,
        failure_message: str,
    ) -> tuple[Row, bool]:
        """Record a terminal workflow failure idempotently.

        Returns (record, created).
        created=False means this workflow execution was already recorded.
        """
        row = self.conn.execute(
            """
            INSERT INTO dead_letter_items (
                tenant_id,
                raw_item_id,
                workflow_id,
                workflow_run_id,
                failure_stage,
                failure_type,
                failure_message
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, workflow_id, workflow_run_id)
            DO NOTHING
            RETURNING *
            """,
            (
                self.tenant_id,
                raw_item_id,
                workflow_id,
                workflow_run_id,
                failure_stage,
                failure_type,
                failure_message,
            ),
        ).fetchone()

        if row is not None:
            return row, True

        existing = self.conn.execute(
            """
            SELECT *
            FROM dead_letter_items
            WHERE workflow_id = %s
              AND workflow_run_id = %s
            """,
            (workflow_id, workflow_run_id),
        ).fetchone()

        if existing is None:
            raise RuntimeError(
                "DLQ insert conflicted but the existing record "
                "could not be found in this tenant"
            )

        return existing, False

    def list_pending(self, limit: int = 100) -> list[Row]:
        """List pending failures belonging to this tenant."""
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")

        return self.conn.execute(
            """
            SELECT *
            FROM dead_letter_items
            WHERE status = 'pending'
            ORDER BY failed_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()


class TenantConcurrencyRepo(_Repo):
    """PostgreSQL-backed, tenant-scoped workflow concurrency leases."""

    def acquire(
        self,
        *,
        workflow_id: str,
        workflow_run_id: str,
        max_concurrency: int = 5,
        lease_seconds: int = 90,
    ) -> bool:
        """Acquire a slot, or renew this workflow's existing slot.

        Returns False when the tenant has reached its concurrency limit.
        Must run inside a transaction established by tenant_tx().
        """
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be at least 1")

        # Serialize admission decisions for this tenant only.
        self.conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (self.tenant_id,),
        )

        # Remove abandoned leases before checking capacity.
        self.conn.execute(
            """
            DELETE FROM tenant_concurrency_leases
            WHERE tenant_id = %s
              AND expires_at <= now()
            """,
            (self.tenant_id,),
        )

        # Activity retries must not consume another slot.
        existing = self.conn.execute(
            """
            UPDATE tenant_concurrency_leases
            SET expires_at = now() + (%s * interval '1 second')
            WHERE tenant_id = %s
              AND workflow_id = %s
              AND workflow_run_id = %s
            RETURNING workflow_id
            """,
            (
                lease_seconds,
                self.tenant_id,
                workflow_id,
                workflow_run_id,
            ),
        ).fetchone()

        if existing is not None:
            return True

        active = self.conn.execute(
            """
            SELECT count(*) AS total
            FROM tenant_concurrency_leases
            WHERE tenant_id = %s
              AND expires_at > now()
            """,
            (self.tenant_id,),
        ).fetchone()["total"]

        if active >= max_concurrency:
            return False

        self.conn.execute(
            """
            INSERT INTO tenant_concurrency_leases (
                tenant_id,
                workflow_id,
                workflow_run_id,
                expires_at
            )
            VALUES (
                %s, %s, %s,
                now() + (%s * interval '1 second')
            )
            """,
            (
                self.tenant_id,
                workflow_id,
                workflow_run_id,
                lease_seconds,
            ),
        )

        return True

    def renew(
        self,
        *,
        workflow_id: str,
        workflow_run_id: str,
        lease_seconds: int = 90,
    ) -> bool:
        """Renew an unexpired lease. False means the lease was lost."""
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be at least 1")

        row = self.conn.execute(
            """
            UPDATE tenant_concurrency_leases
            SET expires_at = now() + (%s * interval '1 second')
            WHERE tenant_id = %s
              AND workflow_id = %s
              AND workflow_run_id = %s
              AND expires_at > now()
            RETURNING workflow_id
            """,
            (
                lease_seconds,
                self.tenant_id,
                workflow_id,
                workflow_run_id,
            ),
        ).fetchone()

        return row is not None

    def release(
        self,
        *,
        workflow_id: str,
        workflow_run_id: str,
    ) -> bool:
        """Release this workflow's lease. Safe to call repeatedly."""
        row = self.conn.execute(
            """
            DELETE FROM tenant_concurrency_leases
            WHERE tenant_id = %s
              AND workflow_id = %s
              AND workflow_run_id = %s
            RETURNING workflow_id
            """,
            (self.tenant_id, workflow_id, workflow_run_id),
        ).fetchone()

        return row is not None

    def active_count(self) -> int:
        """Count unexpired leases belonging to this tenant."""
        row = self.conn.execute(
            """
            SELECT count(*) AS total
            FROM tenant_concurrency_leases
            WHERE tenant_id = %s
              AND expires_at > now()
            """,
            (self.tenant_id,),
        ).fetchone()

        return row["total"]


class ProcessedResultRepo(_Repo):
    def persist(
        self,
        *,
        raw_item_id: UUID,
        workflow_id: str,
        workflow_run_id: str,
        result: dict[str, Any],
    ) -> Row:
        """Persist one result and complete its raw item atomically."""

        if not workflow_id or not workflow_run_id:
            raise ValueError("Workflow ID and run ID are required")

        if not isinstance(result, dict):
            raise ValueError("Processed result must be a JSON object")

        # Lock the raw item and verify that this execution owns it.
        raw_item = self.conn.execute(
            """
            SELECT *
            FROM raw_items
            WHERE tenant_id = %s
              AND id = %s
            FOR UPDATE
            """,
            (self.tenant_id, raw_item_id),
        ).fetchone()

        if raw_item is None:
            raise ValueError(f"Raw item {raw_item_id} does not exist")

        # An activity retry after a successful commit must be safe.
        existing = self.conn.execute(
            """
            SELECT *
            FROM processed_results
            WHERE tenant_id = %s
              AND raw_item_id = %s
            """,
            (self.tenant_id, raw_item_id),
        ).fetchone()

        if existing is not None:
            if (
                existing["workflow_id"] != workflow_id
                or existing["workflow_run_id"] != workflow_run_id
            ):
                raise ValueError(
                    "A processed result already exists for another workflow execution"
                )

            if raw_item["status"] != "processed":
                raise ValueError("A result exists but the raw item is not processed")

            return existing

        # Only the execution that claimed the raw item may persist.
        if (
            raw_item["status"] != "processing"
            or raw_item["processing_workflow_id"] != workflow_id
            or raw_item["processing_workflow_run_id"] != workflow_run_id
        ):
            raise ValueError("Raw item is not owned by this workflow execution")

        inserted = self.conn.execute(
            """
            INSERT INTO processed_results (
                tenant_id,
                raw_item_id,
                workflow_id,
                workflow_run_id,
                result
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, raw_item_id) DO NOTHING
            RETURNING *
            """,
            (
                self.tenant_id,
                raw_item_id,
                workflow_id,
                workflow_run_id,
                Jsonb(result),
            ),
        ).fetchone()

        if inserted is None:
            raise ValueError(
                "A concurrent workflow execution already persisted a result"
            )

        RawItemRepo(self.conn, self.tenant_id).complete_processing(
            raw_item_id,
            workflow_id,
            workflow_run_id,
        )

        return inserted
