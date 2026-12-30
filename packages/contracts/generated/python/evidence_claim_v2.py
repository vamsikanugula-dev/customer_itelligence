"""AUTO-GENERATED from packages/contracts/schemas/evidence.claim.v2.json. Do not edit by hand."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import json

from jsonschema import Draft202012Validator

_SCHEMA: dict[str, Any] = json.loads(
    r'''{"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": "https://customer-intelligence.local/contracts/evidence.claim.v2.json", "title": "evidence.claim.v2", "type": "object", "additionalProperties": false, "required": ["claim_type", "statement", "asserted_by", "polarity", "modality", "spans", "abstained"], "properties": {"claim_type": {"type": "string", "enum": ["goal", "pain", "workaround", "impact", "frequency", "requested_solution", "praise", "churn_intent", "competitor"]}, "statement": {"type": "string", "minLength": 1, "description": "One plain sentence. Nothing the spans do not say."}, "asserted_by": {"type": "string", "enum": ["customer", "prospect", "our_staff_about_customer", "unknown"]}, "polarity": {"type": "string", "enum": ["affirmed", "negated"]}, "modality": {"type": "string", "enum": ["happened", "happens_repeatedly", "hypothetical", "reported_second_hand"]}, "spans": {"type": "array", "minItems": 1, "items": {"type": "object", "additionalProperties": true, "required": ["segment_id", "quote"], "properties": {"segment_id": {"type": "string", "minLength": 1}, "quote": {"type": "string"}}}}, "abstained": {"type": "boolean", "description": "True when the text holds no usable claim"}, "impact_value": {"type": ["number", "null"], "description": "Only if a number appears inside a span"}, "impact_unit": {"type": ["string", "null"]}, "need_ref": {"type": ["string", "null"], "description": "Links requested_solution to the pain it serves"}}}'''
)

@dataclass(frozen=True, slots=True)
class EvidenceClaimV2:
    claim_type: Any
    statement: Any
    asserted_by: Any
    polarity: Any
    modality: Any
    spans: Any
    abstained: Any
    impact_value: Any = field(default=None)
    impact_unit: Any = field(default=None)
    need_ref: Any = field(default=None)

    def as_dict(self) -> dict[str, Any]:
        data = {
            "claim_type": self.claim_type,
            "statement": self.statement,
            "asserted_by": self.asserted_by,
            "polarity": self.polarity,
            "modality": self.modality,
            "spans": self.spans,
            "abstained": self.abstained,
            "impact_value": self.impact_value,
            "impact_unit": self.impact_unit,
            "need_ref": self.need_ref,
        }
        return validate_contract({k: v for k, v in data.items() if v is not None})


def validate_contract(payload: dict[str, Any]) -> dict[str, Any]:
    Draft202012Validator(_SCHEMA).validate(payload)
    return dict(payload)
