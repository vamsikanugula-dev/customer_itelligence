import base64
import hashlib
import hmac
import json
from typing import Any

import pytest
from memory.identity_llm import (
    AdjudicationCandidate,
    AdjudicationEvidence,
    AdjudicationGatewayError,
    AdjudicationInvalidResponse,
    AdjudicationInvalidSelection,
    AdjudicationRequest,
    AdjudicationTimeout,
    GatewayLLMAdjudicator,
    LLMGatewayConfig,
    build_adjudication_request_key,
    create_gateway_token,
    parse_adjudication_content,
)

SECRET = "test-gateway-secret-that-is-long-enough-123"


def make_request() -> AdjudicationRequest:
    return AdjudicationRequest(
        tenant_id="11111111-1111-4111-8111-111111111111",
        evidence=AdjudicationEvidence(
            entity_type="account",
            evidence_id="22222222-2222-4222-8222-222222222222",
            email="alice@acme.example",
            name="Acme Corporation",
            domain="acme.example",
        ),
        candidates=(
            AdjudicationCandidate(
                entity_type="account",
                entity_id="acct-1",
                confidence=0.9,
                signal="fuzzy",
                details={"name": "Acme Corporation"},
            ),
            AdjudicationCandidate(
                entity_type="account",
                entity_id="acct-2",
                confidence=0.8,
                signal="fuzzy",
                details={"name": "Acme Holdings"},
            ),
        ),
        request_key=build_adjudication_request_key(
            tenant_id="11111111-1111-4111-8111-111111111111",
            evidence_id="22222222-2222-4222-8222-222222222222",
            candidate_ids=["acct-1", "acct-2"],
            resolver_version="identity-v1",
        ),
    )


def make_config() -> LLMGatewayConfig:
    return LLMGatewayConfig(
        jwt_secret=SECRET,
        base_url="https://gateway.test:4010",
        timeout_seconds=2.5,
    )


def response_body(content: str, model: str = "mock-model") -> bytes:
    return json.dumps({"model": model, "content": content}).encode("utf-8")


def decode_jwt(token: str) -> tuple[dict[str, Any], str, str]:
    header_part, payload_part, signature_part = token.split(".")
    payload = json.loads(base64.urlsafe_b64decode(payload_part + "==").decode("utf-8"))
    return payload, header_part, payload_part


def test_gateway_token_has_required_claims_and_signature():
    config = make_config()

    token = create_gateway_token(
        config,
        "11111111-1111-4111-8111-111111111111",
        now=1_000,
    )
    payload, header_part, payload_part = decode_jwt(token)

    assert payload["sub"] == "identity-resolution"
    assert payload["tenant_id"] == "11111111-1111-4111-8111-111111111111"
    assert payload["iss"] == "customer-intelligence"
    assert payload["aud"] == "llm-gateway"
    assert payload["iat"] == 1_000
    assert payload["exp"] == 1_060

    expected_signature = hmac.new(
        SECRET.encode("utf-8"),
        f"{header_part}.{payload_part}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    encoded_signature = (
        base64.urlsafe_b64encode(expected_signature).rstrip(b"=").decode("ascii")
    )
    assert token.split(".")[2] == encoded_signature


def test_adjudicator_calls_gateway_with_auth_and_idempotency():
    captured: dict[str, Any] = {}
    request = make_request()

    def transport(
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes]:
        captured["url"] = url
        captured["body"] = json.loads(body.decode("utf-8"))
        captured["headers"] = headers
        captured["timeout"] = timeout
        return (
            200,
            response_body(
                json.dumps(
                    {
                        "decision": "select",
                        "selected_entity_id": "acct-1",
                        "confidence": 0.87,
                        "reason": "name and domain match",
                    }
                )
            ),
        )

    adjudicator = GatewayLLMAdjudicator(make_config(), transport=transport)
    result = adjudicator.adjudicate(request)

    assert result.decision == "select"
    assert result.selected_entity_id == "acct-1"
    assert result.confidence == 0.87
    assert result.model == "mock-model"

    assert captured["url"] == "https://gateway.test:4010/v1/llm/invoke"
    assert captured["timeout"] == 2.5
    headers = captured["headers"]
    assert headers["Idempotency-Key"] == request.request_key
    assert headers["Authorization"].startswith("Bearer ")
    body = captured["body"]
    assert body["model"] == "glm-flash"
    assert body["maxTokens"] == 300
    assert body["temperature"] == 0
    assert [message["role"] for message in body["messages"]] == [
        "system",
        "user",
    ]
    user_payload = json.loads(body["messages"][1]["content"])
    assert user_payload["evidence"]["entity_type"] == "account"
    assert [candidate["entity_id"] for candidate in user_payload["candidates"]] == [
        "acct-1",
        "acct-2",
    ]


def test_adjudicator_redacts_pii_but_keeps_identifiers_verbatim():
    request = AdjudicationRequest(
        tenant_id="11111111-1111-4111-8111-111111111111",
        evidence=AdjudicationEvidence(
            entity_type="person",
            evidence_id="ev-555-123-4567",
            crm_id="crm-555-123-4567",
            email="alice@acme.example",
            name="Alice Example",
        ),
        candidates=(
            AdjudicationCandidate(
                entity_type="person",
                entity_id="person-555-123-4567",
                confidence=0.9,
                signal="fuzzy",
                details={"name": "Alice Example", "email": "alice@acme.example"},
            ),
        ),
        request_key="redaction-test-key",
    )
    captured: dict[str, Any] = {}

    def transport(
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes]:
        del url, headers, timeout
        captured["body"] = json.loads(body.decode("utf-8"))
        return (
            200,
            response_body(
                json.dumps(
                    {
                        "decision": "abstain",
                        "selected_entity_id": None,
                        "confidence": 0.2,
                        "reason": "ambiguous",
                    }
                )
            ),
        )

    GatewayLLMAdjudicator(make_config(), transport=transport).adjudicate(request)
    payload = json.loads(captured["body"]["messages"][1]["content"])
    assert payload["evidence"]["evidence_id"] == "ev-555-123-4567"
    assert payload["evidence"]["crm_id"] == "crm-555-123-4567"
    assert payload["evidence"]["email"] == "[REDACTED_EMAIL]"
    assert payload["candidates"][0]["entity_id"] == "person-555-123-4567"
    assert payload["candidates"][0]["details"]["email"] == "[REDACTED_EMAIL]"


def test_adjudicator_supports_abstention():
    request = make_request()

    def transport(
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes]:
        del url, body, headers, timeout
        return (
            200,
            response_body(
                json.dumps(
                    {
                        "decision": "abstain",
                        "selected_entity_id": None,
                        "confidence": 0.2,
                        "reason": "ambiguous",
                    }
                )
            ),
        )

    result = GatewayLLMAdjudicator(
        make_config(),
        transport=transport,
    ).adjudicate(request)

    assert result.decision == "abstain"
    assert result.selected_entity_id is None


def test_adjudicator_rejects_invalid_responses():
    request = make_request()

    with pytest.raises(AdjudicationInvalidResponse):
        parse_adjudication_content("not-json", {"acct-1"})

    with pytest.raises(AdjudicationInvalidResponse):
        parse_adjudication_content(
            json.dumps(
                {
                    "decision": "select",
                    "selected_entity_id": None,
                    "confidence": 0.5,
                    "reason": "",
                }
            ),
            {"acct-1"},
        )

    with pytest.raises(AdjudicationInvalidSelection):
        parse_adjudication_content(
            json.dumps(
                {
                    "decision": "select",
                    "selected_entity_id": "invented-id",
                    "confidence": 0.9,
                    "reason": "guess",
                }
            ),
            {"acct-1"},
        )

    with pytest.raises(AdjudicationInvalidResponse):
        parse_adjudication_content(
            json.dumps(
                {
                    "decision": "abstain",
                    "selected_entity_id": "acct-1",
                    "confidence": 0.2,
                    "reason": "bad",
                }
            ),
            {"acct-1"},
        )

    def invalid_transport(
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes]:
        del url, body, headers, timeout
        return 200, b'{"content": "not-json"}'

    with pytest.raises(AdjudicationInvalidResponse):
        GatewayLLMAdjudicator(
            make_config(),
            transport=invalid_transport,
        ).adjudicate(request)


def test_adjudicator_raises_gateway_and_timeout_errors():
    request = make_request()

    def error_transport(
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes]:
        del url, body, headers, timeout
        return 503, b'{"error": "unavailable"}'

    with pytest.raises(AdjudicationGatewayError):
        GatewayLLMAdjudicator(
            make_config(),
            transport=error_transport,
        ).adjudicate(request)

    def timeout_transport(
        url: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, bytes]:
        del url, body, headers, timeout
        raise TimeoutError("timed out")

    with pytest.raises(AdjudicationTimeout):
        GatewayLLMAdjudicator(
            make_config(),
            transport=timeout_transport,
        ).adjudicate(request)


def test_gateway_config_reads_environment_without_embedded_secret():
    assert LLMGatewayConfig.from_env({}) is None

    config = LLMGatewayConfig.from_env(
        {
            "GATEWAY_JWT_SECRET": SECRET,
            "LLM_GATEWAY_URL": "http://127.0.0.1:4010/",
            "LLM_GATEWAY_MODEL": "glm-flash",
            "GATEWAY_JWT_ISSUER": "custom-issuer",
            "GATEWAY_JWT_AUDIENCE": "custom-audience",
        }
    )

    assert config is not None
    assert config.base_url == "http://127.0.0.1:4010"
    assert config.model == "glm-flash"
    assert config.issuer == "custom-issuer"
    assert config.audience == "custom-audience"
    assert SECRET not in repr(config)

    with pytest.raises(ValueError):
        LLMGatewayConfig.from_env({"GATEWAY_JWT_SECRET": "too-short"})

    with pytest.raises(ValueError):
        LLMGatewayConfig.from_env(
            {
                "GATEWAY_JWT_SECRET": SECRET,
                "LLM_GATEWAY_TIMEOUT_SECONDS": "not-a-number",
            }
        )

    with pytest.raises(ValueError):
        LLMGatewayConfig(
            jwt_secret=SECRET,
            base_url="http://gateway.test:4010",
        )

    for loopback_url in (
        "http://127.0.0.1:4010",
        "http://localhost:4010",
        "http://[::1]:4010",
    ):
        assert (
            LLMGatewayConfig(
                jwt_secret=SECRET,
                base_url=loopback_url,
            ).base_url
            == loopback_url
        )


def test_adjudication_request_key_is_stable_and_order_independent():
    first = build_adjudication_request_key(
        tenant_id="t",
        evidence_id="e",
        candidate_ids=["b", "a"],
        resolver_version="identity-v1",
    )
    second = build_adjudication_request_key(
        tenant_id="t",
        evidence_id="e",
        candidate_ids=["a", "b"],
        resolver_version="identity-v1",
    )
    other = build_adjudication_request_key(
        tenant_id="t",
        evidence_id="e",
        candidate_ids=["a", "c"],
        resolver_version="identity-v1",
    )

    assert first == second
    assert first != other
    assert first.startswith("identity-adjudication:")
    assert len(first) <= 255


def test_adjudication_request_key_covers_full_request_payload():
    base = dict(
        tenant_id="t",
        evidence_id="e",
        candidate_ids=["a"],
        resolver_version="identity-v1",
        evidence={"name": "Acme"},
        candidates=[{"entity_id": "a", "confidence": 0.9}],
        model="glm-flash",
        max_tokens=300,
    )
    original = build_adjudication_request_key(**base)

    assert original != build_adjudication_request_key(
        **{**base, "evidence": {"name": "Acme Ltd"}}
    )
    assert original != build_adjudication_request_key(
        **{
            **base,
            "candidates": [{"entity_id": "a", "confidence": 0.8}],
        }
    )
    assert original != build_adjudication_request_key(
        **{**base, "model": "other-model"}
    )
    assert original != build_adjudication_request_key(**{**base, "max_tokens": 200})
