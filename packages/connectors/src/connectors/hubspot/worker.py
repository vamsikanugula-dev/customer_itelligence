"""Durable processing of HubSpot webhook events."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from connectors.hubspot.client import HubSpotAPIError
from connectors.hubspot.connector import HubSpotConnector
from connectors.models import CRMRecord
from connectors.sync import SyncService
from memory import (
    AccountRepo,
    ConnectorInstallationRepo,
    ConnectorWebhookEventRepo,
    Database,
    DealRepo,
    PersonRepo,
    tenant_tx,
)


class HubSpotWebhookWorker:
    """Process durable HubSpot webhook events for one installation."""

    def __init__(
        self,
        db: Database,
        sync_service: SyncService,
        connector: HubSpotConnector,
    ) -> None:
        self.db = db
        self.sync_service = sync_service
        self.connector = connector

    def process_next(
        self,
        tenant_id: UUID,
        installation_id: UUID,
    ) -> bool:
        """Process one eligible event.

        Returns True if an event was claimed, even if processing failed.
        Returns False if the installation is inactive or no event is ready.
        """

        # Claim and commit before making any external API request.
        with tenant_tx(self.db, tenant_id) as conn:
            installation_repo = ConnectorInstallationRepo(conn, tenant_id)
            installation = installation_repo.get(installation_id)

            if installation is None:
                raise ValueError(f"Installation {installation_id} does not exist")

            if installation["status"] != "active":
                return False

            event = ConnectorWebhookEventRepo(conn, tenant_id).claim_next(
                installation_id
            )

        if event is None:
            return False

        event_id = event["id"]
        attempts = event["attempts"]

        if not self.connector.compliance.storage_allowed:
            reason = (
                f"Source '{type(self.connector).__name__}' terms prohibit "
                "persistence (storage_allowed=false); webhook event blocked."
            )
            with tenant_tx(self.db, tenant_id) as conn:
                ConnectorWebhookEventRepo(conn, tenant_id).mark_blocked(
                    event_id=event_id,
                    reason=reason,
                )
            return True

        try:
            record = self._build_record(event)

            with tenant_tx(self.db, tenant_id) as conn:
                accounts = AccountRepo(conn, tenant_id)
                persons = PersonRepo(conn, tenant_id)
                deals = DealRepo(conn, tenant_id)

                self.sync_service._process_record(
                    conn=conn,
                    tenant_id=tenant_id,
                    record=record,
                    accounts=accounts,
                    persons=persons,
                    deals=deals,
                )

                marked = ConnectorWebhookEventRepo(conn, tenant_id).mark_processed(
                    event_id
                )

                if marked is None:
                    raise RuntimeError(
                        f"Could not mark webhook event {event_id} as processed"
                    )

        except Exception as exc:
            self._record_failure(
                tenant_id=tenant_id,
                installation_id=installation_id,
                event_id=event_id,
                attempts=attempts,
                error=exc,
            )

        return True

    def _build_record(self, event: dict[str, Any]) -> CRMRecord:
        """Fetch the current record or construct an archive record."""

        object_type = event.get("object_type")
        external_id = event.get("external_id")
        event_type = event.get("event_type")
        payload = event.get("payload")

        if object_type not in {"companies", "contacts", "deals"}:
            raise ValueError(f"Unsupported webhook object type: {object_type!r}")

        if not isinstance(external_id, str) or not external_id.strip():
            raise ValueError("Webhook event has no external ID")

        if not isinstance(payload, dict):
            raise ValueError("Webhook event payload must be an object")

        archived = isinstance(event_type, str) and event_type.endswith(".deletion")

        if archived:
            return CRMRecord(
                object_type=object_type,
                external_id=external_id,
                properties={},
                updated_at=self._parse_occurred_at(payload.get("occurredAt")),
                archived=True,
                raw_payload=payload,
            )

        return self.connector.fetch_record(
            object_type=object_type,
            external_id=external_id,
        )

    @staticmethod
    def _parse_occurred_at(value: Any) -> datetime | None:
        """Parse HubSpot webhook timestamps into aware UTC datetimes."""

        if value is None:
            return None

        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(
                value / 1000,
                tz=UTC,
            )

        if isinstance(value, str):
            value = value.strip()

            if not value:
                return None

            if value.isdigit():
                return datetime.fromtimestamp(
                    int(value) / 1000,
                    tz=UTC,
                )

            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))

            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError("Webhook occurredAt timestamp must include a timezone")

            return parsed.astimezone(UTC)

        raise ValueError("Unsupported webhook occurredAt timestamp")

    def _record_failure(
        self,
        tenant_id: UUID,
        installation_id: UUID,
        event_id: UUID,
        attempts: int,
        error: Exception,
    ) -> None:
        """Persist failure and schedule a bounded retry."""

        retry_delay = min(
            3600,
            30 * (2 ** min(max(attempts - 1, 0), 7)),
        )

        with tenant_tx(self.db, tenant_id) as conn:
            webhook_repo = ConnectorWebhookEventRepo(conn, tenant_id)

            webhook_repo.mark_failed(
                event_id=event_id,
                error_message=f"{type(error).__name__}: {error}"[:2000],
                retry_delay_seconds=retry_delay,
            )

            requires_reauthorization = getattr(
                error, "requires_reauthorization", False
            ) or (isinstance(error, HubSpotAPIError) and error.status_code == 401)

            if requires_reauthorization:
                ConnectorInstallationRepo(
                    conn,
                    tenant_id,
                ).mark_reauthorization_required_if_not_disabled(installation_id)
