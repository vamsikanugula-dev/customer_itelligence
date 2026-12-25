from urllib.parse import parse_qs, urlparse

import pytest
from connectors.hubspot.config import HubSpotConfig
from connectors.hubspot.oauth import (
    AUTHORIZATION_URL,
    HubSpotOAuth,
)


class FakeOAuthStateStore:
    """Test-only state store with one-time consumption."""

    def __init__(self):
        self.values = {}
        self.saved_ttl = None

    def save(self, state, payload, ttl_seconds):
        self.values[state] = payload
        self.saved_ttl = ttl_seconds

    def consume(self, state):
        return self.values.pop(state, None)


@pytest.fixture
def config():
    return HubSpotConfig(
        client_id="test-client-id",
        client_secret="test-client-secret",
        redirect_uri="http://localhost:8000/oauth/callback",
    )


@pytest.fixture
def state_store():
    return FakeOAuthStateStore()


@pytest.fixture
def oauth(config, state_store):
    return HubSpotOAuth(config, state_store)


def test_creates_valid_authorization_url(oauth):
    result = oauth.create_authorization("tenant-123")

    parsed = urlparse(result.authorization_url)
    params = parse_qs(parsed.query)

    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == AUTHORIZATION_URL
    assert params["client_id"] == ["test-client-id"]
    assert params["redirect_uri"] == ["http://localhost:8000/oauth/callback"]
    assert params["scope"] == [" ".join(oauth.config.scopes)]
    assert params["state"] == [result.state]


def test_state_is_cryptographically_random(oauth):
    first = oauth.create_authorization("tenant-123")
    second = oauth.create_authorization("tenant-123")

    assert first.state != second.state
    assert len(first.state) >= 32


def test_saves_state_with_ttl(oauth, state_store):
    result = oauth.create_authorization("tenant-123")

    assert result.state in state_store.values
    assert state_store.saved_ttl == 600


def test_callback_returns_original_tenant(oauth):
    result = oauth.create_authorization("tenant-123")

    tenant_id = oauth.validate_callback(result.state)

    assert tenant_id == "tenant-123"


def test_state_can_only_be_used_once(oauth):
    result = oauth.create_authorization("tenant-123")

    assert oauth.validate_callback(result.state) == "tenant-123"

    with pytest.raises(ValueError, match="Invalid, expired, or already-used"):
        oauth.validate_callback(result.state)


def test_rejects_unknown_state(oauth):
    with pytest.raises(ValueError, match="Invalid, expired, or already-used"):
        oauth.validate_callback("unknown-state")


def test_rejects_empty_state(oauth):
    with pytest.raises(ValueError, match="cannot be empty"):
        oauth.validate_callback("")


def test_rejects_empty_tenant_id(oauth):
    with pytest.raises(ValueError, match="tenant_id cannot be empty"):
        oauth.create_authorization("   ")


def test_rejects_invalid_ttl(config, state_store):
    with pytest.raises(ValueError, match="TTL must be positive"):
        HubSpotOAuth(config, state_store, state_ttl_seconds=0)
