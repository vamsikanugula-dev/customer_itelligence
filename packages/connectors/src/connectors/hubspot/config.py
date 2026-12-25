"""Configuration for the HubSpot OAuth connector."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

DEFAULT_SCOPES = (
    "crm.objects.companies.read",
    "crm.objects.contacts.read",
    "crm.objects.deals.read",
)


@dataclass(frozen=True)
class HubSpotConfig:
    """Non-secret application configuration for HubSpot OAuth."""

    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str = ""
    scopes: tuple[str, ...] = DEFAULT_SCOPES

    def __post_init__(self) -> None:
        if not self.client_id.strip():
            raise ValueError("HubSpot client_id cannot be empty")

        if not self.client_secret.strip():
            raise ValueError("HubSpot client_secret cannot be empty")

        if not self.redirect_uri.strip():
            raise ValueError("HubSpot redirect_uri cannot be empty")

        if not self.scopes:
            raise ValueError("At least one HubSpot OAuth scope is required")

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> "HubSpotConfig":
        """Load configuration from environment variables."""

        env = os.environ if environ is None else environ

        client_id = env.get("HUBSPOT_CLIENT_ID", "")
        client_secret = env.get("HUBSPOT_CLIENT_SECRET", "")
        redirect_uri = env.get("HUBSPOT_REDIRECT_URI", "")

        raw_scopes = env.get("HUBSPOT_SCOPES", "")

        scopes = (
            tuple(scope.strip() for scope in raw_scopes.split(",") if scope.strip())
            if raw_scopes
            else DEFAULT_SCOPES
        )

        return cls(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scopes=scopes,
        )
