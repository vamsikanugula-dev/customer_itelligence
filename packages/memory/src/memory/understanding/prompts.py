"""Prompt builders and server-side validation for Task 7 stages."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from jsonschema import (  # type: ignore[import-untyped]
    Draft202012Validator,
    ValidationError,
)

from .models import (
    ASSERTED_BY,
    CLAIM_TYPES,
    MODALITIES,
    POLARITIES,
    SUPPORT_STATUSES,
    ExtractedClaim,
)
from .normalisation import NORMALISATION_POLICY_VERSION

# Literal prompt text is pinned by version constants in models.py.
EXTRACTION_SYSTEM_PROMPT = (
    "You extract customer evidence claims from one support ticket turn.\n"
    "Return only a JSON object matching evidence.claim.v2:\n"
    '- Put "spans" first: an array of {"segment_id","quote"}. The quote '
    "must be copied verbatim from the supplied text.\n"
    "- Then return claim_type, statement, asserted_by, polarity, modality, "
    "abstained, and optional impact fields.\n"
    "- Do not invent facts, entities, numbers, or quotes.\n"
    '- If this turn has no customer feedback claim, return {"spans": [], '
    '"claim_type": "pain", "statement": "No claim", '
    '"asserted_by": "unknown", "polarity": "affirmed", '
    '"modality": "happened", "abstained": true}.\n'
    "- Never include PII in the statement. Use placeholders already present "
    "in the text.\n"
)

SUPPORT_SYSTEM_PROMPT = """You are a strict evidence support judge.
Given one quote and one extracted claim, decide whether the quote entails the claim.
Return only JSON with keys support_status ("supported","partial","unsupported"),
support_score (0 to 1), and reason. "supported" requires every material part of
the statement, polarity, modality, attribution, and numbers to follow from the
quote. Use "partial" when only part is supported. Use "unsupported" when the
quote contradicts or does not support the statement.
"""

RELEVANCE_SYSTEM_PROMPT = """Classify this support ticket as "feedback" (customer pain,
request, praise, goal, churn intent, competitor mention, or product feedback)
or "noise" (spam, out-of-office, automated notification, newsletter, or
unrelated message). Return only JSON with keys decision, confidence (0 to 1),
and reason. Use placeholders already present in the text and never repeat PII.
"""


def estimate_tokens(messages: list[dict[str, str]]) -> int:
    """Conservative budget estimate (~4 characters per token)."""
    chars = sum(len(item.get("content", "")) for item in messages)
    return max(1, (chars + 3) // 4)


def enforce_prompt_budget(
    messages: list[dict[str, str]],
    max_prompt_tokens: int = 100000,
) -> None:
    if max_prompt_tokens < 1 or max_prompt_tokens > 100000:
        raise ValueError("max_prompt_tokens must be between 1 and 100000")
    if estimate_tokens(messages) > max_prompt_tokens:
        raise ValueError(
            f"Prompt exceeds max_prompt_tokens ({max_prompt_tokens}); "
            "split the message before extraction"
        )


def _load_claim_schema() -> dict[str, Any]:
    for parent in Path(__file__).resolve().parents:
        candidate = (
            parent / "packages" / "contracts" / "schemas" / "evidence.claim.v2.json"
        )
        if candidate.is_file():
            return cast(
                dict[str, Any], json.loads(candidate.read_text(encoding="utf-8"))
            )
    raise FileNotFoundError("evidence.claim.v2.json contract schema was not found")


_CLAIM_SCHEMA = _load_claim_schema()
_CLAIM_VALIDATOR = Draft202012Validator(_CLAIM_SCHEMA)


def validate_claim_contract(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate model output server-side against evidence.claim.v2."""
    if not isinstance(payload, dict):
        raise ValueError("Claim output must be a JSON object")
    # Preserve quote-first order when present, and reject schema errors.
    ordered = dict(payload)
    try:
        _CLAIM_VALIDATOR.validate(ordered)
    except ValidationError as exc:
        raise ValueError(
            f"Claim output failed schema validation: {exc.message}"
        ) from exc
    if ordered.get("claim_type") not in CLAIM_TYPES:
        raise ValueError("Invalid claim_type")
    if ordered.get("asserted_by") not in ASSERTED_BY:
        raise ValueError("Invalid asserted_by")
    if ordered.get("polarity") not in POLARITIES:
        raise ValueError("Invalid polarity")
    if ordered.get("modality") not in MODALITIES:
        raise ValueError("Invalid modality")
    return ordered


def build_extraction_messages(
    *,
    segment_id: str,
    text: str,
    author_role: str | None,
    subject: str | None,
    ticket_context: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    user_payload: dict[str, Any] = {
        "segment_id": segment_id,
        "text": text,
        "author_role": author_role or "unknown",
        "subject": subject,
        "normalisation_policy_version": NORMALISATION_POLICY_VERSION,
    }
    if ticket_context:
        user_payload["ticket_context"] = ticket_context
    return [
        {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(
                user_payload, ensure_ascii=False, separators=(",", ":")
            ),
        },
    ]


def build_repair_messages(
    *,
    segment_id: str,
    text: str,
    claim: ExtractedClaim,
    failed_quotes: list[str],
) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "task": "repair_quote_once",
                    "segment_id": segment_id,
                    "text": text,
                    "failed_quotes": failed_quotes,
                    "claim": claim.to_contract_dict(),
                    "instruction": (
                        "Return the same claim with each quote replaced by an exact "
                        "verbatim substring of text. Do not paraphrase."
                    ),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        },
    ]


def parse_extracted_claim(content: str) -> ExtractedClaim:
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Model extraction content is empty")
    try:
        raw = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Extraction output is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("Extraction output must be one JSON object")
    if raw.get("abstained") is True:
        spans = raw.get("spans")
        if spans is None:
            spans = []
        if not isinstance(spans, list):
            raise ValueError("Abstained spans must be a list")
        return ExtractedClaim(
            claim_type=str(raw.get("claim_type") or "pain"),
            statement=str(raw.get("statement") or "No claim"),
            asserted_by=str(raw.get("asserted_by") or "unknown"),
            polarity=str(raw.get("polarity") or "affirmed"),
            modality=str(raw.get("modality") or "happened"),
            spans=tuple(dict(item) for item in spans if isinstance(item, dict)),
            abstained=True,
            impact_value=raw.get("impact_value"),
            impact_unit=raw.get("impact_unit"),
            need_ref=raw.get("need_ref"),
            raw_payload=raw,
        )
    # Model may include null optional fields; schema allows them.
    normalized = dict(raw)
    for key in ("impact_value", "impact_unit", "need_ref"):
        if normalized.get(key) is None:
            normalized.pop(key, None)
    validated = validate_claim_contract(normalized)
    return ExtractedClaim(
        claim_type=validated["claim_type"],
        statement=validated["statement"].strip(),
        asserted_by=validated["asserted_by"],
        polarity=validated["polarity"],
        modality=validated["modality"],
        spans=tuple(dict(item) for item in validated["spans"]),
        abstained=bool(validated.get("abstained", False)),
        impact_value=validated.get("impact_value"),
        impact_unit=validated.get("impact_unit"),
        need_ref=validated.get("need_ref"),
        raw_payload=validated,
    )


def build_support_messages(
    *,
    statement: str,
    claim_type: str,
    polarity: str,
    modality: str,
    asserted_by: str,
    quote: str,
    impact_value: float | None = None,
    impact_unit: str | None = None,
) -> list[dict[str, str]]:
    payload: dict[str, Any] = {
        "claim_type": claim_type,
        "statement": statement,
        "polarity": polarity,
        "modality": modality,
        "asserted_by": asserted_by,
        "quote": quote,
    }
    if impact_value is not None:
        payload["impact_value"] = impact_value
    if impact_unit is not None:
        payload["impact_unit"] = impact_unit
    return [
        {"role": "system", "content": SUPPORT_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        },
    ]


def parse_support_result(content: str) -> tuple[str, float, str]:
    try:
        raw = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError("Support judge output is not JSON") from exc
    if not isinstance(raw, dict):
        raise ValueError("Support judge output must be an object")
    status = raw.get("support_status", raw.get("status"))
    score = raw.get("support_score", raw.get("score"))
    reason = raw.get("reason", "")
    if status not in SUPPORT_STATUSES or status == "unchecked":
        raise ValueError("Support judge returned an invalid support_status")
    if (
        isinstance(score, bool)
        or not isinstance(score, (int, float))
        or not 0.0 <= float(score) <= 1.0
    ):
        raise ValueError("Support judge returned an invalid support_score")
    if not isinstance(reason, str):
        raise ValueError("Support judge reason must be a string")
    return status, float(score), reason.strip()


def build_relevance_messages(
    *,
    subject: str | None,
    text: str,
    source: str | None,
) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": RELEVANCE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(
                {"subject": subject, "text": text, "source": source},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        },
    ]


def parse_relevance_result(content: str) -> tuple[str, float, str]:
    try:
        raw = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError("Relevance output is not JSON") from exc
    if not isinstance(raw, dict):
        raise ValueError("Relevance output must be an object")
    decision = raw.get("decision")
    confidence = raw.get("confidence")
    reason = raw.get("reason", "")
    if decision not in ("feedback", "noise"):
        raise ValueError("Relevance decision must be feedback or noise")
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.0 <= float(confidence) <= 1.0
    ):
        raise ValueError("Relevance confidence is out of range")
    if not isinstance(reason, str):
        raise ValueError("Relevance reason must be a string")
    return str(decision), float(confidence), reason.strip()
