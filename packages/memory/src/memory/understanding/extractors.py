"""Claim extraction adapters for the understanding pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from .gateway import GatewayClient, GatewayResponse
from .models import (
    AccountingSettings,
    ExtractedClaim,
)
from .prompts import (
    build_extraction_messages,
    build_repair_messages,
    enforce_prompt_budget,
    parse_extracted_claim,
)


@dataclass(frozen=True, slots=True)
class ExtractionOutcome:
    claim: ExtractedClaim
    model: str | None
    usage: dict[str, object] = field(default_factory=dict)
    latency_ms: float = 0.0
    response: GatewayResponse | None = None


class ExtractionParseError(ValueError):
    """Raised when model output cannot be parsed; keeps usage for metrics."""

    def __init__(
        self,
        message: str,
        *,
        model: str | None,
        usage: dict[str, object],
        latency_ms: float,
        response: GatewayResponse | None,
    ) -> None:
        super().__init__(message)
        self.model = model
        self.usage = usage
        self.latency_ms = latency_ms
        self.response = response


class ClaimExtractor(Protocol):
    def extract(
        self,
        *,
        tenant_id: str,
        segment_id: str,
        text: str,
        author_role: str | None,
        subject: str | None,
        ticket_context: dict[str, object] | None,
        settings: AccountingSettings,
        idempotency_key: str,
    ) -> ExtractionOutcome:
        """Extract at most one claim from one message segment."""

    def repair(
        self,
        *,
        tenant_id: str,
        segment_id: str,
        text: str,
        claim: ExtractedClaim,
        failed_quotes: list[str],
        settings: AccountingSettings,
        idempotency_key: str,
    ) -> ExtractionOutcome:
        """Return one repaired claim after Gate 1 failed."""


class LLMClaimExtractor:
    """Structured extraction through the LLM gateway using evidence.claim.v2."""

    def __init__(self, gateway: GatewayClient, max_tokens: int = 800) -> None:
        self.gateway = gateway
        self.max_tokens = max_tokens

    def extract(
        self,
        *,
        tenant_id: str,
        segment_id: str,
        text: str,
        author_role: str | None,
        subject: str | None,
        ticket_context: dict[str, object] | None,
        settings: AccountingSettings,
        idempotency_key: str,
    ) -> ExtractionOutcome:
        messages = build_extraction_messages(
            segment_id=segment_id,
            text=text,
            author_role=author_role,
            subject=subject,
            ticket_context=ticket_context,
        )
        enforce_prompt_budget(messages, settings.max_prompt_tokens)
        response = self.gateway.invoke(
            tenant_id=tenant_id,
            model=settings.extraction_model,
            messages=messages,
            max_tokens=self.max_tokens,
            idempotency_key=idempotency_key,
        )
        try:
            claim = parse_extracted_claim(response.content)
        except ValueError as exc:
            raise ExtractionParseError(
                str(exc),
                model=response.model or settings.extraction_model,
                usage=dict(response.usage),
                latency_ms=response.latency_ms,
                response=response,
            ) from exc
        return ExtractionOutcome(
            claim=claim,
            model=response.model or settings.extraction_model,
            usage=dict(response.usage),
            latency_ms=response.latency_ms,
            response=response,
        )

    def repair(
        self,
        *,
        tenant_id: str,
        segment_id: str,
        text: str,
        claim: ExtractedClaim,
        failed_quotes: list[str],
        settings: AccountingSettings,
        idempotency_key: str,
    ) -> ExtractionOutcome:
        messages = build_repair_messages(
            segment_id=segment_id,
            text=text,
            claim=claim,
            failed_quotes=failed_quotes,
        )
        enforce_prompt_budget(messages, settings.max_prompt_tokens)
        response = self.gateway.invoke(
            tenant_id=tenant_id,
            model=settings.extraction_model,
            messages=messages,
            max_tokens=self.max_tokens,
            idempotency_key=idempotency_key,
        )
        try:
            repaired = parse_extracted_claim(response.content)
        except ValueError as exc:
            raise ExtractionParseError(
                str(exc),
                model=response.model or settings.extraction_model,
                usage=dict(response.usage),
                latency_ms=response.latency_ms,
                response=response,
            ) from exc
        return ExtractionOutcome(
            claim=repaired,
            model=response.model or settings.extraction_model,
            usage=dict(response.usage),
            latency_ms=response.latency_ms,
            response=response,
        )


class OfflineRuleExtractor:
    """Deterministic offline extractor for harness tests and fixture baselines.

    This is not a production model. It reads only the supplied redacted text.
    """

    model = "offline-rules-v1"

    def extract(
        self,
        *,
        tenant_id: str,
        segment_id: str,
        text: str,
        author_role: str | None,
        subject: str | None,
        ticket_context: dict[str, object] | None,
        settings: AccountingSettings,
        idempotency_key: str,
    ) -> ExtractionOutcome:
        from .relevance import rule_relevance

        del tenant_id, ticket_context, settings, idempotency_key
        relevance = rule_relevance(subject, text)
        if relevance is None or relevance.decision == "noise" or not text.strip():
            return ExtractionOutcome(
                claim=ExtractedClaim(
                    claim_type="pain",
                    statement="No claim",
                    asserted_by="unknown",
                    polarity="affirmed",
                    modality="happened",
                    spans=(),
                    abstained=True,
                ),
                model=self.model,
            )
        full = text.strip()
        statement = full
        quote = full
        if ";" in full:
            first_clause, rest = full.split(";", 1)
            if first_clause.strip() and rest.strip():
                quote = first_clause.strip()
        lowered = full.casefold()
        if "competitor" in lowered or "switching to" in lowered:
            claim_type = "competitor"
        elif "cancel" in lowered or "churn" in lowered or "refund" in lowered:
            claim_type = "churn_intent"
        elif "love" in lowered or "great" in lowered or "praise" in lowered:
            claim_type = "praise"
        elif "workaround" in lowered or "manually" in lowered:
            claim_type = "workaround"
        elif any(
            cue in lowered
            for cue in ("please add", "would like", "feature request", "wish")
        ):
            claim_type = "requested_solution"
        elif "we want" in lowered or "goal" in lowered or "plan to" in lowered:
            claim_type = "goal"
        elif any(
            cue in lowered
            for cue in ("every day", "always", "daily", "weekly", "repeatedly")
        ):
            claim_type = "frequency"
        elif ("takes" in lowered and "seconds" in lowered) or "slow" in lowered:
            claim_type = "impact"
        elif any(
            cue in lowered
            for cue in (
                "cannot",
                "can't",
                "fail",
                "error",
                "bug",
                "broken",
                "hate",
                "frustrat",
                "issue",
                "problem",
            )
        ):
            claim_type = "pain"
        else:
            claim_type = "pain"
        if any(
            cue in lowered
            for cue in ("every day", "always", "daily", "weekly", "repeatedly")
        ):
            modality = "happens_repeatedly"
        elif any(cue in lowered for cue in ("wish", "hope", "if we", "hypothetical")):
            modality = "hypothetical"
        elif any(cue in lowered for cue in ("told me", "reported that", "second-hand")):
            modality = "reported_second_hand"
        else:
            modality = "happened"
        role = (author_role or "customer").casefold()
        if role in ("our_staff_about_customer", "agent", "staff", "admin"):
            asserted_by = "our_staff_about_customer"
        elif role == "prospect":
            asserted_by = "prospect"
        elif role == "customer":
            asserted_by = "customer"
        else:
            asserted_by = "unknown"
        return ExtractionOutcome(
            claim=ExtractedClaim(
                claim_type=claim_type,
                statement=statement,
                asserted_by=asserted_by,
                polarity="affirmed",
                modality=modality,
                spans=({"segment_id": segment_id, "quote": quote},),
                abstained=False,
                raw_payload={
                    "spans": [{"segment_id": segment_id, "quote": quote}],
                    "claim_type": claim_type,
                    "statement": statement,
                    "asserted_by": asserted_by,
                    "polarity": "affirmed",
                    "modality": modality,
                    "abstained": False,
                },
            ),
            model=self.model,
            usage={"inputTokens": 0, "outputTokens": 0},
            latency_ms=0.0,
        )

    def repair(
        self,
        *,
        tenant_id: str,
        segment_id: str,
        text: str,
        claim: ExtractedClaim,
        failed_quotes: list[str],
        settings: AccountingSettings,
        idempotency_key: str,
    ) -> ExtractionOutcome:
        del tenant_id, segment_id, text, failed_quotes, settings, idempotency_key
        return ExtractionOutcome(claim=claim, model=self.model)
