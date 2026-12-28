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
) -> tuple[Row, bool]:
    """
    Store raw content and register its metadata.

    Returns:
        (raw_item, created)
        created is True only when a new database row was inserted.
    """

    content_hash, payload_ref = store.put(
        tenant_id=tenant_id,
        source_type=source_type,
        occurred_at=occurred_at,
        content=content,
        content_type=content_type,
    )

    repo = RawItemRepo(conn, tenant_id)

    return repo.register(
        source_type=source_type,
        source_id=source_id,
        content_hash=content_hash,
        s3_uri=payload_ref,
        occurred_at=occurred_at,
    )
