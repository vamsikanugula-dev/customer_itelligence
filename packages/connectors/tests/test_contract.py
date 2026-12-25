from datetime import UTC, datetime
from typing import Any

import pytest
from connectors.base import Connector
from connectors.models import (
    ConnectorHealth,
    CRMRecord,
    SyncCursor,
    SyncPage,
)


class FakeConnector(Connector):
    def authorize(self) -> None:
        pass

    def backfill(self, object_type, cursor=None) -> SyncPage:
        return SyncPage(records=(), next_cursor=None, has_more=False)

    def incremental_sync(self, object_type, cursor) -> SyncPage:
        return SyncPage(records=(), next_cursor=None, has_more=False)

    def webhook_handler(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> list[dict[str, Any]]:
        return [payload]

    def health(self) -> ConnectorHealth:
        return ConnectorHealth(
            healthy=True,
            status="connected",
            checked_at=datetime.now(UTC),
        )

    @property
    def schema_version(self) -> str:
        return "1.0"


def test_connector_implements_required_contract():
    connector = FakeConnector()

    connector.authorize()

    assert connector.schema_version == "1.0"
    assert connector.health().healthy


def test_backfill_returns_page():
    connector = FakeConnector()

    page = connector.backfill("companies")

    assert page.records == ()
    assert page.next_cursor is None
    assert not page.has_more


def test_incremental_sync_accepts_saved_cursor():
    connector = FakeConnector()
    cursor = SyncCursor({"after": "12345"})

    page = connector.incremental_sync("companies", cursor)

    assert page.records == ()


def test_webhook_handler_receives_payload():
    connector = FakeConnector()
    payload = {"event": "company.updated"}

    result = connector.webhook_handler(payload, {})

    assert result == [payload]


def test_cursor_is_serializable():
    cursor = SyncCursor({"after": "12345", "offset": 10})

    assert cursor.to_dict() == {"after": "12345", "offset": 10}


def test_crm_record_preserves_source_properties():
    record = CRMRecord(
        object_type="companies",
        external_id="company-1",
        properties={"name": "Acme", "domain": "acme.com"},
    )

    assert record.external_id == "company-1"
    assert record.properties["name"] == "Acme"


def test_incomplete_connector_cannot_be_instantiated():
    class IncompleteConnector(Connector):
        pass

    with pytest.raises(TypeError):
        IncompleteConnector()
