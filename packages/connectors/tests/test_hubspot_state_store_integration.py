"""Integration tests for HubSpot OAuth state storage using real Redis."""

from uuid import uuid4

import pytest
from connectors.hubspot.state_store import RedisOAuthStateStore
from redis import Redis


@pytest.fixture
def redis_client():
    client = Redis.from_url(
        "redis://localhost:6379/0",
        decode_responses=True,
    )

    try:
        client.ping()
    except Exception:
        client.close()
        pytest.skip("Redis is not available at localhost:6379")

    yield client

    client.close()


def test_real_redis_state_lifecycle(redis_client):
    store = RedisOAuthStateStore(redis_client)
    state = f"integration-test-{uuid4().hex}"
    key = f"customer-intelligence:hubspot:oauth-state:{state}"

    try:
        # Save state with a 60-second TTL.
        store.save(
            state,
            {"tenant_id": "integration-tenant"},
            ttl_seconds=60,
        )

        # Confirm Redis actually stores the value.
        assert redis_client.exists(key) == 1

        # Confirm Redis expiration is configured.
        ttl = redis_client.ttl(key)
        assert 0 < ttl <= 60

        # First consumption returns the original payload.
        payload = store.consume(state)
        assert payload == {"tenant_id": "integration-tenant"}

        # GETDEL ensures the same state cannot be consumed again.
        assert store.consume(state) is None

        # Confirm Redis deleted the key.
        assert redis_client.exists(key) == 0

    finally:
        redis_client.delete(key)
