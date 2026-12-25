from datetime import UTC, datetime, timedelta

import httpx
import pytest
from connectors.hubspot.client import (
    HUBSPOT_API_BASE_URL,
    HubSpotAPIError,
    HubSpotClient,
)
from connectors.hubspot.tokens import HubSpotTokenSet


def make_tokens(
    access_token="access-token",
    refresh_token="refresh-token",
    expires_in=3600,
):
    return HubSpotTokenSet(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
    )


class FakeTokenStore:
    def __init__(self, tokens=None):
        self.tokens = tokens

    def get(self, installation_id):
        return self.tokens


class FakeTokenRefresher:
    def __init__(self, token_store, refreshed_tokens=None):
        self.token_store = token_store
        self.refreshed_tokens = refreshed_tokens or make_tokens(
            access_token="refreshed-access-token",
            refresh_token="rotated-refresh-token",
        )
        self.calls = 0

    def refresh(self, installation_id):
        self.calls += 1
        self.token_store.tokens = self.refreshed_tokens
        return self.refreshed_tokens


@pytest.fixture
def token_store():
    return FakeTokenStore(make_tokens())


@pytest.fixture
def refresher(token_store):
    return FakeTokenRefresher(token_store)


def make_client(token_store, refresher, handler):
    return HubSpotClient(
        installation_id="installation-1",
        token_store=token_store,
        token_refresher=refresher,
        transport=httpx.MockTransport(handler),
    )


def test_sends_authenticated_request(token_store, refresher):
    def handler(request):
        assert request.url == httpx.URL(
            f"{HUBSPOT_API_BASE_URL}/crm/v3/objects/companies"
        )
        assert request.headers["Authorization"] == "Bearer access-token"
        return httpx.Response(200, json={"results": []})

    client = make_client(token_store, refresher, handler)

    try:
        response = client.request("GET", "/crm/v3/objects/companies")

        assert response.status_code == 200
        assert refresher.calls == 0
    finally:
        client.close()


def test_refreshes_expired_token_before_request(token_store):
    token_store.tokens = make_tokens(expires_in=30)
    refresher = FakeTokenRefresher(token_store)

    def handler(request):
        assert request.headers["Authorization"] == ("Bearer refreshed-access-token")
        return httpx.Response(200, json={"results": []})

    client = make_client(token_store, refresher, handler)

    try:
        client.request("GET", "crm/v3/objects/companies")

        assert refresher.calls == 1
    finally:
        client.close()


def test_retries_once_after_401(token_store):
    refresher = FakeTokenRefresher(token_store)
    request_count = 0

    def handler(request):
        nonlocal request_count
        request_count += 1

        if request_count == 1:
            assert request.headers["Authorization"] == "Bearer access-token"
            return httpx.Response(401)

        assert request.headers["Authorization"] == ("Bearer refreshed-access-token")
        return httpx.Response(200, json={"results": []})

    client = make_client(token_store, refresher, handler)

    try:
        response = client.request("GET", "crm/v3/objects/companies")

        assert response.status_code == 200
        assert request_count == 2
        assert refresher.calls == 1
    finally:
        client.close()


def test_does_not_retry_repeated_401(token_store):
    refresher = FakeTokenRefresher(token_store)
    request_count = 0

    def handler(request):
        nonlocal request_count
        request_count += 1
        return httpx.Response(401)

    client = make_client(token_store, refresher, handler)

    try:
        with pytest.raises(HubSpotAPIError) as error:
            client.request("GET", "crm/v3/objects/companies")

        assert error.value.status_code == 401
        assert request_count == 2
        assert refresher.calls == 1
    finally:
        client.close()


def test_rejects_missing_tokens():
    token_store = FakeTokenStore()
    refresher = FakeTokenRefresher(token_store)

    client = make_client(
        token_store,
        refresher,
        lambda request: httpx.Response(200),
    )

    try:
        with pytest.raises(HubSpotAPIError, match="No OAuth tokens"):
            client.request("GET", "crm/v3/objects/companies")
    finally:
        client.close()


def test_reports_api_errors_without_response_body(token_store, refresher):
    def handler(request):
        return httpx.Response(
            500,
            json={"message": "internal error"},
        )

    client = make_client(token_store, refresher, handler)

    try:
        with pytest.raises(HubSpotAPIError) as error:
            client.request("GET", "crm/v3/objects/companies")

        assert error.value.status_code == 500
        assert "internal error" not in str(error.value)
    finally:
        client.close()


def test_rejects_empty_path(token_store, refresher):
    client = make_client(
        token_store,
        refresher,
        lambda request: httpx.Response(200),
    )

    try:
        with pytest.raises(ValueError, match="path cannot be empty"):
            client.request("GET", "")
    finally:
        client.close()


def test_rejects_absolute_url(token_store, refresher):
    client = make_client(
        token_store,
        refresher,
        lambda request: httpx.Response(200),
    )

    try:
        with pytest.raises(ValueError, match="relative HubSpot API paths"):
            client.request("GET", "https://example.com/api")
    finally:
        client.close()


def test_rejects_invalid_refresh_skew(token_store, refresher):
    with pytest.raises(ValueError, match="Refresh skew cannot be negative"):
        HubSpotClient(
            installation_id="installation-1",
            token_store=token_store,
            token_refresher=refresher,
            refresh_skew_seconds=-1,
        )


def test_rejects_empty_installation_id(token_store, refresher):
    with pytest.raises(ValueError, match="installation_id cannot be empty"):
        HubSpotClient(
            installation_id=" ",
            token_store=token_store,
            token_refresher=refresher,
        )


def test_retries_429_using_retry_after_header(token_store):
    refresher = FakeTokenRefresher(token_store)
    request_count = 0
    sleep_calls = []

    def handler(request):
        nonlocal request_count
        request_count += 1

        if request_count == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "2"},
            )

        return httpx.Response(200, json={"results": []})

    client = HubSpotClient(
        installation_id="installation-1",
        token_store=token_store,
        token_refresher=refresher,
        transport=httpx.MockTransport(handler),
        sleep=sleep_calls.append,
    )

    try:
        response = client.request("GET", "crm/v3/objects/companies")

        assert response.status_code == 200
        assert request_count == 2
        assert sleep_calls == [2.0]
    finally:
        client.close()


def test_retries_429_using_http_date_retry_after(token_store):
    refresher = FakeTokenRefresher(token_store)
    request_count = 0
    sleep_calls = []

    retry_at = datetime.now(UTC) + timedelta(seconds=5)
    retry_after = retry_at.strftime("%a, %d %b %Y %H:%M:%S GMT")

    def handler(request):
        nonlocal request_count
        request_count += 1

        if request_count == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": retry_after},
            )

        return httpx.Response(200, json={"results": []})

    client = HubSpotClient(
        installation_id="installation-1",
        token_store=token_store,
        token_refresher=refresher,
        transport=httpx.MockTransport(handler),
        sleep=sleep_calls.append,
    )

    try:
        response = client.request("GET", "crm/v3/objects/companies")

        assert response.status_code == 200
        assert request_count == 2
        assert len(sleep_calls) == 1
        assert 0 <= sleep_calls[0] <= 5
    finally:
        client.close()


def test_invalid_retry_after_uses_exponential_backoff(token_store):
    refresher = FakeTokenRefresher(token_store)
    request_count = 0
    sleep_calls = []

    def handler(request):
        nonlocal request_count
        request_count += 1

        if request_count == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "invalid"},
            )

        return httpx.Response(200, json={"results": []})

    client = HubSpotClient(
        installation_id="installation-1",
        token_store=token_store,
        token_refresher=refresher,
        transport=httpx.MockTransport(handler),
        sleep=sleep_calls.append,
    )

    try:
        response = client.request("GET", "crm/v3/objects/companies")

        assert response.status_code == 200
        assert request_count == 2
        assert sleep_calls == [0.5]
    finally:
        client.close()


def test_retries_transient_5xx_with_exponential_backoff(token_store):
    refresher = FakeTokenRefresher(token_store)
    request_count = 0
    sleep_calls = []

    def handler(request):
        nonlocal request_count
        request_count += 1

        if request_count < 3:
            return httpx.Response(503)

        return httpx.Response(200, json={"results": []})

    client = HubSpotClient(
        installation_id="installation-1",
        token_store=token_store,
        token_refresher=refresher,
        transport=httpx.MockTransport(handler),
        sleep=sleep_calls.append,
    )

    try:
        response = client.request("GET", "crm/v3/objects/companies")

        assert response.status_code == 200
        assert request_count == 3
        assert sleep_calls == [0.5, 1.0]
    finally:
        client.close()


def test_stops_after_maximum_retries(token_store):
    refresher = FakeTokenRefresher(token_store)
    request_count = 0
    sleep_calls = []

    def handler(request):
        nonlocal request_count
        request_count += 1
        return httpx.Response(503)

    client = HubSpotClient(
        installation_id="installation-1",
        token_store=token_store,
        token_refresher=refresher,
        transport=httpx.MockTransport(handler),
        max_retries=2,
        sleep=sleep_calls.append,
    )

    try:
        with pytest.raises(HubSpotAPIError) as error:
            client.request("GET", "crm/v3/objects/companies")

        assert error.value.status_code == 503
        assert request_count == 3
        assert sleep_calls == [0.5, 1.0]
    finally:
        client.close()


def test_does_not_retry_non_retryable_4xx(token_store):
    refresher = FakeTokenRefresher(token_store)
    request_count = 0
    sleep_calls = []

    def handler(request):
        nonlocal request_count
        request_count += 1
        return httpx.Response(400)

    client = HubSpotClient(
        installation_id="installation-1",
        token_store=token_store,
        token_refresher=refresher,
        transport=httpx.MockTransport(handler),
        sleep=sleep_calls.append,
    )

    try:
        with pytest.raises(HubSpotAPIError) as error:
            client.request("GET", "crm/v3/objects/companies")

        assert error.value.status_code == 400
        assert request_count == 1
        assert sleep_calls == []
    finally:
        client.close()


def test_rejects_negative_max_retries(token_store, refresher):
    with pytest.raises(ValueError, match="max_retries cannot be negative"):
        HubSpotClient(
            installation_id="installation-1",
            token_store=token_store,
            token_refresher=refresher,
            max_retries=-1,
        )
