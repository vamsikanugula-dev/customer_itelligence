"""Zendesk support ticket connector on the Task 5 connector framework."""

from __future__ import annotations

import base64
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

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
ZENDESK_API_BASE_URL = "https://your-subdomain.zendesk.com"
DEFAULT_PAGE_SIZE = 100


class ZendeskAPIError(Exception):
    """Raised when a Zendesk API operation fails."""

    def __init__(self, status_code: int | None, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class ZendeskTicketClient:
    """Small authenticated client for ticket and comment reads."""

    def __init__(
        self,
        subdomain: str,
        email: str,
        api_token: str,
        *,
        base_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 20.0,
        max_retries: int = 3,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if not subdomain.strip() and not base_url:
            raise ValueError("Zendesk subdomain cannot be empty")
        if not email.strip() or not api_token.strip():
            raise ValueError("Zendesk email and API token are required")
        if timeout <= 0:
            raise ValueError("HTTP timeout must be positive")
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        resolved_base = (
            base_url.rstrip("/")
            if base_url
            else f"https://{subdomain.strip()}.zendesk.com"
        )
        parsed_base = urlsplit(resolved_base)
        if not (
            parsed_base.scheme == "https"
            or (
                parsed_base.scheme == "http"
                and parsed_base.hostname in ("localhost", "127.0.0.1")
            )
        ):
            raise ValueError("Zendesk base URL must use HTTPS")
        credentials = base64.b64encode(
            f"{email.strip()}/token:{api_token.strip()}".encode()
        ).decode("ascii")
        self.base_url = resolved_base
        self.max_retries = max_retries
        self._sleep = sleep or time.sleep
        self._client = httpx.Client(
            base_url=resolved_base,
            headers={
                "Authorization": f"Basic {credentials}",
                "Accept": "application/json",
            },
            transport=transport,
            timeout=timeout,
        )

    def close(self) -> None:
        self._client.close()

    def get_json(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        normalized = path.lstrip("/")
        if not normalized or "://" in normalized:
            raise ValueError("Zendesk path must be relative")
        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.get(normalized, params=params)
            except httpx.HTTPError:
                raise ZendeskAPIError(
                    None, "Could not communicate with Zendesk"
                ) from None
            if response.status_code == 429 or 500 <= response.status_code <= 599:
                if attempt < self.max_retries:
                    self._sleep(0.5 * (2**attempt))
                    continue
            if not response.is_success:
                raise ZendeskAPIError(
                    response.status_code,
                    f"Zendesk API request failed with HTTP {response.status_code}",
                )
            try:
                payload = response.json()
            except ValueError:
                raise ZendeskAPIError(
                    response.status_code, "Zendesk returned invalid JSON"
                ) from None
            if not isinstance(payload, dict):
                raise ZendeskAPIError(
                    response.status_code, "Zendesk response must be a JSON object"
                )
            return payload
        raise ZendeskAPIError(None, "Zendesk request retry loop ended")


class ZendeskTicketConnector(Connector):
    """Read Zendesk tickets and their public comment threads."""

    def __init__(
        self,
        client: Any,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> None:
        if not 1 <= page_size <= 100:
            raise ValueError("Zendesk page_size must be between 1 and 100")
        self.client = client
        self.page_size = page_size

    @property
    def schema_version(self) -> str:
        return SCHEMA_VERSION

    @property
    def compliance(self) -> ConnectorCompliance:
        return ConnectorCompliance(
            terms_version="zendesk-api-terms-v1",
            legal_basis="customer_controller_agreement",
            storage_allowed=True,
            retention_policy="source_default",
            ai_use_restrictions=(),
        )

    def authorize(self) -> None:
        health = self.health()
        if not health.healthy:
            raise ZendeskAPIError(
                health.details.get("http_status"),
                "Zendesk authorization check failed",
            )

    def health(self) -> ConnectorHealth:
        checked_at = datetime.now(UTC)
        try:
            response = self._request(
                "/api/v2/tickets.json",
                {"page[size]": 1},
            )
            return ConnectorHealth(
                healthy=True,
                status="healthy",
                checked_at=checked_at,
                details={"ticket_count": len(response.get("tickets", []))},
            )
        except Exception as exc:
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
        value = cursor.to_dict() if cursor else {}
        started_raw = value.get("started_at")
        started = (
            int(datetime.now(UTC).timestamp())
            if started_raw is None
            else int(started_raw)
        )
        params: dict[str, Any] = {"page[size]": self.page_size}
        after = value.get("after")
        if after:
            params["page[after]"] = str(after)
        payload = self._request("/api/v2/tickets.json", params)
        page = self._build_page(payload, backfill=True)
        if page.next_cursor is not None:
            next_values = page.next_cursor.to_dict()
            next_values["started_at"] = started
            next_cursor = SyncCursor(next_values)
        else:
            # Carry the backfill start point on the final page so ingestion
            # can seed the first incremental cursor from the backfill start.
            next_cursor = SyncCursor({"mode": "backfill", "started_at": started})
        return SyncPage(
            records=page.records,
            next_cursor=next_cursor,
            has_more=page.has_more,
        )

    def incremental_sync(
        self,
        object_type: ObjectType,
        cursor: SyncCursor | None,
    ) -> SyncPage:
        self._validate_object_type(object_type)
        value = cursor.to_dict() if cursor else {}
        params: dict[str, Any] = {"per_page": self.page_size}
        if value.get("cursor"):
            params["cursor"] = str(value["cursor"])
        elif value.get("start_time") is not None:
            params["start_time"] = int(value["start_time"])
        else:
            # Zendesk requires an explicit start_time for a first export and
            # excludes the most recent minute.
            params["start_time"] = int(datetime.now(UTC).timestamp()) - 120
        payload = self._request("/api/v2/incremental/tickets/cursor.json", params)
        page = self._build_page(payload, backfill=False)
        end_time = payload.get("end_time")
        after = payload.get("after_cursor")
        start_time = int(end_time) if end_time is not None else value.get("start_time")
        next_value: dict[str, Any] = {"mode": "incremental"}
        if after:
            # Cursor exports continue from after_cursor on the next run.
            next_value["cursor"] = str(after)
            next_value["start_time"] = start_time
        else:
            next_value["cursor"] = None
            next_value["start_time"] = (
                int(start_time)
                if start_time is not None
                else int(datetime.now(UTC).timestamp())
            )
        return SyncPage(
            records=page.records,
            next_cursor=SyncCursor(next_value),
            has_more=page.has_more,
        )

    def webhook_handler(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Normalize Zendesk webhook ticket events.

        Signature verification must happen in the ingress layer.
        """
        del headers
        if not isinstance(payload, dict):
            raise ValueError("Zendesk webhook payload must be an object")
        event_type = str(payload.get("type") or payload.get("event_type") or "")
        ticket = payload.get("ticket") or payload.get("detail") or payload
        if not isinstance(ticket, dict):
            raise ValueError("Zendesk webhook payload has no ticket object")
        ticket_id = ticket.get("id")
        if ticket_id is None:
            raise ValueError("Zendesk webhook ticket has no id")
        if not any(part in event_type for part in ("ticket", "comment")):
            return []
        return [
            {
                "object_type": "tickets",
                "external_id": str(ticket_id),
                "event_type": event_type or "ticket.updated",
                "archived": False,
                "occurred_at": payload.get("occurred_at") or payload.get("time"),
                "raw_payload": payload,
            }
        ]

    def _request(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if hasattr(self.client, "get_json"):
            payload = self.client.get_json(path, params)
        else:
            response = self.client.get(path, params=params)
            if not getattr(response, "is_success", True):
                raise ZendeskAPIError(
                    response.status_code,
                    f"Zendesk API request failed with HTTP {response.status_code}",
                )
            payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Zendesk response must be a JSON object")
        return payload

    def _build_page(self, payload: dict[str, Any], *, backfill: bool) -> SyncPage:
        tickets = payload.get("tickets")
        if not isinstance(tickets, list):
            raise ValueError("Zendesk response does not contain tickets")
        records = tuple(self._normalize_ticket(ticket) for ticket in tickets)
        if backfill:
            meta = payload.get("meta") or {}
            after = meta.get("after_cursor") or payload.get("after_cursor")
            has_more = bool(
                meta.get("has_more") or payload.get("end_of_stream") is False
            )
            next_cursor = (
                SyncCursor({"after": after, "mode": "backfill"})
                if has_more and after
                else None
            )
            if has_more and next_cursor is None:
                raise ValueError("Zendesk pagination has more pages without a cursor")
            return SyncPage(records=records, next_cursor=next_cursor, has_more=has_more)
        after = payload.get("after_cursor")
        end_of_stream = bool(payload.get("end_of_stream", True))
        has_more = not end_of_stream
        next_cursor = (
            SyncCursor({"cursor": after, "mode": "incremental"}) if has_more else None
        )
        return SyncPage(records=records, next_cursor=next_cursor, has_more=has_more)

    def _normalize_ticket(self, ticket: dict[str, Any]) -> CRMRecord:
        if not isinstance(ticket, dict):
            raise ValueError("Zendesk returned an invalid ticket")
        ticket_id = ticket.get("id")
        if ticket_id is None:
            raise ValueError("Zendesk ticket is missing its ID")
        comments: list[dict[str, Any]] = []
        try:
            comments = self._fetch_comments(ticket_id)
        except ZendeskAPIError as exc:
            # A ticket with no comments can still be understood from description.
            if exc.status_code not in (404, 403):
                raise
        author_cache: dict[str, dict[str, Any]] = {}
        messages: list[dict[str, Any]] = []
        for comment in comments:
            author = self._resolve_comment_author(comment, author_cache)
            messages.append(
                {
                    "id": comment.get("id"),
                    "body": comment.get("body") or comment.get("plain_body") or "",
                    "author_type": _author_role(author, ticket),
                    "author_name": author.get("name"),
                    "author_email": author.get("email"),
                    "created_at": comment.get("created_at"),
                    "public": comment.get("public", True),
                    "is_internal": comment.get("public") is False,
                    "channel": ticket.get("via", {}).get("channel")
                    if isinstance(ticket.get("via"), dict)
                    else None,
                }
            )
        if not messages and ticket.get("description"):
            requester = (
                ticket.get("requester")
                if isinstance(ticket.get("requester"), dict)
                else {}
            )
            messages.append(
                {
                    "id": f"{ticket_id}-description",
                    "body": ticket.get("description"),
                    "author_type": "customer",
                    "author_name": requester.get("name"),
                    "author_email": requester.get("email"),
                    "created_at": ticket.get("created_at"),
                    "public": True,
                    "is_internal": False,
                }
            )
        normalized = {
            "id": str(ticket_id),
            "subject": ticket.get("subject"),
            "status": ticket.get("status"),
            "channel": (
                ticket.get("via", {}).get("channel")
                if isinstance(ticket.get("via"), dict)
                else ticket.get("channel")
            ),
            "account_external_id": ticket.get("organization_id"),
            "account_name": (
                ticket.get("organization", {}).get("name")
                if isinstance(ticket.get("organization"), dict)
                else ticket.get("account_name")
            ),
            "requester_email": (
                ticket.get("requester", {}).get("email")
                if isinstance(ticket.get("requester"), dict)
                else ticket.get("requester_email")
            ),
            "requester_name": (
                ticket.get("requester", {}).get("name")
                if isinstance(ticket.get("requester"), dict)
                else ticket.get("requester_name")
            ),
            "created_at": ticket.get("created_at"),
            "updated_at": ticket.get("updated_at"),
            "source": "zendesk",
            "messages": messages,
            "zendesk_raw": ticket,
        }
        updated_at = _parse_timestamp(ticket.get("updated_at"))
        created_at = _parse_timestamp(ticket.get("created_at")) or updated_at
        return CRMRecord(
            object_type="tickets",
            external_id=str(ticket_id),
            properties=normalized,
            updated_at=updated_at or created_at,
            archived=str(ticket.get("status") or "").lower() == "deleted",
            raw_payload=normalized,
        )

    def _fetch_comments(self, ticket_id: Any) -> list[dict[str, Any]]:
        comments: list[dict[str, Any]] = []
        params: dict[str, Any] = {"page[size]": self.page_size}
        while True:
            comment_payload = self._request(
                f"/api/v2/tickets/{ticket_id}/comments.json",
                params,
            )
            raw_comments = comment_payload.get("comments") or []
            if not isinstance(raw_comments, list):
                raise ValueError("Zendesk comments must be a list")
            comments.extend(item for item in raw_comments if isinstance(item, dict))
            meta = comment_payload.get("meta") or {}
            after = meta.get("after_cursor") or comment_payload.get("after_cursor")
            next_page = comment_payload.get("next_page")
            if next_page and not after:
                query = parse_qs(urlsplit(str(next_page)).query)
                after = (
                    query.get("page[after]") or query.get("page[before]") or [None]
                )[0]
            has_more = bool(
                meta.get("has_more")
                or comment_payload.get("end_of_stream") is False
                or next_page
            )
            if not has_more:
                return comments
            if not after:
                raise ValueError(
                    "Zendesk comments pagination has more pages without a cursor"
                )
            params = {"page[size]": self.page_size, "page[after]": str(after)}

    def _resolve_comment_author(
        self,
        comment: dict[str, Any],
        cache: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        nested = (
            comment.get("author") if isinstance(comment.get("author"), dict) else {}
        )
        author_id = comment.get("author_id")
        if author_id is None:
            return nested
        key = str(author_id)
        if key in cache:
            return cache[key]
        author = dict(nested)
        author.setdefault("id", author_id)
        if not author.get("role"):
            try:
                payload = self._request(f"/api/v2/users/{key}.json")
            except ZendeskAPIError:
                payload = {}
            user = payload.get("user") if isinstance(payload, dict) else None
            if isinstance(user, dict):
                author = {**author, **user}
        cache[key] = author
        return author

    @staticmethod
    def _validate_object_type(object_type: str) -> None:
        if object_type != "tickets":
            raise ValueError(f"Unsupported Zendesk object type: {object_type}")


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        parsed = datetime.fromtimestamp(float(value), tz=UTC)
    else:
        raw = str(value).strip()
        if not raw:
            return None
        if raw.isdigit():
            parsed = datetime.fromtimestamp(int(raw), tz=UTC)
        else:
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _author_role(author: dict[str, Any], ticket: dict[str, Any]) -> str:
    role = str(author.get("role") or author.get("type") or "").lower()
    requester = (
        ticket.get("requester") if isinstance(ticket.get("requester"), dict) else {}
    )
    requester_id = ticket.get("requester_id") or requester.get("id")
    author_id = author.get("id")
    if requester_id is not None and author_id is not None:
        if str(requester_id) == str(author_id):
            return "customer"
    if role in ("agent", "admin", "staff"):
        return "our_staff_about_customer"
    if role in ("end-user", "requester", "customer"):
        return "customer"
    return "unknown"
