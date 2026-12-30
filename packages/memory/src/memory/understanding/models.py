"""Shared models and constants for the Task 7 understanding pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

CleaningVersion = Literal["ticket-clean-v1"]

CLEANING_VERSION = "ticket-clean-v1"
EXTRACTION_VERSION = "understanding-v1"
EXTRACTION_PROMPT_VERSION = "extract-claim-v2-order-v1"
SUPPORT_PROMPT_VERSION = "support-check-v1"
RELEVANCE_PROMPT_VERSION = "relevance-filter-v1"
NORMALISATION_POLICY_VERSION = "nfkc_ws_punct_v1"

CLAIM_TYPES = (
    "goal",
    "pain",
    "workaround",
    "impact",
    "frequency",
    "requested_solution",
    "praise",
    "churn_intent",
    "competitor",
)
ASSERTED_BY = (
    "customer",
    "prospect",
    "our_staff_about_customer",
    "unknown",
)
POLARITIES = ("affirmed", "negated")
MODALITIES = (
    "happened",
    "happens_repeatedly",
    "hypothetical",
    "reported_second_hand",
)
SUPPORT_STATUSES = ("supported", "partial", "unsupported", "unchecked")

FAILURE_CODES: dict[str, str] = {
    "ERR-01": "fabricated quote",
    "ERR-02": "misgrounded",
    "ERR-03": "partial support",
    "ERR-04": "polarity flip",
    "ERR-05": "modality inflation",
    "ERR-06": "attribution swap",
    "ERR-07": "entity misattribution",
    "ERR-08": "numeric distortion",
    "ERR-09": "overgeneralisation",
    "ERR-10": "stale-as-current",
    "ERR-11": "post-rationalised citation",
    "ERR-12": "aggregation error",
    "ERR-13": "fabricated source",
    "ERR-14": "over-abstention",
}


@dataclass(frozen=True, slots=True)
class SourceMessage:
    """One raw message/turn before cleaning."""

    message_index: int
    body: str
    message_id: str | None = None
    author_type: str = "customer"
    author_name: str | None = None
    author_email: str | None = None
    created_at: datetime | None = None
    channel: str | None = None
    is_internal: bool = False
    thread_key: str | None = None


@dataclass(frozen=True, slots=True)
class OffsetChunk:
    """A contiguous range in the final text mapped to a raw message range."""

    start: int
    end: int
    raw_start: int
    raw_end: int
    kind: str = "kept"

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "raw_start": self.raw_start,
            "raw_end": self.raw_end,
            "kind": self.kind,
        }


@dataclass(frozen=True, slots=True)
class TicketSegment:
    """A versioned, PII-redacted message segment with offset map to raw."""

    segment_id: str
    message_index: int
    text_version: str
    cleaning_version: str
    redaction_policy_version: str
    channel: str | None
    author_role: str | None
    occurred_at: datetime | None
    raw_char_start: int
    raw_char_end: int
    cleaned_text: str
    redacted_text: str
    offset_map: tuple[OffsetChunk, ...] = field(default_factory=tuple)
    thread_key: str | None = None

    def map_to_raw(self, start: int, end: int) -> tuple[int, int]:
        """Map a redacted-text range back to the raw message range."""

        if start < 0 or end <= start or end > len(self.redacted_text):
            raise ValueError("Span range is outside the stored text version")
        mapped: list[tuple[int, int]] = []
        for chunk in self.offset_map:
            overlap_start = max(start, chunk.start)
            overlap_end = min(end, chunk.end)
            if overlap_start >= overlap_end:
                continue
            if chunk.kind == "redacted":
                mapped.append((chunk.raw_start, chunk.raw_end))
                continue
            raw_offset = chunk.raw_start - chunk.start
            mapped.append(
                (
                    overlap_start + raw_offset,
                    overlap_end + raw_offset,
                )
            )
        if not mapped:
            # Empty text/short segments fall back to the segment's raw range.
            return self.raw_char_start + start, self.raw_char_start + end
        return min(item[0] for item in mapped), max(item[1] for item in mapped)


@dataclass(frozen=True, slots=True)
class RelevanceResult:
    decision: Literal["feedback", "noise"]
    method: Literal["rule", "model", "fallback"]
    score: float
    reason: str
    model: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "method": self.method,
            "score": self.score,
            "reason": self.reason,
            "model": self.model,
        }


@dataclass(frozen=True, slots=True)
class VerifiedSpan:
    segment_id: str
    quote: str
    model_quote: str
    char_start: int
    char_end: int
    raw_char_start: int
    raw_char_end: int
    text_version: str
    normalisation_policy_version: str
    verified_exact: bool = True
    repaired: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "quote": self.quote,
            "model_quote": self.model_quote,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "raw_char_start": self.raw_char_start,
            "raw_char_end": self.raw_char_end,
            "text_version": self.text_version,
            "normalisation_policy_version": self.normalisation_policy_version,
            "verified_exact": self.verified_exact,
            "repaired": self.repaired,
        }


@dataclass(frozen=True, slots=True)
class ExtractedClaim:
    claim_type: str
    statement: str
    asserted_by: str
    polarity: str
    modality: str
    spans: tuple[dict[str, Any], ...]
    abstained: bool = False
    impact_value: float | None = None
    impact_unit: str | None = None
    need_ref: str | None = None
    raw_payload: dict[str, Any] = field(default_factory=dict)

    def to_contract_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "spans": [dict(span) for span in self.spans],
            "claim_type": self.claim_type,
            "statement": self.statement,
            "asserted_by": self.asserted_by,
            "polarity": self.polarity,
            "modality": self.modality,
            "abstained": self.abstained,
        }
        if self.impact_value is not None:
            payload["impact_value"] = self.impact_value
        if self.impact_unit is not None:
            payload["impact_unit"] = self.impact_unit
        if self.need_ref is not None:
            payload["need_ref"] = self.need_ref
        return payload


@dataclass(frozen=True, slots=True)
class SupportResult:
    status: Literal["supported", "partial", "unsupported"]
    score: float
    method: str
    reason: str = ""
    model: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    latency_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "score": self.score,
            "method": self.method,
            "reason": self.reason,
            "model": self.model,
            "usage": dict(self.usage),
            "latency_ms": self.latency_ms,
        }


@dataclass(frozen=True, slots=True)
class AccountingSettings:
    tenant_id: UUID
    redaction_enabled: bool = True
    redaction_categories: tuple[str, ...] = ("email", "phone", "ssn", "ipv4")
    partial_support_policy: Literal["review", "discard"] = "review"
    unsupported_policy: Literal["review", "discard"] = "discard"
    relevance_model: str = "claude-haiku-5.5"
    extraction_model: str = "claude-haiku-5.5"
    support_model: str = "claude-sonnet-5.6"
    max_prompt_tokens: int = 100000

    @property
    def redaction_policy_version(self) -> str:
        if not self.redaction_enabled:
            return "off"
        categories = ",".join(sorted(self.redaction_categories))
        return f"redaction-v1:{categories}"
