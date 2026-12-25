"""Redis-backed storage for one-time HubSpot OAuth states."""

import json

from redis import Redis


class RedisOAuthStateStore:
    """Store OAuth state in Redis with TTL and atomic consumption."""

    def __init__(
        self,
        redis_client: Redis,
        key_prefix: str = "customer-intelligence:hubspot:oauth-state:",
    ) -> None:
        if not key_prefix:
            raise ValueError("Redis OAuth state key prefix cannot be empty")

        self.redis = redis_client
        self.key_prefix = key_prefix

    def save(
        self,
        state: str,
        payload: dict[str, str],
        ttl_seconds: int,
    ) -> None:
        """Save state with an expiration time."""

        if not state:
            raise ValueError("OAuth state cannot be empty")

        if ttl_seconds <= 0:
            raise ValueError("OAuth state TTL must be positive")

        key = f"{self.key_prefix}{state}"
        value = json.dumps(payload, separators=(",", ":"))

        self.redis.set(key, value, ex=ttl_seconds)

    def consume(self, state: str) -> dict[str, str] | None:
        """Atomically retrieve and delete a state value."""

        if not state:
            return None

        key = f"{self.key_prefix}{state}"

        # GETDEL ensures only one callback can consume this state.
        value = self.redis.getdel(key)

        if value is None:
            return None

        if isinstance(value, bytes):
            value = value.decode("utf-8")

        payload = json.loads(value)

        if not isinstance(payload, dict):
            raise ValueError("Invalid OAuth state payload")

        if not all(
            isinstance(key, str) and isinstance(item, str)
            for key, item in payload.items()
        ):
            raise ValueError("Invalid OAuth state payload")

        return payload
