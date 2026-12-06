import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

from memory import Database, RawItemRepo, tenant_tx  # noqa: E402


def psycopg_url(value: str) -> str:
    return value.replace(
        "postgresql+psycopg://",
        "postgresql://",
        1,
    )


admin_url = psycopg_url(os.environ["DATABASE_ADMIN_URL"])
app_url = psycopg_url(os.environ["DATABASE_URL"])

tenant_id = uuid4()
source_id = f"temporal-dlq-test-{uuid4()}"

admin = psycopg.connect(admin_url, autocommit=True)
db = Database(app_url)

try:
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, %s)",
        (tenant_id, "Temporal DLQ Integration Test"),
    )

    try:
        with tenant_tx(db, tenant_id) as conn:
            raw, created = RawItemRepo(conn, tenant_id).register(
                source_type="ticket",
                source_id=source_id,
                content_hash="temporal-dlq-test-hash",
                s3_uri="s3://customer-intelligence-raw/temporal-dlq-test",
                occurred_at=datetime.now(UTC),
            )

        if not created:
            raise RuntimeError("Expected a newly created raw item")

        print(f"TENANT_ID={tenant_id}")
        print(f"RAW_ITEM_ID={raw['id']}")
        print("Seed records created successfully.")

    except Exception:
        admin.execute("DELETE FROM tenants WHERE id = %s", (tenant_id,))
        raise

finally:
    db.close()
    admin.close()
