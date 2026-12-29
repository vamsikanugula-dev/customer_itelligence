"""LLM-assisted identity adjudication through the existing LLM gateway.

The client uses the gateway's HS256 bearer JWT authentication, structured
JSON response content, and Idempotency-Key support. Any failure is raised as
an AdjudicationError so callers can fall back to human review.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

from .redaction import redact_structured, redact_text

DEFAULT_GATEWAY_URL = "http://127.0.0.1:4010"
DEFAULT_GATEWAY_MODEL = "glm-flash"
DEFAULT_GATEWAY_ISSUER = "customer-intelligence"
DEFAULT_GATEWAY_AUDIENCE = "llm-gateway"
DEFAULT_GATEWAY_SUBJECT = "identity-resolution"
DEFAULT_GATEWAY_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_TOKENS = 300

POSTTransport = Callable[
    [str, bytes, dict[str, str], float],
    tuple[int, bytes],
]


class AdjudicationError(Exception):
    """Base error for LLM adjudication failures."""


class AdjudicationTimeout(AdjudicationError):
    """Raised when the gateway request times out."""


class AdjudicationGatewayError(AdjudicationError):
    """Raised when the gateway is unavailable or returns an error."""


class AdjudicationInvalidResponse(AdjudicationError):
    """Raised when the gateway response is not valid adjudication JSON."""


class AdjudicationInvalidSelection(AdjudicationInvalidResponse):
    """Raised when the model selects an ID outside the candidate set."""


@dataclass(frozen=True, slots=True)
class AdjudicationEvidence:
    entity_type: str
    evidence_id: str
    crm_id: str | None = None
    email: str | None = None
    alias_type: str | None = None
    alias_value: str | None = None
    name: str | None = None
    domain: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "entity_type": self.entity_type,
            "evidence_id": self.evidence_id,
            "crm_id": self.crm_id,
            "email": self.email,
            "alias_type": self.alias_type,
            "alias_value": self.alias_value,
            "name": self.name,
            "domain": self.domain,
        }


@dataclass(frozen=True, slots=True)
class AdjudicationCandidate:
    entity_type: str
    entity_id: str
    confidence: float
    signal: str
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "confidence": self.confidence,
            "signal": self.signal,
            "details": dict(self.details),
        }


@dataclass(frozen=True, slots=True)
class AdjudicationRequest:
    tenant_id: str
    evidence: AdjudicationEvidence
    candidates: tuple[AdjudicationCandidate, ...]
    request_key: str


@dataclass(frozen=True, slots=True)
class AdjudicationResult:
    decision: Literal["select", "abstain"]
    selected_entity_id: str | None
    confidence: float
    reason: str
    model: str | None = None


class IdentityAdjudicator(Protocol):
    """Interface for LLM-assisted candidate adjudication."""

    def adjudicate(self, request: AdjudicationRequest) -> AdjudicationResult:
        """Select one supplied candidate, abstain, or raise AdjudicationError."""
        ...


def _is_loopback_host(hostname: str) -> bool:
    normalized = hostname.strip().strip("[]").casefold()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class LLMGatewayConfig:
    jwt_secret: str = field(repr=False)
    base_url: str = DEFAULT_GATEWAY_URL
    model: str = DEFAULT_GATEWAY_MODEL
    issuer: str = DEFAULT_GATEWAY_ISSUER
    audience: str = DEFAULT_GATEWAY_AUDIENCE
    subject: str = DEFAULT_GATEWAY_SUBJECT
    timeout_seconds: float = DEFAULT_GATEWAY_TIMEOUT_SECONDS
    max_tokens: int = DEFAULT_MAX_TOKENS

    def __post_init__(self) -> None:
        if not self.base_url.strip():
            raise ValueError("base_url must not be empty")

        parsed_url = urlparse(self.base_url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
            raise ValueError("base_url must be an http(s) URL with a hostname")
        if parsed_url.username is not None or parsed_url.password is not None:
            raise ValueError("base_url must not include credentials")
        if parsed_url.scheme == "http" and not _is_loopback_host(parsed_url.hostname):
            raise ValueError("base_url must use https outside loopback")

        if len(self.jwt_secret.encode("utf-8")) < 32:
            raise ValueError("jwt_secret must contain at least 32 bytes")

        if not self.model.strip():
            raise ValueError("model must not be empty")

        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")

        if self.max_tokens < 1:
            raise ValueError("max_tokens must be positive")

    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
    ) -> LLMGatewayConfig | None:
        """Load gateway configuration from the environment when configured."""
        values = env if env is not None else dict(os.environ)
        secret = (values.get("GATEWAY_JWT_SECRET") or "").strip()

        if not secret:
            return None

        base_url = (
            (values.get("LLM_GATEWAY_URL") or DEFAULT_GATEWAY_URL).strip().rstrip("/")
        )

        timeout_raw = (
            values.get("LLM_GATEWAY_TIMEOUT_SECONDS")
            or str(DEFAULT_GATEWAY_TIMEOUT_SECONDS)
        ).strip()

        try:
            timeout = float(timeout_raw)
        except ValueError as exc:
            raise ValueError("LLM_GATEWAY_TIMEOUT_SECONDS must be numeric") from exc

        return cls(
            base_url=base_url,
            jwt_secret=secret,
            model=((values.get("LLM_GATEWAY_MODEL") or DEFAULT_GATEWAY_MODEL).strip()),
            issuer=(
                (values.get("GATEWAY_JWT_ISSUER") or DEFAULT_GATEWAY_ISSUER).strip()
            ),
            audience=(
                (values.get("GATEWAY_JWT_AUDIENCE") or DEFAULT_GATEWAY_AUDIENCE).strip()
            ),
            subject=(
                (values.get("LLM_GATEWAY_SUBJECT") or DEFAULT_GATEWAY_SUBJECT).strip()
            ),
            timeout_seconds=timeout,
        )


def _base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def create_gateway_token(
    config: LLMGatewayConfig,
    tenant_id: str,
    *,
    now: int | None = None,
) -> str:
    """Create an HS256 JWT accepted by the LLM gateway."""
    issued_at = int(time.time()) if now is None else int(now)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": config.subject,
        "tenant_id": tenant_id,
        "iss": config.issuer,
        "aud": config.audience,
        "iat": issued_at,
        "exp": issued_at + 60,
    }

    header_part = _base64url_encode(
        json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    payload_part = _base64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )

    signing_input = f"{header_part}.{payload_part}".encode("ascii")
    signature = hmac.new(
        config.jwt_secret.encode("utf-8"),
        signing_input,
        hashlib.sha256,
    ).digest()

    return f"{header_part}.{payload_part}.{_base64url_encode(signature)}"


def build_adjudication_request_key(
    *,
    tenant_id: str,
    evidence_id: str,
    candidate_ids: list[str],
    resolver_version: str,
    evidence: dict[str, Any] | None = None,
    candidates: list[dict[str, Any]] | None = None,
    model: str | None = None,
    max_tokens: int | None = None,
) -> str:
    """Build a stable idempotency key for one full adjudication request."""
    canonical = json.dumps(
        {
            "tenant_id": tenant_id,
            "evidence_id": evidence_id,
            "candidates": sorted(candidate_ids),
            "resolver_version": resolver_version,
            "evidence": evidence,
            "candidate_payloads": candidates,
            "model": model,
            "max_tokens": max_tokens,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return f"identity-adjudication:{digest}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        del req, fp, code, msg, headers, newurl
        return None


_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _default_transport(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float,
) -> tuple[int, bytes]:
    request = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method="POST",
    )

    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()
    except TimeoutError as exc:
        raise AdjudicationTimeout("LLM gateway request timed out") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise AdjudicationTimeout("LLM gateway request timed out") from exc
        raise AdjudicationGatewayError(
            f"LLM gateway request failed: {exc.reason}"
        ) from exc
    except OSError as exc:
        raise AdjudicationGatewayError(f"LLM gateway request failed: {exc}") from exc


def parse_adjudication_content(
    content: str,
    candidate_ids: set[str],
    *,
    model: str | None = None,
) -> AdjudicationResult:
    """Validate structured JSON adjudication from the model."""
    if not isinstance(content, str) or not content.strip():
        raise AdjudicationInvalidResponse(
            "LLM response content must be a non-empty string"
        )

    try:
        payload = json.loads(content)
    except json.JSONDecodeError as exc:
        raise AdjudicationInvalidResponse(
            "LLM response content is not valid JSON"
        ) from exc

    if not isinstance(payload, dict):
        raise AdjudicationInvalidResponse("LLM response content must be a JSON object")

    decision = payload.get("decision")
    selected = payload.get("selected_entity_id")
    confidence = payload.get("confidence")
    reason = payload.get("reason", "")

    if decision not in ("select", "abstain"):
        raise AdjudicationInvalidResponse("LLM decision must be 'select' or 'abstain'")

    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.0 <= float(confidence) <= 1.0
    ):
        raise AdjudicationInvalidResponse(
            "LLM confidence must be a number between 0 and 1"
        )

    if not isinstance(reason, str):
        raise AdjudicationInvalidResponse("LLM reason must be a string")

    if decision == "abstain":
        if selected is not None:
            raise AdjudicationInvalidResponse("Abstention cannot select an entity")
        return AdjudicationResult(
            decision="abstain",
            selected_entity_id=None,
            confidence=float(confidence),
            reason=reason.strip(),
            model=model,
        )

    if not isinstance(selected, str) or not selected:
        raise AdjudicationInvalidSelection("Selection requires a candidate entity ID")

    if selected not in candidate_ids:
        raise AdjudicationInvalidSelection(
            "Selected entity ID is not in the supplied candidate set"
        )

    return AdjudicationResult(
        decision="select",
        selected_entity_id=selected,
        confidence=float(confidence),
        reason=reason.strip(),
        model=model,
    )


def validate_adjudication_result(
    result: Any,
    candidate_ids: set[str],
) -> AdjudicationResult:
    """Validate an adjudication result returned by any implementation."""
    if not isinstance(result, AdjudicationResult):
        raise AdjudicationInvalidResponse(
            "Adjudicator must return an AdjudicationResult"
        )

    decision = result.decision
    selected = result.selected_entity_id
    confidence = result.confidence
    reason = result.reason

    if decision not in ("select", "abstain"):
        raise AdjudicationInvalidResponse(
            "Adjudicator decision must be 'select' or 'abstain'"
        )

    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.0 <= float(confidence) <= 1.0
    ):
        raise AdjudicationInvalidResponse(
            "Adjudicator confidence must be between 0 and 1"
        )

    if not isinstance(reason, str):
        raise AdjudicationInvalidResponse("Adjudicator reason must be a string")

    if decision == "abstain":
        if selected is not None:
            raise AdjudicationInvalidResponse("Abstention cannot select an entity")
        return AdjudicationResult(
            decision="abstain",
            selected_entity_id=None,
            confidence=float(confidence),
            reason=reason.strip(),
            model=result.model,
        )

    if not isinstance(selected, str) or selected not in candidate_ids:
        raise AdjudicationInvalidSelection(
            "Selected entity ID is not in the supplied candidate set"
        )

    return AdjudicationResult(
        decision="select",
        selected_entity_id=selected,
        confidence=float(confidence),
        reason=reason.strip(),
        model=result.model,
    )


class GatewayLLMAdjudicator:
    """Call the existing Fastify LLM gateway for identity adjudication."""

    def __init__(
        self,
        config: LLMGatewayConfig,
        transport: POSTTransport | None = None,
    ) -> None:
        self.config = config
        self._transport = transport or _default_transport

    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
        transport: POSTTransport | None = None,
    ) -> GatewayLLMAdjudicator | None:
        config = LLMGatewayConfig.from_env(env)
        if config is None:
            return None
        return cls(config, transport=transport)

    def adjudicate(self, request: AdjudicationRequest) -> AdjudicationResult:
        candidate_ids = {candidate.entity_id for candidate in request.candidates}
        if not candidate_ids:
            raise AdjudicationInvalidResponse("Cannot adjudicate without candidates")

        token = create_gateway_token(
            self.config,
            request.tenant_id,
        )
        evidence_payload = request.evidence.as_dict()
        for field_name in ("email", "name", "alias_value", "domain"):
            field_value = evidence_payload.get(field_name)
            if isinstance(field_value, str):
                evidence_payload[field_name] = redact_text(field_value).text
        candidate_payloads = []
        for candidate in request.candidates:
            candidate_payload = candidate.as_dict()
            candidate_payload["details"] = redact_structured(
                candidate_payload.get("details", {})
            )
            candidate_payloads.append(candidate_payload)

        body = json.dumps(
            {
                "model": self.config.model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You adjudicate identity resolution candidates. "
                            "Return only a JSON object with keys "
                            "'decision' ('select' or 'abstain'), "
                            "'selected_entity_id' (a supplied candidate ID "
                            "or null), 'confidence' (0 to 1), and 'reason'. "
                            "Never invent candidate IDs. If evidence is "
                            "ambiguous or insufficient, abstain."
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "evidence": evidence_payload,
                                "candidates": candidate_payloads,
                            },
                            separators=(",", ":"),
                            sort_keys=True,
                        ),
                    },
                ],
                "maxTokens": self.config.max_tokens,
                "temperature": 0,
            },
            separators=(",", ":"),
        ).encode("utf-8")

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Idempotency-Key": request.request_key,
        }
        url = f"{self.config.base_url}/v1/llm/invoke"

        try:
            status, response_body = self._transport(
                url,
                body,
                headers,
                self.config.timeout_seconds,
            )
        except AdjudicationError:
            raise
        except TimeoutError as exc:
            raise AdjudicationTimeout("LLM gateway request timed out") from exc
        except OSError as exc:
            raise AdjudicationGatewayError(
                f"LLM gateway request failed: {exc}"
            ) from exc

        if status < 200 or status >= 300:
            raise AdjudicationGatewayError(f"LLM gateway returned HTTP {status}")

        try:
            response = json.loads(response_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AdjudicationInvalidResponse(
                "LLM gateway response is not valid JSON"
            ) from exc

        if not isinstance(response, dict):
            raise AdjudicationInvalidResponse(
                "LLM gateway response must be a JSON object"
            )

        content = response.get("content")
        model_value = response.get("model")
        model = (
            model_value
            if isinstance(model_value, str) and model_value
            else self.config.model
        )

        if not isinstance(content, str):
            raise AdjudicationInvalidResponse("LLM gateway response is missing content")

        return parse_adjudication_content(
            content,
            candidate_ids,
            model=model,
        )
