from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

ObjectType = Literal["companies", "contacts", "deals", "tickets"]
SyncType = Literal["backfill", "incremental", "webhook", "csv_import"]
SyncStatus = Literal["idle", "running", "backoff", "failed"]


@dataclass(frozen=True)
class SyncCursor:
    """Serializable position in a connector's source data."""

    value: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.value)


@dataclass(frozen=True)
class CRMRecord:
    """One CRM object with normalized properties and its original payload."""

    object_type: ObjectType
    external_id: str
    properties: dict[str, Any]
    updated_at: datetime | None = None
    archived: bool = False
    raw_payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class SyncPage:
    """A page of records and the cursor for the next page."""

    records: tuple[CRMRecord, ...]
    next_cursor: SyncCursor | None
    has_more: bool


@dataclass(frozen=True)
class SyncResult:
    """Summary of a completed sync operation."""

    object_type: ObjectType
    sync_type: SyncType
    records_seen: int
    records_created: int
    records_updated: int
    records_archived: int
    next_cursor: SyncCursor | None


@dataclass(frozen=True)
class ConnectorCompliance:
    """Terms and permitted-use metadata for a connector source."""

    terms_version: str
    legal_basis: str
    storage_allowed: bool = True
    retention_policy: str = "default"
    ai_use_restrictions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "terms_version": self.terms_version,
            "legal_basis": self.legal_basis,
            "storage_allowed": self.storage_allowed,
            "retention_policy": self.retention_policy,
            "ai_use_restrictions": list(self.ai_use_restrictions),
        }


@dataclass(frozen=True)
class ConnectorHealth:
    healthy: bool
    status: str
    checked_at: datetime
    details: dict[str, Any] = field(default_factory=dict)
