"""Request-scoped tenant context. All app DB access goes through tenant_tx()."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


class Database:
    def __init__(
        self,
        url: str | None = None,
        **pool_kwargs: Any,
    ) -> None:
        # DATABASE_URL must be the app_user role (NOBYPASSRLS), never the owner.
        self.pool = ConnectionPool(
            url or os.environ["DATABASE_URL"],
            kwargs={"row_factory": dict_row},
            open=True,
            **pool_kwargs,
        )

    def close(self) -> None:
        self.pool.close()


@contextmanager
def tenant_tx(
    db: Database,
    tenant_id: UUID | str,
) -> Iterator[psycopg.Connection[dict[str, Any]]]:
    """One transaction with app.tenant_id set LOCALLY (is_local=true).

    Local scope means the setting is discarded at commit/rollback, so a pooled
    connection can never leak one tenant's context into the next request.
    """
    with db.pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),)
            )
            yield conn
