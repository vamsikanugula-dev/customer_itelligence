"""HubSpot CRM connector with pagination and incremental synchronization."""

from datetime import UTC, date, datetime
from typing import Any

from connectors.base import Connector
from connectors.hubspot.client import HubSpotAPIError, HubSpotClient
from connectors.models import (
    ConnectorCompliance,
    ConnectorHealth,
    CRMRecord,
    ObjectType,
    SyncCursor,
    SyncPage,
)

API_VERSION = "v3"
ASSOCIATIONS_API_VERSION = "v4"
SCHEMA_VERSION = "1.0"
DEFAULT_PAGE_SIZE = 100
ASSOCIATION_BATCH_SIZE = 1000

OBJECT_PROPERTIES: dict[str, tuple[str, ...]] = {
    "companies": (
        "name",
        "domain",
        "industry",
        "numberofemployees",
        "annualrevenue",
        "lifecyclestage",
        "city",
        "state",
        "country",
    ),
    "contacts": (
        "firstname",
        "lastname",
        "email",
        "jobtitle",
        "phone",
    ),
    "deals": (
        "dealname",
        "dealstage",
        "pipeline",
        "amount",
        "closedate",
        "hs_currency_code",
    ),
}


class HubSpotConnector(Connector):
    """HubSpot implementation of the generic CRM connector contract."""

    def __init__(
        self,
        client: HubSpotClient,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> None:
        if not 1 <= page_size <= 100:
            raise ValueError("HubSpot page_size must be between 1 and 100")

        self.client = client
        self.page_size = page_size

    @property
    def schema_version(self) -> str:
        return SCHEMA_VERSION

    @property
    def compliance(self) -> ConnectorCompliance:
        return ConnectorCompliance(
            terms_version="hubspot-api-terms-v1",
            legal_basis="customer_controller_agreement",
            storage_allowed=True,
            retention_policy="source_default",
            ai_use_restrictions=(),
        )

    def close(self) -> None:
        self.client.close()

    def authorize(self) -> None:
        health = self.health()

        if not health.healthy:
            raise HubSpotAPIError(
                health.details.get("http_status"),
                "HubSpot authorization check failed",
            )

    def health(self) -> ConnectorHealth:
        checked_at = datetime.now(UTC)

        try:
            response = self.client.request(
                "GET",
                f"/crm/{API_VERSION}/objects/companies",
                params={
                    "limit": 1,
                    "archived": "false",
                    "properties": "name",
                },
            )

            return ConnectorHealth(
                healthy=True,
                status="healthy",
                checked_at=checked_at,
                details={"http_status": response.status_code},
            )

        except HubSpotAPIError as exc:
            return ConnectorHealth(
                healthy=False,
                status="unhealthy",
                checked_at=checked_at,
                details={
                    "http_status": exc.status_code,
                    "error": str(exc),
                },
            )

    def backfill(
        self,
        object_type: ObjectType,
        cursor: SyncCursor | None = None,
    ) -> SyncPage:
        """Fetch active and archived CRM records with resumable pagination."""
        self._validate_object_type(object_type)

        cursor_value = cursor.to_dict() if cursor else {}
        after = cursor_value.get("after")
        archived_phase = bool(cursor_value.get("archived", False))

        params: dict[str, Any] = {
            "limit": self.page_size,
            "archived": str(archived_phase).lower(),
            "properties": ",".join(OBJECT_PROPERTIES[object_type]),
        }

        if after is not None:
            params["after"] = str(after)

        response = self.client.request(
            "GET",
            f"/crm/{API_VERSION}/objects/{object_type}",
            params=params,
        )

        page = self._build_page(
            object_type,
            self._response_payload(response),
            fetch_associations=object_type in ("contacts", "deals"),
        )

        # Continue pagination within the current phase.
        if page.has_more:
            next_value = page.next_cursor.to_dict()
            next_value["archived"] = archived_phase

            return SyncPage(
                records=page.records,
                next_cursor=SyncCursor(next_value),
                has_more=True,
            )

        # Once active records are exhausted, begin archived-record recovery.
        if not archived_phase:
            return SyncPage(
                records=page.records,
                next_cursor=SyncCursor({"archived": True}),
                has_more=True,
            )

        # Both active and archived records have been processed.
        return page

    def incremental_sync(
        self,
        object_type: ObjectType,
        cursor: SyncCursor | None,
    ) -> SyncPage:
        """Fetch changed records while safely advancing the sync watermark."""
        self._validate_object_type(object_type)

        cursor_value = cursor.to_dict() if cursor else {}
        after = cursor_value.get("after")
        saved_since = cursor_value.get("since")

        now_ms = int(datetime.now(UTC).timestamp() * 1000)

        if saved_since is None:
            since_value = now_ms
        else:
            try:
                since_value = int(saved_since)
            except (TypeError, ValueError):
                raise ValueError("Invalid incremental sync timestamp") from None

        if after is not None:
            # Resume an incomplete cycle without changing its watermark.
            watermark_value = cursor_value.get(
                "watermark",
                since_value,
            )

            try:
                watermark_value = int(watermark_value)
            except (TypeError, ValueError):
                raise ValueError("Invalid incremental sync watermark") from None
        else:
            # Start a new cycle. Query from the last completed watermark,
            # but advance to the current time only after all pages succeed.
            watermark_value = now_ms

        body: dict[str, Any] = {
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": "hs_lastmodifieddate",
                            "operator": "GTE",
                            "value": str(since_value),
                        }
                    ]
                }
            ],
            "sorts": [
                {
                    "propertyName": "hs_lastmodifieddate",
                    "direction": "ASCENDING",
                }
            ],
            "properties": list(OBJECT_PROPERTIES[object_type])
            + ["hs_lastmodifieddate"],
            "limit": self.page_size,
        }

        if after is not None:
            body["after"] = str(after)

        response = self.client.request(
            "POST",
            f"/crm/{API_VERSION}/objects/{object_type}/search",
            json_body=body,
        )

        payload = self._response_payload(response)

        return self._build_page(
            object_type,
            payload,
            cursor_metadata={
                "since": since_value,
                "watermark": watermark_value,
            },
            fetch_associations=object_type in ("contacts", "deals"),
        )

    def fetch_record(
        self,
        object_type: ObjectType,
        external_id: str,
    ) -> CRMRecord:
        """Fetch and normalize one HubSpot CRM record by its ID."""
        self._validate_object_type(object_type)

        if not isinstance(external_id, str) or not external_id.strip():
            raise ValueError("external_id must be a non-empty string")

        params = {
            "properties": ",".join(
                (*OBJECT_PROPERTIES[object_type], "hs_lastmodifieddate")
            ),
        }

        response = self.client.request(
            "GET",
            f"/crm/{API_VERSION}/objects/{object_type}/{external_id}",
            params=params,
        )

        payload = self._response_payload(response)

        page = self._build_page(
            object_type,
            {"results": [payload]},
            fetch_associations=object_type in ("contacts", "deals"),
        )

        if len(page.records) != 1:
            raise ValueError(f"HubSpot did not return record {external_id}")

        return page.records[0]

    def webhook_handler(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Normalize HubSpot webhook events.

        Signature verification must be performed by the webhook ingress
        layer before this method is called.
        """
        del headers

        if not isinstance(payload, dict):
            raise ValueError("HubSpot webhook payload must be an object")

        events = payload.get("events")

        if not isinstance(events, list):
            raise ValueError("HubSpot webhook payload must contain events")

        normalized: list[dict[str, Any]] = []

        object_prefixes = {
            "company": "companies",
            "contact": "contacts",
            "deal": "deals",
        }

        for event in events:
            if not isinstance(event, dict):
                raise ValueError("Invalid HubSpot webhook event")

            subscription_type = event.get("subscriptionType", "")

            if not isinstance(subscription_type, str):
                continue

            prefix = subscription_type.split(".", maxsplit=1)[0]
            object_type = object_prefixes.get(prefix)

            if object_type is None:
                continue

            object_id = event.get("objectId")

            if object_id is None:
                continue

            normalized.append(
                {
                    "object_type": object_type,
                    "external_id": str(object_id),
                    "subscription_type": subscription_type,
                    "archived": subscription_type.endswith(".deletion"),
                    "occurred_at": event.get("occurredAt"),
                    "raw_payload": event,
                }
            )

        return normalized

    def _build_page(
        self,
        object_type: ObjectType,
        payload: dict[str, Any],
        cursor_metadata: dict[str, Any] | None = None,
        fetch_associations: bool = False,
        fetch_archived_phase: bool = False,
    ) -> SyncPage:
        """Convert HubSpot API results into normalized connector records."""
        results = payload.get("results")

        if not isinstance(results, list):
            raise ValueError("HubSpot response does not contain a results list")

        association_map: dict[str, str | None] = {}

        if fetch_associations and results:
            association_map = self._fetch_company_associations(
                object_type,
                results,
            )

        records: list[CRMRecord] = []

        for item in results:
            if not isinstance(item, dict):
                raise ValueError("HubSpot returned an invalid CRM record")

            external_id = item.get("id")

            if external_id is None:
                raise ValueError("HubSpot CRM record is missing its ID")

            properties = item.get("properties") or {}

            if not isinstance(properties, dict):
                raise ValueError("HubSpot CRM record properties must be an object")

            associations = item.get("associations")

            if fetch_associations:
                company_id = association_map.get(str(external_id))
                associations = self._association_payload(company_id)

            normalized_properties = self._normalize_properties(
                object_type,
                properties,
                associations,
            )

            updated_at = self._parse_updated_at(
                properties.get("hs_lastmodifieddate") or item.get("updatedAt")
            )

            records.append(
                CRMRecord(
                    object_type=object_type,
                    external_id=str(external_id),
                    properties=normalized_properties,
                    updated_at=updated_at,
                    archived=(
                        fetch_archived_phase or bool(item.get("archived", False))
                    ),
                    raw_payload=item,
                )
            )

        paging = payload.get("paging") or {}
        next_data = paging.get("next") or {}
        next_after = next_data.get("after")

        if next_after is not None:
            next_value: dict[str, Any] = {
                "after": str(next_after),
            }

            if cursor_metadata:
                next_value.update(cursor_metadata)

            next_cursor = SyncCursor(value=next_value)
            has_more = True

        elif cursor_metadata:
            # Incremental cycle complete: persist the new watermark.
            next_cursor = SyncCursor(
                value={
                    "since": cursor_metadata.get(
                        "watermark",
                        cursor_metadata["since"],
                    )
                }
            )
            has_more = False

        else:
            next_cursor = None
            has_more = False

        return SyncPage(
            records=tuple(records),
            next_cursor=next_cursor,
            has_more=has_more,
        )

    def _fetch_company_associations(
        self,
        object_type: ObjectType,
        records: list[dict[str, Any]],
    ) -> dict[str, str | None]:
        """Retrieve company associations in batches of at most 1,000 IDs."""
        if object_type not in ("contacts", "deals"):
            return {}

        record_ids = [
            str(item["id"])
            for item in records
            if isinstance(item, dict) and item.get("id") is not None
        ]

        association_map: dict[str, str | None] = {
            record_id: None for record_id in record_ids
        }

        for start in range(0, len(record_ids), ASSOCIATION_BATCH_SIZE):
            batch_ids = record_ids[start : start + ASSOCIATION_BATCH_SIZE]

            response = self.client.request(
                "POST",
                (
                    f"/crm/{ASSOCIATIONS_API_VERSION}/associations/"
                    f"{object_type}/companies/batch/read"
                ),
                json_body={"inputs": [{"id": record_id} for record_id in batch_ids]},
            )

            payload = self._response_payload(response)
            results = payload.get("results")

            if not isinstance(results, list):
                raise ValueError(
                    "HubSpot association response does not contain a results list"
                )

            for result in results:
                if not isinstance(result, dict):
                    raise ValueError("HubSpot returned an invalid association result")

                source = result.get("from")

                if not isinstance(source, dict) or source.get("id") is None:
                    continue

                source_id = str(source["id"])
                targets = result.get("to") or []

                if not isinstance(targets, list):
                    raise ValueError("HubSpot association targets must be a list")

                if not targets:
                    continue

                first_target = targets[0]

                if not isinstance(first_target, dict):
                    continue

                target_id = first_target.get("toObjectId")

                if target_id is not None:
                    association_map[source_id] = str(target_id)

        return association_map

    @staticmethod
    def _association_payload(
        company_id: str | None,
    ) -> dict[str, Any] | None:
        if company_id is None:
            return None

        return {
            "companies": {
                "results": [{"id": company_id}],
            }
        }

    @classmethod
    def _normalize_properties(
        cls,
        object_type: ObjectType,
        properties: dict[str, Any],
        associations: Any,
    ) -> dict[str, Any]:
        """Map HubSpot property names to the internal CRM schema."""
        if object_type == "companies":
            segment_attrs = {
                key: properties[key]
                for key in (
                    "industry",
                    "numberofemployees",
                    "annualrevenue",
                    "lifecyclestage",
                    "city",
                    "state",
                    "country",
                )
                if properties.get(key) is not None
            }

            return {
                "name": properties.get("name"),
                "domain": properties.get("domain"),
                "segment_attrs": segment_attrs,
            }

        if object_type == "contacts":
            first_name = cls._optional_text(properties.get("firstname"))
            last_name = cls._optional_text(properties.get("lastname"))
            full_name = " ".join(part for part in (first_name, last_name) if part)

            return {
                "name": full_name or None,
                "email": properties.get("email"),
                "role": properties.get("jobtitle"),
                "company_crm_id": cls._first_associated_company_id(associations),
                "phone": properties.get("phone"),
            }

        if object_type == "deals":
            return {
                "name": properties.get("dealname"),
                "stage": properties.get("dealstage"),
                "pipeline": properties.get("pipeline"),
                "amount": properties.get("amount"),
                "currency": properties.get("hs_currency_code"),
                "close_date": cls._normalize_close_date(properties.get("closedate")),
                "company_crm_id": cls._first_associated_company_id(associations),
            }

        raise ValueError(f"Unsupported HubSpot object type: {object_type}")

    @staticmethod
    def _first_associated_company_id(associations: Any) -> str | None:
        if not isinstance(associations, dict):
            return None

        companies = associations.get("companies")

        if not isinstance(companies, dict):
            return None

        results = companies.get("results")

        if not isinstance(results, list) or not results:
            return None

        first = results[0]

        if not isinstance(first, dict) or first.get("id") is None:
            return None

        return str(first["id"])

    @staticmethod
    def _optional_text(value: Any) -> str | None:
        if value is None:
            return None

        normalized = str(value).strip()
        return normalized or None

    @staticmethod
    def _normalize_close_date(value: Any) -> str | None:
        if value is None:
            return None

        normalized = str(value).strip()

        if not normalized:
            return None

        if normalized.isdigit():
            timestamp = int(normalized) / 1000
            return (
                datetime.fromtimestamp(
                    timestamp,
                    tz=UTC,
                )
                .date()
                .isoformat()
            )

        try:
            return date.fromisoformat(normalized[:10]).isoformat()
        except ValueError:
            raise ValueError("Invalid HubSpot deal close date") from None

    @staticmethod
    def _response_payload(response: Any) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            raise ValueError("HubSpot returned invalid JSON") from None

        if not isinstance(payload, dict):
            raise ValueError("HubSpot response must be a JSON object")

        return payload

    @staticmethod
    def _parse_updated_at(value: Any) -> datetime | None:
        if value is None:
            return None

        if isinstance(value, bool):
            raise ValueError("Invalid HubSpot updated_at timestamp")

        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(
                value / 1000,
                tz=UTC,
            )

        if not isinstance(value, str):
            raise ValueError("Invalid HubSpot updated_at timestamp")

        normalized = value.strip()

        if not normalized:
            return None

        try:
            parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("Invalid HubSpot updated_at timestamp") from None

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)

        return parsed.astimezone(UTC)

    @staticmethod
    def _validate_object_type(object_type: str) -> None:
        if object_type not in OBJECT_PROPERTIES:
            raise ValueError(f"Unsupported HubSpot object type: {object_type}")
