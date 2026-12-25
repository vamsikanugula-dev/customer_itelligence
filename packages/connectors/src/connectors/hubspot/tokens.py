"""HubSpot OAuth token exchange and refresh."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

import httpx
from connectors.hubspot.config import HubSpotConfig

TOKEN_URL = "https://api.hubapi.com/oauth/v1/token"
DEFAULT_TIMEOUT_SECONDS = 15.0


class HubSpotOAuthError(Exception):
    """Raised when a HubSpot OAuth operation fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.requires_reauthorization = error_code == "invalid_grant"


@dataclass(frozen=True)
class HubSpotTokenSet:
    """OAuth tokens, portal identity, and expiration time."""

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: datetime
    token_type: str = "Bearer"
    hub_id: str | None = None

    def __post_init__(self) -> None:
        if not self.access_token.strip():
            raise ValueError("Access token cannot be empty")

        if not self.refresh_token.strip():
            raise ValueError("Refresh token cannot be empty")

        if self.expires_at.tzinfo is None:
            raise ValueError("Token expiration must be timezone-aware")

        if self.hub_id is not None and not self.hub_id.strip():
            raise ValueError("Hub ID cannot be empty")


class OAuthTokenStore(Protocol):
    """External secret-storage contract for OAuth tokens."""

    def save(
        self,
        installation_id: str,
        tokens: HubSpotTokenSet,
    ) -> None:
        """Save or replace tokens for an installation."""

    def get(self, installation_id: str) -> HubSpotTokenSet | None:
        """Retrieve tokens for an installation."""

    def delete(self, installation_id: str) -> None:
        """Delete tokens for an installation."""


class HubSpotOAuthTokenClient:
    """Exchange authorization codes and refresh HubSpot tokens."""

    def __init__(
        self,
        config: HubSpotConfig,
        token_store: OAuthTokenStore,
        transport: httpx.BaseTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if timeout <= 0:
            raise ValueError("HTTP timeout must be positive")

        self.config = config
        self.token_store = token_store
        self._client = httpx.Client(
            transport=transport,
            timeout=timeout,
        )

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def exchange_code_for_tokens(
        self,
        authorization_code: str,
    ) -> HubSpotTokenSet:
        """Exchange an authorization code without persisting the tokens."""

        if not authorization_code.strip():
            raise ValueError("Authorization code cannot be empty")

        data = {
            "grant_type": "authorization_code",
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "redirect_uri": self.config.redirect_uri,
            "code": authorization_code,
        }

        return self._request_tokens(data)

    def exchange_code(
        self,
        installation_id: str,
        authorization_code: str,
    ) -> HubSpotTokenSet:
        """Exchange an authorization code and persist the resulting tokens."""

        self._validate_installation_id(installation_id)

        tokens = self.exchange_code_for_tokens(authorization_code)
        self.token_store.save(installation_id, tokens)

        return tokens

    def refresh(self, installation_id: str) -> HubSpotTokenSet:
        """Refresh an installation's access and refresh tokens."""

        self._validate_installation_id(installation_id)

        existing_tokens = self.token_store.get(installation_id)

        if existing_tokens is None:
            raise HubSpotOAuthError(
                "No stored OAuth tokens exist for this installation"
            )

        data = {
            "grant_type": "refresh_token",
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "refresh_token": existing_tokens.refresh_token,
        }

        new_tokens = self._request_tokens(data)

        # Preserve portal identity if the refresh response omits hub_id.
        if new_tokens.hub_id is None and existing_tokens.hub_id is not None:
            new_tokens = HubSpotTokenSet(
                access_token=new_tokens.access_token,
                refresh_token=new_tokens.refresh_token,
                expires_at=new_tokens.expires_at,
                token_type=new_tokens.token_type,
                hub_id=existing_tokens.hub_id,
            )

        # Replace both tokens because the provider may rotate refresh tokens.
        self.token_store.save(installation_id, new_tokens)

        return new_tokens

    def _request_tokens(self, data: dict[str, str]) -> HubSpotTokenSet:
        """Send a token request and validate the response."""

        try:
            response = self._client.post(TOKEN_URL, data=data)
        except httpx.HTTPError:
            raise HubSpotOAuthError(
                "Could not communicate with the HubSpot OAuth endpoint"
            ) from None

        if not response.is_success:
            error_code = None

            try:
                payload = response.json()
            except ValueError:
                payload = None

            if isinstance(payload, dict):
                raw_error_code = payload.get("error")
                if isinstance(raw_error_code, str):
                    error_code = raw_error_code

            raise HubSpotOAuthError(
                f"HubSpot OAuth request failed with HTTP {response.status_code}",
                status_code=response.status_code,
                error_code=error_code,
            )

        try:
            payload = response.json()
        except ValueError:
            raise HubSpotOAuthError(
                "HubSpot returned an invalid OAuth response"
            ) from None

        if not isinstance(payload, dict):
            raise HubSpotOAuthError("HubSpot returned an invalid OAuth response")

        access_token = payload.get("access_token")
        refresh_token = payload.get("refresh_token")
        expires_in = payload.get("expires_in")
        token_type = payload.get("token_type", "Bearer")
        raw_hub_id = payload.get("hub_id")

        if isinstance(raw_hub_id, (str, int)) and not isinstance(raw_hub_id, bool):
            hub_id = str(raw_hub_id)
        else:
            hub_id = None

        if (
            not isinstance(access_token, str)
            or not access_token.strip()
            or not isinstance(refresh_token, str)
            or not refresh_token.strip()
            or isinstance(expires_in, bool)
            or not isinstance(expires_in, int)
            or expires_in <= 0
            or not isinstance(token_type, str)
            or not token_type.strip()
        ):
            raise HubSpotOAuthError(
                "HubSpot returned incomplete or invalid OAuth tokens"
            )

        expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)

        return HubSpotTokenSet(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
            token_type=token_type,
            hub_id=hub_id,
        )

    @staticmethod
    def _validate_installation_id(installation_id: str) -> None:
        if not installation_id.strip():
            raise ValueError("installation_id cannot be empty")
