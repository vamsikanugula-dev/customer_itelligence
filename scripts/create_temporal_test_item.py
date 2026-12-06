import os
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
from dotenv import load_dotenv
from memory import Database, S3RawStore, ingest_raw_item, tenant_tx
from sqlalchemy.engine import make_url

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(ROOT, ".env"))

tenant_id = uuid4()
source_id = f"temporal-e2e-{uuid4()}"

content = (
    b"TEST CUSTOMER SUPPORT TICKET\n"
    b"Customer Acme Demo reports that order DEMO-1042 arrived late.\n"
    b"The customer requests an update on the delivery status.\n"
)

db = Database()
store = S3RawStore()

try:
    # Convert SQLAlchemy URL to a psycopg-compatible connection string.
    admin_url = (
        make_url(os.environ["DATABASE_ADMIN_URL"])
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )

    # Create a dedicated disposable tenant.
    with psycopg.connect(admin_url) as admin:
        admin.execute(
            "INSERT INTO tenants (id, name) VALUES (%s, %s)",
            (tenant_id, "temporal-e2e-test"),
        )

    # Upload content and register metadata using app_user.
    with tenant_tx(db, tenant_id) as conn:
        row, created = ingest_raw_item(
            conn=conn,
            tenant_id=tenant_id,
            store=store,
            source_type="ticket",
            source_id=source_id,
            occurred_at=datetime.now(UTC),
            content=content,
            content_type="text/plain",
        )

    print("Ingestion successful")
    print(f"TENANT_ID={tenant_id}")
    print(f"RAW_ITEM_ID={row['id']}")
    print(f"S3_URI={row['s3_uri']}")
    print(f"CONTENT_HASH={row['content_hash']}")
    print(f"CREATED={created}")

finally:
    db.close()
