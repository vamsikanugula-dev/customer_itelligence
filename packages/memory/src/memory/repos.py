"""Repository layer: the only place SQL lives. Services never write raw SQL."""

from __future__ import annotations

import builtins
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

Row = dict[str, Any]


class _UnsetType:
    __slots__ = ()


_UNSET = _UnsetType()


class _Repo:
    def __init__(
        self,
        conn: psycopg.Connection[dict[str, Any]],
        tenant_id: UUID | str,
    ) -> None:
        self.conn = conn
        self.tenant_id = str(tenant_id)

    @staticmethod
    def _required_row(row: Row | None) -> Row:
        if row is None:
            raise RuntimeError("Database operation returned no row")
        return row


class AccountRepo(_Repo):
    def upsert_by_crm_id(
        self,
        crm_id: str,
        name: str,
        domain: str | None = None,
        segment_attrs: dict[str, Any] | None = None,
    ) -> Row:
        """Create or update an account using its stable CRM ID."""
        normalized_domain = (
            domain.strip().casefold() or None if domain is not None else None
        )
        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO accounts (
                    tenant_id, crm_id, name, domain, segment_attrs
                )
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, crm_id)
                DO UPDATE SET
                    name = EXCLUDED.name,
                    domain = EXCLUDED.domain,
                    segment_attrs = EXCLUDED.segment_attrs,
                    archived_at = NULL,
                    updated_at = now()
                RETURNING *
                """,
                (
                    self.tenant_id,
                    crm_id,
                    name,
                    normalized_domain,
                    Jsonb(segment_attrs or {}),
                ),
            ).fetchone()
        )

    def archive_by_crm_id(self, crm_id: str) -> Row | None:
        """Soft-delete an account archived in the CRM."""
        return self.conn.execute(
            """
            UPDATE accounts
            SET archived_at = COALESCE(archived_at, now()),
                updated_at = now()
            WHERE tenant_id = %s AND crm_id = %s
            RETURNING *
            """,
            (self.tenant_id, crm_id),
        ).fetchone()

    def get(self, account_id: UUID) -> Row | None:
        return self.conn.execute(
            """
            SELECT *
            FROM accounts
            WHERE tenant_id = %s AND id = %s AND archived_at IS NULL
            """,
            (self.tenant_id, account_id),
        ).fetchone()

    def list(self, limit: int = 100) -> list[Row]:
        if limit < 1:
            raise ValueError("limit must be positive")

        return self.conn.execute(
            """
            SELECT *
            FROM accounts
            WHERE tenant_id = %s AND archived_at IS NULL
            ORDER BY created_at
            LIMIT %s
            """,
            (self.tenant_id, limit),
        ).fetchall()

    def list_all(self) -> builtins.list[Row]:
        return self.conn.execute(
            """
            SELECT *
            FROM accounts
            WHERE tenant_id = %s AND archived_at IS NULL
            ORDER BY created_at
            """,
            (self.tenant_id,),
        ).fetchall()

    def add_alias(
        self,
        account_id: UUID,
        alias_type: str,
        alias_value: str,
        confidence: float,
        source: str,
    ) -> Row:
        """Create a validated, versioned account alias."""
        normalized_type = alias_type.strip()
        normalized_value = alias_value.strip()
        normalized_source = source.strip()

        if not normalized_type:
            raise ValueError("alias_type must not be empty")
        if not normalized_value:
            raise ValueError("alias_value must not be empty")
        if not normalized_source:
            raise ValueError("source must not be empty")
        if not 0 <= confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")

        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO account_aliases (
                    tenant_id, account_id, alias_type, alias_value,
                    confidence, source
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    self.tenant_id,
                    account_id,
                    normalized_type,
                    normalized_value,
                    confidence,
                    normalized_source,
                ),
            ).fetchone()
        )

    def find_by_alias(self, alias_type: str, alias_value: str) -> builtins.list[Row]:
        normalized_type = alias_type.strip()
        normalized_value = alias_value.strip()

        if not normalized_type or not normalized_value:
            return []

        return self.conn.execute(
            """
            SELECT a.*, al.confidence
            FROM account_aliases al
            JOIN accounts a
              ON a.tenant_id = al.tenant_id
             AND a.id = al.account_id
            WHERE al.tenant_id = %s
              AND trim(al.alias_type) = %s
              AND trim(al.alias_value) = %s
              AND al.valid_to IS NULL
              AND a.archived_at IS NULL
            """,
            (self.tenant_id, normalized_type, normalized_value),
        ).fetchall()

    def get_by_crm_id(self, crm_id: str) -> Row | None:
        return self.conn.execute(
            """
            SELECT *
            FROM accounts
            WHERE tenant_id = %s AND crm_id = %s
            """,
            (self.tenant_id, crm_id),
        ).fetchone()

    def find_by_domain(self, domain: str) -> builtins.list[Row]:
        """Find active accounts by exact, normalized corporate domain."""
        normalized_domain = domain.strip().casefold()

        if not normalized_domain:
            return []

        return self.conn.execute(
            """
            SELECT *
            FROM accounts
            WHERE tenant_id = %s
              AND lower(trim(domain)) = %s
              AND archived_at IS NULL
            ORDER BY created_at
            """,
            (self.tenant_id, normalized_domain),
        ).fetchall()


class PersonRepo(_Repo):
    def create(
        self,
        account_id: UUID | None,
        name: str | None,
        email: str | None,
        role: str | None = None,
    ) -> Row:
        normalized_email: str | None = None
        if email is not None:
            normalized_email = email.strip().casefold() or None
        if normalized_email is not None:
            self._lock_normalized_email(normalized_email)
            existing = self._find_by_normalized_email(normalized_email)
            if existing is not None:
                raise ValueError("Person with this email already exists")
        return self._required_row(
            self.conn.execute(
                """INSERT INTO persons (tenant_id, account_id, name, email, role)
                   VALUES (%s,%s,%s,%s,%s) RETURNING *""",
                (self.tenant_id, account_id, name, normalized_email, role),
            ).fetchone()
        )

    def _lock_normalized_email(self, normalized_email: str) -> None:
        self.conn.execute(
            """
            SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))
            """,
            (f"person-email:{self.tenant_id}:{normalized_email}",),
        )

    def _find_by_normalized_email(self, normalized_email: str) -> Row | None:
        return self.conn.execute(
            """
            SELECT *
            FROM persons
            WHERE tenant_id = %s
              AND lower(trim(email)) = %s
            ORDER BY archived_at NULLS FIRST, created_at
            LIMIT 1
            """,
            (self.tenant_id, normalized_email),
        ).fetchone()

    def find_by_email(self, email: str) -> list[Row]:
        normalized_email = email.strip().casefold()
        if not normalized_email:
            return []

        return self.conn.execute(
            """
            SELECT *
            FROM persons
            WHERE tenant_id = %s
              AND lower(trim(email)) = %s
              AND archived_at IS NULL
            """,
            (self.tenant_id, normalized_email),
        ).fetchall()

    def list(self, limit: int = 100) -> list[Row]:
        if limit < 1:
            raise ValueError("limit must be positive")

        return self.conn.execute(
            """
            SELECT *
            FROM persons
            WHERE tenant_id = %s AND archived_at IS NULL
            ORDER BY created_at
            LIMIT %s
            """,
            (self.tenant_id, limit),
        ).fetchall()

    def list_all(self) -> builtins.list[Row]:
        return self.conn.execute(
            """
            SELECT *
            FROM persons
            WHERE tenant_id = %s AND archived_at IS NULL
            ORDER BY created_at
            """,
            (self.tenant_id,),
        ).fetchall()

    def add_alias(
        self,
        person_id: UUID,
        alias_type: str,
        alias_value: str,
        confidence: float,
        source: str,
    ) -> Row:
        normalized_type = alias_type.strip()
        normalized_value = alias_value.strip()
        normalized_source = source.strip()
        if not normalized_type:
            raise ValueError("alias_type must not be empty")
        if not normalized_value:
            raise ValueError("alias_value must not be empty")
        if not normalized_source:
            raise ValueError("source must not be empty")
        if not 0 <= confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")

        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO person_aliases (
                    tenant_id, person_id, alias_type, alias_value,
                    confidence, source
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    self.tenant_id,
                    person_id,
                    normalized_type,
                    normalized_value,
                    confidence,
                    normalized_source,
                ),
            ).fetchone()
        )

    def find_by_alias(self, alias_type: str, alias_value: str) -> builtins.list[Row]:
        return self.conn.execute(
            """
            SELECT p.*, pa.confidence
            FROM person_aliases pa
            JOIN persons p
              ON p.tenant_id = pa.tenant_id
             AND p.id = pa.person_id
            WHERE pa.tenant_id = %s
              AND trim(pa.alias_type) = %s
              AND trim(pa.alias_value) = %s
              AND pa.valid_to IS NULL
              AND p.archived_at IS NULL
            """,
            (self.tenant_id, alias_type.strip(), alias_value.strip()),
        ).fetchall()

    def upsert_by_email(
        self,
        account_id: UUID | None,
        name: str | None,
        email: str,
        role: str | None = None,
    ) -> Row:
        """Create a person or return the existing person for this tenant/email."""
        normalized_email = email.strip().casefold()
        with self.conn.transaction():
            self._lock_normalized_email(normalized_email)
            existing = self._find_by_normalized_email(normalized_email)
            if existing is not None:
                return existing

            return self._required_row(
                self.conn.execute(
                    """
                    INSERT INTO persons (tenant_id, account_id, name, email, role)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, email)
                    WHERE email IS NOT NULL
                    DO UPDATE SET email = EXCLUDED.email
                    RETURNING *
                    """,
                    (self.tenant_id, account_id, name, normalized_email, role),
                ).fetchone()
            )

    def upsert_by_crm_id(
        self,
        crm_id: str,
        account_id: UUID | None,
        name: str | None,
        email: str | None,
        role: str | None = None,
    ) -> Row:
        """Create or update a person using the CRM's stable external ID."""
        normalized_email: str | None = None
        if email is not None:
            normalized_email = email.strip().casefold() or None
        if normalized_email is not None:
            self._lock_normalized_email(normalized_email)
            existing = self._find_by_normalized_email(normalized_email)
            if existing is not None and existing["crm_id"] != crm_id:
                raise ValueError("Person with this email already exists")
        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO persons (
                    tenant_id, crm_id, account_id, name, email, role
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, crm_id)
                WHERE crm_id IS NOT NULL
                DO UPDATE SET
                    account_id = EXCLUDED.account_id,
                    name = EXCLUDED.name,
                    email = EXCLUDED.email,
                    role = EXCLUDED.role,
                    archived_at = NULL,
                    updated_at = now()
                RETURNING *
                """,
                (
                    self.tenant_id,
                    crm_id,
                    account_id,
                    name,
                    normalized_email,
                    role,
                ),
            ).fetchone()
        )

    def archive_by_crm_id(self, crm_id: str) -> Row | None:
        """Soft-delete a person archived in the CRM."""
        return self.conn.execute(
            """
            UPDATE persons
            SET archived_at = COALESCE(archived_at, now()),
                updated_at = now()
            WHERE tenant_id = %s AND crm_id = %s
            RETURNING *
            """,
            (self.tenant_id, crm_id),
        ).fetchone()

    def get_by_crm_id(self, crm_id: str) -> Row | None:
        return self.conn.execute(
            """
            SELECT *
            FROM persons
            WHERE tenant_id = %s AND crm_id = %s
            """,
            (self.tenant_id, crm_id),
        ).fetchone()


class DealRepo(_Repo):
    """Create, update, and archive CRM deals."""

    def upsert_by_crm_id(
        self,
        crm_id: str,
        account_id: UUID | None,
        name: str,
        stage: str | None = None,
        pipeline: str | None = None,
        amount: Decimal | None = None,
        currency: str | None = None,
        close_date: date | None = None,
        properties: dict[str, Any] | None = None,
        archived: bool = False,
    ) -> Row:
        """Create or update a deal using its stable CRM ID."""
        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO deals (
                    tenant_id,
                    crm_id,
                    account_id,
                    name,
                    stage,
                    pipeline,
                    amount,
                    currency,
                    close_date,
                    properties,
                    archived_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    CASE WHEN %s THEN now() ELSE NULL END
                )
                ON CONFLICT (tenant_id, crm_id)
                DO UPDATE SET
                    account_id = EXCLUDED.account_id,
                    name = EXCLUDED.name,
                    stage = EXCLUDED.stage,
                    pipeline = EXCLUDED.pipeline,
                    amount = EXCLUDED.amount,
                    currency = EXCLUDED.currency,
                    close_date = EXCLUDED.close_date,
                    properties = EXCLUDED.properties,
                    archived_at = EXCLUDED.archived_at,
                    updated_at = now()
                RETURNING *
                """,
                (
                    self.tenant_id,
                    crm_id,
                    account_id,
                    name,
                    stage,
                    pipeline,
                    amount,
                    currency,
                    close_date,
                    Jsonb(properties or {}),
                    archived,
                ),
            ).fetchone()
        )

    def archive_by_crm_id(self, crm_id: str) -> Row | None:
        """Soft-delete a deal that was archived in the CRM."""
        return self.conn.execute(
            """
            UPDATE deals
            SET archived_at = COALESCE(archived_at, now()),
                updated_at = now()
            WHERE tenant_id = %s
              AND crm_id = %s
            RETURNING *
            """,
            (self.tenant_id, crm_id),
        ).fetchone()

    def get_by_crm_id(self, crm_id: str) -> Row | None:
        return self.conn.execute(
            """
            SELECT *
            FROM deals
            WHERE tenant_id = %s AND crm_id = %s
            """,
            (self.tenant_id, crm_id),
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
        occurred_at: datetime,
        subject_key_id: UUID | None = None,
        retention_expires_at: datetime | None = None,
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
                occurred_at,
                subject_key_id,
                retention_expires_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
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
                subject_key_id,
                retention_expires_at,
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
        occurred_at: datetime,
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
        """Write one claim per non-empty field into ``claims``.

        Legacy compatibility only: the flat ``evidence`` table is now
        read-only, and the model-supplied ``confidence`` is not persisted as
        a calibrated score.
        """
        from .claims import ClaimsRepo, build_span

        del confidence, identity_confidence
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

        char_start, char_end = quote_span
        claims = ClaimsRepo(self.conn, self.tenant_id)
        first: Row | None = None
        for claim_type, statement in fields.items():
            if statement is None or not statement.strip():
                continue
            span = build_span(
                segment_id=f"legacy:{raw_item_id}:{claim_type}:{char_start}:{char_end}",
                quote=quote,
                text_version=extraction_version,
            )
            # Preserve caller-computed v1 offsets for legacy-shaped input.
            span["char_start"] = char_start
            span["char_end"] = char_end
            row = claims.insert(
                raw_item_id=raw_item_id,
                claim_type=claim_type,
                statement=statement,
                spans=[span],
                account_id=account_id,
                person_id=person_id,
                source_type=source_type,
                occurred_at=occurred_at,
                extraction_version=extraction_version,
                model=model,
                asserted_by="customer",
            )
            if first is None and row is not None:
                first = row
        if not fields:
            raise ValueError("at least one evidence field is required")
        return first

    def for_account(self, account_id: UUID, limit: int = 100) -> list[Row]:
        from .claims import ClaimsRepo

        return ClaimsRepo(self.conn, self.tenant_id).legacy_for_account(
            account_id, limit
        )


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

        self.conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (self.tenant_id,),
        )

        self.conn.execute(
            """
            DELETE FROM tenant_concurrency_leases
            WHERE tenant_id = %s
              AND expires_at <= now()
            """,
            (self.tenant_id,),
        )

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

        active_row = self.conn.execute(
            """
            SELECT count(*) AS total
            FROM tenant_concurrency_leases
            WHERE tenant_id = %s
              AND expires_at > now()
            """,
            (self.tenant_id,),
        ).fetchone()

        if active_row is None:
            raise RuntimeError("Failed to count active concurrency leases")

        active = active_row["total"]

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

        if row is None:
            raise RuntimeError("Failed to count active concurrency leases")

        return int(row["total"])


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


class ConnectorInstallationRepo(_Repo):
    """Manage tenant-scoped CRM connector installations."""

    def create(
        self,
        provider: str,
        external_account_id: str,
        display_name: str,
        credential_ref: str | None = None,
        webhook_secret_ref: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> Row:
        """Register a CRM connector installation."""
        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO connector_installations (
                    tenant_id,
                    provider,
                    external_account_id,
                    display_name,
                    credential_ref,
                    webhook_secret_ref,
                    config
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    self.tenant_id,
                    provider,
                    external_account_id,
                    display_name,
                    credential_ref,
                    webhook_secret_ref,
                    Jsonb(config or {}),
                ),
            ).fetchone()
        )

    def get(self, installation_id: UUID) -> Row | None:
        """Get an installation by its ID."""
        return self.conn.execute(
            """
            SELECT *
            FROM connector_installations
            WHERE tenant_id = %s
              AND id = %s
            """,
            (self.tenant_id, installation_id),
        ).fetchone()

    def update_compliance(
        self,
        installation_id: UUID,
        *,
        terms_version: str,
        legal_basis: str,
        storage_allowed: bool,
        retention_policy: str,
        ai_use_restrictions: list[str],
    ) -> Row | None:
        """Persist connector terms and permitted-use metadata."""
        return self.conn.execute(
            """
            UPDATE connector_installations
            SET terms_version = %s,
                legal_basis = %s,
                storage_allowed = %s,
                retention_policy = %s,
                ai_use_restrictions = %s,
                updated_at = now()
            WHERE tenant_id = %s
              AND id = %s
            RETURNING *
            """,
            (
                terms_version,
                legal_basis,
                storage_allowed,
                retention_policy,
                Jsonb(ai_use_restrictions),
                self.tenant_id,
                installation_id,
            ),
        ).fetchone()

    def get_by_provider_account(
        self,
        provider: str,
        external_account_id: str,
    ) -> Row | None:
        """Find an installation using its provider and external account ID."""
        return self.conn.execute(
            """
            SELECT *
            FROM connector_installations
            WHERE tenant_id = %s
              AND provider = %s
              AND external_account_id = %s
            """,
            (self.tenant_id, provider, external_account_id),
        ).fetchone()

    def upsert_oauth_installation(
        self,
        provider: str,
        external_account_id: str,
        display_name: str,
        credential_ref: str,
        config: dict[str, Any] | None = None,
    ) -> Row:
        """Create or prepare an OAuth installation for token storage.

        Existing disabled installations remain disabled. Other existing
        installations move to reauthorization_required until new tokens
        have been stored successfully.
        """
        row = self.conn.execute(
            """
            INSERT INTO connector_installations (
                tenant_id,
                provider,
                external_account_id,
                display_name,
                status,
                credential_ref,
                config
            )
            VALUES (%s, %s, %s, %s, 'reauthorization_required', %s, %s)
            ON CONFLICT (tenant_id, provider, external_account_id)
            DO UPDATE SET
                display_name = EXCLUDED.display_name,
                credential_ref = EXCLUDED.credential_ref,
                config = EXCLUDED.config,
                status = CASE
                    WHEN connector_installations.status = 'disabled'
                    THEN 'disabled'
                    ELSE 'reauthorization_required'
                END,
                updated_at = now()
            RETURNING *
            """,
            (
                self.tenant_id,
                provider,
                external_account_id,
                display_name,
                credential_ref,
                Jsonb(config or {}),
            ),
        ).fetchone()

        if row is None:
            raise RuntimeError("Could not upsert OAuth installation")

        return row

    def set_status(
        self,
        installation_id: UUID,
        status: str,
    ) -> Row:
        """Update an installation's lifecycle status."""
        row = self.conn.execute(
            """
            UPDATE connector_installations
            SET status = %s,
                updated_at = now()
            WHERE tenant_id = %s
              AND id = %s
            RETURNING *
            """,
            (status, self.tenant_id, installation_id),
        ).fetchone()

        if row is None:
            raise ValueError(f"Connector installation {installation_id} does not exist")

        return row

    def mark_reauthorization_required_if_not_disabled(
        self,
        installation_id: UUID,
    ) -> Row | None:
        """Require reauthorization without overriding a disabled installation."""
        return self.conn.execute(
            """
            UPDATE connector_installations
            SET status = 'reauthorization_required',
                updated_at = now()
            WHERE tenant_id = %s
              AND id = %s
              AND status <> 'disabled'
            RETURNING *
            """,
            (self.tenant_id, installation_id),
        ).fetchone()

    def activate_if_not_disabled(
        self,
        installation_id: UUID,
    ) -> Row | None:
        """Activate an installation unless it has been disabled."""
        return self.conn.execute(
            """
            UPDATE connector_installations
            SET status = 'active',
                updated_at = now()
            WHERE tenant_id = %s
              AND id = %s
              AND status <> 'disabled'
            RETURNING *
            """,
            (self.tenant_id, installation_id),
        ).fetchone()


class ConnectorSyncRepo(_Repo):
    """Manage CRM synchronization state, runs, and checkpoints."""

    def ensure_state(
        self,
        installation_id: UUID,
        object_type: str,
    ) -> Row:
        """Create sync state if it does not already exist."""
        self.conn.execute(
            """
            INSERT INTO connector_sync_state (
                tenant_id, installation_id, object_type
            )
            VALUES (%s, %s, %s)
            ON CONFLICT (tenant_id, installation_id, object_type)
            DO NOTHING
            """,
            (self.tenant_id, installation_id, object_type),
        )
        return self.get_state(installation_id, object_type)

    def get_state(
        self,
        installation_id: UUID,
        object_type: str,
    ) -> Row:
        """Retrieve the saved state for one CRM object type."""
        row = self.conn.execute(
            """
            SELECT *
            FROM connector_sync_state
            WHERE tenant_id = %s
              AND installation_id = %s
              AND object_type = %s
            """,
            (self.tenant_id, installation_id, object_type),
        ).fetchone()

        if row is None:
            raise ValueError("Connector sync state does not exist")

        return row

    def start_run(
        self,
        installation_id: UUID,
        object_type: str,
        sync_type: str,
        cursor_start: dict[str, Any] | None = None,
    ) -> Row:
        """Start a sync run, preventing concurrent runs and enforcing backoff."""
        self.ensure_state(installation_id, object_type)

        state = self.conn.execute(
            """
            SELECT *
            FROM connector_sync_state
            WHERE tenant_id = %s
              AND installation_id = %s
              AND object_type = %s
            FOR UPDATE
            """,
            (self.tenant_id, installation_id, object_type),
        ).fetchone()

        if state is None:
            raise RuntimeError("Connector sync state was not created")

        if state["status"] == "running":
            raise ValueError(f"A sync is already running for {object_type}")

        if state["backoff_until"] is not None:
            backoff_until = state["backoff_until"]

            if backoff_until > datetime.now(UTC):
                raise ValueError(
                    f"Sync for {object_type} is in backoff until "
                    f"{backoff_until.isoformat()}"
                )

        run = self._required_row(
            self.conn.execute(
                """
                INSERT INTO connector_sync_runs (
                    tenant_id,
                    installation_id,
                    object_type,
                    sync_type,
                    status,
                    cursor_start,
                    started_at
                )
                VALUES (%s, %s, %s, %s, 'running', %s, now())
                RETURNING *
                """,
                (
                    self.tenant_id,
                    installation_id,
                    object_type,
                    sync_type,
                    Jsonb(cursor_start) if cursor_start is not None else None,
                ),
            ).fetchone()
        )

        self.conn.execute(
            """
            UPDATE connector_sync_state
            SET status = 'running',
                backoff_until = NULL,
                last_error_code = NULL,
                last_error_message = NULL
            WHERE tenant_id = %s
              AND installation_id = %s
              AND object_type = %s
            """,
            (self.tenant_id, installation_id, object_type),
        )

        return run

    def checkpoint_page(
        self,
        run_id: UUID,
        next_cursor: dict[str, Any] | None,
        has_more: bool,
        records_fetched: int,
        records_created: int,
        records_updated: int,
        records_archived: int,
    ) -> Row:
        """Persist page progress and its cursor in the same transaction."""
        if (
            min(
                records_fetched,
                records_created,
                records_updated,
                records_archived,
            )
            < 0
        ):
            raise ValueError("Record counts cannot be negative")

        run = self.conn.execute(
            """
            SELECT *
            FROM connector_sync_runs
            WHERE tenant_id = %s
              AND id = %s
            FOR UPDATE
            """,
            (self.tenant_id, run_id),
        ).fetchone()

        if run is None:
            raise ValueError(f"Sync run {run_id} does not exist")

        if run["status"] != "running":
            raise ValueError("Cannot checkpoint a sync run that is not running")

        if has_more and next_cursor is None:
            raise ValueError("A next cursor is required when more pages exist")

        cursor_json = Jsonb(next_cursor) if next_cursor is not None else None
        seed_incremental: dict[str, Any] | None = None
        if (
            run["sync_type"] == "backfill"
            and not has_more
            and isinstance(next_cursor, dict)
            and next_cursor.get("started_at") is not None
        ):
            seed_incremental = {
                "mode": "incremental",
                "start_time": int(next_cursor["started_at"]),
            }
        seed_incremental_json = (
            Jsonb(seed_incremental) if seed_incremental is not None else None
        )

        updated_run = self._required_row(
            self.conn.execute(
                """
                UPDATE connector_sync_runs
                SET cursor_end = COALESCE(%s, cursor_end),
                    records_fetched = records_fetched + %s,
                    records_created = records_created + %s,
                    records_updated = records_updated + %s,
                    records_archived = records_archived + %s,
                    status = CASE WHEN %s THEN 'running' ELSE 'succeeded' END,
                    finished_at = CASE WHEN %s THEN NULL ELSE now() END
                WHERE tenant_id = %s
                  AND id = %s
                RETURNING *
                """,
                (
                    cursor_json,
                    records_fetched,
                    records_created,
                    records_updated,
                    records_archived,
                    has_more,
                    has_more,
                    self.tenant_id,
                    run_id,
                ),
            ).fetchone()
        )

        if run["sync_type"] == "backfill":
            self.conn.execute(
                """
                UPDATE connector_sync_state
                SET backfill_cursor = %s,
                    backfill_completed_at =
                        CASE WHEN %s THEN NULL ELSE now() END,
                    incremental_cursor = CASE
                        WHEN NOT %s AND incremental_cursor IS NULL
                             AND %s::jsonb IS NOT NULL
                        THEN %s::jsonb
                        ELSE incremental_cursor
                    END,
                    status = CASE WHEN %s THEN 'running' ELSE 'idle' END,
                    last_synced_at = CASE WHEN %s THEN last_synced_at ELSE now() END,
                    consecutive_failures = CASE
                        WHEN %s THEN consecutive_failures
                        ELSE 0
                    END
                WHERE tenant_id = %s
                  AND installation_id = %s
                  AND object_type = %s
                """,
                (
                    cursor_json if has_more else None,
                    has_more,
                    has_more,
                    seed_incremental_json,
                    seed_incremental_json,
                    has_more,
                    has_more,
                    has_more,
                    self.tenant_id,
                    run["installation_id"],
                    run["object_type"],
                ),
            )
        elif run["sync_type"] == "incremental":
            self.conn.execute(
                """
                UPDATE connector_sync_state
                SET incremental_cursor = COALESCE(%s, incremental_cursor),
                    status = CASE WHEN %s THEN 'running' ELSE 'idle' END,
                    last_synced_at = CASE WHEN %s THEN last_synced_at ELSE now() END,
                    consecutive_failures = CASE
                        WHEN %s THEN consecutive_failures
                        ELSE 0
                    END
                WHERE tenant_id = %s
                  AND installation_id = %s
                  AND object_type = %s
                """,
                (
                    cursor_json,
                    has_more,
                    has_more,
                    has_more,
                    self.tenant_id,
                    run["installation_id"],
                    run["object_type"],
                ),
            )
        else:
            self.conn.execute(
                """
                UPDATE connector_sync_state
                SET status = CASE WHEN %s THEN 'running' ELSE 'idle' END,
                    last_synced_at = CASE WHEN %s THEN last_synced_at ELSE now() END,
                    consecutive_failures = CASE
                        WHEN %s THEN consecutive_failures
                        ELSE 0
                    END
                WHERE tenant_id = %s
                  AND installation_id = %s
                  AND object_type = %s
                """,
                (
                    has_more,
                    has_more,
                    has_more,
                    self.tenant_id,
                    run["installation_id"],
                    run["object_type"],
                ),
            )

        return updated_run

    def fail_run(
        self,
        run_id: UUID,
        error_code: str,
        error_message: str,
    ) -> Row:
        """Mark a run as failed and schedule exponential backoff."""
        run = self.conn.execute(
            """
            UPDATE connector_sync_runs
            SET status = 'failed',
                error_code = %s,
                error_message = %s,
                finished_at = now()
            WHERE tenant_id = %s
              AND id = %s
              AND status = 'running'
            RETURNING *
            """,
            (error_code, error_message, self.tenant_id, run_id),
        ).fetchone()

        if run is None:
            raise ValueError(f"Running sync run {run_id} does not exist")

        self.conn.execute(
            """
            UPDATE connector_sync_state
            SET status = 'backoff',
                consecutive_failures = consecutive_failures + 1,
                backoff_until = now() + (
                    LEAST(
                        3600,
                        30 * POWER(
                            2,
                            LEAST(consecutive_failures, 7)
                        )
                    ) * INTERVAL '1 second'
                ),
                last_error_code = %s,
                last_error_message = %s
            WHERE tenant_id = %s
              AND installation_id = %s
              AND object_type = %s
            """,
            (
                error_code,
                error_message,
                self.tenant_id,
                run["installation_id"],
                run["object_type"],
            ),
        )

        return run


class ConnectorWebhookEventRepo(_Repo):
    """Manage durable, tenant-scoped connector webhook events."""

    def register_event(
        self,
        installation_id: UUID,
        event_key: str,
        payload: dict[str, Any],
        event_type: str | None = None,
        object_type: str | None = None,
        external_id: str | None = None,
    ) -> Row | None:
        """Persist an event once; return None for duplicate deliveries."""
        if not isinstance(event_key, str) or not event_key.strip():
            raise ValueError("Webhook event key must be a non-empty string")

        inserted = self.conn.execute(
            """
            INSERT INTO connector_webhook_events (
                tenant_id,
                installation_id,
                event_key,
                event_type,
                object_type,
                external_id,
                payload
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (
                tenant_id,
                installation_id,
                event_key
            ) DO NOTHING
            RETURNING *
            """,
            (
                self.tenant_id,
                installation_id,
                event_key,
                event_type,
                object_type,
                external_id,
                Jsonb(payload),
            ),
        ).fetchone()

        return inserted

    def get(self, event_id: UUID) -> Row | None:
        """Retrieve one webhook event."""
        return self.conn.execute(
            """
            SELECT *
            FROM connector_webhook_events
            WHERE tenant_id = %s
              AND id = %s
            """,
            (self.tenant_id, event_id),
        ).fetchone()

    def claim_next(
        self,
        installation_id: UUID,
    ) -> Row | None:
        """Atomically claim the next eligible event."""
        return self.conn.execute(
            """
            WITH candidate AS (
                SELECT id
                FROM connector_webhook_events
                WHERE tenant_id = %s
                  AND installation_id = %s
                  AND status IN ('pending', 'failed')
                  AND next_attempt_at <= now()
                ORDER BY received_at, id
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE connector_webhook_events AS event
            SET status = 'processing',
                attempts = event.attempts + 1,
                processing_started_at = now(),
                last_error = NULL
            FROM candidate
            WHERE event.tenant_id = %s
              AND event.id = candidate.id
            RETURNING event.*
            """,
            (
                self.tenant_id,
                installation_id,
                self.tenant_id,
            ),
        ).fetchone()

    def mark_processed(self, event_id: UUID) -> Row:
        """Mark a claimed event as successfully processed."""
        row = self.conn.execute(
            """
            UPDATE connector_webhook_events
            SET status = 'processed',
                processed_at = now(),
                processing_started_at = NULL,
                last_error = NULL
            WHERE tenant_id = %s
              AND id = %s
              AND status = 'processing'
            RETURNING *
            """,
            (self.tenant_id, event_id),
        ).fetchone()

        if row is None:
            raise ValueError(f"Processing webhook event {event_id} does not exist")

        return row

    def mark_blocked(self, event_id: UUID, reason: str) -> Row:
        """Close an event that policy blocks; do not schedule a retry."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Blocked reason must be a non-empty string")

        row = self.conn.execute(
            """
            UPDATE connector_webhook_events
            SET status = 'processed',
                processed_at = now(),
                processing_started_at = NULL,
                last_error = %s
            WHERE tenant_id = %s
              AND id = %s
              AND status = 'processing'
            RETURNING *
            """,
            (reason, self.tenant_id, event_id),
        ).fetchone()

        if row is None:
            raise ValueError(f"Processing webhook event {event_id} does not exist")

        return row

    def mark_failed(
        self,
        event_id: UUID,
        error_message: str,
        retry_delay_seconds: int = 30,
    ) -> Row:
        """Record a processing failure and schedule its next attempt."""
        if not isinstance(error_message, str) or not error_message.strip():
            raise ValueError("Error message must be a non-empty string")

        if retry_delay_seconds < 0:
            raise ValueError("Retry delay cannot be negative")

        row = self.conn.execute(
            """
            UPDATE connector_webhook_events
            SET status = 'failed',
                processing_started_at = NULL,
                last_error = %s,
                next_attempt_at = now() + (
                    %s * INTERVAL '1 second'
                )
            WHERE tenant_id = %s
              AND id = %s
              AND status = 'processing'
            RETURNING *
            """,
            (
                error_message,
                retry_delay_seconds,
                self.tenant_id,
                event_id,
            ),
        ).fetchone()

        if row is None:
            raise ValueError(f"Processing webhook event {event_id} does not exist")

        return row

    def recover_stale(
        self,
        stale_after_seconds: int = 300,
    ) -> int:
        """Return abandoned processing events to the retry queue."""
        if stale_after_seconds <= 0:
            raise ValueError("Stale timeout must be positive")

        result = self.conn.execute(
            """
            UPDATE connector_webhook_events
            SET status = 'failed',
                processing_started_at = NULL,
                last_error = 'Processing lease expired',
                next_attempt_at = now()
            WHERE tenant_id = %s
              AND status = 'processing'
              AND processing_started_at <
                  now() - (%s * INTERVAL '1 second')
            """,
            (self.tenant_id, stale_after_seconds),
        )

        return result.rowcount


class IdentityDecisionRepo(_Repo):
    """Persist append-only identity resolution decisions."""

    def record_decision(
        self,
        evidence_id: UUID,
        entity_type: str,
        method: str,
        outcome: str,
        confidence: float,
        rationale: dict[str, Any],
        resolver_version: str,
        model: str | None = None,
    ) -> Row:
        """Record one identity resolution decision."""
        if entity_type not in {"account", "person"}:
            raise ValueError("Invalid entity_type")

        if method not in {"deterministic", "fuzzy", "llm", "manual"}:
            raise ValueError("Invalid resolution method")

        if outcome not in {"linked", "review", "rejected"}:
            raise ValueError("Invalid decision outcome")

        if not 0 <= confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")

        if not resolver_version.strip():
            raise ValueError("resolver_version must not be empty")

        if not isinstance(rationale, dict):
            raise ValueError("rationale must be a dictionary")

        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO identity_resolution_decisions (
                    tenant_id,
                    evidence_id,
                    entity_type,
                    method,
                    outcome,
                    confidence,
                    rationale,
                    model,
                    resolver_version
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    self.tenant_id,
                    evidence_id,
                    entity_type,
                    method,
                    outcome,
                    confidence,
                    Jsonb(rationale),
                    model,
                    resolver_version.strip(),
                ),
            ).fetchone()
        )


class IdentityLinkRepo(_Repo):
    """Manage versioned identity links without deleting history."""

    def lock_evidence(self, evidence_id: UUID) -> None:
        self.conn.execute(
            """
            SELECT pg_advisory_xact_lock(
                hashtextextended(%s, 0)
            )
            """,
            (f"{self.tenant_id}:{evidence_id}",),
        )

    def lock_evidence_ids(self, evidence_ids: Iterable[UUID]) -> None:
        for evidence_id in sorted({str(item) for item in evidence_ids}):
            self.conn.execute(
                """
                SELECT pg_advisory_xact_lock(
                    hashtextextended(%s, 0)
                )
                """,
                (f"{self.tenant_id}:{evidence_id}",),
            )

    def create_link(
        self,
        evidence_id: UUID,
        decision_id: UUID,
        confidence: float,
        account_id: UUID | None = None,
        person_id: UUID | None = None,
    ) -> Row:
        """Create a new version of an evidence-to-entity link."""
        if (account_id is None) == (person_id is None):
            raise ValueError("Exactly one of account_id or person_id must be provided")

        if not 0 <= confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")

        with self.conn.transaction():
            self.lock_evidence(evidence_id)

            current = self.conn.execute(
                """
                SELECT *
                FROM identity_links
                WHERE tenant_id = %s
                AND evidence_id = %s
                AND valid_to IS NULL
                FOR UPDATE
                """,
                (self.tenant_id, evidence_id),
            ).fetchone()

            version = 1
            valid_from: datetime | None = None

            if current is not None:
                version = int(current["version"]) + 1

                closed = self._required_row(
                    self.conn.execute(
                        """
                        UPDATE identity_links
                        SET valid_to = GREATEST(
                            clock_timestamp(),
                            valid_from + INTERVAL '1 microsecond'
                        )
                        WHERE tenant_id = %s
                        AND id = %s
                        AND valid_to IS NULL
                        RETURNING valid_to
                        """,
                        (self.tenant_id, current["id"]),
                    ).fetchone()
                )
                valid_from = closed["valid_to"]

            return self._required_row(
                self.conn.execute(
                    """
                    INSERT INTO identity_links (
                        tenant_id,
                        evidence_id,
                        account_id,
                        person_id,
                        decision_id,
                        version,
                        confidence,
                        valid_from
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        COALESCE(%s, now())
                    )
                    RETURNING *
                    """,
                    (
                        self.tenant_id,
                        evidence_id,
                        account_id,
                        person_id,
                        decision_id,
                        version,
                        confidence,
                        valid_from,
                    ),
                ).fetchone()
            )

    def get_current_by_evidence(self, evidence_id: UUID) -> Row | None:
        """Return the current active link for an evidence item."""
        return self.conn.execute(
            """
            SELECT *
            FROM identity_links
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND valid_to IS NULL
            """,
            (self.tenant_id, evidence_id),
        ).fetchone()


class IdentityReviewRepo(_Repo):
    """Manage identity resolution cases requiring human review."""

    def get_open_by_evidence(self, evidence_id: UUID) -> Row | None:
        return self.conn.execute(
            """
            SELECT *
            FROM identity_review_queue
            WHERE tenant_id = %s
              AND evidence_id = %s
              AND status IN ('pending', 'in_review')
            ORDER BY created_at
            LIMIT 1
            """,
            (self.tenant_id, evidence_id),
        ).fetchone()

    def create_review(
        self,
        evidence_id: UUID,
        reason: str,
        candidate_entities: list[dict[str, Any]],
        decision_id: UUID | None = None,
    ) -> Row:
        """Create or refresh the open identity review case."""
        if not reason.strip():
            raise ValueError("reason must not be empty")

        if not isinstance(candidate_entities, list):
            raise ValueError("candidate_entities must be a list")

        with self.conn.transaction():
            self.conn.execute(
                """
                SELECT pg_advisory_xact_lock(
                    hashtextextended(%s, 0)
                )
                """,
                (f"identity-review:{self.tenant_id}:{evidence_id}",),
            )
            existing = self.get_open_by_evidence(evidence_id)

            if existing is not None:
                refreshed = self.conn.execute(
                    """
                    UPDATE identity_review_queue
                    SET decision_id = COALESCE(%s, decision_id),
                        reason = %s,
                        candidate_entities = %s,
                        updated_at = now()
                    WHERE tenant_id = %s
                      AND id = %s
                      AND status IN ('pending', 'in_review')
                    RETURNING *
                    """,
                    (
                        decision_id,
                        reason.strip(),
                        Jsonb(candidate_entities),
                        self.tenant_id,
                        existing["id"],
                    ),
                ).fetchone()
                if refreshed is not None:
                    return refreshed

            return self._required_row(
                self.conn.execute(
                    """
                    INSERT INTO identity_review_queue (
                        tenant_id,
                        evidence_id,
                        decision_id,
                        reason,
                        candidate_entities
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        self.tenant_id,
                        evidence_id,
                        decision_id,
                        reason.strip(),
                        Jsonb(candidate_entities),
                    ),
                ).fetchone()
            )

    def get_pending(self, limit: int = 100) -> list[Row]:
        """Return pending and in-review cases, oldest first."""
        if limit <= 0:
            raise ValueError("limit must be positive")

        return self.conn.execute(
            """
            SELECT *
            FROM identity_review_queue
            WHERE tenant_id = %s
              AND status IN ('pending', 'in_review')
            ORDER BY created_at
            LIMIT %s
            """,
            (self.tenant_id, limit),
        ).fetchall()

    def update_status(
        self,
        review_id: UUID,
        status: str,
        resolution: dict[str, Any] | None | _UnsetType = _UNSET,
        assigned_to: UUID | None | _UnsetType = _UNSET,
    ) -> Row:
        """Update a review case, preserving fields that were not supplied."""
        if status not in {
            "pending",
            "in_review",
            "resolved",
            "dismissed",
        }:
            raise ValueError("Invalid review status")

        assignments = [
            "status = %s",
            "updated_at = now()",
            "resolved_at = CASE "
            "WHEN %s IN ('resolved', 'dismissed') THEN now() ELSE NULL END",
        ]
        values: list[Any] = [status, status]

        if not isinstance(resolution, _UnsetType):
            assignments.append("resolution = %s")
            values.append(Jsonb(resolution) if resolution is not None else None)

        if not isinstance(assigned_to, _UnsetType):
            assignments.append("assigned_to = %s")
            values.append(assigned_to)

        values.extend((self.tenant_id, review_id))
        return self._required_row(
            self.conn.execute(
                f"""
                UPDATE identity_review_queue
                SET {", ".join(assignments)}
                WHERE tenant_id = %s
                  AND id = %s
                RETURNING *
                """,
                values,
            ).fetchone()
        )


class IdentityMergeRepo(_Repo):
    """Record auditable account and person merge/split operations."""

    def record_event(
        self,
        entity_type: str,
        operation: str,
        reason: str,
        source_account_id: UUID | None = None,
        target_account_id: UUID | None = None,
        source_person_id: UUID | None = None,
        target_person_id: UUID | None = None,
        performed_by: UUID | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Row:
        """Record one identity merge or split event."""
        if entity_type not in {"account", "person"}:
            raise ValueError("Invalid entity_type")

        if operation not in {"merge", "split"}:
            raise ValueError("Invalid operation")

        if not reason.strip():
            raise ValueError("reason must not be empty")

        if entity_type == "account":
            if source_account_id is None or source_person_id is not None:
                raise ValueError("Account events require source_account_id only")

            if target_person_id is not None:
                raise ValueError("Account events cannot have target_person_id")

            if operation == "merge" and target_account_id is None:
                raise ValueError("Account merge requires target_account_id")

            if target_account_id is not None and target_account_id == source_account_id:
                raise ValueError("Source and target accounts must differ")

        else:
            if source_person_id is None or source_account_id is not None:
                raise ValueError("Person events require source_person_id only")

            if target_account_id is not None:
                raise ValueError("Person events cannot have target_account_id")

            if operation == "merge" and target_person_id is None:
                raise ValueError("Person merge requires target_person_id")

            if target_person_id is not None and target_person_id == source_person_id:
                raise ValueError("Source and target persons must differ")

        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO identity_merge_events (
                    tenant_id,
                    entity_type,
                    operation,
                    source_account_id,
                    target_account_id,
                    source_person_id,
                    target_person_id,
                    reason,
                    metadata,
                    performed_by
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    self.tenant_id,
                    entity_type,
                    operation,
                    source_account_id,
                    target_account_id,
                    source_person_id,
                    target_person_id,
                    reason.strip(),
                    Jsonb(metadata or {}),
                    performed_by,
                ),
            ).fetchone()
        )


_NIL_UUID = "00000000-0000-0000-0000-000000000000"


class TicketSegmentRepo(_Repo):
    """Store append-only versioned ticket text segments."""

    def insert(
        self,
        *,
        raw_item_id: UUID,
        segment_id: str,
        thread_key: str | None,
        message_index: int,
        channel: str | None,
        author_role: str | None,
        occurred_at: datetime | None,
        text_version: str,
        cleaning_version: str,
        redaction_policy_version: str,
        raw_char_start: int,
        raw_char_end: int,
        cleaned_text: str,
        redacted_text: str,
        offset_map: list[dict[str, Any]],
        content_hash: str,
    ) -> Row | None:
        inserted = self.conn.execute(
            """
            INSERT INTO ticket_segments (
                tenant_id, raw_item_id, segment_id, thread_key, message_index,
                channel, author_role, occurred_at, text_version,
                cleaning_version, redaction_policy_version, raw_char_start,
                raw_char_end, cleaned_text, redacted_text, offset_map,
                content_hash
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s
            )
            ON CONFLICT (tenant_id, raw_item_id, segment_id) DO NOTHING
            RETURNING *
            """,
            (
                self.tenant_id,
                raw_item_id,
                segment_id,
                thread_key,
                message_index,
                channel,
                author_role,
                occurred_at,
                text_version,
                cleaning_version,
                redaction_policy_version,
                raw_char_start,
                raw_char_end,
                cleaned_text,
                redacted_text,
                Jsonb(offset_map),
                content_hash,
            ),
        ).fetchone()
        if inserted is not None:
            return inserted
        return self.get_by_segment_id(raw_item_id, segment_id)

    def get_by_segment_id(self, raw_item_id: UUID, segment_id: str) -> Row | None:
        return self.conn.execute(
            """
            SELECT * FROM ticket_segments
            WHERE tenant_id = %s AND raw_item_id = %s AND segment_id = %s
            """,
            (self.tenant_id, raw_item_id, segment_id),
        ).fetchone()

    def list_for_raw_item(self, raw_item_id: UUID) -> list[Row]:
        return self.conn.execute(
            """
            SELECT * FROM ticket_segments
            WHERE tenant_id = %s AND raw_item_id = %s
            ORDER BY message_index, created_at
            """,
            (self.tenant_id, raw_item_id),
        ).fetchall()


class UnderstandingSettingsRepo(_Repo):
    """Read and update per-tenant redaction and pipeline policy."""

    def get_or_create(self) -> Row:
        self.conn.execute(
            """
            INSERT INTO tenant_understanding_settings (tenant_id)
            VALUES (%s)
            ON CONFLICT (tenant_id) DO NOTHING
            """,
            (self.tenant_id,),
        )
        row = self.conn.execute(
            "SELECT * FROM tenant_understanding_settings WHERE tenant_id = %s",
            (self.tenant_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("Failed to load tenant understanding settings")
        return row

    def update(
        self,
        *,
        redaction_enabled: bool | None = None,
        redaction_categories: list[str] | None = None,
        partial_support_policy: str | None = None,
        unsupported_policy: str | None = None,
        relevance_model: str | None = None,
        extraction_model: str | None = None,
        support_model: str | None = None,
        max_prompt_tokens: int | None = None,
    ) -> Row:
        row = self.get_or_create()
        updates = {
            "redaction_enabled": redaction_enabled,
            "redaction_categories": redaction_categories,
            "partial_support_policy": partial_support_policy,
            "unsupported_policy": unsupported_policy,
            "relevance_model": relevance_model,
            "extraction_model": extraction_model,
            "support_model": support_model,
            "max_prompt_tokens": max_prompt_tokens,
        }
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in updates.items():
            if value is None:
                continue
            assignments.append(f"{key} = %s")
            values.append(Jsonb(value) if key == "redaction_categories" else value)
        if not assignments:
            return row
        assignments.append("updated_at = now()")
        values.append(self.tenant_id)
        updated = self.conn.execute(
            f"UPDATE tenant_understanding_settings SET {', '.join(assignments)} "
            "WHERE tenant_id = %s RETURNING *",
            values,
        ).fetchone()
        if updated is None:
            raise RuntimeError("Failed to update tenant understanding settings")
        return updated


class TicketRelevanceRepo(_Repo):
    """Persist one relevance decision per raw item."""

    def record(
        self,
        *,
        raw_item_id: UUID,
        decision: str,
        method: str,
        score: float,
        reason: str,
        model: str | None,
        source_type: str | None,
    ) -> Row:
        if decision not in ("feedback", "noise"):
            raise ValueError("Invalid relevance decision")
        if method not in ("rule", "model", "fallback"):
            raise ValueError("Invalid relevance method")
        if not 0.0 <= score <= 1.0:
            raise ValueError("Relevance score must be between 0 and 1")
        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO ticket_relevance_results (
                    tenant_id, raw_item_id, decision, method, score, reason,
                    model, source_type
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, raw_item_id)
                DO UPDATE SET
                    decision = EXCLUDED.decision,
                    method = EXCLUDED.method,
                    score = EXCLUDED.score,
                    reason = EXCLUDED.reason,
                    model = EXCLUDED.model,
                    source_type = EXCLUDED.source_type
                RETURNING *
                """,
                (
                    self.tenant_id,
                    raw_item_id,
                    decision,
                    method,
                    score,
                    reason,
                    model,
                    source_type,
                ),
            ).fetchone()
        )

    def get(self, raw_item_id: UUID) -> Row | None:
        return self.conn.execute(
            "SELECT * FROM ticket_relevance_results "
            "WHERE tenant_id = %s AND raw_item_id = %s",
            (self.tenant_id, raw_item_id),
        ).fetchone()


class UnderstandingMetricsRepo(_Repo):
    """Record per-stage tokens, latency, and cost."""

    def record(
        self,
        *,
        task: str,
        model: str | None,
        item_count: int = 1,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: float = 0.0,
        cost_usd: float = 0.0,
        metadata: dict[str, Any] | None = None,
    ) -> Row:
        if task not in ("relevance", "extraction", "support", "relevance_eval"):
            raise ValueError("Invalid understanding metric task")
        if item_count < 0 or input_tokens < 0 or output_tokens < 0 or latency_ms < 0:
            raise ValueError("Metric counts and latency cannot be negative")
        if cost_usd < 0:
            raise ValueError("Metric cost cannot be negative")
        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO understanding_metric_events (
                    tenant_id, task, model, item_count, input_tokens,
                    output_tokens, latency_ms, cost_usd, metadata
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    self.tenant_id,
                    task,
                    model,
                    item_count,
                    input_tokens,
                    output_tokens,
                    latency_ms,
                    cost_usd,
                    Jsonb(metadata or {}),
                ),
            ).fetchone()
        )

    def summary(self, task: str | None = None) -> dict[str, Any]:
        params: list[Any] = [self.tenant_id]
        task_filter = ""
        if task is not None:
            task_filter = "AND task = %s"
            params.append(task)
        row = self.conn.execute(
            f"""
            SELECT coalesce(sum(item_count), 0) AS items,
                   coalesce(sum(input_tokens), 0) AS input_tokens,
                   coalesce(sum(output_tokens), 0) AS output_tokens,
                   coalesce(sum(cost_usd), 0) AS total_cost_usd,
                   coalesce(sum(latency_ms), 0) AS total_latency_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
                       AS p95_latency_ms
            FROM understanding_metric_events
            WHERE tenant_id = %s {task_filter}
            """,
            params,
        ).fetchone()
        if row is None:
            raise RuntimeError("Failed to summarize understanding metrics")
        items = int(row["items"])
        total_cost = float(row["total_cost_usd"])
        total_latency = float(row["total_latency_ms"])
        return {
            "task": task,
            "items": items,
            "input_tokens": int(row["input_tokens"]),
            "output_tokens": int(row["output_tokens"]),
            "total_cost_usd": total_cost,
            "cost_per_1000_usd": (total_cost / items * 1000) if items else None,
            "p95_latency_ms": (
                float(row["p95_latency_ms"])
                if row["p95_latency_ms"] is not None
                else None
            ),
            "items_per_second": (
                items / (total_latency / 1000) if total_latency > 0 else None
            ),
        }


class UnderstandingFailureRepo(_Repo):
    """Log failure taxonomy events (P-306)."""

    def record(
        self,
        *,
        raw_item_id: UUID | None,
        claim_id: UUID | None,
        segment_id: str | None,
        error_code: str,
        detector: str,
        detail: dict[str, Any] | None = None,
    ) -> Row:
        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO understanding_failure_events (
                    tenant_id, raw_item_id, claim_id, segment_id, error_code,
                    detector, detail
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    self.tenant_id,
                    raw_item_id,
                    claim_id,
                    segment_id,
                    error_code,
                    detector,
                    Jsonb(detail or {}),
                ),
            ).fetchone()
        )

    def record_once(
        self,
        *,
        raw_item_id: UUID | None,
        claim_id: UUID | None,
        segment_id: str | None,
        error_code: str,
        detector: str,
        detail: dict[str, Any] | None = None,
    ) -> Row | None:
        lock_key = "|".join(
            [
                "failure-event",
                str(self.tenant_id),
                str(raw_item_id or ""),
                str(claim_id or ""),
                str(segment_id or ""),
                error_code,
                detector,
            ]
        )
        self.conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (lock_key,),
        )
        existing = self.conn.execute(
            """
            SELECT * FROM understanding_failure_events
            WHERE tenant_id = %s
              AND coalesce(raw_item_id, %s::uuid)
                  = coalesce(%s::uuid, %s::uuid)
              AND coalesce(claim_id, %s::uuid)
                  = coalesce(%s::uuid, %s::uuid)
              AND coalesce(segment_id, '') = coalesce(%s, '')
              AND error_code = %s
              AND detector = %s
            LIMIT 1
            """,
            (
                self.tenant_id,
                _NIL_UUID,
                raw_item_id,
                _NIL_UUID,
                _NIL_UUID,
                claim_id,
                _NIL_UUID,
                segment_id,
                error_code,
                detector,
            ),
        ).fetchone()
        if existing is not None:
            return existing
        return self.record(
            raw_item_id=raw_item_id,
            claim_id=claim_id,
            segment_id=segment_id,
            error_code=error_code,
            detector=detector,
            detail=detail,
        )

    def list_for_raw_item(self, raw_item_id: UUID) -> list[Row]:
        return self.conn.execute(
            """
            SELECT * FROM understanding_failure_events
            WHERE tenant_id = %s AND raw_item_id = %s
            ORDER BY created_at, id
            """,
            (self.tenant_id, raw_item_id),
        ).fetchall()


class TicketContentDedupeRepo(_Repo):
    """Deduplicate the same ticket content across channels per tenant."""

    def lock_content_hash(self, content_hash: str) -> None:
        self.conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"ticket-content:{self.tenant_id}:{content_hash}",),
        )

    def get_by_hash(self, content_hash: str) -> Row | None:
        return self.conn.execute(
            "SELECT * FROM ticket_content_dedupe "
            "WHERE tenant_id = %s AND content_hash = %s",
            (self.tenant_id, content_hash),
        ).fetchone()

    def record(
        self,
        *,
        content_hash: str,
        raw_item_id: UUID,
        source_type: str,
        source_id: str,
    ) -> Row | None:
        return self.conn.execute(
            """
            INSERT INTO ticket_content_dedupe (
                tenant_id, content_hash, raw_item_id, source_type, source_id
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, content_hash) DO NOTHING
            RETURNING *
            """,
            (self.tenant_id, content_hash, raw_item_id, source_type, source_id),
        ).fetchone()


class ReviewTaskRepo(_Repo):
    """Create support-review tasks idempotently for flagged claims."""

    def create_once(
        self,
        *,
        kind: str,
        target_type: str,
        target_id: UUID,
        payload: dict[str, Any],
    ) -> Row:
        lock_key = "|".join(
            [
                "review-task",
                str(self.tenant_id),
                kind,
                target_type,
                str(target_id),
            ]
        )
        self.conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (lock_key,),
        )
        existing = self.conn.execute(
            """
            SELECT * FROM review_tasks
            WHERE tenant_id = %s
              AND kind = %s
              AND target_type = %s
              AND target_id = %s
              AND status IN ('pending', 'in_review')
            LIMIT 1
            """,
            (self.tenant_id, kind, target_type, target_id),
        ).fetchone()
        if existing is not None:
            return existing
        return self._required_row(
            self.conn.execute(
                """
                INSERT INTO review_tasks (
                    tenant_id, kind, target_type, target_id, payload
                )
                VALUES (%s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    self.tenant_id,
                    kind,
                    target_type,
                    target_id,
                    Jsonb(payload),
                ),
            ).fetchone()
        )
