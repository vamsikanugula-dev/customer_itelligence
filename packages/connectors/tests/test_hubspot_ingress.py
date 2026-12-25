import base64
import hashlib
import hmac

import pytest
from connectors.hubspot.ingress import (
    HubSpotWebhookAuthenticationError,
    HubSpotWebhookIngress,
    HubSpotWebhookPayloadError,
)
from connectors.hubspot.webhook import HubSpotWebhookVerifier

CLIENT_SECRET = "test-hubspot-client-secret"
CURRENT_TIME = 1800000000.0
URI = "https://example.com/webhooks/hubspot"


class FakeConnector:
    def __init__(self):
        self.calls = []

    def webhook_handler(self, payload, headers):
        self.calls.append((payload, headers))
        return [{"processed": True}]


def make_request(body=b'{"events":[]}'):
    timestamp = str(int(CURRENT_TIME * 1000))

    signed_content = ("POST" + URI).encode("utf-8") + body + timestamp.encode("utf-8")

    digest = hmac.new(
        CLIENT_SECRET.encode("utf-8"),
        signed_content,
        hashlib.sha256,
    ).digest()

    signature = base64.b64encode(digest).decode("ascii")

    headers = {
        "X-HubSpot-Signature-v3": signature,
        "X-HubSpot-Request-Timestamp": timestamp,
    }

    return body, headers


def make_ingress():
    verifier = HubSpotWebhookVerifier(
        client_secret=CLIENT_SECRET,
        clock=lambda: CURRENT_TIME,
    )
    connector = FakeConnector()

    return HubSpotWebhookIngress(verifier, connector), connector


def test_valid_request_is_verified_and_processed():
    ingress, connector = make_ingress()
    body, headers = make_request()

    result = ingress.handle(
        "POST",
        URI,
        body,
        headers,
    )

    assert result == [{"processed": True}]
    assert len(connector.calls) == 1
    assert connector.calls[0][0] == {"events": []}


def test_invalid_signature_is_rejected():
    ingress, connector = make_ingress()
    body, headers = make_request()

    headers["X-HubSpot-Signature-v3"] = "invalid"

    with pytest.raises(HubSpotWebhookAuthenticationError):
        ingress.handle("POST", URI, body, headers)

    assert connector.calls == []


def test_modified_body_is_rejected():
    ingress, connector = make_ingress()
    body, headers = make_request()

    modified_body = b'{"events":[{"objectId":123}]}'

    with pytest.raises(HubSpotWebhookAuthenticationError):
        ingress.handle("POST", URI, modified_body, headers)

    assert connector.calls == []


def test_invalid_json_is_rejected_after_signature_verification():
    ingress, connector = make_ingress()
    body, headers = make_request(b"{invalid-json")

    with pytest.raises(HubSpotWebhookPayloadError):
        ingress.handle("POST", URI, body, headers)

    assert connector.calls == []


def test_non_object_json_payload_is_rejected():
    ingress, connector = make_ingress()
    body, headers = make_request(b"[]")

    with pytest.raises(HubSpotWebhookPayloadError):
        ingress.handle("POST", URI, body, headers)

    assert connector.calls == []


def test_invalid_utf8_is_rejected():
    ingress, connector = make_ingress()
    body, headers = make_request(b"\xff")

    with pytest.raises(HubSpotWebhookPayloadError):
        ingress.handle("POST", URI, body, headers)

    assert connector.calls == []


def test_connector_receives_original_headers():
    ingress, connector = make_ingress()
    body, headers = make_request()

    ingress.handle("POST", URI, body, headers)

    received_headers = connector.calls[0][1]

    assert (
        received_headers["X-HubSpot-Signature-v3"] == headers["X-HubSpot-Signature-v3"]
    )


def test_non_bytes_body_is_rejected():
    ingress, connector = make_ingress()

    with pytest.raises(HubSpotWebhookPayloadError):
        ingress.handle(
            "POST",
            URI,
            '{"events":[]}',
            {},
        )

    assert connector.calls == []
