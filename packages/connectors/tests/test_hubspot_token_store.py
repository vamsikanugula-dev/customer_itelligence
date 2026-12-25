from datetime import UTC, datetime, timedelta

import pytest
from connectors.hubspot.token_store import (
    RedisOAuthTokenStore,
    TokenStoreError,
)
from connectors.hubspot.tokens import HubSpotTokenSet
from cryptography.fernet import Fernet


class FakeRedis:
    def __init__(self):
        self.values = {}

    def set(self, key, value):
        self.values[key] = value
        return True

    def get(self, key):
        return self.values.get(key)

    def delete(self, key):
        return int(self.values.pop(key, None) is not None)


@pytest.fixture
def redis_client():
    return FakeRedis()


@pytest.fixture
def encryption_key():
    return Fernet.generate_key().decode("ascii")


@pytest.fixture
def store(redis_client, encryption_key):
    return RedisOAuthTokenStore(redis_client, encryption_key)


@pytest.fixture
def tokens():
    return HubSpotTokenSet(
        access_token="secret-access-token",
        refresh_token="secret-refresh-token",
        expires_at=datetime.now(UTC) + timedelta(seconds=1800),
    )


def test_saves_encrypted_tokens(store, redis_client, tokens):
    store.save("installation-1", tokens)

    key = "customer-intelligence:hubspot:tokens:installation-1"
    stored_value = redis_client.values[key]

    assert b"secret-access-token" not in stored_value
    assert b"secret-refresh-token" not in stored_value


def test_retrieves_original_tokens(store, tokens):
    store.save("installation-1", tokens)

    retrieved = store.get("installation-1")

    assert retrieved == tokens


def test_returns_none_for_missing_installation(store):
    assert store.get("missing-installation") is None


def test_deletes_tokens(store, redis_client, tokens):
    store.save("installation-1", tokens)

    store.delete("installation-1")

    assert store.get("installation-1") is None


def test_tokens_are_not_expired_with_access_token(store, redis_client, tokens):
    store.save("installation-1", tokens)

    key = "customer-intelligence:hubspot:tokens:installation-1"

    # No Redis TTL: refresh credentials must survive access-token expiry.
    assert key in redis_client.values


def test_rejects_wrong_encryption_key(redis_client, encryption_key, tokens):
    store = RedisOAuthTokenStore(redis_client, encryption_key)
    store.save("installation-1", tokens)

    wrong_key = Fernet.generate_key().decode("ascii")
    wrong_store = RedisOAuthTokenStore(redis_client, wrong_key)

    with pytest.raises(TokenStoreError):
        wrong_store.get("installation-1")


def test_rejects_invalid_encryption_key(redis_client):
    with pytest.raises(ValueError, match="Invalid Fernet encryption key"):
        RedisOAuthTokenStore(redis_client, "invalid-key")


def test_rejects_missing_encryption_key(redis_client):
    with pytest.raises(ValueError, match="required"):
        RedisOAuthTokenStore.from_env(
            redis_client,
            environ={},
        )


def test_loads_encryption_key_from_environment(redis_client, encryption_key):
    store = RedisOAuthTokenStore.from_env(
        redis_client,
        environ={
            "HUBSPOT_TOKEN_ENCRYPTION_KEY": encryption_key,
        },
    )

    assert isinstance(store, RedisOAuthTokenStore)


def test_rejects_empty_installation_id(store):
    with pytest.raises(ValueError, match="installation_id cannot be empty"):
        store.get(" ")
