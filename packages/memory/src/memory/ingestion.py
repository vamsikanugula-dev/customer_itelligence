"""Coordinates raw object storage and database registration."""

from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg

from .repos import RawItemRepo, Row
from .storage import S3RawStore


def ingest_raw_item(
    conn: psycopg.Connection[dict[str, Any]],
    tenant_id: UUID,
    store: S3RawStore,
    source_type: str,
    source_id: str,
    occurred_at: datetime,
    content: bytes,
    content_type: str = "application/octet-stream",
    key_service: Any | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    retention_days: int | None = None,
) -> tuple[Row, bool]:
    """
    Store raw content and register its metadata.

    When a key service and subject are given, content is encrypted with a
    per-subject envelope key before the S3 put.

    Returns:
        (raw_item, created)
        created is True only when a new database row was inserted.
    """

    encrypt_key: bytes | None = None
    subject_key_id: UUID | None = None
    if key_service is not None and subject_type and subject_id:
        subject_key_id, encrypt_key = key_service.get_or_create_subject_key(
            tenant_id, subject_type, subject_id
        )

    put_kwargs: dict[str, Any] = {}
    if encrypt_key is not None:
        put_kwargs["encrypt_key"] = encrypt_key
        put_kwargs["subject_key_id"] = subject_key_id
    content_hash, payload_ref = store.put(
        tenant_id=tenant_id,
        source_type=source_type,
        occurred_at=occurred_at,
        content=content,
        content_type=content_type,
        **put_kwargs,
    )

    retention_expires_at = None
    if retention_days is not None:
        from datetime import timedelta

        retention_expires_at = occurred_at + timedelta(days=retention_days)

    repo = RawItemRepo(conn, tenant_id)

    return repo.register(
        source_type=source_type,
        source_id=source_id,
        content_hash=content_hash,
        s3_uri=payload_ref,
        occurred_at=occurred_at,
        subject_key_id=subject_key_id,
        retention_expires_at=retention_expires_at,
    )
