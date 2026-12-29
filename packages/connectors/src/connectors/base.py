from abc import ABC, abstractmethod
from typing import Any

from connectors.models import (
    ConnectorCompliance,
    ConnectorHealth,
    ObjectType,
    SyncCursor,
    SyncPage,
)


class Connector(ABC):
    """Contract implemented by every CRM connector."""

    @property
    def compliance(self) -> ConnectorCompliance:
        """Terms metadata. Subclasses must override for real sources.

        The default fails closed for storage until a connector declares its
        terms explicitly.
        """
        return ConnectorCompliance(
            terms_version="unconfigured",
            legal_basis="unconfigured",
            storage_allowed=False,
            retention_policy="unconfigured",
            ai_use_restrictions=("all",),
        )

    @abstractmethod
    def authorize(self) -> None:
        """Validate credentials and establish access."""

    @abstractmethod
    def backfill(
        self,
        object_type: ObjectType,
        cursor: SyncCursor | None = None,
    ) -> SyncPage:
        """Fetch a page during the initial full import."""

    @abstractmethod
    def incremental_sync(
        self,
        object_type: ObjectType,
        cursor: SyncCursor | None,
    ) -> SyncPage:
        """Fetch records changed since the saved cursor."""

    @abstractmethod
    def webhook_handler(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Validate and normalize an incoming webhook."""

    @abstractmethod
    def health(self) -> ConnectorHealth:
        """Report whether the external connector is healthy."""

    @property
    @abstractmethod
    def schema_version(self) -> str:
        """Version of this connector's normalized output schema."""
