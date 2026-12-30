"""LLM gateway client for understanding prompts.

All extraction, relevance, and support calls go through this client. Callers
must redact text before building prompt messages.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from memory.identity_llm import (
    DEFAULT_GATEWAY_URL,
    LLMGatewayConfig,
    create_gateway_token,
)

DEFAULT_SUBJECT = "understanding-pipeline"
ALLOWED_STOP_REASONS = {None, "end_turn", "stop", "stop_sequence", "completed"}


class GatewayError(Exception):
    """Base error for LLM gateway calls."""


class GatewayTimeout(GatewayError):
    pass


class GatewayHTTPError(GatewayError):
    pass


class GatewayInvalidResponse(GatewayError):
    pass


class GatewayTerminated(GatewayError):
    """Raised when a model stops early, refuses, or hits the token limit."""


@dataclass(frozen=True, slots=True)
class GatewayResponse:
    content: str
    model: str
    provider: str | None = None
    stop_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0

    @property
    def input_tokens(self) -> int:
        return int(
            self.usage.get("inputTokens", self.usage.get("input_tokens", 0)) or 0
        )

    @property
    def output_tokens(self) -> int:
        return int(
            self.usage.get("outputTokens", self.usage.get("output_tokens", 0)) or 0
        )


class GatewayClient(Protocol):
    def invoke(
        self,
        *,
        tenant_id: str,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int,
        idempotency_key: str,
        temperature: float = 0.0,
    ) -> GatewayResponse:
        """Invoke a model through the only approved LLM route."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        del req, fp, code, msg, headers, newurl
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


class HTTPGatewayClient:
    """HTTP client for the existing `/v1/llm/invoke` gateway."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_GATEWAY_URL,
        jwt_secret: str,
        issuer: str = "customer-intelligence",
        audience: str = "llm-gateway",
        subject: str = DEFAULT_SUBJECT,
        timeout_seconds: float = 60.0,
    ) -> None:
        # Reuse validation and token creation from the identity gateway client.
        self.config = LLMGatewayConfig(
            jwt_secret=jwt_secret,
            base_url=base_url,
            model="understanding",
            issuer=issuer,
            audience=audience,
            subject=subject,
            timeout_seconds=timeout_seconds,
            max_tokens=4096,
        )
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> HTTPGatewayClient:
        values = env if env is not None else dict(os.environ)
        secret = (values.get("GATEWAY_JWT_SECRET") or "").strip()
        if not secret:
            raise GatewayError("GATEWAY_JWT_SECRET is required for the LLM gateway")
        base_url = (
            (values.get("LLM_GATEWAY_URL") or DEFAULT_GATEWAY_URL).strip().rstrip("/")
        )
        timeout = float(values.get("LLM_GATEWAY_TIMEOUT_SECONDS") or "60")
        return cls(
            base_url=base_url,
            jwt_secret=secret,
            issuer=(
                values.get("GATEWAY_JWT_ISSUER") or "customer-intelligence"
            ).strip(),
            audience=(values.get("GATEWAY_JWT_AUDIENCE") or "llm-gateway").strip(),
            timeout_seconds=timeout,
        )

    def invoke(
        self,
        *,
        tenant_id: str,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int,
        idempotency_key: str,
        temperature: float = 0.0,
    ) -> GatewayResponse:
        if not 1 <= max_tokens <= 100_000:
            raise ValueError("max_tokens must be between 1 and 100000")
        if not idempotency_key or len(idempotency_key) > 255:
            raise ValueError("idempotency_key must be 1 to 255 characters")
        token = create_gateway_token(self.config, tenant_id)
        body = json.dumps(
            {
                "model": model,
                "messages": messages,
                "maxTokens": max_tokens,
                "temperature": temperature,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/v1/llm/invoke",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Idempotency-Key": idempotency_key,
            },
        )
        started = time.monotonic()
        try:
            with _OPENER.open(request, timeout=self.timeout_seconds) as response:
                raw = response.read()
        except TimeoutError as exc:
            raise GatewayTimeout("LLM gateway request timed out") from exc
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise GatewayHTTPError(
                f"LLM gateway returned HTTP {exc.code}: {detail}"
            ) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise GatewayTimeout("LLM gateway request timed out") from exc
            raise GatewayError(f"LLM gateway request failed: {exc.reason}") from exc
        elapsed_ms = (time.monotonic() - started) * 1000
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GatewayInvalidResponse("Gateway response is not JSON") from exc
        if not isinstance(payload, dict):
            raise GatewayInvalidResponse("Gateway response must be an object")
        content = payload.get("content")
        if not isinstance(content, str) or not content.strip():
            raise GatewayInvalidResponse("Gateway response has no content")
        stop_reason = payload.get("stopReason", payload.get("stop_reason"))
        if stop_reason not in ALLOWED_STOP_REASONS:
            raise GatewayTerminated(
                f"Model ended before a complete answer: stop_reason={stop_reason!r}"
            )
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        response_model = payload.get("model")
        return GatewayResponse(
            content=content,
            model=response_model
            if isinstance(response_model, str) and response_model
            else model,
            provider=payload.get("provider")
            if isinstance(payload.get("provider"), str)
            else None,
            stop_reason=stop_reason if isinstance(stop_reason, str) else None,
            usage=dict(usage),
            latency_ms=float(
                payload.get("latencyMs") or payload.get("latency_ms") or elapsed_ms
            ),
        )
