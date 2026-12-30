"""Durable ticket ingestion with tenant content-hash deduplication."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from memory import (
    ConnectorInstallationRepo,
    ConnectorSyncRepo,
    Database,
    S3RawStore,
    TicketContentDedupeRepo,
    ingest_raw_item,
    tenant_tx,
)

from connectors.base import Connector
from connectors.models import CRMRecord, SyncCursor, SyncResult


class TicketIngestionService:
    """Run resumable ticket sync on the Task 5 state/run framework."""

    def __init__(self, db: Database, store: S3RawStore) -> None:
        self.db = db
        self.store = store

    def run(
        self,
        connector: Connector,
        tenant_id: UUID,
        installation_id: UUID,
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
            repo.ensure_state(installation_id, "tickets")
            state = repo.get_state(installation_id, "tickets")
            cursor_data = (
                state["backfill_cursor"]
                if sync_type == "backfill"
                else state["incremental_cursor"]
            )
            cursor = SyncCursor(dict(cursor_data)) if cursor_data else None
            run = repo.start_run(
                installation_id=installation_id,
                object_type="tickets",
                sync_type=sync_type,
                cursor_start=cursor.to_dict() if cursor else None,
            )
            run_id = run["id"]

        records_seen = records_created = records_updated = records_archived = 0
        last_cursor = cursor
        try:
            connector.authorize()
            while True:
                page = (
                    connector.backfill("tickets", cursor)
                    if sync_type == "backfill"
                    else connector.incremental_sync("tickets", cursor)
                )
                if page.has_more and page.next_cursor is None:
                    raise ValueError(
                        "Ticket connector returned more pages without cursor"
                    )
                page_created = page_updated = page_archived = 0
                with tenant_tx(self.db, tenant_id) as conn:
                    for record in page.records:
                        if not isinstance(record, CRMRecord):
                            raise ValueError("Ticket connector returned invalid record")
                        if record.object_type != "tickets":
                            raise ValueError(
                                f"Expected tickets, got {record.object_type}"
                            )
                        created, updated, archived = self._ingest_record(
                            conn=conn,
                            tenant_id=tenant_id,
                            record=record,
                            source_type=f"ticket_{sync_type}",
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
                    f"Additionally, recording failed ticket run failed: {failure_error}"
                )
            raise

        return SyncResult(
            object_type="tickets",  # type: ignore[arg-type]
            sync_type=sync_type,  # type: ignore[arg-type]
            records_seen=records_seen,
            records_created=records_created,
            records_updated=records_updated,
            records_archived=records_archived,
            next_cursor=last_cursor,
        )

    @staticmethod
    def _canonical_content(record: CRMRecord) -> bytes:
        payload = (
            record.raw_payload if record.raw_payload is not None else record.properties
        )
        canonical: Any = payload
        if isinstance(payload, dict):
            messages_raw = payload.get("messages") or payload.get("comments")
            canonical_messages: list[dict[str, Any]] = []
            if isinstance(messages_raw, list):
                for item in messages_raw:
                    if not isinstance(item, dict):
                        continue
                    author = item.get("author")
                    author = author if isinstance(author, dict) else {}
                    canonical_messages.append(
                        {
                            "body": str(
                                item.get("body")
                                or item.get("text")
                                or item.get("plain_body")
                                or ""
                            ).strip(),
                            "author_type": str(
                                item.get("author_type")
                                or author.get("type")
                                or author.get("role")
                                or payload.get("requester_type")
                                or "customer"
                            ),
                            "author_email": (
                                str(
                                    item.get("author_email")
                                    or author.get("email")
                                    or ""
                                )
                                .strip()
                                .casefold()
                                or None
                            ),
                            "created_at": str(
                                item.get("created_at")
                                or item.get("createdAt")
                                or item.get("occurred_at")
                                or ""
                            ),
                        }
                    )
            elif (
                payload.get("body") or payload.get("description") or payload.get("text")
            ):
                canonical_messages.append(
                    {
                        "body": str(
                            payload.get("body")
                            or payload.get("description")
                            or payload.get("text")
                            or ""
                        ).strip(),
                        "author_type": str(payload.get("requester_type") or "customer"),
                        "author_email": (
                            str(payload.get("requester_email") or "").strip().casefold()
                            or None
                        ),
                        "created_at": str(payload.get("created_at") or ""),
                    }
                )
            requester_email = (
                str(payload.get("requester_email") or "").strip().casefold() or None
            )
            account_external_id = payload.get("account_external_id")
            account_name = (
                str(payload.get("account_name") or "").strip().casefold() or None
            )
            canonical = {
                "subject": str(payload.get("subject") or "").strip(),
                "requester_email": requester_email,
                "account_external_id": account_external_id,
                "account_name": account_name,
                "messages": canonical_messages,
            }
            if not (account_external_id or account_name or requester_email):
                # Without account identity, scope dedupe to the ticket ID so
                # unrelated tickets with similar text do not collapse.
                canonical["ticket_id"] = (
                    str(payload.get("id") or payload.get("external_id") or "").strip()
                    or None
                )
        return json.dumps(
            canonical,
            default=str,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    @staticmethod
    def _stored_content(record: CRMRecord) -> bytes:
        payload = (
            record.raw_payload if record.raw_payload is not None else record.properties
        )
        return json.dumps(
            payload,
            default=str,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    def _ingest_record(
        self,
        *,
        conn: Any,
        tenant_id: UUID,
        record: CRMRecord,
        source_type: str,
    ) -> tuple[int, int, int]:
        content = self._canonical_content(record)
        content_hash = hashlib.sha256(content).hexdigest()
        dedupe = TicketContentDedupeRepo(conn, tenant_id)
        dedupe.lock_content_hash(content_hash)
        existing = dedupe.get_by_hash(content_hash)
        if existing is not None:
            # Same content seen from another channel or source ID is a duplicate.
            return (0, 0, 1 if record.archived else 0)

        occurred_at = record.updated_at or datetime.now(UTC)
        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            occurred_at = occurred_at.replace(tzinfo=UTC)
        raw_item, created = ingest_raw_item(
            conn=conn,
            tenant_id=tenant_id,
            store=self.store,
            source_type=source_type,
            source_id=record.external_id,
            occurred_at=occurred_at,
            content=self._stored_content(record),
            content_type="application/json",
        )
        dedupe.record(
            content_hash=content_hash,
            raw_item_id=raw_item["id"],
            source_type=source_type,
            source_id=record.external_id,
        )
        return (1 if created else 0, 0 if created else 1, 0)
