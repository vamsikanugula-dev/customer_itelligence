import json
from datetime import UTC, datetime

import httpx
import pytest
from connectors.hubspot.client import HubSpotClient
from connectors.hubspot.connector import HubSpotConnector
from connectors.models import SyncCursor


class FakeTokenStore:
    def get(self, installation_id):
        from datetime import timedelta

        from connectors.hubspot.tokens import HubSpotTokenSet

        return HubSpotTokenSet(
            access_token="test-access-token",
            refresh_token="test-refresh-token",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )


class FakeTokenRefresher:
    def refresh(self, installation_id):
        raise AssertionError("Token refresh should not be required")


def make_connector(handler, page_size=100):
    client = HubSpotClient(
        installation_id="test-installation",
        token_store=FakeTokenStore(),
        token_refresher=FakeTokenRefresher(),
        transport=httpx.MockTransport(handler),
    )

    return HubSpotConnector(client, page_size=page_size)


@pytest.mark.parametrize("object_type", ["companies", "contacts", "deals"])
def test_backfill_fetches_correct_object_type(object_type):
    get_requests = []
    post_requests = []

    def handler(request):
        if request.method == "POST":
            post_requests.append(request)

            assert request.url.path.endswith(
                f"/associations/{object_type}/companies/batch/read"
            )

            body = json.loads(request.read().decode("utf-8"))
            assert body == {"inputs": [{"id": "123"}]}

            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "from": {"id": "123"},
                            "to": [{"toObjectId": 456}],
                        }
                    ]
                },
            )

        assert request.method == "GET"
        assert request.url.path.endswith(f"/crm/v3/objects/{object_type}")
        assert request.url.params["limit"] == "100"

        get_requests.append(request)

        if len(get_requests) == 1:
            assert request.url.params["archived"] == "false"

            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "123",
                            "properties": {
                                "name": "Example",
                                "hs_lastmodifieddate": ("2026-12-12T10:00:00Z"),
                            },
                            "archived": False,
                        }
                    ]
                },
            )

        assert request.url.params["archived"] == "true"

        return httpx.Response(200, json={"results": []})

    connector = make_connector(handler)

    try:
        active_page = connector.backfill(object_type)

        assert len(active_page.records) == 1
        assert active_page.records[0].external_id == "123"
        assert active_page.records[0].object_type == object_type
        assert active_page.records[0].archived is False
        assert active_page.records[0].raw_payload["id"] == "123"

        assert active_page.has_more is True
        assert active_page.next_cursor is not None
        assert active_page.next_cursor.to_dict() == {
            "archived": True,
        }

        archived_page = connector.backfill(
            object_type,
            active_page.next_cursor,
        )

        assert archived_page.records == ()
        assert archived_page.has_more is False
        assert archived_page.next_cursor is None

        assert len(get_requests) == 2

        if object_type in ("contacts", "deals"):
            assert len(post_requests) == 1
        else:
            assert len(post_requests) == 0

    finally:
        connector.close()


def test_backfill_sends_saved_after_cursor():
    def handler(request):
        assert request.method == "GET"
        assert request.url.params["after"] == "cursor-2"
        assert request.url.params["archived"] == "false"

        return httpx.Response(200, json={"results": []})

    connector = make_connector(handler)

    try:
        page = connector.backfill(
            "companies",
            SyncCursor({"after": "cursor-2"}),
        )

        assert page.records == ()
        assert page.has_more is True
        assert page.next_cursor is not None
        assert page.next_cursor.to_dict() == {
            "archived": True,
        }

    finally:
        connector.close()


def test_backfill_returns_next_cursor():
    def handler(request):
        assert request.method == "GET"
        assert request.url.params["archived"] == "false"

        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "company-1",
                        "properties": {"name": "Acme"},
                    }
                ],
                "paging": {"next": {"after": "cursor-2"}},
            },
        )

    connector = make_connector(handler)

    try:
        page = connector.backfill("companies")

        assert page.has_more is True
        assert page.next_cursor is not None
        assert page.next_cursor.to_dict() == {
            "after": "cursor-2",
            "archived": False,
        }

    finally:
        connector.close()


def test_incremental_sync_sends_search_filter():
    def handler(request):
        assert request.method == "POST"
        assert request.url.path.endswith("/crm/v3/objects/companies/search")

        payload = json.loads(request.read().decode("utf-8"))
        filter_item = payload["filterGroups"][0]["filters"][0]

        assert filter_item["propertyName"] == "hs_lastmodifieddate"
        assert filter_item["operator"] == "GTE"
        assert filter_item["value"] == "1797070000000"

        assert payload["sorts"][0]["propertyName"] == ("hs_lastmodifieddate")

        return httpx.Response(200, json={"results": []})

    connector = make_connector(handler)

    try:
        page = connector.incremental_sync(
            "companies",
            SyncCursor({"since": 1797070000000}),
        )

        assert page.records == ()
        assert page.has_more is False
    finally:
        connector.close()


def test_incremental_sync_preserves_since_across_pages():
    def handler(request):
        payload = json.loads(request.read().decode("utf-8"))

        assert payload["after"] == "page-2"
        assert payload["filterGroups"][0]["filters"][0]["value"] == ("1797070000000")

        return httpx.Response(200, json={"results": []})

    connector = make_connector(handler)

    try:
        page = connector.incremental_sync(
            "companies",
            SyncCursor(
                {
                    "since": 1797070000000,
                    "after": "page-2",
                }
            ),
        )

        assert page.has_more is False
    finally:
        connector.close()


def test_incremental_sync_preserves_watermark_when_resuming_pagination():
    request_count = 0

    def handler(request):
        nonlocal request_count
        request_count += 1

        payload = json.loads(request.read().decode("utf-8"))

        filter_value = payload["filterGroups"][0]["filters"][0]["value"]
        assert filter_value == "1700000000000"

        if request_count == 1:
            assert "after" not in payload

            return httpx.Response(
                200,
                json={
                    "results": [],
                    "paging": {"next": {"after": "page-2"}},
                },
            )

        assert payload["after"] == "page-2"

        return httpx.Response(
            200,
            json={
                "results": [],
                "paging": {"next": {"after": "page-3"}},
            },
        )

    connector = make_connector(handler)

    try:
        first_page = connector.incremental_sync(
            "companies",
            SyncCursor({"since": 1700000000000}),
        )

        assert first_page.has_more is True
        assert first_page.next_cursor is not None

        first_cursor = first_page.next_cursor.to_dict()
        original_watermark = first_cursor["watermark"]

        assert first_cursor["after"] == "page-2"

        resumed_page = connector.incremental_sync(
            "companies",
            first_page.next_cursor,
        )

        assert resumed_page.has_more is True
        assert resumed_page.next_cursor is not None

        resumed_cursor = resumed_page.next_cursor.to_dict()

        assert resumed_cursor["after"] == "page-3"
        assert resumed_cursor["since"] == 1700000000000
        assert resumed_cursor["watermark"] == original_watermark
        assert request_count == 2

    finally:
        connector.close()


def test_completed_incremental_sync_advances_watermark():
    def handler(request):
        payload = json.loads(request.read().decode("utf-8"))

        assert payload["filterGroups"][0]["filters"][0]["value"] == ("1700000000000")

        return httpx.Response(200, json={"results": []})

    connector = make_connector(handler)

    try:
        page = connector.incremental_sync(
            "companies",
            SyncCursor({"since": 1700000000000}),
        )

        assert page.has_more is False
        assert page.next_cursor is not None

        cursor_value = page.next_cursor.to_dict()

        assert "after" not in cursor_value
        assert cursor_value["since"] >= 1700000000000
        assert "watermark" not in cursor_value
    finally:
        connector.close()


def test_record_updated_at_is_timezone_aware():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "contact-1",
                        "properties": {"hs_lastmodifieddate": ("2026-12-12T10:30:00Z")},
                    }
                ]
            },
        )

    connector = make_connector(handler)

    try:
        page = connector.backfill("contacts")
        updated_at = page.records[0].updated_at

        assert updated_at is not None
        assert updated_at.tzinfo is not None
        assert updated_at.utcoffset().total_seconds() == 0
    finally:
        connector.close()


def test_archived_record_is_preserved():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "company-1",
                        "properties": {"name": "Acme"},
                        "archived": True,
                    }
                ]
            },
        )

    connector = make_connector(handler)

    try:
        page = connector.backfill("companies")
        assert page.records[0].archived is True
    finally:
        connector.close()


def test_webhook_normalizes_creation_and_deletion_events():
    connector = make_connector(lambda request: httpx.Response(200))

    payload = {
        "events": [
            {
                "subscriptionType": "company.creation",
                "objectId": 100,
                "occurredAt": 1797070000000,
            },
            {
                "subscriptionType": "contact.deletion",
                "objectId": 200,
                "occurredAt": 1797070000001,
            },
            {
                "subscriptionType": "deal.propertyChange",
                "objectId": 300,
                "occurredAt": 1797070000002,
            },
        ]
    }

    try:
        events = connector.webhook_handler(payload, {})

        assert len(events) == 3
        assert events[0]["object_type"] == "companies"
        assert events[0]["external_id"] == "100"
        assert events[0]["archived"] is False

        assert events[1]["object_type"] == "contacts"
        assert events[1]["external_id"] == "200"
        assert events[1]["archived"] is True

        assert events[2]["object_type"] == "deals"
        assert events[2]["archived"] is False
    finally:
        connector.close()


def test_webhook_ignores_unsupported_object_types():
    connector = make_connector(lambda request: httpx.Response(200))

    try:
        events = connector.webhook_handler(
            {
                "events": [
                    {
                        "subscriptionType": "ticket.creation",
                        "objectId": 123,
                    }
                ]
            },
            {},
        )

        assert events == []
    finally:
        connector.close()


def test_webhook_rejects_invalid_payload():
    connector = make_connector(lambda request: httpx.Response(200))

    try:
        with pytest.raises(ValueError, match="must contain events"):
            connector.webhook_handler({}, {})
    finally:
        connector.close()


def test_rejects_invalid_object_type():
    connector = make_connector(lambda request: httpx.Response(200))

    try:
        with pytest.raises(ValueError, match="Unsupported HubSpot"):
            connector.backfill("tickets")
    finally:
        connector.close()


def test_rejects_invalid_page_size():
    with pytest.raises(ValueError, match="page_size"):
        make_connector(
            lambda request: httpx.Response(200),
            page_size=101,
        )


def test_rejects_invalid_hubspot_response():
    connector = make_connector(
        lambda request: httpx.Response(
            200,
            json={"unexpected": "response"},
        )
    )

    try:
        with pytest.raises(ValueError, match="results list"):
            connector.backfill("companies")
    finally:
        connector.close()


def test_incremental_contact_sync_fetches_company_association():
    def handler(request):
        if request.url.path.endswith("/contacts/search"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "contact-101",
                            "properties": {
                                "firstname": "John",
                                "lastname": "Smith",
                                "email": "john@example.com",
                                "jobtitle": "Engineer",
                            },
                        }
                    ]
                },
            )

        assert request.method == "POST"
        assert request.url.path.endswith("/associations/contacts/companies/batch/read")

        body = json.loads(request.read().decode("utf-8"))
        assert body == {"inputs": [{"id": "contact-101"}]}

        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "from": {"id": "contact-101"},
                        "to": [{"toObjectId": 501}],
                    }
                ]
            },
        )

    connector = make_connector(handler)

    try:
        page = connector.incremental_sync(
            "contacts",
            SyncCursor({"since": 1797070000000}),
        )

        assert len(page.records) == 1
        assert page.records[0].properties["name"] == "John Smith"
        assert page.records[0].properties["company_crm_id"] == "501"
        assert page.records[0].raw_payload["id"] == "contact-101"
    finally:
        connector.close()


def test_incremental_deal_sync_fetches_company_association():
    def handler(request):
        if request.url.path.endswith("/deals/search"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "deal-201",
                            "properties": {
                                "dealname": "Enterprise contract",
                                "dealstage": "closedwon",
                                "pipeline": "default",
                                "amount": "5000",
                                "hs_currency_code": "USD",
                                "closedate": "2026-12-31",
                            },
                        }
                    ]
                },
            )

        assert request.url.path.endswith("/associations/deals/companies/batch/read")

        body = json.loads(request.read().decode("utf-8"))
        assert body == {"inputs": [{"id": "deal-201"}]}

        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "from": {"id": "deal-201"},
                        "to": [{"toObjectId": 601}],
                    }
                ]
            },
        )

    connector = make_connector(handler)

    try:
        page = connector.incremental_sync(
            "deals",
            SyncCursor({"since": 1797070000000}),
        )

        assert len(page.records) == 1
        assert page.records[0].properties["name"] == "Enterprise contract"
        assert page.records[0].properties["stage"] == "closedwon"
        assert page.records[0].properties["company_crm_id"] == "601"
        assert page.records[0].properties["close_date"] == "2026-12-31"
    finally:
        connector.close()


def test_association_requests_are_split_into_batches_of_1000():
    requested_batch_sizes = []

    def handler(request):
        if request.url.path.endswith("/contacts/search"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": str(index),
                            "properties": {
                                "firstname": "Test",
                                "lastname": str(index),
                            },
                        }
                        for index in range(1001)
                    ]
                },
            )

        assert request.url.path.endswith("/associations/contacts/companies/batch/read")

        body = json.loads(request.read().decode("utf-8"))
        inputs = body["inputs"]
        requested_batch_sizes.append(len(inputs))

        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "from": {"id": item["id"]},
                        "to": [],
                    }
                    for item in inputs
                ]
            },
        )

    connector = make_connector(handler)

    try:
        page = connector.incremental_sync(
            "contacts",
            SyncCursor({"since": 1797070000000}),
        )

        assert len(page.records) == 1001
        assert requested_batch_sizes == [1000, 1]
    finally:
        connector.close()


@pytest.mark.parametrize(
    ("object_type", "properties"),
    [
        (
            "companies",
            {
                "name": "Acme Ltd",
                "domain": "acme.com",
            },
        ),
        (
            "contacts",
            {
                "firstname": "John",
                "lastname": "Doe",
                "email": "john@acme.com",
            },
        ),
        (
            "deals",
            {
                "dealname": "Enterprise Contract",
                "dealstage": "closedwon",
                "pipeline": "default",
                "amount": "5000",
                "hs_currency_code": "USD",
                "closedate": "2026-12-31",
            },
        ),
    ],
)
def test_fetch_record_returns_normalized_record(
    object_type,
    properties,
):
    get_requests = []
    post_requests = []

    raw_payload = {
        "id": "123",
        "properties": {
            **properties,
            "hs_lastmodifieddate": "2026-12-12T10:00:00Z",
        },
        "archived": False,
    }

    def handler(request):
        if request.method == "GET":
            get_requests.append(request)

            assert request.url.path.endswith(f"/crm/v3/objects/{object_type}/123")
            assert "hs_lastmodifieddate" in request.url.params["properties"]

            return httpx.Response(200, json=raw_payload)

        assert request.method == "POST"
        post_requests.append(request)

        assert request.url.path.endswith(
            f"/associations/{object_type}/companies/batch/read"
        )

        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "from": {"id": "123"},
                        "to": [{"toObjectId": 456}],
                    }
                ]
            },
        )

    connector = make_connector(handler)

    try:
        record = connector.fetch_record(object_type, "123")

        assert record.object_type == object_type
        assert record.external_id == "123"
        assert record.archived is False
        assert record.raw_payload == raw_payload
        assert record.updated_at is not None

        assert len(get_requests) == 1

        if object_type in ("contacts", "deals"):
            assert len(post_requests) == 1
            assert record.properties["company_crm_id"] == "456"
        else:
            assert len(post_requests) == 0

    finally:
        connector.close()


@pytest.mark.parametrize("external_id", ["", " ", None])
def test_fetch_record_rejects_invalid_external_id(external_id):
    connector = make_connector(lambda request: httpx.Response(200, json={}))

    try:
        with pytest.raises(ValueError, match="external_id"):
            connector.fetch_record("companies", external_id)

    finally:
        connector.close()
