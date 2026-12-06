from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest
from conftest import APP_URL
from memory import (
    AccountRepo,
    Database,
    DeadLetterRepo,
    EvidenceRepo,
    ProcessedResultRepo,
    RawItemRepo,
    tenant_tx,
)

NOW = datetime.now(UTC)


@pytest.fixture
def db():
    database = Database(APP_URL)
    yield database
    database.close()


def test_raw_registration_is_idempotent(db, admin):
    tid = uuid4()
    admin.execute("INSERT INTO tenants (id,name) VALUES (%s,'t')", (tid,))

    try:
        for _ in range(10):
            with tenant_tx(db, tid) as c:
                RawItemRepo(c, tid).register("ticket", "1", "hash", "s3://x", NOW)

        with tenant_tx(db, tid) as c:
            assert c.execute("SELECT count(*) AS n FROM raw_items").fetchone()["n"] == 1

            _, created = RawItemRepo(c, tid).register(
                "ticket", "1", "hash2", "s3://y", NOW
            )
            assert created

    finally:
        admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_raw_item_get_by_id(db, admin):
    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'get-by-id-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as c:
            repo = RawItemRepo(c, tid)

            raw, _ = repo.register(
                "ticket", "get-1", "hash-get-1", "s3://bucket/object", NOW
            )

            fetched = repo.get_by_id(raw["id"])

            assert fetched is not None
            assert fetched["id"] == raw["id"]
            assert fetched["tenant_id"] == tid
            assert fetched["source_type"] == "ticket"
            assert fetched["content_hash"] == "hash-get-1"
            assert fetched["s3_uri"] == "s3://bucket/object"

    finally:
        admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_raw_item_get_by_id_cannot_read_foreign_tenant(db, admin):
    tenant_a, tenant_b = uuid4(), uuid4()

    for tid in (tenant_a, tenant_b):
        admin.execute(
            "INSERT INTO tenants (id, name) VALUES (%s, 'get-isolation-test')",
            (tid,),
        )

    try:
        with tenant_tx(db, tenant_a) as c:
            raw, _ = RawItemRepo(c, tenant_a).register(
                "ticket",
                "private-1",
                "private-hash",
                "s3://bucket/private",
                NOW,
            )

        with tenant_tx(db, tenant_b) as c:
            fetched = RawItemRepo(c, tenant_b).get_by_id(raw["id"])
            assert fetched is None

    finally:
        admin.execute("DELETE FROM raw_items WHERE tenant_id = %s", (tenant_a,))
        for tid in (tenant_a, tenant_b):
            admin.execute("DELETE FROM tenants WHERE id = %s", (tid,))


def test_raw_item_claim_is_idempotent_and_rejects_competitors(db, admin):
    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'claim-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as c:
            repo = RawItemRepo(c, tid)
            raw, _ = repo.register(
                "ticket", "claim-1", "claim-hash", "s3://bucket/claim", NOW
            )
            raw_id = raw["id"]

            claimed = repo.claim_for_processing(raw_id, "workflow-A", "run-A")

            assert claimed["status"] == "processing"
            assert claimed["processing_workflow_id"] == "workflow-A"
            assert claimed["processing_workflow_run_id"] == "run-A"

            retried = repo.claim_for_processing(raw_id, "workflow-A", "run-A")
            assert retried["id"] == raw_id

            with pytest.raises(ValueError, match="cannot be claimed"):
                repo.claim_for_processing(raw_id, "workflow-B", "run-B")

    finally:
        admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_raw_item_claim_cannot_access_foreign_tenant(db, admin):
    tenant_a, tenant_b = uuid4(), uuid4()

    for tid in (tenant_a, tenant_b):
        admin.execute(
            "INSERT INTO tenants (id, name) VALUES (%s, 'claim-isolation-test')",
            (tid,),
        )

    try:
        with tenant_tx(db, tenant_a) as c:
            raw, _ = RawItemRepo(c, tenant_a).register(
                "ticket",
                "private-claim",
                "private-claim-hash",
                "s3://bucket/private-claim",
                NOW,
            )

        with tenant_tx(db, tenant_b) as c:
            with pytest.raises(ValueError, match="does not exist"):
                RawItemRepo(c, tenant_b).claim_for_processing(
                    raw["id"], "workflow-B", "run-B"
                )

    finally:
        admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tenant_a,))
        for tid in (tenant_a, tenant_b):
            admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_raw_item_completion_requires_correct_workflow_owner(db, admin):
    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id,name) VALUES (%s,'completion-owner-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as c:
            repo = RawItemRepo(c, tid)

            raw, _ = repo.register(
                "ticket", "completion-1", "hash-completion", "s3://x", NOW
            )
            raw_id = raw["id"]

            repo.claim_for_processing(raw_id, "workflow-A", "run-A")

            with pytest.raises(ValueError, match="ownership does not match"):
                repo.complete_processing(raw_id, "workflow-B", "run-A")

            with pytest.raises(ValueError, match="ownership does not match"):
                repo.complete_processing(raw_id, "workflow-A", "run-B")

            completed = repo.complete_processing(raw_id, "workflow-A", "run-A")

            assert completed["status"] == "processed"
            assert completed["processing_workflow_id"] is None
            assert completed["processing_workflow_run_id"] is None

            # A second completion must not silently succeed after ownership
            # has been cleared.
            with pytest.raises(ValueError):
                repo.complete_processing(raw_id, "workflow-A", "run-A")

    finally:
        admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_raw_item_completion_cannot_access_foreign_tenant(db, admin):
    tenant_a, tenant_b = uuid4(), uuid4()

    for tid in (tenant_a, tenant_b):
        admin.execute(
            "INSERT INTO tenants (id,name) VALUES (%s,'completion-isolation')",
            (tid,),
        )

    try:
        with tenant_tx(db, tenant_a) as c:
            repo_a = RawItemRepo(c, tenant_a)

            raw, _ = repo_a.register(
                "ticket", "private-completion", "private-hash", "s3://x", NOW
            )
            repo_a.claim_for_processing(raw["id"], "workflow-private", "run-private")

        with tenant_tx(db, tenant_b) as c:
            repo_b = RawItemRepo(c, tenant_b)

            with pytest.raises(ValueError, match="does not exist"):
                repo_b.complete_processing(raw["id"], "workflow-private", "run-private")

        with tenant_tx(db, tenant_a) as c:
            stored = RawItemRepo(c, tenant_a).get_by_id(raw["id"])

            assert stored["status"] == "processing"
            assert stored["processing_workflow_id"] == "workflow-private"

    finally:
        admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tenant_a,))
        for tid in (tenant_a, tenant_b):
            admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_raw_item_cannot_enter_processing_without_workflow_claim(db, admin):
    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id,name) VALUES (%s,'claim-required-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as c:
            repo = RawItemRepo(c, tid)

            raw, _ = repo.register(
                "ticket", "claim-required", "claim-required-hash", "s3://x", NOW
            )

            assert raw["status"] == "registered"
            assert raw["processing_workflow_id"] is None
            assert raw["processing_workflow_run_id"] is None

            assert not hasattr(repo, "transition_status")

    finally:
        admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_evidence_insert_is_idempotent(db, admin):
    tid = uuid4()
    admin.execute("INSERT INTO tenants (id,name) VALUES (%s,'t')", (tid,))

    try:
        with tenant_tx(db, tid) as c:
            raw, _ = RawItemRepo(c, tid).register("ticket", "1", "h", "s3://x", NOW)

            kw = dict(
                raw_item_id=raw["id"],
                source_type="ticket",
                occurred_at=NOW,
                quote="q",
                quote_span=(0, 1),
                extraction_version="v1",
                pain="p",
            )

            assert EvidenceRepo(c, tid).insert(**kw) is not None
            assert EvidenceRepo(c, tid).insert(**kw) is None

    finally:
        for table in ("evidence", "raw_items"):
            admin.execute(f"DELETE FROM {table} WHERE tenant_id=%s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_repo_cannot_write_foreign_tenant(db, admin):
    tenant_a, tenant_b = uuid4(), uuid4()

    for tid in (tenant_a, tenant_b):
        admin.execute("INSERT INTO tenants (id,name) VALUES (%s,'t')", (tid,))

    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with tenant_tx(db, tenant_a) as c:
                AccountRepo(c, tenant_b).upsert_by_crm_id("x", "evil")

    finally:
        for tid in (tenant_a, tenant_b):
            admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_dead_letter_record_is_idempotent(db, admin):
    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id,name) VALUES (%s,'dlq-idempotency')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as c:
            raw, _ = RawItemRepo(c, tid).register(
                "ticket", "dlq-1", "hash-dlq-1", "s3://x", NOW
            )

            repo = DeadLetterRepo(c, tid)

            kwargs = dict(
                raw_item_id=raw["id"],
                workflow_id="workflow-dlq-1",
                workflow_run_id="run-dlq-1",
                failure_stage="understandRawItem",
                failure_type="ActivityError",
                failure_message="Simulated terminal failure",
            )

            first, created_first = repo.record_failure(**kwargs)
            second, created_second = repo.record_failure(**kwargs)

            assert created_first is True
            assert created_second is False
            assert first["id"] == second["id"]

            count = c.execute("SELECT count(*) AS n FROM dead_letter_items").fetchone()[
                "n"
            ]

            assert count == 1

    finally:
        admin.execute("DELETE FROM dead_letter_items WHERE tenant_id=%s", (tid,))
        admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_dead_letter_list_pending_is_tenant_scoped(db, admin):
    tenant_a, tenant_b = uuid4(), uuid4()

    for tid in (tenant_a, tenant_b):
        admin.execute(
            "INSERT INTO tenants (id,name) VALUES (%s,'dlq-list')",
            (tid,),
        )

    try:
        for tid, suffix in ((tenant_a, "a"), (tenant_b, "b")):
            with tenant_tx(db, tid) as c:
                raw, _ = RawItemRepo(c, tid).register(
                    "ticket",
                    f"dlq-list-{suffix}",
                    f"hash-{suffix}",
                    "s3://x",
                    NOW,
                )

                DeadLetterRepo(c, tid).record_failure(
                    raw_item_id=raw["id"],
                    workflow_id=f"workflow-{suffix}",
                    workflow_run_id=f"run-{suffix}",
                    failure_stage="resolveEntities",
                    failure_type="ActivityError",
                    failure_message="Test failure",
                )

        with tenant_tx(db, tenant_a) as c:
            pending = DeadLetterRepo(c, tenant_a).list_pending()

            assert len(pending) == 1
            assert pending[0]["workflow_id"] == "workflow-a"
            assert pending[0]["status"] == "pending"

    finally:
        for tid in (tenant_a, tenant_b):
            admin.execute("DELETE FROM dead_letter_items WHERE tenant_id=%s", (tid,))
            admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tid,))
            admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_dead_letter_repo_cannot_read_foreign_tenant(db, admin):
    tenant_a, tenant_b = uuid4(), uuid4()

    for tid in (tenant_a, tenant_b):
        admin.execute(
            "INSERT INTO tenants (id,name) VALUES (%s,'dlq-isolation')",
            (tid,),
        )

    try:
        with tenant_tx(db, tenant_a) as c:
            raw, _ = RawItemRepo(c, tenant_a).register(
                "ticket", "dlq-isolation", "hash-isolation", "s3://x", NOW
            )

            DeadLetterRepo(c, tenant_a).record_failure(
                raw_item_id=raw["id"],
                workflow_id="workflow-private",
                workflow_run_id="run-private",
                failure_stage="persistResult",
                failure_type="ActivityError",
                failure_message="Private tenant failure",
            )

        with tenant_tx(db, tenant_b) as c:
            visible = c.execute(
                """
                SELECT *
                FROM dead_letter_items
                WHERE workflow_id = %s
                """,
                ("workflow-private",),
            ).fetchall()

            assert visible == []

    finally:
        admin.execute("DELETE FROM dead_letter_items WHERE tenant_id=%s", (tenant_a,))
        admin.execute("DELETE FROM raw_items WHERE tenant_id=%s", (tenant_a,))
        for tid in (tenant_a, tenant_b):
            admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_tenant_concurrency_respects_limit(db, admin):
    from memory import TenantConcurrencyRepo

    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'concurrency-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as conn:
            repo = TenantConcurrencyRepo(conn, tid)

            assert repo.acquire(
                workflow_id="workflow-1",
                workflow_run_id="run-1",
                max_concurrency=2,
            )
            assert repo.acquire(
                workflow_id="workflow-2",
                workflow_run_id="run-2",
                max_concurrency=2,
            )
            assert not repo.acquire(
                workflow_id="workflow-3",
                workflow_run_id="run-3",
                max_concurrency=2,
            )
            assert repo.active_count() == 2

    finally:
        admin.execute(
            "DELETE FROM tenant_concurrency_leases WHERE tenant_id=%s", (tid,)
        )
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_tenant_concurrency_acquire_is_idempotent(db, admin):
    from memory import TenantConcurrencyRepo

    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'idempotency-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as conn:
            repo = TenantConcurrencyRepo(conn, tid)

            assert repo.acquire(
                workflow_id="workflow-1",
                workflow_run_id="run-1",
                max_concurrency=1,
            )
            assert repo.acquire(
                workflow_id="workflow-1",
                workflow_run_id="run-1",
                max_concurrency=1,
            )
            assert repo.active_count() == 1

    finally:
        admin.execute(
            "DELETE FROM tenant_concurrency_leases WHERE tenant_id=%s", (tid,)
        )
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_tenant_concurrency_isolation(db, admin):
    from memory import TenantConcurrencyRepo

    tenant_a, tenant_b = uuid4(), uuid4()

    for tid in (tenant_a, tenant_b):
        admin.execute(
            "INSERT INTO tenants (id, name) VALUES (%s, 'isolation-test')",
            (tid,),
        )

    try:
        with tenant_tx(db, tenant_a) as conn:
            repo_a = TenantConcurrencyRepo(conn, tenant_a)
            assert repo_a.acquire(
                workflow_id="workflow-a",
                workflow_run_id="run-a",
                max_concurrency=1,
            )

        with tenant_tx(db, tenant_b) as conn:
            repo_b = TenantConcurrencyRepo(conn, tenant_b)
            assert repo_b.acquire(
                workflow_id="workflow-b",
                workflow_run_id="run-b",
                max_concurrency=1,
            )
            assert repo_b.active_count() == 1

    finally:
        for tid in (tenant_a, tenant_b):
            admin.execute(
                "DELETE FROM tenant_concurrency_leases WHERE tenant_id=%s",
                (tid,),
            )
            admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_tenant_concurrency_expired_lease_is_reclaimed(db, admin):
    from memory import TenantConcurrencyRepo

    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'expiry-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as conn:
            repo = TenantConcurrencyRepo(conn, tid)

            assert repo.acquire(
                workflow_id="old-workflow",
                workflow_run_id="old-run",
                max_concurrency=1,
            )

            conn.execute(
                """
                UPDATE tenant_concurrency_leases
                SET expires_at = now() - interval '1 second'
                WHERE tenant_id = %s
                """,
                (str(tid),),
            )

            assert repo.acquire(
                workflow_id="new-workflow",
                workflow_run_id="new-run",
                max_concurrency=1,
            )
            assert repo.active_count() == 1

    finally:
        admin.execute(
            "DELETE FROM tenant_concurrency_leases WHERE tenant_id=%s", (tid,)
        )
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_tenant_concurrency_release_is_idempotent(db, admin):
    from memory import TenantConcurrencyRepo

    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'release-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as conn:
            repo = TenantConcurrencyRepo(conn, tid)

            assert repo.acquire(
                workflow_id="workflow-1",
                workflow_run_id="run-1",
                max_concurrency=1,
            )
            assert repo.release(
                workflow_id="workflow-1",
                workflow_run_id="run-1",
            )
            assert not repo.release(
                workflow_id="workflow-1",
                workflow_run_id="run-1",
            )
            assert repo.active_count() == 0

    finally:
        admin.execute(
            "DELETE FROM tenant_concurrency_leases WHERE tenant_id=%s", (tid,)
        )
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))


def test_processed_result_persist_completes_raw_item(db, admin):
    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'result-persist-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as c:
            raw, _ = RawItemRepo(c, tid).register(
                "ticket", "result-1", "result-hash", "s3://bucket/result", NOW
            )
            raw_id = raw["id"]

            RawItemRepo(c, tid).claim_for_processing(raw_id, "workflow-A", "run-A")

            result = {
                "rawItemId": str(raw_id),
                "summary": "Customer reported a late order",
                "resolvedEntities": ["Acme Demo"],
            }

            persisted = ProcessedResultRepo(c, tid).persist(
                raw_item_id=raw_id,
                workflow_id="workflow-A",
                workflow_run_id="run-A",
                result=result,
            )

            assert persisted["raw_item_id"] == raw_id
            assert persisted["workflow_id"] == "workflow-A"
            assert persisted["workflow_run_id"] == "run-A"
            assert persisted["result"] == result

            completed = RawItemRepo(c, tid).get_by_id(raw_id)
            assert completed["status"] == "processed"
            assert completed["processing_workflow_id"] is None
            assert completed["processing_workflow_run_id"] is None

            count = c.execute("SELECT count(*) AS n FROM processed_results").fetchone()[
                "n"
            ]
            assert count == 1

    finally:
        admin.execute("DELETE FROM processed_results WHERE tenant_id = %s", (tid,))
        admin.execute("DELETE FROM raw_items WHERE tenant_id = %s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id = %s", (tid,))


def test_processed_result_persist_is_idempotent_for_same_execution(db, admin):
    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'result-retry-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as c:
            raw, _ = RawItemRepo(c, tid).register(
                "ticket",
                "result-retry",
                "result-retry-hash",
                "s3://bucket/result-retry",
                NOW,
            )
            raw_id = raw["id"]

            RawItemRepo(c, tid).claim_for_processing(
                raw_id, "workflow-retry", "run-retry"
            )

            repo = ProcessedResultRepo(c, tid)
            kwargs = {
                "raw_item_id": raw_id,
                "workflow_id": "workflow-retry",
                "workflow_run_id": "run-retry",
                "result": {"summary": "Retry-safe result"},
            }

            first = repo.persist(**kwargs)
            second = repo.persist(**kwargs)

            assert first["id"] == second["id"]

            count = c.execute("SELECT count(*) AS n FROM processed_results").fetchone()[
                "n"
            ]
            assert count == 1

            completed = RawItemRepo(c, tid).get_by_id(raw_id)
            assert completed["status"] == "processed"

    finally:
        admin.execute("DELETE FROM processed_results WHERE tenant_id = %s", (tid,))
        admin.execute("DELETE FROM raw_items WHERE tenant_id = %s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id = %s", (tid,))


def test_processed_result_rejects_different_workflow_execution(db, admin):
    tid = uuid4()
    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'result-owner-test')",
        (tid,),
    )

    try:
        with tenant_tx(db, tid) as c:
            raw, _ = RawItemRepo(c, tid).register(
                "ticket",
                "result-owner",
                "result-owner-hash",
                "s3://bucket/result-owner",
                NOW,
            )
            raw_id = raw["id"]

            RawItemRepo(c, tid).claim_for_processing(raw_id, "workflow-A", "run-A")

            repo = ProcessedResultRepo(c, tid)
            repo.persist(
                raw_item_id=raw_id,
                workflow_id="workflow-A",
                workflow_run_id="run-A",
                result={"summary": "Original result"},
            )

            with pytest.raises(ValueError, match="another workflow execution"):
                repo.persist(
                    raw_item_id=raw_id,
                    workflow_id="workflow-B",
                    workflow_run_id="run-B",
                    result={"summary": "Conflicting result"},
                )

            stored = c.execute(
                """
                SELECT workflow_id, workflow_run_id, result
                FROM processed_results
                WHERE raw_item_id = %s
                """,
                (raw_id,),
            ).fetchone()

            assert stored["workflow_id"] == "workflow-A"
            assert stored["workflow_run_id"] == "run-A"
            assert stored["result"] == {"summary": "Original result"}

    finally:
        admin.execute("DELETE FROM processed_results WHERE tenant_id = %s", (tid,))
        admin.execute("DELETE FROM raw_items WHERE tenant_id = %s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id = %s", (tid,))


def test_processed_result_cannot_access_foreign_tenant(db, admin):
    tenant_a, tenant_b = uuid4(), uuid4()

    for tid in (tenant_a, tenant_b):
        admin.execute(
            "INSERT INTO tenants (id, name) VALUES (%s, 'result-isolation')",
            (tid,),
        )

    try:
        with tenant_tx(db, tenant_a) as c:
            raw, _ = RawItemRepo(c, tenant_a).register(
                "ticket",
                "private-result",
                "private-result-hash",
                "s3://bucket/private-result",
                NOW,
            )
            raw_id = raw["id"]

            RawItemRepo(c, tenant_a).claim_for_processing(
                raw_id, "workflow-private", "run-private"
            )

        with tenant_tx(db, tenant_b) as c:
            with pytest.raises(ValueError, match="does not exist"):
                ProcessedResultRepo(c, tenant_b).persist(
                    raw_item_id=raw_id,
                    workflow_id="workflow-private",
                    workflow_run_id="run-private",
                    result={"summary": "Should not be visible"},
                )

            count = c.execute("SELECT count(*) AS n FROM processed_results").fetchone()[
                "n"
            ]
            assert count == 0

        with tenant_tx(db, tenant_a) as c:
            stored = RawItemRepo(c, tenant_a).get_by_id(raw_id)
            assert stored["status"] == "processing"

            count = c.execute("SELECT count(*) AS n FROM processed_results").fetchone()[
                "n"
            ]
            assert count == 0

    finally:
        admin.execute(
            "DELETE FROM processed_results WHERE tenant_id = %s",
            (tenant_a,),
        )
        admin.execute(
            "DELETE FROM raw_items WHERE tenant_id = %s",
            (tenant_a,),
        )
        for tid in (tenant_a, tenant_b):
            admin.execute("DELETE FROM tenants WHERE id = %s", (tid,))
