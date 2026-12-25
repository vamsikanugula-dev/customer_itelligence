"""Tests for the HubSpot OAuth installation lifecycle."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import connectors.hubspot.oauth_service as oauth_service_module
import pytest
from connectors.hubspot.oauth_service import HubSpotOAuthLifecycleService
from connectors.hubspot.tokens import HubSpotOAuthError, HubSpotTokenSet

TENANT_ID = "tenant-123"


class FakeOAuth:
    config = type("Config", (), {"scopes": ("crm.objects.companies.read",)})()

    def validate_callback(self, state):
        if state != "valid-state":
            raise ValueError("Invalid state")
        return TENANT_ID


class FakeTokenClient:
    def __init__(self, tokens):
        self.tokens = tokens

    def exchange_code_for_tokens(self, authorization_code):
        return self.tokens


class FakeTokenStore:
    key_prefix = "test:hubspot:tokens:"

    def __init__(self, fail_on_save=False):
        self.fail_on_save = fail_on_save
        self.saved = {}
        self.deleted = []

    def save(self, installation_id, tokens):
        if self.fail_on_save:
            raise RuntimeError("Redis unavailable")
        self.saved[installation_id] = tokens

    def delete(self, installation_id):
        self.deleted.append(installation_id)
        self.saved.pop(installation_id, None)


class FakeInstallationRepo:
    installation_id = uuid4()
    status = "reauthorization_required"
    upsert_calls = 0

    def __init__(self, conn, tenant_id):
        self.tenant_id = tenant_id

    def upsert_oauth_installation(self, **kwargs):
        type(self).upsert_calls += 1
        return {
            "id": self.installation_id,
            "status": self.status,
            "display_name": kwargs["display_name"],
        }

    def activate_if_not_disabled(self, installation_id):
        if type(self).status == "disabled":
            return None

        type(self).status = "active"
        return {
            "id": installation_id,
            "status": "active",
            "display_name": "HubSpot portal 12345",
        }


@pytest.fixture
def tokens():
    return HubSpotTokenSet(
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        hub_id="12345",
    )


@pytest.fixture
def service(monkeypatch, tokens):
    FakeInstallationRepo.status = "reauthorization_required"
    FakeInstallationRepo.upsert_calls = 0

    monkeypatch.setattr(
        oauth_service_module,
        "tenant_tx",
        lambda db, tenant_id: nullcontext(object()),
    )
    monkeypatch.setattr(
        oauth_service_module,
        "ConnectorInstallationRepo",
        FakeInstallationRepo,
    )

    token_store = FakeTokenStore()

    instance = HubSpotOAuthLifecycleService(
        db=object(),
        oauth=FakeOAuth(),
        token_client=FakeTokenClient(tokens),
        token_store=token_store,
    )

    return instance, token_store


def test_successful_callback_creates_and_activates_installation(service):
    instance, token_store = service

    result = instance.complete_callback(
        state="valid-state",
        authorization_code="authorization-code",
    )

    installation_id = str(FakeInstallationRepo.installation_id)

    assert result["installation_id"] == installation_id
    assert result["tenant_id"] == TENANT_ID
    assert result["hub_id"] == "12345"
    assert result["status"] == "active"
    assert installation_id in token_store.saved
    assert FakeInstallationRepo.upsert_calls == 1


def test_existing_installation_is_reused(service):
    instance, token_store = service

    first = instance.complete_callback(
        state="valid-state",
        authorization_code="first-code",
    )

    second = instance.complete_callback(
        state="valid-state",
        authorization_code="second-code",
    )

    assert first["installation_id"] == second["installation_id"]
    assert FakeInstallationRepo.upsert_calls == 2
    assert len(token_store.saved) == 1


def test_missing_hub_id_prevents_installation_creation(
    monkeypatch,
    tokens,
):
    tokens_without_hub_id = HubSpotTokenSet(
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=tokens.expires_at,
    )
    FakeInstallationRepo.upsert_calls = 0

    monkeypatch.setattr(
        oauth_service_module,
        "tenant_tx",
        lambda db, tenant_id: nullcontext(object()),
    )
    monkeypatch.setattr(
        oauth_service_module,
        "ConnectorInstallationRepo",
        FakeInstallationRepo,
    )

    instance = HubSpotOAuthLifecycleService(
        db=object(),
        oauth=FakeOAuth(),
        token_client=FakeTokenClient(tokens_without_hub_id),
        token_store=FakeTokenStore(),
    )

    with pytest.raises(HubSpotOAuthError, match="portal ID"):
        instance.complete_callback("valid-state", "authorization-code")

    assert FakeInstallationRepo.upsert_calls == 0


def test_redis_failure_does_not_activate_installation(
    monkeypatch,
    tokens,
):
    FakeInstallationRepo.status = "reauthorization_required"

    monkeypatch.setattr(
        oauth_service_module,
        "tenant_tx",
        lambda db, tenant_id: nullcontext(object()),
    )
    monkeypatch.setattr(
        oauth_service_module,
        "ConnectorInstallationRepo",
        FakeInstallationRepo,
    )

    token_store = FakeTokenStore(fail_on_save=True)

    instance = HubSpotOAuthLifecycleService(
        db=object(),
        oauth=FakeOAuth(),
        token_client=FakeTokenClient(tokens),
        token_store=token_store,
    )

    with pytest.raises(RuntimeError, match="Redis unavailable"):
        instance.complete_callback("valid-state", "authorization-code")

    assert FakeInstallationRepo.status == "reauthorization_required"


def test_disabled_installation_is_not_reactivated(service):
    instance, token_store = service
    FakeInstallationRepo.status = "disabled"

    with pytest.raises(HubSpotOAuthError, match="disabled"):
        instance.complete_callback("valid-state", "authorization-code")

    assert FakeInstallationRepo.status == "disabled"
    assert token_store.saved == {}


def test_installation_disabled_during_token_storage_is_not_activated(
    service,
):
    instance, token_store = service

    original_save = token_store.save

    def save_then_disable(installation_id, token_set):
        original_save(installation_id, token_set)
        FakeInstallationRepo.status = "disabled"

    token_store.save = save_then_disable

    with pytest.raises(HubSpotOAuthError, match="disabled during authorization"):
        instance.complete_callback("valid-state", "authorization-code")

    installation_id = str(FakeInstallationRepo.installation_id)

    assert FakeInstallationRepo.status == "disabled"
    assert installation_id in token_store.deleted
    assert installation_id not in token_store.saved
