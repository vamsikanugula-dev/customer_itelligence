import hashlib
from datetime import UTC, datetime

import psycopg
import pytest
from conftest import ADMIN_URL, APP_URL
from connectors.base import Connector
from connectors.models import (
    ConnectorCompliance,
    ConnectorHealth,
    CRMRecord,
    SyncCursor,
    SyncPage,
)
from connectors.sync import SyncService
from memory import (
    AccountRepo,
    ConnectorInstallationRepo,
    ConnectorSyncRepo,
    Database,
    DealRepo,
    PersonRepo,
    tenant_tx,
)


class FakeStore:
    """In-memory replacement for S3RawStore."""

    def __init__(self):
        self.objects = {}

    def put(
        self,
        tenant_id,
        source_type,
        occurred_at,
        content,
        content_type="application/octet-stream",
    ):
        content_hash = hashlib.sha256(content).hexdigest()
        payload_ref = f"s3://test-bucket/{tenant_id}/{source_type}/{content_hash}"
        self.objects[payload_ref] = content
        return content_hash, payload_ref


class FakeConnector(Connector):
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def authorize(self):
        pass

    def backfill(self, object_type, cursor=None):
        self.calls.append(cursor)
        if not self.pages:
            raise AssertionError("Unexpected extra backfill request")
        return self.pages.pop(0)

    def incremental_sync(self, object_type, cursor):
        self.calls.append(cursor)
        if not self.pages:
            raise AssertionError("Unexpected extra incremental request")
        return self.pages.pop(0)

    def webhook_handler(self, payload, headers):
        return [payload]

    def health(self):
        return ConnectorHealth(
            healthy=True,
            status="connected",
            checked_at=datetime.now(UTC),
        )

    @property
    def schema_version(self):
        return "1.0"

    @property
    def compliance(self):
        return ConnectorCompliance(
            terms_version="test-v1",
            legal_basis="test",
            storage_allowed=True,
        )


@pytest.fixture
def sync_context(two_tenants, admin):
    tenant_id = two_tenants["A"]["tenant"]
    db = Database(APP_URL)
    store = FakeStore()

    with tenant_tx(db, tenant_id) as conn:
        installation = ConnectorInstallationRepo(conn, tenant_id).create(
            provider="hubspot",
            external_account_id="sync-test-account",
            display_name="Sync integration test",
        )

    yield {
        "db": db,
        "store": store,
        "tenant_id": tenant_id,
        "installation_id": installation["id"],
    }

    # Use admin access for cleanup. app_user intentionally cannot
    # DELETE raw_items.
    with psycopg.connect(ADMIN_URL, autocommit=True) as cleanup:
        cleanup.execute(
            "DELETE FROM connector_sync_runs WHERE tenant_id = %s",
            (tenant_id,),
        )
        cleanup.execute(
            "DELETE FROM connector_sync_state WHERE tenant_id = %s",
            (tenant_id,),
        )
        cleanup.execute(
            "DELETE FROM connector_installations WHERE tenant_id = %s",
            (tenant_id,),
        )
        cleanup.execute(
            "DELETE FROM deals WHERE tenant_id = %s",
            (tenant_id,),
        )
        cleanup.execute(
            "DELETE FROM persons WHERE tenant_id = %s",
            (tenant_id,),
        )
        cleanup.execute(
            "DELETE FROM raw_items WHERE tenant_id = %s "
            "AND left(source_type, 4) = 'crm_'",
            (tenant_id,),
        )
        cleanup.execute(
            "DELETE FROM accounts WHERE tenant_id = %s "
            "AND left(crm_id, 10) = 'sync-test-'",
            (tenant_id,),
        )

    db.close()


def test_backfill_processes_multiple_pages_and_saves_completion(
    sync_context,
):
    tenant_id = sync_context["tenant_id"]
    installation_id = sync_context["installation_id"]
    db = sync_context["db"]
    store = sync_context["store"]

    first_cursor = SyncCursor({"after": "page-2"})

    connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-1",
                        properties={
                            "name": "Acme",
                            "domain": "acme.example",
                        },
                        raw_payload={
                            "id": "sync-test-company-1",
                            "properties": {
                                "name": "Acme",
                                "domain": "acme.example",
                                "original_source_marker": "preserved",
                            },
                            "archived": False,
                        },
                    ),
                ),
                next_cursor=first_cursor,
                has_more=True,
            ),
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-2",
                        properties={
                            "name": "Globex",
                            "domain": "globex.example",
                        },
                    ),
                ),
                next_cursor=None,
                has_more=False,
            ),
        ]
    )

    service = SyncService(db, store)

    result = service.run(
        connector=connector,
        tenant_id=tenant_id,
        installation_id=installation_id,
        object_type="companies",
    )

    assert result.records_seen == 2
    assert result.records_created == 2
    assert result.records_updated == 0
    assert result.records_archived == 0

    assert connector.calls == [None, first_cursor]

    expected_payload = (
        b'{"id":"sync-test-company-1",'
        b'"properties":{"name":"Acme","domain":"acme.example",'
        b'"original_source_marker":"preserved"},'
        b'"archived":false}'
    )

    with tenant_tx(db, tenant_id) as conn:
        accounts = AccountRepo(conn, tenant_id)
        sync_repo = ConnectorSyncRepo(conn, tenant_id)

        assert accounts.get_by_crm_id("sync-test-company-1")["name"] == "Acme"

        assert accounts.get_by_crm_id("sync-test-company-2")["name"] == "Globex"

        state = sync_repo.get_state(installation_id, "companies")

        assert state["status"] == "idle"
        assert state["backfill_cursor"] is None
        assert state["backfill_completed_at"] is not None

        raw_rows = conn.execute(
            """
            SELECT source_id, content_hash, s3_uri
            FROM raw_items
            WHERE tenant_id = %s
              AND source_type = 'crm_companies'
            ORDER BY source_id
            """,
            (tenant_id,),
        ).fetchall()

        assert len(raw_rows) == 2

        first_raw_row = next(
            row for row in raw_rows if row["source_id"] == "sync-test-company-1"
        )

        assert store.objects[first_raw_row["s3_uri"]] == expected_payload

        assert (
            first_raw_row["content_hash"]
            == hashlib.sha256(expected_payload).hexdigest()
        )


def test_failed_page_rolls_back_and_resume_uses_saved_cursor(sync_context):
    db = sync_context["db"]
    tenant_id = sync_context["tenant_id"]
    installation_id = sync_context["installation_id"]
    store = sync_context["store"]

    service = SyncService(db, store)

    first_page = SyncPage(
        records=(
            CRMRecord(
                object_type="companies",
                external_id="company-1",
                properties={"name": "Acme"},
            ),
        ),
        next_cursor=SyncCursor({"after": "page-2"}),
        has_more=True,
    )

    failing_page = SyncPage(
        records=(
            CRMRecord(
                object_type="companies",
                external_id="company-2",
                properties={"name": ""},
            ),
        ),
        next_cursor=SyncCursor({"after": "page-3"}),
        has_more=False,
    )

    connector = FakeConnector([first_page, failing_page])

    with pytest.raises(ValueError, match="non-empty string"):
        service.run(
            connector,
            tenant_id,
            installation_id,
            "companies",
            "backfill",
        )

    with tenant_tx(db, tenant_id) as conn:
        account_repo = AccountRepo(conn, tenant_id)
        sync_repo = ConnectorSyncRepo(conn, tenant_id)

        assert account_repo.get_by_crm_id("company-1") is not None
        assert account_repo.get_by_crm_id("company-2") is None

        state = sync_repo.get_state(installation_id, "companies")
        assert state["status"] == "backoff"
        assert state["consecutive_failures"] == 1
        assert state["backoff_until"] is not None
        assert state["backfill_cursor"] == {"after": "page-2"}

    saved_cursor = SyncCursor({"after": "page-2"})

    with tenant_tx(db, tenant_id) as conn:
        conn.execute(
            """
            UPDATE connector_sync_state
            SET backoff_until = now() - INTERVAL '1 second'
            WHERE tenant_id = %s
            AND installation_id = %s
            AND object_type = %s
            """,
            (tenant_id, installation_id, "companies"),
        )

    retry_page = SyncPage(
        records=(
            CRMRecord(
                object_type="companies",
                external_id="company-2",
                properties={"name": "Globex"},
            ),
        ),
        next_cursor=None,
        has_more=False,
    )

    retry_connector = FakeConnector([retry_page])

    result = service.run(
        retry_connector,
        tenant_id,
        installation_id,
        "companies",
        "backfill",
    )

    # FakeConnector.calls[0] is a SyncCursor directly, not a tuple.
    assert retry_connector.calls[0].to_dict() == saved_cursor.to_dict()

    assert result.records_seen == 1
    assert result.records_created == 1

    with tenant_tx(db, tenant_id) as conn:
        account_repo = AccountRepo(conn, tenant_id)
        sync_repo = ConnectorSyncRepo(conn, tenant_id)

        assert account_repo.get_by_crm_id("company-2") is not None

        state = sync_repo.get_state(installation_id, "companies")
        assert state["status"] == "idle"
        assert state["consecutive_failures"] == 0
        assert state["backfill_completed_at"] is not None


def test_contacts_and_deals_are_mapped_to_existing_company(sync_context):
    tenant_id = sync_context["tenant_id"]
    installation_id = sync_context["installation_id"]
    db = sync_context["db"]

    # Create the company that contacts and deals will reference.
    with tenant_tx(db, tenant_id) as conn:
        account = AccountRepo(conn, tenant_id).upsert_by_crm_id(
            crm_id="sync-test-company-100",
            name="Acme Corporation",
            domain="acme.example",
        )
        account_id = account["id"]

    service = SyncService(db, sync_context["store"])

    # Sync a contact.
    contact_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="contacts",
                        external_id="sync-test-contact-100",
                        properties={
                            "name": "John Smith",
                            "email": "john@acme.example",
                            "role": "Engineering Manager",
                            "company_crm_id": "sync-test-company-100",
                        },
                    ),
                ),
                next_cursor=None,
                has_more=False,
            ),
        ]
    )

    contact_result = service.run(
        contact_connector,
        tenant_id,
        installation_id,
        "contacts",
    )

    assert contact_result.records_created == 1

    # Sync a deal.
    deal_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="deals",
                        external_id="sync-test-deal-100",
                        properties={
                            "name": "Acme Enterprise Contract",
                            "stage": "closed_won",
                            "pipeline": "enterprise",
                            "amount": "12500.50",
                            "currency": "USD",
                            "close_date": "2026-12-31",
                            "company_crm_id": "sync-test-company-100",
                        },
                    ),
                ),
                next_cursor=None,
                has_more=False,
            ),
        ]
    )

    deal_result = service.run(
        deal_connector,
        tenant_id,
        installation_id,
        "deals",
    )

    assert deal_result.records_created == 1
    # Archive the company without deleting its relationships.
    with tenant_tx(db, tenant_id) as conn:
        archived = AccountRepo(
            conn,
            tenant_id,
        ).archive_by_crm_id("sync-test-company-100")

        assert archived is not None
        assert archived["archived_at"] is not None

    # Updating the contact must preserve its archived company's ID.
    contact_update_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="contacts",
                        external_id="sync-test-contact-100",
                        properties={
                            "name": "John Smith",
                            "email": "john@acme.example",
                            "role": "Engineering Manager",
                            "company_crm_id": "sync-test-company-100",
                        },
                    ),
                ),
                next_cursor=None,
                has_more=False,
            ),
        ]
    )

    contact_update_result = service.run(
        contact_update_connector,
        tenant_id,
        installation_id,
        "contacts",
    )

    assert contact_update_result.records_updated == 1

    # Updating the deal must also preserve its archived company's ID.
    deal_update_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="deals",
                        external_id="sync-test-deal-100",
                        properties={
                            "name": "Acme Enterprise Contract",
                            "stage": "closed_won",
                            "pipeline": "enterprise",
                            "amount": "12500.50",
                            "currency": "USD",
                            "close_date": "2026-12-31",
                            "company_crm_id": "sync-test-company-100",
                        },
                    ),
                ),
                next_cursor=None,
                has_more=False,
            ),
        ]
    )

    deal_update_result = service.run(
        deal_update_connector,
        tenant_id,
        installation_id,
        "deals",
    )

    assert deal_update_result.records_updated == 1

    # Verify database mappings and company relationships.
    with tenant_tx(db, tenant_id) as conn:
        person = PersonRepo(conn, tenant_id).get_by_crm_id("sync-test-contact-100")

        assert person is not None
        assert person["name"] == "John Smith"
        assert person["email"] == "john@acme.example"
        assert person["role"] == "Engineering Manager"
        assert person["account_id"] == account_id

        deal = DealRepo(conn, tenant_id).get_by_crm_id("sync-test-deal-100")

        assert deal is not None
        assert deal["name"] == "Acme Enterprise Contract"
        assert deal["stage"] == "closed_won"
        assert deal["pipeline"] == "enterprise"
        assert str(deal["amount"]) == "12500.50"
        assert deal["currency"] == "USD"
        assert deal["close_date"].isoformat() == "2026-12-31"
        assert deal["account_id"] == account_id


def test_incremental_sync_updates_existing_company_and_persists_cursor(
    sync_context,
):
    tenant_id = sync_context["tenant_id"]
    installation_id = sync_context["installation_id"]
    db = sync_context["db"]

    service = SyncService(db, sync_context["store"])

    # 1. Initial backfill creates the company.
    backfill_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-200",
                        properties={
                            "name": "Acme",
                            "domain": "old.example",
                        },
                    ),
                ),
                next_cursor=None,
                has_more=False,
            ),
        ]
    )

    backfill_result = service.run(
        backfill_connector,
        tenant_id,
        installation_id,
        "companies",
        sync_type="backfill",
    )

    assert backfill_result.records_created == 1
    assert backfill_result.records_updated == 0

    # 2. First incremental sync updates the existing company.
    first_incremental_cursor = SyncCursor({"since": "2026-12-10T10:00:00Z"})

    first_incremental_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-200",
                        properties={
                            "name": "Acme Technologies",
                            "domain": "new.example",
                        },
                    ),
                ),
                next_cursor=first_incremental_cursor,
                has_more=False,
            ),
        ]
    )

    first_result = service.run(
        first_incremental_connector,
        tenant_id,
        installation_id,
        "companies",
        sync_type="incremental",
    )

    assert first_incremental_connector.calls == [None]
    assert first_result.records_seen == 1
    assert first_result.records_created == 0
    assert first_result.records_updated == 1

    # 3. Second incremental sync must receive the saved cursor.
    second_incremental_cursor = SyncCursor({"since": "2026-12-10T11:00:00Z"})

    second_incremental_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-200",
                        properties={
                            "name": "Acme Global",
                            "domain": "global.example",
                        },
                    ),
                ),
                next_cursor=second_incremental_cursor,
                has_more=False,
            ),
        ]
    )

    second_result = service.run(
        second_incremental_connector,
        tenant_id,
        installation_id,
        "companies",
        sync_type="incremental",
    )

    assert second_incremental_connector.calls == [first_incremental_cursor]
    assert second_result.records_created == 0
    assert second_result.records_updated == 1

    # 4. Verify final database state and cursor persistence.
    with tenant_tx(db, tenant_id) as conn:
        accounts = AccountRepo(conn, tenant_id)
        sync_repo = ConnectorSyncRepo(conn, tenant_id)

        company = accounts.get_by_crm_id("sync-test-company-200")

        assert company is not None
        assert company["name"] == "Acme Global"
        assert company["domain"] == "global.example"

        count = conn.execute(
            """
            SELECT count(*) AS count
            FROM accounts
            WHERE tenant_id = %s
              AND crm_id = %s
            """,
            (tenant_id, "sync-test-company-200"),
        ).fetchone()["count"]

        assert count == 1

        state = sync_repo.get_state(
            installation_id,
            "companies",
        )

        assert state["status"] == "idle"
        assert state["incremental_cursor"] == {"since": "2026-12-10T11:00:00Z"}
        assert state["backfill_completed_at"] is not None


def test_archived_company_can_be_restored_by_incremental_sync(sync_context):
    tenant_id = sync_context["tenant_id"]
    installation_id = sync_context["installation_id"]
    db = sync_context["db"]

    service = SyncService(db, sync_context["store"])

    # 1. Create the company through backfill.
    backfill_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-300",
                        properties={
                            "name": "Acme",
                            "domain": "acme.example",
                        },
                    ),
                ),
                next_cursor=None,
                has_more=False,
            ),
        ]
    )

    service.run(
        backfill_connector,
        tenant_id,
        installation_id,
        "companies",
        sync_type="backfill",
    )

    # 2. CRM reports that the company was archived.
    archive_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-300",
                        properties={},
                        archived=True,
                    ),
                ),
                next_cursor=SyncCursor({"since": "archive-1"}),
                has_more=False,
            ),
        ]
    )

    archive_result = service.run(
        archive_connector,
        tenant_id,
        installation_id,
        "companies",
        sync_type="incremental",
    )

    assert archive_result.records_archived == 1
    assert archive_result.records_created == 0

    with tenant_tx(db, tenant_id) as conn:
        accounts = AccountRepo(conn, tenant_id)
        archived_company = accounts.get_by_crm_id("sync-test-company-300")

        assert archived_company is not None
        assert archived_company["archived_at"] is not None

        original_id = archived_company["id"]

    # 3. CRM reports that the same company is active again.
    restore_connector = FakeConnector(
        [
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-300",
                        properties={
                            "name": "Acme Technologies",
                            "domain": "acme-tech.example",
                        },
                        archived=False,
                    ),
                ),
                next_cursor=SyncCursor({"since": "restore-1"}),
                has_more=False,
            ),
        ]
    )

    restore_result = service.run(
        restore_connector,
        tenant_id,
        installation_id,
        "companies",
        sync_type="incremental",
    )

    assert restore_result.records_created == 0
    assert restore_result.records_updated == 1
    assert restore_result.records_archived == 0

    # 4. Verify the original row was restored, not duplicated.
    with tenant_tx(db, tenant_id) as conn:
        accounts = AccountRepo(conn, tenant_id)

        restored_company = accounts.get_by_crm_id("sync-test-company-300")

        assert restored_company is not None
        assert restored_company["id"] == original_id
        assert restored_company["name"] == "Acme Technologies"
        assert restored_company["domain"] == "acme-tech.example"
        assert restored_company["archived_at"] is None

        count = conn.execute(
            """
            SELECT count(*) AS count
            FROM accounts
            WHERE tenant_id = %s
              AND crm_id = %s
            """,
            (tenant_id, "sync-test-company-300"),
        ).fetchone()["count"]

        assert count == 1


def test_backfill_processes_archived_phase_and_archives_company(
    sync_context,
):
    tenant_id = sync_context["tenant_id"]
    installation_id = sync_context["installation_id"]
    db = sync_context["db"]

    archived_phase_cursor = SyncCursor({"archived": True})

    connector = FakeConnector(
        [
            # Phase 1: active records.
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-400",
                        properties={
                            "name": "Acme",
                            "domain": "acme.example",
                        },
                        archived=False,
                    ),
                ),
                next_cursor=archived_phase_cursor,
                has_more=True,
            ),
            # Phase 2: archived records.
            SyncPage(
                records=(
                    CRMRecord(
                        object_type="companies",
                        external_id="sync-test-company-400",
                        properties={},
                        archived=True,
                    ),
                ),
                next_cursor=None,
                has_more=False,
            ),
        ]
    )

    service = SyncService(db, sync_context["store"])

    result = service.run(
        connector=connector,
        tenant_id=tenant_id,
        installation_id=installation_id,
        object_type="companies",
        sync_type="backfill",
    )

    assert connector.calls == [None, archived_phase_cursor]

    assert result.records_seen == 2
    assert result.records_created == 1
    assert result.records_updated == 0
    assert result.records_archived == 1

    with tenant_tx(db, tenant_id) as conn:
        account_repo = AccountRepo(conn, tenant_id)
        sync_repo = ConnectorSyncRepo(conn, tenant_id)

        company = account_repo.get_by_crm_id("sync-test-company-400")

        assert company is not None
        assert company["archived_at"] is not None

        state = sync_repo.get_state(
            installation_id,
            "companies",
        )

        assert state["status"] == "idle"
        assert state["backfill_cursor"] is None
        assert state["backfill_completed_at"] is not None
