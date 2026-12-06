from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from memory import Database
from temporalio.testing import ActivityEnvironment

from workers.temporal_python.activities import RawItemActivities

NOW = datetime.now(UTC)


@pytest.fixture
def activity_setup(admin):
    """Create a test database-backed activity using the restricted app role."""
    from conftest import APP_URL

    tenant_id = uuid4()

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'load-activity-test')",
        (tenant_id,),
    )

    admin.execute(
        """
        INSERT INTO raw_items (
            tenant_id, source_type, source_id,
            content_hash, s3_uri, occurred_at
        )
        VALUES (%s, 'ticket', %s, 'test-hash', 's3://bucket/test', %s)
        """,
        (tenant_id, str(uuid4()), NOW),
    )

    raw_item_id = admin.execute(
        """
        SELECT id FROM raw_items
        WHERE tenant_id = %s
        """,
        (tenant_id,),
    ).fetchone()[0]

    db = Database(APP_URL)
    activities = RawItemActivities(db)

    try:
        yield activities, tenant_id, raw_item_id
    finally:
        db.close()
        admin.execute(
            "DELETE FROM raw_items WHERE tenant_id = %s",
            (tenant_id,),
        )
        admin.execute(
            "DELETE FROM tenants WHERE id = %s",
            (tenant_id,),
        )


def run_load(activities, tenant_id, raw_item_id, workflow_id, run_id):
    env = ActivityEnvironment()
    env.info = replace(
        ActivityEnvironment.default_info(),
        workflow_id=workflow_id,
        workflow_run_id=run_id,
    )

    return env.run(
        activities.load_raw_item,
        str(raw_item_id),
        str(tenant_id),
    )


def test_load_raw_item_claims_record(activity_setup, admin):
    activities, tenant_id, raw_item_id = activity_setup

    result = run_load(activities, tenant_id, raw_item_id, "workflow-1", "run-1")

    assert result["rawItemId"] == str(raw_item_id)
    assert result["tenantId"] == str(tenant_id)
    assert result["sourceType"] == "ticket"
    assert result["contentHash"] == "test-hash"
    assert result["payloadRef"] == "s3://bucket/test"

    row = admin.execute(
        """
        SELECT status, processing_workflow_id, processing_workflow_run_id
        FROM raw_items WHERE id = %s
        """,
        (raw_item_id,),
    ).fetchone()

    assert row == ("processing", "workflow-1", "run-1")


def test_load_raw_item_same_run_retry_is_idempotent(activity_setup, admin):
    activities, tenant_id, raw_item_id = activity_setup

    first = run_load(activities, tenant_id, raw_item_id, "workflow-1", "run-1")
    second = run_load(activities, tenant_id, raw_item_id, "workflow-1", "run-1")

    assert first == second


def test_load_raw_item_rejects_competing_workflow(activity_setup, admin):
    activities, tenant_id, raw_item_id = activity_setup

    run_load(activities, tenant_id, raw_item_id, "workflow-1", "run-1")

    with pytest.raises(ValueError, match="cannot be claimed"):
        run_load(activities, tenant_id, raw_item_id, "workflow-2", "run-2")


def test_load_raw_item_cannot_claim_foreign_tenant(activity_setup):
    activities, tenant_id, raw_item_id = activity_setup

    with pytest.raises(ValueError, match="does not exist"):
        run_load(activities, uuid4(), raw_item_id, "workflow-1", "run-1")
