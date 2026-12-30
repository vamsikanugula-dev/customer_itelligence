"""CSV fallback connector for support tickets."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from connectors.base import Connector
from connectors.models import (
    ConnectorCompliance,
    ConnectorHealth,
    CRMRecord,
    ObjectType,
    SyncCursor,
    SyncPage,
)

SCHEMA_VERSION = "1.0"
DEFAULT_COLUMNS = {
    "id": "id",
    "subject": "subject",
    "body": "body",
    "created_at": "created_at",
    "updated_at": "updated_at",
    "requester_name": "requester_name",
    "requester_email": "requester_email",
    "account_external_id": "account_external_id",
    "account_name": "account_name",
    "channel": "channel",
    "status": "status",
    "messages": "messages_json",
}


class TicketCSVConnector(Connector):
    """Read support tickets from a CSV export and normalize message turns."""

    def __init__(
        self,
        file_path: str | Path,
        column_mappings: Mapping[str, str] | None = None,
        page_size: int = 100,
        encoding: str = "utf-8-sig",
    ) -> None:
        if page_size < 1:
            raise ValueError("page_size must be positive")
        self.file_path = Path(file_path)
        self.column_mappings = {
            **DEFAULT_COLUMNS,
            **dict(column_mappings or {}),
        }
        self.page_size = page_size
        self.encoding = encoding
        self._cached_fingerprint: str | None = None
        self._cached_rows: list[dict[str, str]] | None = None
        if not self.column_mappings.get("id"):
            raise ValueError("Ticket CSV mapping must define an 'id' column")
        if not (
            self.column_mappings.get("body") or self.column_mappings.get("messages")
        ):
            raise ValueError("Ticket CSV mapping must define body or messages")

    @property
    def schema_version(self) -> str:
        return SCHEMA_VERSION

    @property
    def compliance(self) -> ConnectorCompliance:
        return ConnectorCompliance(
            terms_version="csv-ticket-export-v1",
            legal_basis="customer_provided_export",
            storage_allowed=True,
            retention_policy="source_default",
            ai_use_restrictions=(),
        )

    def authorize(self) -> None:
        self._read_rows()

    def health(self) -> ConnectorHealth:
        checked_at = datetime.now(UTC)
        try:
            rows, fingerprint = self._read_rows()
            return ConnectorHealth(
                healthy=True,
                status="healthy",
                checked_at=checked_at,
                details={"rows": len(rows), "fingerprint": fingerprint},
            )
        except (OSError, ValueError, csv.Error) as exc:
            return ConnectorHealth(
                healthy=False,
                status="unhealthy",
                checked_at=checked_at,
                details={"error": str(exc)},
            )

    def backfill(
        self,
        object_type: ObjectType,
        cursor: SyncCursor | None = None,
    ) -> SyncPage:
        self._validate_object_type(object_type)
        rows, fingerprint = self._read_rows()
        offset = self._validate_cursor(cursor, fingerprint, "backfill")
        page_rows = rows[offset : offset + self.page_size]
        records = tuple(self._build_record(row) for row in page_rows)
        next_offset = offset + len(page_rows)
        has_more = next_offset < len(rows)
        next_cursor = (
            SyncCursor(
                {
                    "mode": "backfill",
                    "offset": next_offset,
                    "fingerprint": fingerprint,
                }
            )
            if has_more
            else None
        )
        return SyncPage(records=records, next_cursor=next_cursor, has_more=has_more)

    def incremental_sync(
        self,
        object_type: ObjectType,
        cursor: SyncCursor | None,
    ) -> SyncPage:
        self._validate_object_type(object_type)
        if not self.column_mappings.get("updated_at"):
            raise ValueError("Ticket CSV requires updated_at for incremental sync")
        mapping = self.column_mappings
        rows, fingerprint = self._read_rows()
        value = cursor.to_dict() if cursor else {}
        expected_mode = "incremental"
        if cursor is not None and value.get("mode") != expected_mode:
            raise ValueError("Expected an incremental cursor")
        offset = value.get("offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("Ticket CSV cursor has an invalid offset")
        # A completed cursor (offset 0) may resume against a new export.
        # Only reject a changed file when resuming an unfinished page run.
        if (
            cursor is not None
            and offset > 0
            and value.get("fingerprint") != fingerprint
        ):
            raise ValueError("Ticket CSV changed during incremental synchronization")
        watermark = self._parse_datetime(value.get("watermark"))
        changed: list[tuple[dict[str, str], datetime]] = []
        for row in rows:
            updated = self._parse_datetime(row.get(mapping["updated_at"]))
            if updated is None:
                raise ValueError("Ticket CSV row is missing updated_at")
            # Include the watermark boundary so new records sharing the last
            # timestamp are not skipped. Ingestion content dedupe suppresses
            # unchanged boundary records.
            if watermark is None or updated >= watermark:
                changed.append((row, updated))
        page_rows = changed[offset : offset + self.page_size]
        records = tuple(
            self._build_record(row, updated_at=updated) for row, updated in page_rows
        )
        next_offset = offset + len(page_rows)
        has_more = next_offset < len(changed)
        max_updated = max((updated for _, updated in changed), default=watermark)
        if has_more:
            next_cursor = SyncCursor(
                {
                    "mode": "incremental",
                    "offset": next_offset,
                    "fingerprint": fingerprint,
                    "watermark": watermark.isoformat() if watermark else None,
                }
            )
        else:
            next_cursor = SyncCursor(
                {
                    "mode": "incremental",
                    "offset": 0,
                    "fingerprint": fingerprint,
                    "watermark": max_updated.isoformat()
                    if max_updated is not None
                    else None,
                }
            )
        return SyncPage(records=records, next_cursor=next_cursor, has_more=has_more)

    def webhook_handler(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> list[dict[str, Any]]:
        del payload, headers
        raise NotImplementedError("Ticket CSV connectors do not support webhooks")

    def _read_rows(self) -> tuple[list[dict[str, str]], str]:
        content = self.file_path.read_bytes()
        fingerprint = hashlib.sha256(content).hexdigest()
        if self._cached_fingerprint == fingerprint and self._cached_rows is not None:
            return self._cached_rows, fingerprint
        text = content.decode(self.encoding)
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if reader.fieldnames is None:
            raise ValueError("Ticket CSV has no header row")
        if len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError("Ticket CSV contains duplicate column names")
        present = set(reader.fieldnames)
        required = {self.column_mappings["id"]}
        body_columns = {
            self.column_mappings.get("body"),
            self.column_mappings.get("messages"),
        } - {None, ""}
        if not body_columns & present:
            required |= set(body_columns) or {"body"}
        missing = required - present
        if missing:
            raise ValueError(
                f"Ticket CSV is missing columns: {', '.join(sorted(missing))}"
            )
        rows = list(reader)
        if any(None in row for row in rows):
            raise ValueError("Ticket CSV contains rows with extra columns")
        self._cached_fingerprint = fingerprint
        self._cached_rows = rows
        return rows, fingerprint

    def _build_record(
        self,
        row: dict[str, str],
        updated_at: datetime | None = None,
    ) -> CRMRecord:
        mapping = self.column_mappings
        external_id = row.get(mapping["id"], "").strip()
        if not external_id:
            raise ValueError("Ticket CSV row is missing its ID")

        def value(name: str) -> str | None:
            column = mapping.get(name)
            if not column:
                return None
            raw = row.get(column)
            return raw.strip() if isinstance(raw, str) and raw.strip() else None

        messages: list[dict[str, Any]] = []
        messages_raw = value("messages")
        if messages_raw:
            try:
                parsed = json.loads(messages_raw)
            except json.JSONDecodeError as exc:
                raise ValueError("Ticket CSV messages_json is invalid JSON") from exc
            if not isinstance(parsed, list):
                raise ValueError("Ticket CSV messages_json must be a JSON list")
            messages = [dict(item) for item in parsed if isinstance(item, dict)]
        if not messages:
            body = value("body")
            if not body:
                raise ValueError("Ticket CSV row has no body or messages")
            messages.append(
                {
                    "id": f"{external_id}-0",
                    "body": body,
                    "author_type": "customer",
                    "author_name": value("requester_name"),
                    "author_email": value("requester_email"),
                    "created_at": value("created_at"),
                    "public": True,
                    "is_internal": False,
                }
            )
        normalized = {
            "id": external_id,
            "subject": value("subject"),
            "status": value("status"),
            "channel": value("channel") or "csv",
            "account_external_id": value("account_external_id"),
            "account_name": value("account_name"),
            "requester_name": value("requester_name"),
            "requester_email": value("requester_email"),
            "created_at": value("created_at"),
            "updated_at": value("updated_at"),
            "source": "csv",
            "messages": messages,
        }
        if updated_at is None:
            updated_at = self._parse_datetime(value("updated_at"))
        return CRMRecord(
            object_type="tickets",
            external_id=external_id,
            properties=normalized,
            updated_at=updated_at,
            archived=False,
            raw_payload=normalized,
        )

    @staticmethod
    def _validate_object_type(object_type: str) -> None:
        if object_type != "tickets":
            raise ValueError(f"Unsupported ticket CSV object type: {object_type}")

    @staticmethod
    def _validate_cursor(
        cursor: SyncCursor | None,
        fingerprint: str,
        expected_mode: str,
    ) -> int:
        if cursor is None:
            return 0
        value = cursor.value
        if value.get("mode") != expected_mode:
            raise ValueError(f"Expected a {expected_mode} cursor")
        if value.get("fingerprint") != fingerprint:
            raise ValueError("Ticket CSV source changed; restart synchronization")
        offset = value.get("offset")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("Ticket CSV cursor contains an invalid offset")
        return offset

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        if value is None or not str(value).strip():
            return None
        normalized = str(value).strip()
        try:
            parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"Invalid ticket CSV timestamp: {value}") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(f"Ticket CSV timestamp must include timezone: {value}")
        return parsed.astimezone(UTC)
