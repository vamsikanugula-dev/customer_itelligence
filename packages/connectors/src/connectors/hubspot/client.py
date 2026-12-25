"""Authenticated HTTP client for the HubSpot API."""

import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

import httpx
from connectors.hubspot.tokens import HubSpotTokenSet

HUBSPOT_API_BASE_URL = "https://api.hubapi.com"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_REFRESH_SKEW_SECONDS = 120
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_DELAY_SECONDS = 0.5


class HubSpotAPIError(Exception):
    """Raised when a HubSpot API operation fails."""

    def __init__(self, status_code: int | None, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class HubSpotTokenStore(Protocol):
    def get(self, installation_id: str) -> HubSpotTokenSet | None:
        """Retrieve tokens for an installation."""


class HubSpotTokenRefresher(Protocol):
    def refresh(self, installation_id: str) -> HubSpotTokenSet:
        """Refresh and persist tokens for an installation."""


class HubSpotClient:
    """Make authenticated requests to the HubSpot API."""

    def __init__(
        self,
        installation_id: str,
        token_store: HubSpotTokenStore,
        token_refresher: HubSpotTokenRefresher,
        transport: httpx.BaseTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        refresh_skew_seconds: int = DEFAULT_REFRESH_SKEW_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if not installation_id.strip():
            raise ValueError("installation_id cannot be empty")

        if timeout <= 0:
            raise ValueError("HTTP timeout must be positive")

        if refresh_skew_seconds < 0:
            raise ValueError("Refresh skew cannot be negative")

        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")

        self.installation_id = installation_id
        self.token_store = token_store
        self.token_refresher = token_refresher
        self.refresh_skew = timedelta(seconds=refresh_skew_seconds)
        self.max_retries = max_retries
        self._sleep = sleep or time.sleep

        self._client = httpx.Client(
            base_url=f"{HUBSPOT_API_BASE_URL}/",
            transport=transport,
            timeout=timeout,
        )

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self) -> "HubSpotClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Send an authenticated API request.

        Refreshes tokens proactively when near expiration.
        Refreshes once after HTTP 401.
        Retries HTTP 429 and 5xx responses with bounded retries.
        """

        normalized_path = path.lstrip("/")

        if not normalized_path:
            raise ValueError("HubSpot API path cannot be empty")

        if "://" in normalized_path:
            raise ValueError("Only relative HubSpot API paths are allowed")

        token = self._get_valid_token()

        response = self._send_with_retries(
            method,
            normalized_path,
            token,
            params=params,
            json_body=json_body,
        )

        if response.status_code == 401:
            token = self.token_refresher.refresh(self.installation_id)

            response = self._send_with_retries(
                method,
                normalized_path,
                token,
                params=params,
                json_body=json_body,
            )

        if not response.is_success:
            raise HubSpotAPIError(
                response.status_code,
                f"HubSpot API request failed with HTTP {response.status_code}",
            )

        return response

    def _get_valid_token(self) -> HubSpotTokenSet:
        """Return a usable token, refreshing before expiration."""

        tokens = self.token_store.get(self.installation_id)

        if tokens is None:
            raise HubSpotAPIError(
                None,
                "No OAuth tokens found for this HubSpot installation",
            )

        refresh_threshold = datetime.now(UTC) + self.refresh_skew

        if tokens.expires_at <= refresh_threshold:
            tokens = self.token_refresher.refresh(self.installation_id)

        return tokens

    def _send_with_retries(
        self,
        method: str,
        path: str,
        tokens: HubSpotTokenSet,
        *,
        params: Mapping[str, Any] | None,
        json_body: dict[str, Any] | None,
    ) -> httpx.Response:
        """Retry rate limits and transient server errors."""

        for attempt in range(self.max_retries + 1):
            response = self._send(
                method,
                path,
                tokens,
                params=params,
                json_body=json_body,
            )

            retryable = (
                response.status_code == 429 or 500 <= response.status_code <= 599
            )

            if not retryable or attempt == self.max_retries:
                return response

            delay = self._retry_delay(response, attempt)
            self._sleep(delay)

        raise RuntimeError("Unreachable retry state")

    @staticmethod
    def _retry_delay(response: httpx.Response, attempt: int) -> float:
        """Use Retry-After when valid; otherwise use exponential backoff."""

        retry_after = response.headers.get("Retry-After")

        if retry_after:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)

                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)

                    return max(
                        0.0,
                        (retry_at - datetime.now(UTC)).total_seconds(),
                    )
                except (TypeError, ValueError, OverflowError):
                    pass

        return DEFAULT_RETRY_DELAY_SECONDS * (2**attempt)

    def _send(
        self,
        method: str,
        path: str,
        tokens: HubSpotTokenSet,
        *,
        params: Mapping[str, Any] | None,
        json_body: dict[str, Any] | None,
    ) -> httpx.Response:
        """Send one HTTP request without exposing token values in errors."""

        try:
            return self._client.request(
                method=method,
                url=path,
                headers={
                    "Authorization": f"{tokens.token_type} {tokens.access_token}",
                    "Accept": "application/json",
                },
                params=params,
                json=json_body,
            )
        except httpx.HTTPError:
            raise HubSpotAPIError(
                None,
                "Could not communicate with the HubSpot API",
            ) from None
