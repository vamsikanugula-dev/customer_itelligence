"""Customer Intelligence connector package."""

from connectors.hubspot.connector import HubSpotConnector
from connectors.sync import SyncService
from connectors.tickets.csv_ticket_connector import TicketCSVConnector
from connectors.tickets.ingestion import TicketIngestionService
from connectors.tickets.zendesk import (
    ZendeskAPIError,
    ZendeskTicketClient,
    ZendeskTicketConnector,
)

__all__ = [
    "HubSpotConnector",
    "SyncService",
    "TicketCSVConnector",
    "TicketIngestionService",
    "ZendeskAPIError",
    "ZendeskTicketClient",
    "ZendeskTicketConnector",
]
