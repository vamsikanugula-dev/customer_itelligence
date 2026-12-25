"""Authenticated and durable ingress for HubSpot webhook requests."""

import hashlib
import json
from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

from connectors.hubspot.webhook import HubSpotWebhookVerifier
from memory import (
    ConnectorWebhookEventRepo,
    Database,
    tenant_tx,
)


class WebhookConnector(Protocol):
    """Interface required by the webhook ingress."""

    def webhook_handler(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Normalize verified webhook events."""
        ...


class HubSpotWebhookAuthenticationError(Exception):
    """Raised when a webhook request has an invalid signature."""


class HubSpotWebhookPayloadError(Exception):
    """Raised when a verified webhook has an invalid payload."""


class HubSpotWebhookIngress:
    """Verify, normalize, and optionally persist HubSpot webhook events."""

    def __init__(
        self,
        verifier: HubSpotWebhookVerifier,
        connector: WebhookConnector,
        *,
        db: Database | None = None,
        tenant_id: UUID | None = None,
        installation_id: UUID | None = None,
    ) -> None:
        self.verifier = verifier
        self.connector = connector

        persistence_values = (db, tenant_id, installation_id)
        configured_values = sum(value is not None for value in persistence_values)

        if configured_values not in (0, 3):
            raise ValueError(
                "db, tenant_id, and installation_id must be provided together"
            )

        self.db = db
        self.tenant_id = tenant_id
        self.installation_id = installation_id

    def handle(
        self,
        method: str,
        uri: str,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> list[dict[str, Any]]:
        """Verify the request, normalize events, and persist when configured."""

        if not isinstance(raw_body, bytes):
            raise HubSpotWebhookPayloadError("Webhook request body must be bytes")

        if not self.verifier.verify(
            method=method,
            uri=uri,
            raw_body=raw_body,
            headers=headers,
        ):
            raise HubSpotWebhookAuthenticationError(
                "Invalid or expired HubSpot webhook signature"
            )

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HubSpotWebhookPayloadError(
                "HubSpot webhook body must contain valid UTF-8 JSON"
            ) from exc

        if not isinstance(payload, dict):
            raise HubSpotWebhookPayloadError(
                "HubSpot webhook payload must be a JSON object"
            )

        normalized_headers = dict(headers.items())

        normalized_events = self.connector.webhook_handler(
            payload,
            normalized_headers,
        )

        if self.db is None:
            return normalized_events

        return self._persist_events(normalized_events)

    def _persist_events(
        self,
        events: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Persist a batch atomically and identify duplicate deliveries."""

        if self.db is None or self.tenant_id is None:
            raise RuntimeError("Webhook persistence is not configured")

        if self.installation_id is None:
            raise RuntimeError("Webhook installation is not configured")

        results: list[dict[str, Any]] = []

        with tenant_tx(self.db, self.tenant_id) as conn:
            repo = ConnectorWebhookEventRepo(conn, self.tenant_id)

            for event in events:
                raw_event = event.get("raw_payload")

                if not isinstance(raw_event, dict):
                    raise HubSpotWebhookPayloadError(
                        "Normalized event is missing its original payload"
                    )

                event_key = self._event_key(raw_event)

                stored = repo.register_event(
                    installation_id=self.installation_id,
                    event_key=event_key,
                    payload=raw_event,
                    event_type=event.get("subscription_type"),
                    object_type=event.get("object_type"),
                    external_id=event.get("external_id"),
                )

                results.append(
                    {
                        **event,
                        "event_id": stored["id"] if stored else None,
                        "duplicate": stored is None,
                    }
                )

        return results

    @staticmethod
    def _event_key(event: dict[str, Any]) -> str:
        """Build a stable identity for a HubSpot webhook event."""

        event_id = event.get("eventId")

        if event_id is not None and str(event_id).strip():
            return f"hubspot:event:{event_id}"

        # HubSpot may redeliver an event with a different attemptNumber.
        # Exclude that field so retries retain the same identity.
        identity = {
            key: value for key, value in event.items() if key != "attemptNumber"
        }

        canonical = json.dumps(
            identity,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")

        fingerprint = hashlib.sha256(canonical).hexdigest()

        return f"hubspot:sha256:{fingerprint}"
