from datetime import UTC, datetime, timedelta

import httpx
import pytest
from connectors.hubspot.config import HubSpotConfig
from connectors.hubspot.tokens import (
    TOKEN_URL,
    HubSpotOAuthError,
    HubSpotOAuthTokenClient,
    HubSpotTokenSet,
)


class FakeTokenStore:
    def __init__(self):
        self.tokens = {}

    def save(self, installation_id, tokens):
        self.tokens[installation_id] = tokens

    def get(self, installation_id):
        return self.tokens.get(installation_id)

    def delete(self, installation_id):
        self.tokens.pop(installation_id, None)


@pytest.fixture
def config():
    return HubSpotConfig(
        client_id="test-client-id",
        client_secret="test-client-secret",
        redirect_uri="http://localhost:8000/oauth/callback",
    )


@pytest.fixture
def token_store():
    return FakeTokenStore()


@pytest.fixture
def token_payload():
    return {
        "access_token": "new-access-token",
        "refresh_token": "new-refresh-token",
        "expires_in": 1800,
        "token_type": "Bearer",
    }


def make_client(config, token_store, handler):
    transport = httpx.MockTransport(handler)
    return HubSpotOAuthTokenClient(
        config=config,
        token_store=token_store,
        transport=transport,
    )


def test_exchanges_authorization_code(config, token_store, token_payload):
    def handler(request):
        assert request.url == httpx.URL(TOKEN_URL)

        assert "authorization_code" in request.content.decode()
        assert request.method == "POST"

        return httpx.Response(200, json=token_payload)

    client = make_client(config, token_store, handler)

    try:
        tokens = client.exchange_code("installation-1", "test-code")

        assert tokens.access_token == "new-access-token"
        assert tokens.refresh_token == "new-refresh-token"
        assert tokens.token_type == "Bearer"
        assert tokens.expires_at > datetime.now(UTC)
        assert token_store.get("installation-1") == tokens
    finally:
        client.close()


def test_refreshes_existing_tokens(config, token_store, token_payload):
    old_tokens = HubSpotTokenSet(
        access_token="old-access-token",
        refresh_token="old-refresh-token",
        expires_at=datetime.now(UTC),
    )
    token_store.save("installation-1", old_tokens)

    def handler(request):
        body = request.content.decode()
        assert "refresh_token" in body
        assert "old-refresh-token" in body

        return httpx.Response(200, json=token_payload)

    client = make_client(config, token_store, handler)

    try:
        tokens = client.refresh("installation-1")

        assert tokens.access_token == "new-access-token"
        assert tokens.refresh_token == "new-refresh-token"
        assert token_store.get("installation-1") == tokens
    finally:
        client.close()


def test_refresh_rejects_missing_stored_tokens(config, token_store):
    client = make_client(
        config,
        token_store,
        lambda request: httpx.Response(200, json={}),
    )

    try:
        with pytest.raises(HubSpotOAuthError, match="No stored OAuth tokens"):
            client.refresh("installation-missing")
    finally:
        client.close()


def test_rejects_empty_authorization_code(config, token_store):
    client = make_client(
        config,
        token_store,
        lambda request: httpx.Response(200, json={}),
    )

    try:
        with pytest.raises(ValueError, match="Authorization code cannot be empty"):
            client.exchange_code("installation-1", " ")
    finally:
        client.close()


def test_rejects_empty_installation_id(config, token_store):
    client = make_client(
        config,
        token_store,
        lambda request: httpx.Response(200, json={}),
    )

    try:
        with pytest.raises(ValueError, match="installation_id cannot be empty"):
            client.exchange_code(" ", "test-code")
    finally:
        client.close()


def test_handles_hubspot_http_error(config, token_store):
    client = make_client(
        config,
        token_store,
        lambda request: httpx.Response(401, json={"message": "Unauthorized"}),
    )

    try:
        with pytest.raises(HubSpotOAuthError, match="HTTP 401"):
            client.exchange_code("installation-1", "bad-code")
    finally:
        client.close()


def test_rejects_incomplete_token_response(config, token_store):
    client = make_client(
        config,
        token_store,
        lambda request: httpx.Response(
            200,
            json={"access_token": "access-only"},
        ),
    )

    try:
        with pytest.raises(HubSpotOAuthError, match="incomplete or invalid"):
            client.exchange_code("installation-1", "test-code")
    finally:
        client.close()


def test_does_not_expose_tokens_in_repr():
    tokens = HubSpotTokenSet(
        access_token="secret-access",
        refresh_token="secret-refresh",
        expires_at=datetime.now(UTC),
    )

    assert "secret-access" not in repr(tokens)
    assert "secret-refresh" not in repr(tokens)


def test_rejects_naive_expiration_datetime():
    with pytest.raises(ValueError, match="timezone-aware"):
        HubSpotTokenSet(
            access_token="access",
            refresh_token="refresh",
            expires_at=datetime.now(),
        )


def test_invalid_grant_requires_reauthorization(
    config,
    token_store,
):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "Refresh token is invalid",
            },
        )
    )

    client = HubSpotOAuthTokenClient(
        config,
        token_store,
        transport=transport,
    )

    token_store.save(
        "installation-1",
        HubSpotTokenSet(
            access_token="access",
            refresh_token="refresh",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        ),
    )

    try:
        with pytest.raises(HubSpotOAuthError) as exc_info:
            client.refresh("installation-1")

        assert exc_info.value.requires_reauthorization is True
        assert exc_info.value.error_code == "invalid_grant"
        assert exc_info.value.status_code == 400
    finally:
        client.close()


def test_temporary_oauth_failure_does_not_require_reauthorization(
    config,
    token_store,
):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            500,
            json={"error": "server_error"},
        )
    )

    client = HubSpotOAuthTokenClient(
        config,
        token_store,
        transport=transport,
    )

    token_store.save(
        "installation-1",
        HubSpotTokenSet(
            access_token="access",
            refresh_token="refresh",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        ),
    )

    try:
        with pytest.raises(HubSpotOAuthError) as exc_info:
            client.refresh("installation-1")

        assert exc_info.value.requires_reauthorization is False
        assert exc_info.value.error_code == "server_error"
        assert exc_info.value.status_code == 500
    finally:
        client.close()
