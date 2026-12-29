import json
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from memory import (
    AccountRepo,
    ConnectorInstallationRepo,
    ConnectorSyncRepo,
    Database,
    DealRepo,
    PersonRepo,
    S3RawStore,
    ingest_raw_item,
    tenant_tx,
)

from connectors.base import Connector
from connectors.models import (
    CRMRecord,
    ObjectType,
    SyncCursor,
    SyncResult,
)


class SyncService:
    """Run tenant-scoped, resumable CRM synchronization."""

    def __init__(self, db: Database, store: S3RawStore) -> None:
        self.db = db
        self.store = store

    def run(
        self,
        connector: Connector,
        tenant_id: UUID,
        installation_id: UUID,
        object_type: ObjectType,
        sync_type: str = "backfill",
    ) -> SyncResult:
        if sync_type not in {"backfill", "incremental"}:
            raise ValueError("sync_type must be backfill or incremental")

        compliance = connector.compliance
        if not compliance.storage_allowed:
            raise PermissionError(
                f"Source '{type(connector).__name__}' terms prohibit "
                "persistence (storage_allowed=false); sync is blocked."
            )

        # Load the saved cursor and start a durable sync run.
        with tenant_tx(self.db, tenant_id) as conn:
            ConnectorInstallationRepo(conn, tenant_id).update_compliance(
                installation_id,
                terms_version=compliance.terms_version,
                legal_basis=compliance.legal_basis,
                storage_allowed=compliance.storage_allowed,
                retention_policy=compliance.retention_policy,
                ai_use_restrictions=list(compliance.ai_use_restrictions),
            )
            repo = ConnectorSyncRepo(conn, tenant_id)
            repo.ensure_state(installation_id, object_type)
            state = repo.get_state(installation_id, object_type)

            cursor_data = (
                state["backfill_cursor"]
                if sync_type == "backfill"
                else state["incremental_cursor"]
            )

            cursor = SyncCursor(dict(cursor_data)) if cursor_data is not None else None

            run = repo.start_run(
                installation_id=installation_id,
                object_type=object_type,
                sync_type=sync_type,
                cursor_start=cursor.to_dict() if cursor else None,
            )
            run_id = run["id"]

        records_seen = 0
        records_created = 0
        records_updated = 0
        records_archived = 0
        last_cursor = cursor

        try:
            connector.authorize()

            while True:
                if sync_type == "backfill":
                    page = connector.backfill(object_type, cursor)
                else:
                    page = connector.incremental_sync(object_type, cursor)

                if page.has_more and page.next_cursor is None:
                    raise ValueError(
                        "Connector returned has_more=True without a next cursor"
                    )

                page_created = 0
                page_updated = 0
                page_archived = 0

                # Mapping, raw-item registration, and checkpoint share
                # one transaction. A failure rolls back the entire page.
                with tenant_tx(self.db, tenant_id) as conn:
                    accounts = AccountRepo(conn, tenant_id)
                    persons = PersonRepo(conn, tenant_id)
                    deals = DealRepo(conn, tenant_id)

                    for record in page.records:
                        if record.object_type != object_type:
                            raise ValueError(
                                f"Expected {object_type}, got {record.object_type}"
                            )

                        created, updated, archived = self._process_record(
                            conn=conn,
                            tenant_id=tenant_id,
                            record=record,
                            accounts=accounts,
                            persons=persons,
                            deals=deals,
                        )
                        page_created += created
                        page_updated += updated
                        page_archived += archived

                    ConnectorSyncRepo(conn, tenant_id).checkpoint_page(
                        run_id=run_id,
                        next_cursor=(
                            page.next_cursor.to_dict()
                            if page.next_cursor is not None
                            else None
                        ),
                        has_more=page.has_more,
                        records_fetched=len(page.records),
                        records_created=page_created,
                        records_updated=page_updated,
                        records_archived=page_archived,
                    )

                records_seen += len(page.records)
                records_created += page_created
                records_updated += page_updated
                records_archived += page_archived
                last_cursor = page.next_cursor

                if not page.has_more:
                    break

                cursor = page.next_cursor

        except Exception as exc:
            try:
                with tenant_tx(self.db, tenant_id) as conn:
                    ConnectorSyncRepo(conn, tenant_id).fail_run(
                        run_id=run_id,
                        error_code=type(exc).__name__,
                        error_message=str(exc)[:2000],
                    )
            except Exception as failure_error:
                exc.add_note(
                    f"Additionally, recording the failed sync run failed: "
                    f"{failure_error}"
                )

            if getattr(exc, "requires_reauthorization", False):
                try:
                    with tenant_tx(self.db, tenant_id) as conn:
                        ConnectorInstallationRepo(
                            conn,
                            tenant_id,
                        ).mark_reauthorization_required_if_not_disabled(installation_id)
                except Exception as status_error:
                    exc.add_note(
                        "Additionally, marking the connector installation "
                        f"for reauthorization failed: {status_error}"
                    )

            raise

        return SyncResult(
            object_type=object_type,
            sync_type=sync_type,
            records_seen=records_seen,
            records_created=records_created,
            records_updated=records_updated,
            records_archived=records_archived,
            next_cursor=last_cursor,
        )

    def _process_record(
        self,
        conn: Any,
        tenant_id: UUID,
        record: CRMRecord,
        accounts: AccountRepo,
        persons: PersonRepo,
        deals: DealRepo,
    ) -> tuple[int, int, int]:
        """Store the source payload and map one CRM record."""

        occurred_at = record.updated_at or datetime.now(UTC)

        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise ValueError(f"CRM record {record.external_id} has a naive updated_at")

        raw_payload = (
            record.raw_payload if record.raw_payload is not None else record.properties
        )
        content = json.dumps(
            raw_payload,
            default=str,
            separators=(",", ":"),
        ).encode("utf-8")

        ingest_raw_item(
            conn=conn,
            tenant_id=tenant_id,
            store=self.store,
            source_type=f"crm_{record.object_type}",
            source_id=record.external_id,
            occurred_at=occurred_at,
            content=content,
            content_type="application/json",
        )

        props = record.properties

        if record.object_type == "companies":
            existing = accounts.get_by_crm_id(record.external_id)

            if record.archived:
                archived_row = accounts.archive_by_crm_id(record.external_id)
                return (
                    0,
                    0,
                    int(
                        archived_row is not None
                        and existing is not None
                        and existing["archived_at"] is None
                    ),
                )

            accounts.upsert_by_crm_id(
                crm_id=record.external_id,
                name=self._required_text(props, "name"),
                domain=self._optional_text(props, "domain"),
                segment_attrs=self._dict_value(props, "segment_attrs"),
            )

        elif record.object_type == "contacts":
            existing = persons.get_by_crm_id(record.external_id)

            if record.archived:
                archived_row = persons.archive_by_crm_id(record.external_id)
                return (
                    0,
                    0,
                    int(
                        archived_row is not None
                        and existing is not None
                        and existing["archived_at"] is None
                    ),
                )

            company_crm_id = self._optional_text(props, "company_crm_id")
            account = accounts.get_by_crm_id(company_crm_id) if company_crm_id else None

            persons.upsert_by_crm_id(
                crm_id=record.external_id,
                account_id=account["id"] if account else None,
                name=self._optional_text(props, "name"),
                email=self._optional_text(props, "email"),
                role=self._optional_text(props, "role"),
            )

        else:  # deals
            existing = deals.get_by_crm_id(record.external_id)

            if record.archived:
                archived_row = deals.archive_by_crm_id(record.external_id)
                return (
                    0,
                    0,
                    int(
                        archived_row is not None
                        and existing is not None
                        and existing["archived_at"] is None
                    ),
                )

            company_crm_id = self._optional_text(props, "company_crm_id")
            account = accounts.get_by_crm_id(company_crm_id) if company_crm_id else None

            deals.upsert_by_crm_id(
                crm_id=record.external_id,
                account_id=account["id"] if account else None,
                name=self._required_text(props, "name"),
                stage=self._optional_text(props, "stage"),
                pipeline=self._optional_text(props, "pipeline"),
                amount=self._decimal_value(props.get("amount")),
                currency=self._optional_text(props, "currency"),
                close_date=self._date_value(props.get("close_date")),
                properties=props,
            )

        return (0, 1, 0) if existing is not None else (1, 0, 0)

    @staticmethod
    def _required_text(props: dict[str, Any], key: str) -> str:
        value = props.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"CRM property '{key}' must be a non-empty string")
        return value.strip()

    @staticmethod
    def _optional_text(props: dict[str, Any], key: str) -> str | None:
        value = props.get(key)
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValueError(f"CRM property '{key}' must be a string")
        return value.strip()

    @staticmethod
    def _dict_value(props: dict[str, Any], key: str) -> dict[str, Any]:
        value = props.get(key, {})
        if not isinstance(value, dict):
            raise ValueError(f"CRM property '{key}' must be an object")
        return value

    @staticmethod
    def _decimal_value(value: Any) -> Decimal | None:
        if value is None or value == "":
            return None
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"Invalid CRM amount: {value}") from exc

    @staticmethod
    def _date_value(value: Any) -> date | None:
        if value is None or value == "":
            return None
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        try:
            return date.fromisoformat(str(value))
        except ValueError as exc:
            raise ValueError(f"Invalid CRM close_date: {value}") from exc
