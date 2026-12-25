import json

import pytest
from connectors.hubspot.state_store import RedisOAuthStateStore


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.expirations = {}

    def set(self, key, value, ex=None):
        self.values[key] = value
        self.expirations[key] = ex
        return True

    def getdel(self, key):
        return self.values.pop(key, None)


@pytest.fixture
def redis_client():
    return FakeRedis()


@pytest.fixture
def store(redis_client):
    return RedisOAuthStateStore(redis_client)


def test_saves_state_with_ttl(store, redis_client):
    store.save(
        "state-123",
        {"tenant_id": "tenant-456"},
        ttl_seconds=600,
    )

    key = "customer-intelligence:hubspot:oauth-state:state-123"

    assert json.loads(redis_client.values[key]) == {"tenant_id": "tenant-456"}
    assert redis_client.expirations[key] == 600


def test_consumes_state_once(store):
    store.save("state-123", {"tenant_id": "tenant-456"}, 600)

    assert store.consume("state-123") == {"tenant_id": "tenant-456"}
    assert store.consume("state-123") is None


def test_returns_none_for_unknown_state(store):
    assert store.consume("unknown-state") is None


def test_rejects_empty_state_on_save(store):
    with pytest.raises(ValueError, match="cannot be empty"):
        store.save("", {"tenant_id": "tenant-456"}, 600)


def test_rejects_invalid_ttl(store):
    with pytest.raises(ValueError, match="TTL must be positive"):
        store.save("state-123", {"tenant_id": "tenant-456"}, 0)


def test_rejects_empty_key_prefix(redis_client):
    with pytest.raises(ValueError, match="key prefix cannot be empty"):
        RedisOAuthStateStore(redis_client, key_prefix="")


def test_rejects_invalid_json_payload(redis_client):
    store = RedisOAuthStateStore(redis_client)
    key = "customer-intelligence:hubspot:oauth-state:state-123"
    redis_client.values[key] = "{invalid-json"

    with pytest.raises(json.JSONDecodeError):
        store.consume("state-123")


def test_rejects_non_string_payload_values(redis_client):
    store = RedisOAuthStateStore(redis_client)
    key = "customer-intelligence:hubspot:oauth-state:state-123"
    redis_client.values[key] = json.dumps({"tenant_id": 123})

    with pytest.raises(ValueError, match="Invalid OAuth state payload"):
        store.consume("state-123")
