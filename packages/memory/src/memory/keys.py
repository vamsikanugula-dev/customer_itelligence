"""Crypto-shredding key service and envelope encryption (U2).

Production uses a cloud KMS adapter with the same interface. Local dev uses
the ``LocalKeyService``: a master key wraps per-subject data keys stored in
``subject_keys``. Destroying a subject key (setting ``wrapped_key`` to NULL)
makes every object encrypted with it unrecoverable.
"""

from __future__ import annotations

import base64
import os
from typing import Any, Protocol
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.types.json import Jsonb

NONCE_BYTES = 12
KEY_BYTES = 32


class KeyDestroyedError(Exception):
    """Raised when decryption is attempted with a shredded subject key."""


class KeyService(Protocol):
    def get_or_create_subject_key(
        self, tenant_id: UUID, subject_type: str, subject_id: str
    ) -> tuple[UUID, bytes]:
        """Return (subject_key_id, raw data key), creating it if needed."""
        ...

    def unwrap(self, tenant_id: UUID, subject_key_id: UUID) -> bytes:
        """Return the raw data key or raise KeyDestroyedError."""
        ...

    def destroy(self, tenant_id: UUID, subject_key_id: UUID) -> bool:
        """Crypto-shred the key. Idempotent; True when a live key was destroyed."""
        ...


def encrypt_payload(plaintext: bytes, key: bytes) -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, None)


def decrypt_payload(ciphertext: bytes, key: bytes) -> bytes:
    if len(ciphertext) <= NONCE_BYTES:
        raise ValueError("Ciphertext is too short")
    nonce, body = ciphertext[:NONCE_BYTES], ciphertext[NONCE_BYTES:]
    return AESGCM(key).decrypt(nonce, body, None)


class LocalKeyService:
    """Local-dev adapter backed by the PostgreSQL ``subject_keys`` table."""

    def __init__(
        self,
        conn: Any,
        master_key: bytes | None = None,
        *,
        tenant_id: UUID | str | None = None,
    ) -> None:
        if master_key is None:
            encoded = os.environ.get("LOCAL_KMS_MASTER_KEY", "")
            if not encoded:
                raise ValueError(
                    "LOCAL_KMS_MASTER_KEY is required for the local key service"
                )
            master_key = base64.urlsafe_b64decode(encoded)
        if len(master_key) != KEY_BYTES:
            raise ValueError("master_key must be 32 bytes")
        self.conn = conn
        self._master = master_key
        self.tenant_id = str(tenant_id) if tenant_id is not None else None

    def _tenant(self, tenant_id: UUID | str) -> str:
        return str(tenant_id)

    def _wrap(self, key: bytes) -> bytes:
        return encrypt_payload(key, self._master)

    def _unwrap(self, wrapped: bytes) -> bytes:
        return decrypt_payload(wrapped, self._master)

    def get_or_create_subject_key(
        self, tenant_id: UUID, subject_type: str, subject_id: str
    ) -> tuple[UUID, bytes]:
        row = self.conn.execute(
            """
            SELECT id, wrapped_key
            FROM subject_keys
            WHERE tenant_id = %s
              AND subject_type = %s
              AND subject_id = %s
              AND destroyed_at IS NULL
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (self._tenant(tenant_id), subject_type, str(subject_id)),
        ).fetchone()
        if row is not None:
            return row["id"], self._unwrap(bytes(row["wrapped_key"]))

        key_id = uuid4()
        key = os.urandom(KEY_BYTES)
        self.conn.execute(
            """
            INSERT INTO subject_keys (
                id, tenant_id, subject_type, subject_id, wrapped_key
            )
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                key_id,
                self._tenant(tenant_id),
                subject_type,
                str(subject_id),
                self._wrap(key),
            ),
        )
        return key_id, key

    def unwrap(self, tenant_id: UUID, subject_key_id: UUID) -> bytes:
        row = self.conn.execute(
            """
            SELECT wrapped_key, destroyed_at
            FROM subject_keys
            WHERE tenant_id = %s AND id = %s
            """,
            (self._tenant(tenant_id), subject_key_id),
        ).fetchone()
        if row is None or row["wrapped_key"] is None or row["destroyed_at"]:
            raise KeyDestroyedError("Subject key has been destroyed")
        return self._unwrap(bytes(row["wrapped_key"]))

    def destroy(self, tenant_id: UUID, subject_key_id: UUID) -> bool:
        row = self.conn.execute(
            """
            UPDATE subject_keys
            SET wrapped_key = NULL, destroyed_at = now()
            WHERE tenant_id = %s
              AND id = %s
              AND wrapped_key IS NOT NULL
            RETURNING id
            """,
            (self._tenant(tenant_id), subject_key_id),
        ).fetchone()
        return row is not None


def record_audit(
    conn: Any,
    tenant_id: UUID | str,
    *,
    action: str,
    target_type: str,
    target_id: UUID | str | None = None,
    actor_id: UUID | str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_log (
            tenant_id, actor_id, action, target_type, target_id, detail
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            str(tenant_id),
            str(actor_id) if actor_id else None,
            action,
            target_type,
            str(target_id) if target_id else None,
            Jsonb(detail or {}),
        ),
    )
