"""Read-only CSV connector with resumable backfill and incremental sync."""

import csv
import hashlib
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
SUPPORTED_OBJECTS = {"companies", "contacts", "deals"}


class CSVConnector(Connector):
    """Import CRM records from CSV files.

    Each object type has its own CSV file and column mapping.

    Special mapping keys:
        id: source record identifier (required)
        updated_at: source modification timestamp (required for incremental sync)
        archived: optional boolean archive/deletion column

    Other mapping keys are normalized CRM properties, such as name,
    domain, email, company_crm_id, amount, and close_date.
    """

    def __init__(
        self,
        file_paths: Mapping[ObjectType, str | Path],
        column_mappings: Mapping[ObjectType, Mapping[str, str]],
        page_size: int = 100,
        encoding: str = "utf-8-sig",
    ) -> None:
        if page_size < 1:
            raise ValueError("page_size must be positive")

        if not file_paths:
            raise ValueError("At least one CSV file must be configured")

        if set(file_paths) - SUPPORTED_OBJECTS:
            raise ValueError("Unsupported CSV object type")

        if set(column_mappings) != set(file_paths):
            raise ValueError("Every configured CSV file must have a column mapping")

        self.file_paths = {
            object_type: Path(path) for object_type, path in file_paths.items()
        }
        self.column_mappings = {
            object_type: dict(mapping)
            for object_type, mapping in column_mappings.items()
        }
        self.page_size = page_size
        self.encoding = encoding

        for object_type, mapping in self.column_mappings.items():
            if not mapping.get("id"):
                raise ValueError(f"{object_type} mapping must define an 'id' column")

            if any(
                not isinstance(column, str) or not column.strip()
                for column in mapping.values()
            ):
                raise ValueError(
                    f"{object_type} mapping contains an invalid column name"
                )

    @property
    def schema_version(self) -> str:
        return SCHEMA_VERSION

    @property
    def compliance(self) -> ConnectorCompliance:
        return ConnectorCompliance(
            terms_version="csv-import-v1",
            legal_basis="customer_provided_export",
            storage_allowed=True,
            retention_policy="source_default",
            ai_use_restrictions=(),
        )

    def authorize(self) -> None:
        """Validate configured files and their required CSV headers."""
        for object_type in self.file_paths:
            self._read_rows(object_type)

    def health(self) -> ConnectorHealth:
        """Check configured files and their CSV headers."""
        checked_at = datetime.now(UTC)

        try:
            details = {}
            for object_type in self.file_paths:
                rows, fingerprint = self._read_rows(object_type)
                details[object_type] = {
                    "path": str(self.file_paths[object_type]),
                    "rows": len(rows),
                    "fingerprint": fingerprint,
                }

            return ConnectorHealth(
                healthy=True,
                status="healthy",
                checked_at=checked_at,
                details=details,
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
        """Read the next page of CSV rows using a resumable row offset."""
        rows, fingerprint = self._read_rows(object_type)
        offset = self._validate_cursor(
            cursor,
            fingerprint,
            expected_mode="backfill",
        )

        page_rows = rows[offset : offset + self.page_size]
        records = tuple(self._build_record(object_type, row) for row in page_rows)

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

        return SyncPage(
            records=records,
            next_cursor=next_cursor,
            has_more=has_more,
        )

    def incremental_sync(
        self,
        object_type: ObjectType,
        cursor: SyncCursor | None,
    ) -> SyncPage:
        """Read rows newer than the saved modification-time watermark."""
        mapping = self._mapping(object_type)
        if not mapping.get("updated_at"):
            raise ValueError(
                f"{object_type} requires an 'updated_at' column mapping "
                "for incremental sync"
            )

        rows, fingerprint = self._read_rows(object_type)

        watermark = self._parse_cursor_datetime(
            cursor.value.get("watermark") if cursor else None
        )
        offset = self._validate_cursor(
            cursor,
            fingerprint,
            expected_mode="incremental",
        )

        changed_rows: list[tuple[dict[str, str], datetime]] = []

        for row in rows:
            updated_at = self._parse_updated_at(row.get(mapping["updated_at"]))
            if updated_at is None:
                raise ValueError(
                    f"CSV row has no value in updated_at column "
                    f"'{mapping['updated_at']}'"
                )

            if watermark is None or updated_at > watermark:
                changed_rows.append((row, updated_at))

        page = changed_rows[offset : offset + self.page_size]
        records = tuple(
            self._build_record(object_type, row, updated_at) for row, updated_at in page
        )

        next_offset = offset + len(page)
        has_more = next_offset < len(changed_rows)

        max_updated_at = max(
            (updated_at for _, updated_at in changed_rows),
            default=watermark,
        )

        next_cursor = None
        if has_more:
            next_cursor = SyncCursor(
                {
                    "mode": "incremental",
                    "offset": next_offset,
                    "fingerprint": fingerprint,
                    "watermark": (watermark.isoformat() if watermark else None),
                }
            )
        elif max_updated_at is not None:
            next_cursor = SyncCursor(
                {
                    "mode": "incremental",
                    "offset": 0,
                    "fingerprint": fingerprint,
                    "watermark": max_updated_at.isoformat(),
                }
            )

        return SyncPage(
            records=records,
            next_cursor=next_cursor,
            has_more=has_more,
        )

    def webhook_handler(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> list[dict[str, Any]]:
        """CSV files do not support webhooks."""
        del payload, headers
        raise NotImplementedError("CSV connectors do not support webhook events")

    def _mapping(self, object_type: ObjectType) -> dict[str, str]:
        if object_type not in self.file_paths:
            raise ValueError(f"No CSV file configured for object type: {object_type}")
        return self.column_mappings[object_type]

    def _read_rows(
        self,
        object_type: ObjectType,
    ) -> tuple[list[dict[str, str]], str]:
        """Read and validate a CSV file and return its content fingerprint."""
        path = self.file_paths.get(object_type)
        if path is None:
            raise ValueError(f"No CSV file configured for object type: {object_type}")

        content = path.read_bytes()
        fingerprint = hashlib.sha256(content).hexdigest()

        try:
            text = content.decode(self.encoding)
        except UnicodeDecodeError as exc:
            raise ValueError(f"Unable to decode CSV file '{path}': {exc}") from exc

        reader = csv.DictReader(text.splitlines())

        if reader.fieldnames is None:
            raise ValueError(f"CSV file '{path}' has no header row")

        if len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError(f"CSV file '{path}' contains duplicate column names")

        required_columns = set(self._mapping(object_type).values())
        missing = required_columns - set(reader.fieldnames)

        if missing:
            raise ValueError(
                f"CSV file '{path}' is missing columns: {', '.join(sorted(missing))}"
            )

        rows = list(reader)

        if any(None in row for row in rows):
            raise ValueError(f"CSV file '{path}' contains rows with extra columns")

        return rows, fingerprint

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
            raise ValueError(
                "CSV source changed during synchronization; "
                "restart the sync from the beginning"
            )

        offset = value.get("offset")

        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("CSV cursor contains an invalid row offset")

        return offset

    @staticmethod
    def _parse_updated_at(value: Any) -> datetime | None:
        if value is None or not str(value).strip():
            return None

        normalized = str(value).strip()

        try:
            parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"Invalid CSV updated_at timestamp: {value}") from exc

        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(f"CSV updated_at must include a timezone: {value}")

        return parsed.astimezone(UTC)

    @classmethod
    def _parse_cursor_datetime(
        cls,
        value: Any,
    ) -> datetime | None:
        if value is None:
            return None

        parsed = cls._parse_updated_at(value)
        if parsed is None:
            raise ValueError("CSV cursor contains an invalid watermark")
        return parsed

    def _build_record(
        self,
        object_type: ObjectType,
        row: dict[str, str],
        updated_at: datetime | None = None,
    ) -> CRMRecord:
        """Convert a source row into the normalized CRM record schema."""
        mapping = self._mapping(object_type)

        external_id = row.get(mapping["id"], "").strip()
        if not external_id:
            raise ValueError(f"{object_type} CSV row is missing its ID")

        if updated_at is None and mapping.get("updated_at"):
            updated_at = self._parse_updated_at(row.get(mapping["updated_at"]))

        properties = {
            normalized_name: row.get(source_column) or None
            for normalized_name, source_column in mapping.items()
            if normalized_name not in {"id", "updated_at", "archived"}
        }

        if object_type == "companies":
            properties.setdefault("segment_attrs", {})

        archived = False
        archived_column = mapping.get("archived")
        if archived_column:
            archived = self._parse_archived(row.get(archived_column))

        return CRMRecord(
            object_type=object_type,
            external_id=external_id,
            properties=properties,
            updated_at=updated_at,
            archived=archived,
            raw_payload=dict(row),
        )

    @staticmethod
    def _parse_archived(value: Any) -> bool:
        if value is None or not str(value).strip():
            return False

        normalized = str(value).strip().lower()

        if normalized in {"true", "1", "yes", "y", "deleted", "archived"}:
            return True

        if normalized in {"false", "0", "no", "n", "active"}:
            return False

        raise ValueError(f"Invalid CSV archive flag: {value}")
