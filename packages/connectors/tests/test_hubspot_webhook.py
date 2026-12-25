import base64
import hashlib
import hmac

import pytest
from connectors.hubspot.webhook import HubSpotWebhookVerifier

CLIENT_SECRET = "test-hubspot-client-secret"
CURRENT_TIME = 1800000000.0


def make_signature(
    method="POST",
    uri="https://example.com/webhooks/hubspot",
    body=b'{"events":[]}',
    timestamp=str(int(CURRENT_TIME * 1000)),
    secret=CLIENT_SECRET,
):
    signed_content = (
        (method.upper() + uri).encode("utf-8") + body + timestamp.encode("utf-8")
    )

    digest = hmac.new(
        secret.encode("utf-8"),
        signed_content,
        hashlib.sha256,
    ).digest()

    return base64.b64encode(digest).decode("ascii")


def make_verifier():
    return HubSpotWebhookVerifier(
        client_secret=CLIENT_SECRET,
        clock=lambda: CURRENT_TIME,
    )


def test_accepts_valid_signature():
    verifier = make_verifier()

    body = b'{"events":[]}'

    headers = {
        "X-HubSpot-Signature-v3": make_signature(body=body),
        "X-HubSpot-Request-Timestamp": str(int(CURRENT_TIME * 1000)),
    }

    assert (
        verifier.verify(
            "POST",
            "https://example.com/webhooks/hubspot",
            body,
            headers,
        )
        is True
    )


def test_rejects_invalid_signature():
    verifier = make_verifier()

    headers = {
        "X-HubSpot-Signature-v3": "invalid-signature",
        "X-HubSpot-Request-Timestamp": str(int(CURRENT_TIME * 1000)),
    }

    assert (
        verifier.verify(
            "POST",
            "https://example.com/webhooks/hubspot",
            b'{"events":[]}',
            headers,
        )
        is False
    )


def test_rejects_modified_body():
    verifier = make_verifier()

    original_body = b'{"events":[]}'

    headers = {
        "X-HubSpot-Signature-v3": make_signature(body=original_body),
        "X-HubSpot-Request-Timestamp": str(int(CURRENT_TIME * 1000)),
    }

    assert (
        verifier.verify(
            "POST",
            "https://example.com/webhooks/hubspot",
            b'{"events":[{"objectId":123}]}',
            headers,
        )
        is False
    )


def test_rejects_modified_uri():
    verifier = make_verifier()

    body = b'{"events":[]}'

    headers = {
        "X-HubSpot-Signature-v3": make_signature(body=body),
        "X-HubSpot-Request-Timestamp": str(int(CURRENT_TIME * 1000)),
    }

    assert (
        verifier.verify(
            "POST",
            "https://example.com/another-endpoint",
            body,
            headers,
        )
        is False
    )


def test_rejects_modified_http_method():
    verifier = make_verifier()

    body = b'{"events":[]}'

    headers = {
        "X-HubSpot-Signature-v3": make_signature(body=body),
        "X-HubSpot-Request-Timestamp": str(int(CURRENT_TIME * 1000)),
    }

    assert (
        verifier.verify(
            "GET",
            "https://example.com/webhooks/hubspot",
            body,
            headers,
        )
        is False
    )


@pytest.mark.parametrize(
    "timestamp",
    [
        str(int((CURRENT_TIME - 301) * 1000)),
        str(int((CURRENT_TIME + 301) * 1000)),
    ],
)
def test_rejects_expired_or_future_timestamp(timestamp):
    verifier = make_verifier()

    headers = {
        "X-HubSpot-Signature-v3": make_signature(timestamp=timestamp),
        "X-HubSpot-Request-Timestamp": timestamp,
    }

    assert (
        verifier.verify(
            "POST",
            "https://example.com/webhooks/hubspot",
            b'{"events":[]}',
            headers,
        )
        is False
    )


def test_accepts_timestamp_within_tolerance():
    verifier = make_verifier()

    timestamp = str(int((CURRENT_TIME - 299) * 1000))
    body = b'{"events":[]}'

    headers = {
        "X-HubSpot-Signature-v3": make_signature(
            body=body,
            timestamp=timestamp,
        ),
        "X-HubSpot-Request-Timestamp": timestamp,
    }

    assert (
        verifier.verify(
            "POST",
            "https://example.com/webhooks/hubspot",
            body,
            headers,
        )
        is True
    )


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-HubSpot-Signature-v3": "signature"},
        {"X-HubSpot-Request-Timestamp": "1800000000000"},
    ],
)
def test_rejects_missing_signature_headers(headers):
    verifier = make_verifier()

    assert (
        verifier.verify(
            "POST",
            "https://example.com/webhooks/hubspot",
            b'{"events":[]}',
            headers,
        )
        is False
    )


def test_rejects_non_numeric_timestamp():
    verifier = make_verifier()

    headers = {
        "X-HubSpot-Signature-v3": "signature",
        "X-HubSpot-Request-Timestamp": "not-a-timestamp",
    }

    assert (
        verifier.verify(
            "POST",
            "https://example.com/webhooks/hubspot",
            b'{"events":[]}',
            headers,
        )
        is False
    )


def test_normalizes_encoded_uri_characters():
    verifier = make_verifier()

    body = b'{"events":[]}'

    encoded_uri = "https://example.com/webhooks?next=%2Fcontacts%3Factive%3D1"
    normalized_uri = "https://example.com/webhooks?next=/contacts?active%3D1"

    headers = {
        "X-HubSpot-Signature-v3": make_signature(
            uri=normalized_uri,
            body=body,
        ),
        "X-HubSpot-Request-Timestamp": str(int(CURRENT_TIME * 1000)),
    }

    assert (
        verifier.verify(
            "POST",
            encoded_uri,
            body,
            headers,
        )
        is True
    )


def test_header_names_are_case_insensitive():
    verifier = make_verifier()

    body = b'{"events":[]}'

    headers = {
        "x-hubspot-signature-v3": make_signature(body=body),
        "x-hubspot-request-timestamp": str(int(CURRENT_TIME * 1000)),
    }

    assert (
        verifier.verify(
            "POST",
            "https://example.com/webhooks/hubspot",
            body,
            headers,
        )
        is True
    )


def test_rejects_empty_client_secret():
    with pytest.raises(ValueError, match="client_secret"):
        HubSpotWebhookVerifier(" ")


def test_rejects_invalid_timestamp_tolerance():
    with pytest.raises(ValueError, match="must be positive"):
        HubSpotWebhookVerifier(
            CLIENT_SECRET,
            timestamp_tolerance_seconds=0,
        )


def test_rejects_non_bytes_request_body():
    verifier = make_verifier()

    assert (
        verifier.verify(
            "POST",
            "https://example.com/webhooks/hubspot",
            '{"events":[]}',
            {
                "X-HubSpot-Signature-v3": "signature",
                "X-HubSpot-Request-Timestamp": str(int(CURRENT_TIME * 1000)),
            },
        )
        is False
    )
