from uuid import uuid4

from conftest import NOW, as_tenant
from memory import S3RawStore, ingest_raw_item
from psycopg.rows import dict_row


def test_ingestion_is_idempotent_and_versions_changed_content(admin, app):
    tenant_id = uuid4()
    app.row_factory = dict_row
    store = S3RawStore()
    prefix = f"{tenant_id}/ticket/"

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, %s)",
        (tenant_id, "ingestion-test"),
    )

    try:
        with app.transaction():
            as_tenant(app, tenant_id)

            content = b"Customer reported a payment issue."

            # Ingest identical content ten times.
            results = [
                ingest_raw_item(
                    conn=app,
                    tenant_id=tenant_id,
                    store=store,
                    source_type="ticket",
                    source_id="T-100",
                    occurred_at=NOW,
                    content=content,
                )
                for _ in range(10)
            ]

            ids = {row["id"] for row, _ in results}

            assert len(ids) == 1
            assert results[0][1] is True
            assert all(created is False for _, created in results[1:])

            row_count = app.execute(
                """
                SELECT COUNT(*) AS count
                FROM raw_items
                WHERE source_type = 'ticket'
                  AND source_id = 'T-100'
                """
            ).fetchone()["count"]

            assert row_count == 1

            # Change the content while keeping the same source ID.
            changed_content = b"Customer reported a refund issue."

            changed_row, created = ingest_raw_item(
                conn=app,
                tenant_id=tenant_id,
                store=store,
                source_type="ticket",
                source_id="T-100",
                occurred_at=NOW,
                content=changed_content,
            )

            assert created is True
            assert changed_row["id"] not in ids

            row_count = app.execute(
                """
                SELECT COUNT(*) AS count
                FROM raw_items
                WHERE source_type = 'ticket'
                  AND source_id = 'T-100'
                """
            ).fetchone()["count"]

            assert row_count == 2

        # Check actual S3 objects after the database transaction.
        response = store.client.list_objects_v2(
            Bucket=store.bucket,
            Prefix=prefix,
        )

        object_count = response.get("KeyCount", 0)
        assert object_count == 2

    finally:
        # Remove test objects.
        response = store.client.list_objects_v2(
            Bucket=store.bucket,
            Prefix=prefix,
        )

        objects = [{"Key": obj["Key"]} for obj in response.get("Contents", [])]

        if objects:
            store.client.delete_objects(
                Bucket=store.bucket,
                Delete={"Objects": objects},
            )

        # Admin cleanup because app_user is intentionally restricted.
        admin.execute(
            "DELETE FROM raw_items WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def test_storage_put_get_round_trip():
    tenant_id = uuid4()
    store = S3RawStore()
    content = b"Customer reported a payment issue."

    content_hash, payload_ref = store.put(
        tenant_id=tenant_id,
        source_type="ticket",
        occurred_at=NOW,
        content=content,
    )

    try:
        retrieved = store.get(
            payload_ref,
            expected_hash=content_hash,
        )

        assert retrieved == content

    finally:
        parsed_key = payload_ref.split(f"s3://{store.bucket}/", 1)[1]

        store.client.delete_object(
            Bucket=store.bucket,
            Key=parsed_key,
        )
