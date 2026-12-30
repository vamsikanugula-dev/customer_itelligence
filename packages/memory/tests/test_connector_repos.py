import base64
import hashlib
import hmac
import json
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from conftest import APP_URL
from connectors.hubspot.ingress import (
    HubSpotWebhookAuthenticationError,
    HubSpotWebhookIngress,
)
from connectors.hubspot.webhook import HubSpotWebhookVerifier
from memory import (
    AccountRepo,
    ConnectorInstallationRepo,
    ConnectorSyncRepo,
    ConnectorWebhookEventRepo,
    Database,
    DealRepo,
    PersonRepo,
    tenant_tx,
)


@pytest.fixture
def db():
    database = Database(APP_URL)
    yield database
    database.close()


@pytest.fixture
def tenant(admin):
    tid = uuid4()

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, 'connector-test')",
        (tid,),
    )

    yield tid

    # Delete dependent records before their parent records.
    admin.execute(
        "DELETE FROM persons WHERE tenant_id = %s",
        (tid,),
    )
    admin.execute(
        "DELETE FROM deals WHERE tenant_id = %s",
        (tid,),
    )
    admin.execute(
        "DELETE FROM accounts WHERE tenant_id = %s",
        (tid,),
    )
    admin.execute(
        "DELETE FROM connector_installations WHERE tenant_id = %s",
        (tid,),
    )
    admin.execute(
        "DELETE FROM tenants WHERE id = %s",
        (tid,),
    )


def create_installation(conn, tenant_id):
    return ConnectorInstallationRepo(conn, tenant_id).create(
        provider="hubspot",
        external_account_id="hubspot-account-101",
        display_name="Test HubSpot",
        credential_ref="secret://hubspot/test",
        config={"region": "us"},
    )


# ---------------------------------------------------------------------
# Connector installation tests
# ---------------------------------------------------------------------


def test_installation_create_and_lookup(db, tenant):
    with tenant_tx(db, tenant) as conn:
        repo = ConnectorInstallationRepo(conn, tenant)

        installation = create_installation(conn, tenant)

        assert installation["provider"] == "hubspot"
        assert installation["external_account_id"] == "hubspot-account-101"

        fetched = repo.get(installation["id"])
        assert fetched is not None
        assert fetched["id"] == installation["id"]

        found = repo.get_by_provider_account(
            "hubspot",
            "hubspot-account-101",
        )
        assert found is not None
        assert found["id"] == installation["id"]


def test_installation_status_update(db, tenant):
    with tenant_tx(db, tenant) as conn:
        repo = ConnectorInstallationRepo(conn, tenant)
        installation = create_installation(conn, tenant)

        updated = repo.set_status(
            installation["id"],
            "reauthorization_required",
        )

        assert updated["status"] == "reauthorization_required"


# ---------------------------------------------------------------------
# Connector sync tests
# ---------------------------------------------------------------------


def test_reauthorization_status_does_not_override_disabled_installation(
    db,
    tenant,
):
    with tenant_tx(db, tenant) as conn:
        repo = ConnectorInstallationRepo(conn, tenant)
        installation = create_installation(conn, tenant)
        installation_id = installation["id"]

        # Active installation can require reauthorization.
        updated = repo.mark_reauthorization_required_if_not_disabled(installation_id)
        assert updated["status"] == "reauthorization_required"

        # Disabled installations must remain disabled.
        repo.set_status(installation_id, "disabled")

        result = repo.mark_reauthorization_required_if_not_disabled(installation_id)
        assert result is None

        current = repo.get(installation_id)
        assert current["status"] == "disabled"


def test_sync_state_creation(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorSyncRepo(conn, tenant)

        state = repo.ensure_state(installation["id"], "companies")

        assert state["object_type"] == "companies"
        assert state["status"] == "idle"
        assert state["backfill_cursor"] is None

        repeated = repo.ensure_state(installation["id"], "companies")
        assert repeated["id"] == state["id"]


def test_backfill_checkpoint_and_completion(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorSyncRepo(conn, tenant)

        run = repo.start_run(
            installation["id"],
            "companies",
            "backfill",
        )

        assert run["status"] == "running"
        assert run["started_at"] is not None

        first_page = repo.checkpoint_page(
            run["id"],
            {"after": "page-2"},
            True,
            10,
            8,
            2,
            0,
        )

        assert first_page["records_fetched"] == 10
        assert first_page["status"] == "running"

        state = repo.get_state(installation["id"], "companies")
        assert state["backfill_cursor"] == {"after": "page-2"}
        assert state["status"] == "running"

        final_page = repo.checkpoint_page(
            run["id"],
            None,
            False,
            5,
            3,
            2,
            0,
        )

        assert final_page["status"] == "succeeded"
        assert final_page["records_fetched"] == 15

        state = repo.get_state(installation["id"], "companies")
        assert state["status"] == "idle"
        assert state["backfill_cursor"] is None
        assert state["backfill_completed_at"] is not None


def test_backfill_completion_seeds_incremental_cursor(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorSyncRepo(conn, tenant)
        run = repo.start_run(installation["id"], "tickets", "backfill")
        repo.checkpoint_page(
            run["id"],
            {"mode": "backfill", "started_at": 1700000000},
            False,
            1,
            1,
            0,
            0,
        )
        state = repo.get_state(installation["id"], "tickets")
        assert state["backfill_cursor"] is None
        assert state["incremental_cursor"] == {
            "mode": "incremental",
            "start_time": 1700000000,
        }


def test_failed_sync_can_resume_from_saved_cursor(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorSyncRepo(conn, tenant)

        first_run = repo.start_run(
            installation["id"],
            "contacts",
            "backfill",
        )

        repo.checkpoint_page(
            first_run["id"],
            {"after": "contact-200"},
            True,
            20,
            15,
            5,
            0,
        )

        repo.fail_run(
            first_run["id"],
            "TEMPORARY_ERROR",
            "Simulated connection failure",
        )

        state = repo.get_state(installation["id"], "contacts")

        assert state["status"] == "backoff"
        assert state["consecutive_failures"] == 1
        assert state["backoff_until"] is not None
        assert state["backfill_cursor"] == {"after": "contact-200"}

        # Simulate the backoff period expiring.
        conn.execute(
            """
            UPDATE connector_sync_state
            SET backoff_until = now() - INTERVAL '1 second'
            WHERE tenant_id = %s
              AND installation_id = %s
              AND object_type = %s
            """,
            (tenant, installation["id"], "contacts"),
        )

        second_run = repo.start_run(
            installation["id"],
            "contacts",
            "backfill",
            cursor_start=state["backfill_cursor"],
        )

        assert second_run["status"] == "running"
        assert second_run["cursor_start"] == {"after": "contact-200"}

        resumed_state = repo.get_state(
            installation["id"],
            "contacts",
        )

        assert resumed_state["status"] == "running"
        assert resumed_state["backoff_until"] is None


def test_cannot_start_two_sync_runs_for_same_object(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorSyncRepo(conn, tenant)

        repo.start_run(
            installation["id"],
            "deals",
            "backfill",
        )

        with pytest.raises(ValueError, match="already running"):
            repo.start_run(
                installation["id"],
                "deals",
                "incremental",
            )


# ---------------------------------------------------------------------
# Deal repository tests
# ---------------------------------------------------------------------


def test_deal_create(db, tenant):
    with tenant_tx(db, tenant) as conn:
        repo = DealRepo(conn, tenant)

        deal = repo.upsert_by_crm_id(
            crm_id="deal-101",
            account_id=None,
            name="Enterprise License",
            stage="qualified",
            pipeline="sales",
            amount=Decimal("25000.00"),
            currency="USD",
            close_date=date(2027, 1, 31),
            properties={"source": "hubspot"},
        )

        assert deal["crm_id"] == "deal-101"
        assert deal["name"] == "Enterprise License"
        assert deal["amount"] == Decimal("25000.00")
        assert deal["archived_at"] is None


def test_deal_upsert_updates_existing_deal(db, tenant):
    with tenant_tx(db, tenant) as conn:
        repo = DealRepo(conn, tenant)

        first = repo.upsert_by_crm_id(
            crm_id="deal-102",
            account_id=None,
            name="Old Deal Name",
        )

        updated = repo.upsert_by_crm_id(
            crm_id="deal-102",
            account_id=None,
            name="Updated Deal Name",
            stage="closedwon",
            amount=Decimal("50000.00"),
        )

        assert updated["id"] == first["id"]
        assert updated["name"] == "Updated Deal Name"
        assert updated["stage"] == "closedwon"
        assert updated["amount"] == Decimal("50000.00")


def test_deal_archive(db, tenant):
    with tenant_tx(db, tenant) as conn:
        repo = DealRepo(conn, tenant)

        repo.upsert_by_crm_id(
            crm_id="deal-103",
            account_id=None,
            name="Deal to Archive",
        )

        archived = repo.archive_by_crm_id("deal-103")

        assert archived is not None
        assert archived["archived_at"] is not None


def test_deal_upsert_reactivates_archived_deal(db, tenant):
    with tenant_tx(db, tenant) as conn:
        repo = DealRepo(conn, tenant)

        first = repo.upsert_by_crm_id(
            crm_id="deal-104",
            account_id=None,
            name="Archived Deal",
            archived=True,
        )

        assert first["archived_at"] is not None

        reactivated = repo.upsert_by_crm_id(
            crm_id="deal-104",
            account_id=None,
            name="Active Deal",
        )

        assert reactivated["id"] == first["id"]
        assert reactivated["name"] == "Active Deal"
        assert reactivated["archived_at"] is None


# ---------------------------------------------------------------------
# Account repository tests
# ---------------------------------------------------------------------


def test_account_archive(db, tenant):
    with tenant_tx(db, tenant) as conn:
        repo = AccountRepo(conn, tenant)

        repo.upsert_by_crm_id(
            crm_id="company-101",
            name="Example Company",
        )

        archived = repo.archive_by_crm_id("company-101")

        assert archived is not None
        assert archived["archived_at"] is not None


def test_account_upsert_reactivates_archived_account(db, tenant):
    with tenant_tx(db, tenant) as conn:
        repo = AccountRepo(conn, tenant)

        first = repo.upsert_by_crm_id(
            crm_id="company-102",
            name="Old Company Name",
        )

        repo.archive_by_crm_id("company-102")

        reactivated = repo.upsert_by_crm_id(
            crm_id="company-102",
            name="Updated Company Name",
            domain="example.com",
        )

        assert reactivated["id"] == first["id"]
        assert reactivated["name"] == "Updated Company Name"
        assert reactivated["domain"] == "example.com"
        assert reactivated["archived_at"] is None


# ---------------------------------------------------------------------
# Person repository tests
# ---------------------------------------------------------------------


def test_person_archive(db, tenant):
    with tenant_tx(db, tenant) as conn:
        account = AccountRepo(conn, tenant).upsert_by_crm_id(
            crm_id="company-201",
            name="Example Company",
        )

        repo = PersonRepo(conn, tenant)

        repo.upsert_by_crm_id(
            crm_id="contact-201",
            account_id=account["id"],
            name="Alex",
            email="alex@example.com",
        )

        archived = repo.archive_by_crm_id("contact-201")

        assert archived is not None
        assert archived["archived_at"] is not None


def test_person_upsert_reactivates_archived_person(db, tenant):
    with tenant_tx(db, tenant) as conn:
        account = AccountRepo(conn, tenant).upsert_by_crm_id(
            crm_id="company-202",
            name="Example Company",
        )

        repo = PersonRepo(conn, tenant)

        first = repo.upsert_by_crm_id(
            crm_id="contact-202",
            account_id=account["id"],
            name="Old Name",
            email="old@example.com",
        )

        repo.archive_by_crm_id("contact-202")

        reactivated = repo.upsert_by_crm_id(
            crm_id="contact-202",
            account_id=account["id"],
            name="Updated Name",
            email="updated@example.com",
        )

        assert reactivated["id"] == first["id"]
        assert reactivated["name"] == "Updated Name"
        assert reactivated["email"] == "updated@example.com"
        assert reactivated["archived_at"] is None


# ---------------------------------------------------------------------
# Connector webhook event tests
# ---------------------------------------------------------------------


def test_webhook_event_registration_and_deduplication(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorWebhookEventRepo(conn, tenant)

        payload = {"objectId": 12345, "subscriptionType": "company.creation"}

        first = repo.register_event(
            installation_id=installation["id"],
            event_key="event-001",
            payload=payload,
            event_type="company.creation",
            object_type="companies",
            external_id="12345",
        )

        duplicate = repo.register_event(
            installation_id=installation["id"],
            event_key="event-001",
            payload=payload,
        )

        assert first is not None
        assert first["status"] == "pending"
        assert first["attempts"] == 0
        assert first["payload"] == payload
        assert duplicate is None

        fetched = repo.get(first["id"])
        assert fetched is not None
        assert fetched["event_key"] == "event-001"


def test_webhook_event_claim_and_mark_processed(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorWebhookEventRepo(conn, tenant)

        event = repo.register_event(
            installation_id=installation["id"],
            event_key="event-002",
            payload={"objectId": 200},
        )
        assert event is not None

        claimed = repo.claim_next(installation["id"])

        assert claimed is not None
        assert claimed["id"] == event["id"]
        assert claimed["status"] == "processing"
        assert claimed["attempts"] == 1
        assert claimed["processing_started_at"] is not None

        processed = repo.mark_processed(event["id"])

        assert processed["status"] == "processed"
        assert processed["processed_at"] is not None
        assert processed["processing_started_at"] is None
        assert processed["last_error"] is None

        assert repo.claim_next(installation["id"]) is None


def test_webhook_event_failure_and_retry(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorWebhookEventRepo(conn, tenant)

        event = repo.register_event(
            installation_id=installation["id"],
            event_key="event-003",
            payload={"objectId": 300},
        )
        assert event is not None

        claimed = repo.claim_next(installation["id"])
        assert claimed is not None

        failed = repo.mark_failed(
            event["id"],
            "Temporary processing error",
            retry_delay_seconds=60,
        )

        assert failed["status"] == "failed"
        assert failed["last_error"] == "Temporary processing error"
        assert failed["processing_started_at"] is None

        # The event must not be claimable before its retry time.
        assert repo.claim_next(installation["id"]) is None

        # Simulate the retry time arriving.
        conn.execute(
            """
            UPDATE connector_webhook_events
            SET next_attempt_at = now()
            WHERE tenant_id = %s AND id = %s
            """,
            (tenant, event["id"]),
        )

        retried = repo.claim_next(installation["id"])

        assert retried is not None
        assert retried["id"] == event["id"]
        assert retried["status"] == "processing"
        assert retried["attempts"] == 2


def test_webhook_event_stale_processing_recovery(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorWebhookEventRepo(conn, tenant)

        event = repo.register_event(
            installation_id=installation["id"],
            event_key="event-004",
            payload={"objectId": 400},
        )
        assert event is not None

        claimed = repo.claim_next(installation["id"])
        assert claimed is not None

        conn.execute(
            """
            UPDATE connector_webhook_events
            SET processing_started_at = now() - INTERVAL '10 minutes'
            WHERE tenant_id = %s AND id = %s
            """,
            (tenant, event["id"]),
        )

        recovered = repo.recover_stale(stale_after_seconds=300)

        assert recovered == 1

        fetched = repo.get(event["id"])
        assert fetched is not None
        assert fetched["status"] == "failed"
        assert fetched["last_error"] == "Processing lease expired"
        assert fetched["processing_started_at"] is None

        # Recovered event is eligible for another attempt.
        retried = repo.claim_next(installation["id"])

        assert retried is not None
        assert retried["id"] == event["id"]
        assert retried["attempts"] == 2


def test_webhook_event_rejects_invalid_inputs(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)
        repo = ConnectorWebhookEventRepo(conn, tenant)

        with pytest.raises(ValueError):
            repo.register_event(
                installation_id=installation["id"],
                event_key="   ",
                payload={},
            )

        with pytest.raises(ValueError):
            repo.mark_failed(
                uuid4(),
                "",
            )

        with pytest.raises(ValueError):
            repo.mark_failed(
                uuid4(),
                "Temporary error",
                retry_delay_seconds=-1,
            )

        with pytest.raises(ValueError):
            repo.recover_stale(stale_after_seconds=0)


# ---------------------------------------------------------------------
# Durable HubSpot webhook ingress integration tests
# ---------------------------------------------------------------------

WEBHOOK_CLIENT_SECRET = "test-hubspot-client-secret"
WEBHOOK_CURRENT_TIME = 1800000000.0
WEBHOOK_URI = "https://example.com/webhooks/hubspot"


class IntegrationWebhookConnector:
    """Normalize HubSpot events for ingress integration tests."""

    def webhook_handler(self, payload, headers):
        del headers

        normalized = []

        for event in payload["events"]:
            normalized.append(
                {
                    "object_type": "companies",
                    "external_id": str(event["objectId"]),
                    "subscription_type": event["subscriptionType"],
                    "raw_payload": event,
                }
            )

        return normalized


def make_signed_webhook_request(payload):
    body = json.dumps(payload).encode("utf-8")
    timestamp = str(int(WEBHOOK_CURRENT_TIME * 1000))

    signed_content = (
        ("POST" + WEBHOOK_URI).encode("utf-8") + body + timestamp.encode("utf-8")
    )

    digest = hmac.new(
        WEBHOOK_CLIENT_SECRET.encode("utf-8"),
        signed_content,
        hashlib.sha256,
    ).digest()

    signature = base64.b64encode(digest).decode("ascii")

    headers = {
        "X-HubSpot-Signature-v3": signature,
        "X-HubSpot-Request-Timestamp": timestamp,
    }

    return body, headers


def create_persistent_webhook_ingress(
    db,
    tenant_id,
    installation_id,
):
    verifier = HubSpotWebhookVerifier(
        client_secret=WEBHOOK_CLIENT_SECRET,
        clock=lambda: WEBHOOK_CURRENT_TIME,
    )

    return HubSpotWebhookIngress(
        verifier,
        IntegrationWebhookConnector(),
        db=db,
        tenant_id=tenant_id,
        installation_id=installation_id,
    )


def test_webhook_ingress_persists_verified_event(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)

    ingress = create_persistent_webhook_ingress(
        db,
        tenant,
        installation["id"],
    )

    payload = {
        "events": [
            {
                "eventId": 1001,
                "objectId": 12345,
                "subscriptionType": "company.creation",
            }
        ]
    }

    body, headers = make_signed_webhook_request(payload)

    results = ingress.handle("POST", WEBHOOK_URI, body, headers)

    assert len(results) == 1
    assert results[0]["duplicate"] is False
    assert results[0]["event_id"] is not None

    with tenant_tx(db, tenant) as conn:
        repo = ConnectorWebhookEventRepo(conn, tenant)
        stored = repo.get(results[0]["event_id"])

        assert stored is not None
        assert stored["event_key"] == "hubspot:event:1001"
        assert stored["object_type"] == "companies"
        assert stored["external_id"] == "12345"
        assert stored["payload"] == payload["events"][0]
        assert stored["status"] == "pending"


def test_webhook_ingress_deduplicates_redelivery(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)

    ingress = create_persistent_webhook_ingress(
        db,
        tenant,
        installation["id"],
    )

    event = {
        "eventId": 2001,
        "objectId": 54321,
        "subscriptionType": "company.propertyChange",
        "attemptNumber": 1,
    }

    body, headers = make_signed_webhook_request({"events": [event]})

    first = ingress.handle("POST", WEBHOOK_URI, body, headers)

    # HubSpot may redeliver the same event with a changed attempt number.
    retry_event = {**event, "attemptNumber": 2}
    retry_body, retry_headers = make_signed_webhook_request({"events": [retry_event]})

    second = ingress.handle(
        "POST",
        WEBHOOK_URI,
        retry_body,
        retry_headers,
    )

    assert first[0]["duplicate"] is False
    assert second[0]["duplicate"] is True
    assert second[0]["event_id"] is None

    with tenant_tx(db, tenant) as conn:
        count = conn.execute(
            """
            SELECT count(*)
            FROM connector_webhook_events
            WHERE tenant_id = %s
              AND installation_id = %s
            """,
            (tenant, installation["id"]),
        ).fetchone()["count"]

        assert count == 1


def test_webhook_ingress_persists_multiple_events(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)

    ingress = create_persistent_webhook_ingress(
        db,
        tenant,
        installation["id"],
    )

    payload = {
        "events": [
            {
                "eventId": 3001,
                "objectId": 101,
                "subscriptionType": "company.creation",
            },
            {
                "eventId": 3002,
                "objectId": 102,
                "subscriptionType": "company.deletion",
            },
        ]
    }

    body, headers = make_signed_webhook_request(payload)

    results = ingress.handle("POST", WEBHOOK_URI, body, headers)

    assert len(results) == 2
    assert all(result["duplicate"] is False for result in results)
    assert all(result["event_id"] is not None for result in results)

    with tenant_tx(db, tenant) as conn:
        count = conn.execute(
            """
            SELECT count(*)
            FROM connector_webhook_events
            WHERE tenant_id = %s
              AND installation_id = %s
            """,
            (tenant, installation["id"]),
        ).fetchone()["count"]

        assert count == 2


def test_invalid_signature_does_not_persist_events(db, tenant):
    with tenant_tx(db, tenant) as conn:
        installation = create_installation(conn, tenant)

    ingress = create_persistent_webhook_ingress(
        db,
        tenant,
        installation["id"],
    )

    payload = {
        "events": [
            {
                "eventId": 4001,
                "objectId": 999,
                "subscriptionType": "company.creation",
            }
        ]
    }

    body, headers = make_signed_webhook_request(payload)
    headers["X-HubSpot-Signature-v3"] = "invalid"

    with pytest.raises(HubSpotWebhookAuthenticationError):
        ingress.handle("POST", WEBHOOK_URI, body, headers)

    with tenant_tx(db, tenant) as conn:
        count = conn.execute(
            """
            SELECT count(*)
            FROM connector_webhook_events
            WHERE tenant_id = %s
              AND installation_id = %s
            """,
            (tenant, installation["id"]),
        ).fetchone()["count"]

        assert count == 0
