from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import connectors.hubspot.worker as worker_module
import pytest
from connectors.hubspot.client import HubSpotAPIError
from connectors.hubspot.tokens import HubSpotOAuthError
from connectors.hubspot.worker import HubSpotWebhookWorker
from connectors.models import ConnectorCompliance, CRMRecord

TENANT_ID = uuid4()
INSTALLATION_ID = uuid4()
EVENT_ID = uuid4()


class FakeSyncService:
    def __init__(self, error=None):
        self.records = []
        self.error = error

    def _process_record(
        self,
        conn,
        tenant_id,
        record,
        accounts,
        persons,
        deals,
    ):
        if self.error:
            raise self.error

        self.records.append(record)
        return (1, 0, 0)


class FakeConnector:
    def __init__(self, record=None, error=None, storage_allowed=True):
        self.record = record
        self.error = error
        self.calls = []
        self.compliance = ConnectorCompliance(
            terms_version="test-v1",
            legal_basis="test",
            storage_allowed=storage_allowed,
        )

    def fetch_record(self, object_type, external_id):
        self.calls.append((object_type, external_id))

        if self.error:
            raise self.error

        return self.record


class FakeState:
    def __init__(self, event, status="active"):
        self.event = event
        self.status = status
        self.processed = False
        self.failure = None
        self.retry_delay = None


def make_worker(
    monkeypatch, event=None, status="active", connector=None, sync_service=None
):
    state = FakeState(event, status)

    @contextmanager
    def fake_tenant_tx(db, tenant_id):
        yield object()

    class FakeInstallationRepo:
        def __init__(self, conn, tenant_id):
            pass

        def get(self, installation_id):
            return {"status": state.status}

        def mark_reauthorization_required_if_not_disabled(
            self,
            installation_id,
        ):
            if state.status == "disabled":
                return None

            state.status = "reauthorization_required"
            return {"status": state.status}

    class FakeWebhookRepo:
        def __init__(self, conn, tenant_id):
            pass

        def claim_next(self, installation_id):
            return state.event

        def mark_processed(self, event_id):
            state.processed = True
            return {"id": event_id, "status": "processed"}

        def mark_failed(
            self,
            event_id,
            error_message,
            retry_delay_seconds=30,
        ):
            state.failure = error_message
            state.retry_delay = retry_delay_seconds
            return {"id": event_id, "status": "failed"}

        def mark_blocked(self, event_id, reason):
            state.processed = True
            state.failure = reason
            return {"id": event_id, "status": "processed"}

    class FakeRepo:
        def __init__(self, conn, tenant_id):
            pass

    monkeypatch.setattr(worker_module, "tenant_tx", fake_tenant_tx)
    monkeypatch.setattr(
        worker_module,
        "ConnectorInstallationRepo",
        FakeInstallationRepo,
    )
    monkeypatch.setattr(
        worker_module,
        "ConnectorWebhookEventRepo",
        FakeWebhookRepo,
    )
    monkeypatch.setattr(worker_module, "AccountRepo", FakeRepo)
    monkeypatch.setattr(worker_module, "PersonRepo", FakeRepo)
    monkeypatch.setattr(worker_module, "DealRepo", FakeRepo)

    sync_service = sync_service or FakeSyncService()
    connector = connector or FakeConnector()

    worker = HubSpotWebhookWorker(
        db=object(),
        sync_service=sync_service,
        connector=connector,
    )

    return worker, state, connector, sync_service


def make_event(
    event_type="contact.propertyChange",
    object_type="contacts",
    external_id="123",
    attempts=1,
):
    return {
        "id": EVENT_ID,
        "event_type": event_type,
        "object_type": object_type,
        "external_id": external_id,
        "attempts": attempts,
        "payload": {
            "subscriptionType": event_type,
            "objectId": external_id,
        },
    }


def test_process_next_fetches_and_processes_updated_record(monkeypatch):
    record = CRMRecord(
        object_type="contacts",
        external_id="123",
        properties={"name": "Example"},
        updated_at=datetime.now(UTC),
    )
    event = make_event()

    connector = FakeConnector(record=record)
    worker, state, connector, sync = make_worker(
        monkeypatch,
        event=event,
        connector=connector,
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is True

    assert connector.calls == [("contacts", "123")]
    assert sync.records == [record]
    assert state.processed is True
    assert state.failure is None


def test_prohibited_source_blocks_webhook_without_retry(monkeypatch):
    record = CRMRecord(
        object_type="contacts",
        external_id="123",
        properties={"name": "Example"},
        updated_at=datetime.now(UTC),
    )
    connector = FakeConnector(record=record, storage_allowed=False)
    worker, state, connector, sync = make_worker(
        monkeypatch,
        event=make_event(),
        connector=connector,
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is True

    assert connector.calls == []
    assert sync.records == []
    assert state.processed is True
    assert state.retry_delay is None
    assert "storage_allowed=false" in state.failure


def test_deletion_event_archives_without_api_fetch(monkeypatch):
    event = make_event(event_type="contact.deletion")
    event["payload"]["occurredAt"] = 1800000000000

    worker, state, connector, sync = make_worker(
        monkeypatch,
        event=event,
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is True

    assert connector.calls == []
    assert len(sync.records) == 1
    assert sync.records[0].archived is True
    assert sync.records[0].object_type == "contacts"
    assert sync.records[0].external_id == "123"
    assert sync.records[0].updated_at == datetime.fromtimestamp(
        1800000000,
        tz=UTC,
    )
    assert state.processed is True


def test_processing_failure_schedules_retry(monkeypatch):
    event = make_event(attempts=2)
    connector = FakeConnector(error=RuntimeError("temporary failure"))

    worker, state, _, _ = make_worker(
        monkeypatch,
        event=event,
        connector=connector,
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is True

    assert state.processed is False
    assert "temporary failure" in state.failure
    assert state.retry_delay == 60


def test_inactive_installation_does_not_claim_event(monkeypatch):
    event = make_event()

    worker, state, connector, sync = make_worker(
        monkeypatch,
        event=event,
        status="reauthorization_required",
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is False

    assert connector.calls == []
    assert sync.records == []
    assert state.processed is False
    assert state.failure is None


def test_no_available_event_returns_false(monkeypatch):
    worker, state, connector, sync = make_worker(
        monkeypatch,
        event=None,
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is False

    assert connector.calls == []
    assert sync.records == []
    assert state.processed is False


@pytest.mark.parametrize(
    "object_type",
    ["companies", "contacts", "deals"],
)
def test_deletion_supports_all_crm_object_types(
    monkeypatch,
    object_type,
):
    event = make_event(
        event_type=f"{object_type[:-1]}.deletion",
        object_type=object_type,
    )

    worker, state, connector, sync = make_worker(
        monkeypatch,
        event=event,
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is True

    assert connector.calls == []
    assert sync.records[0].object_type == object_type
    assert sync.records[0].archived is True
    assert state.processed is True


def test_invalid_webhook_timestamp_fails_event(monkeypatch):
    event = make_event(event_type="contact.deletion")
    event["payload"]["occurredAt"] = "not-a-timestamp"

    worker, state, _, _ = make_worker(
        monkeypatch,
        event=event,
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is True

    assert state.processed is False
    assert "ValueError" in state.failure
    assert state.retry_delay == 30


def test_unauthorized_api_response_requires_reauthorization(monkeypatch):
    event = make_event()
    connector = FakeConnector(error=HubSpotAPIError(401, "Unauthorized"))

    worker, state, _, _ = make_worker(
        monkeypatch,
        event=event,
        connector=connector,
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is True

    assert state.status == "reauthorization_required"
    assert state.processed is False
    assert "HubSpotAPIError: Unauthorized" in state.failure
    assert state.retry_delay == 30


def test_invalid_grant_requires_reauthorization(monkeypatch):
    event = make_event()
    connector = FakeConnector(
        error=HubSpotOAuthError(
            "Refresh token is invalid",
            status_code=400,
            error_code="invalid_grant",
        )
    )

    worker, state, _, _ = make_worker(
        monkeypatch,
        event=event,
        connector=connector,
    )

    assert worker.process_next(TENANT_ID, INSTALLATION_ID) is True

    assert state.status == "reauthorization_required"
    assert state.processed is False
    assert "invalid_grant" in state.failure or (
        "Refresh token is invalid" in state.failure
    )


def test_disabled_installation_remains_disabled_after_unauthorized_error(
    monkeypatch,
):
    worker, state, _, _ = make_worker(
        monkeypatch,
        status="disabled",
    )

    state.status = "disabled"

    worker._record_failure(
        tenant_id=TENANT_ID,
        installation_id=INSTALLATION_ID,
        event_id=EVENT_ID,
        attempts=1,
        error=HubSpotAPIError(401, "Unauthorized"),
    )

    assert state.status == "disabled"
    assert "Unauthorized" in state.failure
