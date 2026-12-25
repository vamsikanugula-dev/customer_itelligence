"""Customer Intelligence connector package."""

from connectors.hubspot.connector import HubSpotConnector
from connectors.sync import SyncService

__all__ = [
    "HubSpotConnector",
    "SyncService",
]
