import pytest
from connectors.hubspot.config import DEFAULT_SCOPES, HubSpotConfig


def test_loads_required_values_from_environment():
    config = HubSpotConfig.from_env(
        {
            "HUBSPOT_CLIENT_ID": "test-id",
            "HUBSPOT_CLIENT_SECRET": "test-secret",
            "HUBSPOT_REDIRECT_URI": "http://localhost:8000/oauth/callback",
        }
    )

    assert config.client_id == "test-id"
    assert config.client_secret == "test-secret"
    assert config.redirect_uri == "http://localhost:8000/oauth/callback"
    assert config.scopes == DEFAULT_SCOPES


def test_loads_custom_scopes():
    config = HubSpotConfig.from_env(
        {
            "HUBSPOT_CLIENT_ID": "test-id",
            "HUBSPOT_CLIENT_SECRET": "test-secret",
            "HUBSPOT_REDIRECT_URI": "http://localhost:8000/oauth/callback",
            "HUBSPOT_SCOPES": "crm.objects.companies.read, crm.objects.contacts.read",
        }
    )

    assert config.scopes == (
        "crm.objects.companies.read",
        "crm.objects.contacts.read",
    )


@pytest.mark.parametrize(
    "environment",
    [
        {
            "HUBSPOT_CLIENT_SECRET": "secret",
            "HUBSPOT_REDIRECT_URI": "http://localhost/callback",
        },
        {
            "HUBSPOT_CLIENT_ID": "id",
            "HUBSPOT_REDIRECT_URI": "http://localhost/callback",
        },
        {
            "HUBSPOT_CLIENT_ID": "id",
            "HUBSPOT_CLIENT_SECRET": "secret",
        },
    ],
)
def test_rejects_missing_required_values(environment):
    with pytest.raises(ValueError):
        HubSpotConfig.from_env(environment)


def test_client_secret_is_not_in_repr():
    config = HubSpotConfig(
        client_id="test-id",
        client_secret="do-not-print-this",
        redirect_uri="http://localhost/callback",
    )

    assert "do-not-print-this" not in repr(config)
