"""Complete HubSpot OAuth callbacks and manage installation lifecycle."""

from typing import Any
from uuid import UUID

from connectors.hubspot.oauth import HubSpotOAuth
from connectors.hubspot.token_store import RedisOAuthTokenStore
from connectors.hubspot.tokens import (
    HubSpotOAuthError,
    HubSpotOAuthTokenClient,
)
from memory import (
    ConnectorInstallationRepo,
    Database,
    tenant_tx,
)


class HubSpotOAuthLifecycleService:
    """Coordinate OAuth callbacks, installation records, and token storage."""

    def __init__(
        self,
        db: Database,
        oauth: HubSpotOAuth,
        token_client: HubSpotOAuthTokenClient,
        token_store: RedisOAuthTokenStore,
    ) -> None:
        self.db = db
        self.oauth = oauth
        self.token_client = token_client
        self.token_store = token_store

    def complete_callback(
        self,
        state: str,
        authorization_code: str,
        display_name: str | None = None,
    ) -> dict[str, Any]:
        """Exchange an OAuth code and activate its tenant installation."""

        if not authorization_code or not authorization_code.strip():
            raise ValueError("Authorization code cannot be empty")

        # Consume state before exchanging the one-time authorization code.
        tenant_id = self.oauth.validate_callback(state)

        tokens = self.token_client.exchange_code_for_tokens(authorization_code)

        if tokens.hub_id is None:
            raise HubSpotOAuthError(
                "HubSpot did not return a portal ID; restart authorization"
            )

        installation_display_name = (
            display_name.strip()
            if display_name and display_name.strip()
            else f"HubSpot portal {tokens.hub_id}"
        )

        # This reference identifies the configured Redis token namespace.
        # The installation UUID is the suffix used by the token store.
        credential_ref = f"redis-key-prefix:{self.token_store.key_prefix}"

        with tenant_tx(self.db, tenant_id) as conn:
            repo = ConnectorInstallationRepo(conn, tenant_id)
            installation = repo.upsert_oauth_installation(
                provider="hubspot",
                external_account_id=tokens.hub_id,
                display_name=installation_display_name,
                credential_ref=credential_ref,
                config={"scopes": list(self.oauth.config.scopes)},
            )

        installation_id = UUID(str(installation["id"]))

        if installation["status"] == "disabled":
            raise HubSpotOAuthError("This HubSpot installation is disabled")

        # If Redis storage fails, the installation remains pending
        # reauthorization and cannot be used by sync workers.
        self.token_store.save(str(installation_id), tokens)

        with tenant_tx(self.db, tenant_id) as conn:
            repo = ConnectorInstallationRepo(conn, tenant_id)
            activated = repo.activate_if_not_disabled(installation_id)

        if activated is None:
            # It may have been disabled while tokens were being stored.
            self.token_store.delete(str(installation_id))
            raise HubSpotOAuthError(
                "The HubSpot installation was disabled during authorization"
            )

        return {
            "installation_id": str(installation_id),
            "tenant_id": tenant_id,
            "hub_id": tokens.hub_id,
            "status": activated["status"],
            "display_name": activated["display_name"],
        }
