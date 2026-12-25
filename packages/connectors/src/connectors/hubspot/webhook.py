"""HubSpot v3 webhook signature verification."""

import base64
import hashlib
import hmac
import re
import time
from collections.abc import Callable, Mapping

DEFAULT_TIMESTAMP_TOLERANCE_SECONDS = 300

# HubSpot requires these encoded URI characters to be decoded
# before calculating the signature. Do not decode the entire URI.
ENCODED_URI_CHARACTERS = {
    "%3A": ":",
    "%2F": "/",
    "%3F": "?",
    "%40": "@",
    "%21": "!",
    "%24": "$",
    "%27": "'",
    "%28": "(",
    "%29": ")",
    "%2A": "*",
    "%2C": ",",
    "%3B": ";",
}

ENCODED_URI_PATTERN = re.compile(
    "|".join(ENCODED_URI_CHARACTERS),
    re.IGNORECASE,
)


class HubSpotWebhookVerifier:
    """Verify HubSpot v3 webhook signatures."""

    def __init__(
        self,
        client_secret: str,
        timestamp_tolerance_seconds: int = (DEFAULT_TIMESTAMP_TOLERANCE_SECONDS),
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not client_secret.strip():
            raise ValueError("HubSpot client_secret cannot be empty")

        if timestamp_tolerance_seconds <= 0:
            raise ValueError("Timestamp tolerance must be positive")

        self.client_secret = client_secret
        self.timestamp_tolerance_seconds = timestamp_tolerance_seconds
        self._clock = clock or time.time

    def verify(
        self,
        method: str,
        uri: str,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> bool:
        """Return whether the request has a valid v3 signature."""

        if not method or not method.strip():
            return False

        if not uri or not uri.strip():
            return False

        if not isinstance(raw_body, bytes):
            return False

        normalized_headers = {key.lower(): value for key, value in headers.items()}

        signature = normalized_headers.get(
            "x-hubspot-signature-v3",
            "",
        ).strip()

        timestamp = normalized_headers.get(
            "x-hubspot-request-timestamp",
            "",
        ).strip()

        if not signature or not timestamp:
            return False

        if not timestamp.isdigit():
            return False

        timestamp_ms = int(timestamp)

        if timestamp_ms <= 0:
            return False

        current_time_ms = int(self._clock() * 1000)
        tolerance_ms = self.timestamp_tolerance_seconds * 1000

        if abs(current_time_ms - timestamp_ms) > tolerance_ms:
            return False

        normalized_uri = self._normalize_uri(uri)

        signed_content = (
            (method.upper() + normalized_uri).encode("utf-8")
            + raw_body
            + timestamp.encode("utf-8")
        )

        digest = hmac.new(
            self.client_secret.encode("utf-8"),
            signed_content,
            hashlib.sha256,
        ).digest()

        expected_signature = base64.b64encode(digest).decode("ascii")

        return hmac.compare_digest(
            expected_signature,
            signature,
        )

    @staticmethod
    def _normalize_uri(uri: str) -> str:
        """Decode only the URI characters specified by HubSpot."""

        return ENCODED_URI_PATTERN.sub(
            lambda match: ENCODED_URI_CHARACTERS[match.group(0).upper()],
            uri,
        )
