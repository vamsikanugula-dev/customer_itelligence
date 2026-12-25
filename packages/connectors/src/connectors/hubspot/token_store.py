"""Encrypted Redis storage for HubSpot OAuth tokens."""

import json
import os
from collections.abc import Mapping
from datetime import datetime

from connectors.hubspot.tokens import HubSpotTokenSet
from cryptography.fernet import Fernet, InvalidToken
from redis import Redis


class TokenStoreError(Exception):
    """Raised when encrypted OAuth token storage fails."""


class RedisOAuthTokenStore:
    """Store encrypted HubSpot OAuth tokens in Redis."""

    def __init__(
        self,
        redis_client: Redis,
        encryption_key: str,
        key_prefix: str = "customer-intelligence:hubspot:tokens:",
    ) -> None:
        if not key_prefix:
            raise ValueError("Token key prefix cannot be empty")

        if not encryption_key:
            raise ValueError("Token encryption key cannot be empty")

        try:
            self._fernet = Fernet(encryption_key.encode("ascii"))
        except (ValueError, UnicodeEncodeError):
            raise ValueError("Invalid Fernet encryption key") from None

        self.redis = redis_client
        self.key_prefix = key_prefix

    @classmethod
    def from_env(
        cls,
        redis_client: Redis,
        environ: Mapping[str, str] | None = None,
    ) -> "RedisOAuthTokenStore":
        """Create the store using HUBSPOT_TOKEN_ENCRYPTION_KEY."""

        env = os.environ if environ is None else environ
        encryption_key = env.get("HUBSPOT_TOKEN_ENCRYPTION_KEY", "")

        if not encryption_key:
            raise ValueError("HUBSPOT_TOKEN_ENCRYPTION_KEY is required")

        return cls(
            redis_client=redis_client,
            encryption_key=encryption_key,
        )

    @staticmethod
    def _validate_installation_id(installation_id: str) -> None:
        if not installation_id or not installation_id.strip():
            raise ValueError("installation_id cannot be empty")

    def _key(self, installation_id: str) -> str:
        self._validate_installation_id(installation_id)
        return f"{self.key_prefix}{installation_id}"

    def save(
        self,
        installation_id: str,
        tokens: HubSpotTokenSet,
    ) -> None:
        """Encrypt and persist both OAuth tokens and portal identity."""

        key = self._key(installation_id)

        payload = {
            "access_token": tokens.access_token,
            "refresh_token": tokens.refresh_token,
            "expires_at": tokens.expires_at.isoformat(),
            "token_type": tokens.token_type,
            "hub_id": tokens.hub_id,
        }

        serialized = json.dumps(
            payload,
            separators=(",", ":"),
        ).encode("utf-8")

        encrypted = self._fernet.encrypt(serialized)

        # Deliberately no access-token-based TTL:
        # the refresh token must survive access-token expiration.
        self.redis.set(key, encrypted)

    def get(
        self,
        installation_id: str,
    ) -> HubSpotTokenSet | None:
        """Retrieve and decrypt OAuth tokens."""

        key = self._key(installation_id)
        encrypted = self.redis.get(key)

        if encrypted is None:
            return None

        if isinstance(encrypted, str):
            encrypted = encrypted.encode("utf-8")

        try:
            decrypted = self._fernet.decrypt(encrypted)
            payload = json.loads(decrypted.decode("utf-8"))

            if not isinstance(payload, dict):
                raise ValueError("Token payload must be an object")

            access_token = payload["access_token"]
            refresh_token = payload["refresh_token"]
            expires_at_value = payload["expires_at"]
            token_type = payload["token_type"]
            hub_id = payload.get("hub_id")

            if not all(
                isinstance(value, str)
                for value in (
                    access_token,
                    refresh_token,
                    token_type,
                    expires_at_value,
                )
            ):
                raise ValueError("Invalid token fields")

            if hub_id is not None and not isinstance(hub_id, str):
                raise ValueError("Invalid HubSpot portal ID")

            expires_at = datetime.fromisoformat(expires_at_value)

            return HubSpotTokenSet(
                access_token=access_token,
                refresh_token=refresh_token,
                expires_at=expires_at,
                token_type=token_type,
                hub_id=hub_id,
            )

        except (InvalidToken, ValueError, KeyError, TypeError):
            raise TokenStoreError(
                "Could not decrypt or parse stored OAuth tokens"
            ) from None

    def delete(self, installation_id: str) -> None:
        """Delete tokens when an installation is disconnected."""

        key = self._key(installation_id)
        self.redis.delete(key)
