"""Database integration tests for the HubSpot OAuth lifecycle."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from connectors.hubspot.oauth_service import HubSpotOAuthLifecycleService
from connectors.hubspot.tokens import HubSpotTokenSet
from dotenv import load_dotenv
from memory import ConnectorInstallationRepo, Database, tenant_tx
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[3]
load_dotenv(ROOT / ".env")

_admin = make_url(os.environ["DATABASE_ADMIN_URL"])

ADMIN_URL = _admin.set(
    drivername="postgresql",
    database="cip_test",
).render_as_string(hide_password=False)

APP_URL = _admin.set(
    drivername="postgresql",
    username="app_user",
    password=os.environ["APP_DB_PASSWORD"],
    database="cip_test",
).render_as_string(hide_password=False)


class FakeOAuth:
    config = type(
        "Config",
        (),
        {"scopes": ("crm.objects.companies.read", "crm.objects.contacts.read")},
    )()

    def __init__(self, tenant_id):
        self.tenant_id = str(tenant_id)

    def validate_callback(self, state):
        if state != "valid-state":
            raise ValueError("Invalid OAuth state")
        return self.tenant_id


class FakeTokenClient:
    def exchange_code_for_tokens(self, authorization_code):
        if not authorization_code:
            raise ValueError("Authorization code is required")

        return HubSpotTokenSet(
            access_token="integration-access-token",
            refresh_token="integration-refresh-token",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            hub_id="integration-hub-123",
        )


class FakeTokenStore:
    key_prefix = "integration:hubspot:tokens:"

    def __init__(self):
        self.saved = {}
        self.deleted = []

    def save(self, installation_id, tokens):
        self.saved[installation_id] = tokens

    def delete(self, installation_id):
        self.deleted.append(installation_id)
        self.saved.pop(installation_id, None)


@pytest.fixture
def admin():
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        yield conn


@pytest.fixture
def db():
    database = Database(APP_URL)
    yield database
    database.close()


@pytest.fixture
def tenant(admin):
    tenant_id = uuid4()

    admin.execute(
        "INSERT INTO tenants (id, name) VALUES (%s, %s)",
        (tenant_id, "hubspot-oauth-integration-test"),
    )

    yield tenant_id

    admin.execute(
        "DELETE FROM connector_installations WHERE tenant_id = %s",
        (tenant_id,),
    )
    admin.execute(
        "DELETE FROM tenants WHERE id = %s",
        (tenant_id,),
    )


def test_oauth_callback_persists_and_reuses_installation(db, tenant):
    token_store = FakeTokenStore()

    service = HubSpotOAuthLifecycleService(
        db=db,
        oauth=FakeOAuth(tenant),
        token_client=FakeTokenClient(),
        token_store=token_store,
    )

    first = service.complete_callback(
        state="valid-state",
        authorization_code="first-authorization-code",
    )

    installation_id = first["installation_id"]

    assert first["tenant_id"] == str(tenant)
    assert first["hub_id"] == "integration-hub-123"
    assert first["status"] == "active"
    assert installation_id in token_store.saved

    with tenant_tx(db, tenant) as conn:
        repo = ConnectorInstallationRepo(conn, tenant)
        stored = repo.get(installation_id)

        assert stored is not None
        assert stored["provider"] == "hubspot"
        assert stored["external_account_id"] == "integration-hub-123"
        assert stored["status"] == "active"
        assert stored["credential_ref"] == (
            "redis-key-prefix:integration:hubspot:tokens:"
        )
        assert stored["config"]["scopes"] == [
            "crm.objects.companies.read",
            "crm.objects.contacts.read",
        ]

        repo.set_status(installation_id, "reauthorization_required")

    second = service.complete_callback(
        state="valid-state",
        authorization_code="second-authorization-code",
    )

    assert second["installation_id"] == installation_id
    assert second["status"] == "active"
    assert len(token_store.saved) == 1

    with tenant_tx(db, tenant) as conn:
        repo = ConnectorInstallationRepo(conn, tenant)
        installations = conn.execute(
            """
            SELECT id
            FROM connector_installations
            WHERE tenant_id = %s
              AND provider = 'hubspot'
              AND external_account_id = %s
            """,
            (str(tenant), "integration-hub-123"),
        ).fetchall()

        assert len(installations) == 1
        assert str(installations[0]["id"]) == installation_id

        repo.set_status(installation_id, "disabled")

    saves_before_disabled_callback = len(token_store.saved)

    with pytest.raises(Exception, match="disabled"):
        service.complete_callback(
            state="valid-state",
            authorization_code="third-authorization-code",
        )

    assert len(token_store.saved) == saves_before_disabled_callback

    with tenant_tx(db, tenant) as conn:
        repo = ConnectorInstallationRepo(conn, tenant)
        stored = repo.get(installation_id)

        assert stored is not None
        assert stored["status"] == "disabled"
