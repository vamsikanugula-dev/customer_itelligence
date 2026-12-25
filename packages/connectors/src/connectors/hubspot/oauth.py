"""HubSpot OAuth authorization and state validation."""

import secrets
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode

from connectors.hubspot.config import HubSpotConfig

AUTHORIZATION_URL = "https://app.hubspot.com/oauth/authorize"
DEFAULT_STATE_TTL_SECONDS = 600


class OAuthStateStore(Protocol):
    """Storage contract for expiring, one-time OAuth state values."""

    def save(
        self,
        state: str,
        payload: dict[str, str],
        ttl_seconds: int,
    ) -> None:
        """Save state with an expiration time."""

    def consume(self, state: str) -> dict[str, str] | None:
        """Return and delete state, or return None if missing or expired."""


@dataclass(frozen=True)
class OAuthAuthorization:
    """Authorization URL and state returned to the application."""

    authorization_url: str
    state: str


class HubSpotOAuth:
    """Build HubSpot authorization URLs and validate OAuth callbacks."""

    def __init__(
        self,
        config: HubSpotConfig,
        state_store: OAuthStateStore,
        state_ttl_seconds: int = DEFAULT_STATE_TTL_SECONDS,
    ) -> None:
        if state_ttl_seconds <= 0:
            raise ValueError("OAuth state TTL must be positive")

        self.config = config
        self.state_store = state_store
        self.state_ttl_seconds = state_ttl_seconds

    def create_authorization(
        self,
        tenant_id: str,
    ) -> OAuthAuthorization:
        """Create an authorization URL and persist its one-time state."""

        normalized_tenant_id = tenant_id.strip()
        if not normalized_tenant_id:
            raise ValueError("tenant_id cannot be empty")

        state = secrets.token_urlsafe(32)

        self.state_store.save(
            state,
            {"tenant_id": normalized_tenant_id},
            self.state_ttl_seconds,
        )

        query = urlencode(
            {
                "client_id": self.config.client_id,
                "redirect_uri": self.config.redirect_uri,
                "scope": " ".join(self.config.scopes),
                "state": state,
            }
        )

        return OAuthAuthorization(
            authorization_url=f"{AUTHORIZATION_URL}?{query}",
            state=state,
        )

    def validate_callback(self, state: str) -> str:
        """Validate and consume state, returning its associated tenant ID."""

        if not state or not state.strip():
            raise ValueError("OAuth state cannot be empty")

        payload = self.state_store.consume(state)

        if payload is None:
            raise ValueError("Invalid, expired, or already-used OAuth state")

        tenant_id = payload.get("tenant_id", "").strip()

        if not tenant_id:
            raise ValueError("OAuth state is missing its tenant identity")

        return tenant_id
