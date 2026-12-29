"""Connector compliance metadata and storage blocking."""

from uuid import uuid4

import pytest
from connectors.hubspot.connector import HubSpotConnector
from connectors.models import ConnectorCompliance
from connectors.sync import SyncService


def test_hubspot_exposes_terms_metadata():
    connector = HubSpotConnector(client=object())  # type: ignore[arg-type]
    compliance = connector.compliance
    assert isinstance(compliance, ConnectorCompliance)
    assert compliance.terms_version
    assert compliance.legal_basis
    assert compliance.storage_allowed is True
    data = compliance.to_dict()
    assert set(data) == {
        "terms_version",
        "legal_basis",
        "storage_allowed",
        "retention_policy",
        "ai_use_restrictions",
    }


def test_sync_blocks_source_when_storage_disallowed():
    class ProhibitedSource:
        @property
        def compliance(self) -> ConnectorCompliance:
            return ConnectorCompliance(
                terms_version="slack-v1",
                legal_basis="none",
                storage_allowed=False,
                retention_policy="none",
                ai_use_restrictions=("persistence",),
            )

    compliance = ProhibitedSource().compliance
    assert compliance.storage_allowed is False
    assert compliance.to_dict()["ai_use_restrictions"] == ["persistence"]

    service = SyncService(object(), object())  # type: ignore[arg-type]
    with pytest.raises(PermissionError, match="storage_allowed=false"):
        service.run(
            connector=ProhibitedSource(),  # type: ignore[arg-type]
            tenant_id=uuid4(),
            installation_id=uuid4(),
            object_type="companies",
        )
