"""End-to-end Task 7 support ticket understanding pipeline."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from memory.claims import ClaimsRepo
from memory.db import Database, tenant_tx
from memory.keys import LocalKeyService
from memory.redaction import RedactionPolicy, redact_structured, redact_text_with_map
from memory.repos import (
    AccountRepo,
    PersonRepo,
    RawItemRepo,
    ReviewTaskRepo,
    Row,
    TicketRelevanceRepo,
    TicketSegmentRepo,
    UnderstandingFailureRepo,
    UnderstandingMetricsRepo,
    UnderstandingSettingsRepo,
)

from .cleaning import build_ticket_segments, segment_content_hash
from .extractors import (
    ClaimExtractor,
    ExtractionOutcome,
    ExtractionParseError,
    LLMClaimExtractor,
)
from .failures import FailureFinding, detect_claim_failures
from .gateway import GatewayClient, GatewayError, GatewayResponse, HTTPGatewayClient
from .models import (
    EXTRACTION_PROMPT_VERSION,
    EXTRACTION_VERSION,
    RELEVANCE_PROMPT_VERSION,
    SUPPORT_PROMPT_VERSION,
    AccountingSettings,
    ExtractedClaim,
    OffsetChunk,
    RelevanceResult,
    SupportResult,
    TicketSegment,
    VerifiedSpan,
)
from .normalisation import (
    NORMALISATION_POLICY_VERSION,
    ExactMatch,
    find_exact_normalised,
)
from .pricing import estimate_cost_usd
from .relevance import RelevanceFilter
from .support import SupportChecker


@dataclass(frozen=True, slots=True)
class Gate1Outcome:
    verified_spans: list[dict[str, Any]]
    failure_codes: list[str]
    failed_quotes: list[str]
    repaired: bool = False
    repair_outcome: ExtractionOutcome | None = None
    repaired_claim: ExtractedClaim | None = None


@dataclass(slots=True)
class PipelineResult:
    raw_item_id: str
    relevance: RelevanceResult
    segment_count: int
    persisted_claim_ids: list[str] = field(default_factory=list)
    duplicate_claims: int = 0
    abstained: int = 0
    discarded: int = 0
    failure_codes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_item_id": self.raw_item_id,
            "relevance": self.relevance.to_dict(),
            "segment_count": self.segment_count,
            "persisted_claim_ids": list(self.persisted_claim_ids),
            "duplicate_claims": self.duplicate_claims,
            "abstained": self.abstained,
            "discarded": self.discarded,
            "failure_codes": sorted(set(self.failure_codes)),
        }


def _parse_uuid_or_none(value: Any) -> UUID | None:
    if not value:
        return None
    try:
        return UUID(str(value))
    except (ValueError, TypeError):
        return None


def _stable_key(prefix: str, *parts: object) -> str:
    digest = hashlib.sha256(
        "|".join(str(part) for part in parts).encode("utf-8")
    ).hexdigest()
    return f"{prefix}:{digest}"


def _settings_from_row(tenant_id: UUID, row: Row) -> AccountingSettings:
    raw_categories = row.get("redaction_categories")
    categories = (
        ["email", "phone", "ssn", "ipv4"] if raw_categories is None else raw_categories
    )
    return AccountingSettings(
        tenant_id=tenant_id,
        redaction_enabled=bool(row.get("redaction_enabled", True)),
        redaction_categories=tuple(str(item) for item in categories),
        partial_support_policy=row.get("partial_support_policy", "review"),
        unsupported_policy=row.get("unsupported_policy", "discard"),
        relevance_model=row.get("relevance_model", "claude-haiku-5.5"),
        extraction_model=row.get("extraction_model", "claude-haiku-5.5"),
        support_model=row.get("support_model", "claude-sonnet-5.6"),
        max_prompt_tokens=int(row.get("max_prompt_tokens", 100000)),
    )


def _row_to_segment(row: Row) -> TicketSegment:
    offset_map = tuple(
        OffsetChunk(
            start=int(item["start"]),
            end=int(item["end"]),
            raw_start=int(item["raw_start"]),
            raw_end=int(item["raw_end"]),
            kind=str(item.get("kind", "kept")),
        )
        for item in (row.get("offset_map") or [])
        if isinstance(item, dict)
    )
    return TicketSegment(
        segment_id=row["segment_id"],
        message_index=int(row["message_index"]),
        text_version=row["text_version"],
        cleaning_version=row["cleaning_version"],
        redaction_policy_version=row["redaction_policy_version"],
        channel=row.get("channel"),
        author_role=row.get("author_role"),
        occurred_at=row.get("occurred_at"),
        raw_char_start=int(row["raw_char_start"]),
        raw_char_end=int(row["raw_char_end"]),
        cleaned_text=row["cleaned_text"],
        redacted_text=row["redacted_text"],
        offset_map=offset_map,
        thread_key=row.get("thread_key"),
    )


def _map_gateway_quote_to_stored(
    gateway_start: int,
    gateway_end: int,
    offset_map: Any,
    stored_text: str,
) -> tuple[ExactMatch, str] | None:
    """Map a quote matched in gateway-redacted text back into stored text."""

    mapped: list[tuple[int, int]] = []
    for chunk in offset_map:
        overlap_start = max(gateway_start, chunk.start)
        overlap_end = min(gateway_end, chunk.end)
        if overlap_start >= overlap_end:
            continue
        if chunk.kind == "redacted":
            mapped.append((chunk.raw_start, chunk.raw_end))
            continue
        delta = chunk.raw_start - chunk.start
        mapped.append((overlap_start + delta, overlap_end + delta))
    if not mapped:
        return None
    stored_start = min(item[0] for item in mapped)
    stored_end = max(item[1] for item in mapped)
    if stored_start < 0 or stored_end <= stored_start or stored_end > len(stored_text):
        return None
    stored_quote = stored_text[stored_start:stored_end]
    match = find_exact_normalised(
        stored_quote,
        stored_text,
        NORMALISATION_POLICY_VERSION,
    )
    if match is None:
        return None
    exact_quote = stored_text[match.char_start : match.char_end]
    if not exact_quote:
        return None
    return match, exact_quote


def _find_stored_quote(
    quote: str,
    stored: TicketSegment,
    gateway_views: dict[str, tuple[str, Any]],
) -> tuple[ExactMatch, str] | None:
    """Find a model quote in stored text, mapping gateway placeholders first."""

    cached = gateway_views.get(stored.segment_id)
    if cached is None:
        gateway_redaction = redact_text_with_map(
            stored.redacted_text,
            RedactionPolicy(),
        )
        cached = (gateway_redaction.text, gateway_redaction.offset_map)
        gateway_views[stored.segment_id] = cached
    gateway_text, offset_map = cached
    gateway_match = find_exact_normalised(
        quote,
        gateway_text,
        NORMALISATION_POLICY_VERSION,
    )
    if gateway_match is not None:
        mapped = _map_gateway_quote_to_stored(
            gateway_match.char_start,
            gateway_match.char_end,
            offset_map,
            stored.redacted_text,
        )
        if mapped is not None:
            return mapped
    direct_match = find_exact_normalised(
        quote,
        stored.redacted_text,
        NORMALISATION_POLICY_VERSION,
    )
    if direct_match is None:
        return None
    exact_quote = stored.redacted_text[direct_match.char_start : direct_match.char_end]
    if not exact_quote:
        return None
    return direct_match, exact_quote


class UnderstandingPipeline:
    """Clean, redact, filter, extract, verify, support-check, and persist."""

    def __init__(
        self,
        db: Database,
        store: Any,
        *,
        gateway: GatewayClient | None = None,
        extractor: ClaimExtractor | None = None,
        relevance_filter: RelevanceFilter | None = None,
        support_checker: Any | None = None,
        key_service_factory: Any | None = None,
    ) -> None:
        self.db = db
        self.store = store
        self.gateway = gateway
        self.extractor = extractor
        self.relevance_filter = relevance_filter
        self.support_checker = support_checker
        self.key_service_factory = key_service_factory

    def process_raw_item(
        self,
        tenant_id: UUID,
        raw_item_id: UUID,
        *,
        settings_override: AccountingSettings | None = None,
    ) -> PipelineResult:
        tenant_str = str(tenant_id)
        with tenant_tx(self.db, tenant_id) as conn:
            raw = RawItemRepo(conn, tenant_id).get_by_id(raw_item_id)
            if raw is None:
                raise ValueError(f"Raw item {raw_item_id} does not exist")
            settings_row = UnderstandingSettingsRepo(conn, tenant_id).get_or_create()
            settings = settings_override or _settings_from_row(tenant_id, settings_row)

        self._ensure_components(settings)
        assert self.extractor is not None
        assert self.relevance_filter is not None
        assert self.support_checker is not None
        payload = self._load_ticket_payload(tenant_id, raw)

        metadata, computed_segments = build_ticket_segments(
            raw_item_id=str(raw_item_id),
            payload=payload,
            settings=settings,
            raw_item_occurred_at=raw.get("occurred_at"),
            source_id=raw.get("source_id"),
        )
        stored_segments = self._store_segments(
            tenant_id, raw_item_id, computed_segments
        )
        policy = RedactionPolicy(
            enabled=settings.redaction_enabled,
            categories=settings.redaction_categories,
        )
        subject = str(metadata.get("subject") or "")
        redacted_subject = redact_text_with_map(subject, policy).text
        ticket_context = redact_structured(
            {
                "source": metadata.get("source") or raw.get("source_type"),
                "channel": metadata.get("channel"),
                "account_name": metadata.get("account_name"),
                "account_external_id": metadata.get("account_external_id"),
                "subject": redacted_subject,
            },
            policy,
        )
        combined_text = "\n".join(seg.redacted_text for seg in stored_segments)
        relevance, relevance_response = self.relevance_filter.classify(
            tenant_id=tenant_str,
            subject=redacted_subject,
            text=combined_text,
            source=metadata.get("source") or raw.get("source_type"),
            settings=settings,
            idempotency_key=_stable_key(
                "relevance",
                tenant_str,
                raw_item_id,
                RELEVANCE_PROMPT_VERSION,
            ),
        )
        self._record_relevance(
            tenant_id=tenant_id,
            raw_item_id=raw_item_id,
            relevance=relevance,
            source_type=metadata.get("source") or raw.get("source_type"),
            response=relevance_response,
            settings=settings,
        )
        result = PipelineResult(
            raw_item_id=str(raw_item_id),
            relevance=relevance,
            segment_count=len(stored_segments),
        )
        if relevance.decision == "noise":
            return result

        account_id, person_id, identity_ambiguous = self._resolve_directory_ids(
            tenant_id, metadata
        )
        segments_by_id = {segment.segment_id: segment for segment in stored_segments}
        known_segment_ids = set(segments_by_id)

        for segment in stored_segments:
            occurred_at = (
                segment.occurred_at or raw.get("occurred_at") or raw.get("ingested_at")
            )
            extraction_key = _stable_key(
                "extract",
                tenant_str,
                raw_item_id,
                segment.segment_id,
                EXTRACTION_PROMPT_VERSION,
            )
            try:
                outcome = self.extractor.extract(
                    tenant_id=tenant_str,
                    segment_id=segment.segment_id,
                    text=segment.redacted_text,
                    author_role=segment.author_role,
                    subject=redacted_subject,
                    ticket_context=ticket_context,
                    settings=settings,
                    idempotency_key=extraction_key,
                )
            except ExtractionParseError as exc:
                result.discarded += 1
                result.failure_codes.append("ERR-01")
                self._record_extraction_parse_error_metric(
                    tenant_id=tenant_id,
                    error=exc,
                    task="extraction",
                    metadata={"segment_id": segment.segment_id, "stage": "extract"},
                    settings=settings,
                )
                self._log_failures(
                    tenant_id,
                    raw_item_id,
                    None,
                    segment.segment_id,
                    [
                        FailureFinding(
                            code="ERR-01",
                            detector="extraction_error",
                            detail={"error": str(exc)[:500]},
                        )
                    ],
                )
                continue
            except ValueError as exc:
                result.discarded += 1
                result.failure_codes.append("ERR-01")
                self._log_failures(
                    tenant_id,
                    raw_item_id,
                    None,
                    segment.segment_id,
                    [
                        FailureFinding(
                            code="ERR-01",
                            detector="extraction_error",
                            detail={"error": str(exc)[:500]},
                        )
                    ],
                )
                continue
            self._record_extraction_metric(
                tenant_id=tenant_id,
                outcome=outcome,
                task="extraction",
                metadata={"segment_id": segment.segment_id, "stage": "extract"},
                settings=settings,
            )
            claim = outcome.claim
            if claim.abstained:
                result.abstained += 1
                continue

            gate1 = self._gate1(
                tenant_id=tenant_id,
                raw_item_id=raw_item_id,
                segment=segment,
                claim=claim,
                segments_by_id=segments_by_id,
                settings=settings,
            )
            if gate1.repair_outcome is not None:
                self._record_extraction_metric(
                    tenant_id=tenant_id,
                    outcome=gate1.repair_outcome,
                    task="extraction",
                    metadata={"segment_id": segment.segment_id, "stage": "repair"},
                    settings=settings,
                )
            if not gate1.verified_spans:
                result.discarded += 1
                result.failure_codes.extend(gate1.failure_codes)
                self._log_failures(
                    tenant_id,
                    raw_item_id,
                    None,
                    segment.segment_id,
                    [
                        FailureFinding(
                            code=code,
                            detector="gate1_exact_quote",
                            detail={
                                "failed_quotes": gate1.failed_quotes[:5],
                                "repaired": gate1.repaired,
                            },
                        )
                        for code in gate1.failure_codes
                    ],
                )
                continue
            if gate1.repaired_claim is not None:
                claim = gate1.repaired_claim

            quote_for_support = "\n".join(
                dict.fromkeys(str(span["quote"]) for span in gate1.verified_spans)
            )
            support_key = _stable_key(
                "support",
                tenant_str,
                raw_item_id,
                segment.segment_id,
                SUPPORT_PROMPT_VERSION,
                claim.claim_type,
                claim.statement,
                claim.asserted_by,
                claim.polarity,
                claim.modality,
                segment.author_role,
                quote_for_support,
                settings.support_model,
            )
            try:
                support, support_response = self.support_checker.check(
                    tenant_id=tenant_str,
                    claim=claim,
                    quote=quote_for_support,
                    support_model=settings.support_model,
                    idempotency_key=support_key,
                    author_role=segment.author_role,
                )
            except GatewayError:
                raise
            except Exception as exc:
                support = SupportResult(
                    status="unsupported",
                    score=0.0,
                    method="judge_error",
                    reason=str(exc)[:500],
                )
                support_response = None
            self._record_support_metric(
                tenant_id=tenant_id,
                segment_id=segment.segment_id,
                support=support,
                response=support_response,
                settings=settings,
            )

            findings = detect_claim_failures(
                claim=claim,
                quote=quote_for_support,
                author_role=segment.author_role,
                known_segment_ids=known_segment_ids,
                gate1_failed_codes=gate1.failure_codes,
                occurred_at=occurred_at,
                identity_ambiguous=identity_ambiguous,
            )
            result.failure_codes.extend(finding.code for finding in findings)
            if support.status == "partial" and all(
                finding.code != "ERR-03" for finding in findings
            ):
                findings.append(
                    FailureFinding(
                        code="ERR-03",
                        detector="support_check",
                        detail={"support": support.to_dict()},
                    )
                )
                result.failure_codes.append("ERR-03")
            if support.status == "unsupported" and all(
                finding.code != "ERR-02" for finding in findings
            ):
                findings.append(
                    FailureFinding(
                        code="ERR-02",
                        detector="support_check",
                        detail={"support": support.to_dict()},
                    )
                )
                result.failure_codes.append("ERR-02")

            if support.status == "unsupported":
                result.discarded += 1
                self._log_failures(
                    tenant_id,
                    raw_item_id,
                    None,
                    segment.segment_id,
                    findings,
                )
                if settings.unsupported_policy == "review":
                    # One review target per candidate, so later candidates
                    # from the same ticket do not overwrite earlier ones.
                    review_target_id = uuid5(
                        NAMESPACE_URL,
                        _stable_key(
                            "unsupported-review",
                            tenant_str,
                            raw_item_id,
                            segment.segment_id,
                            claim.claim_type,
                            claim.statement,
                            claim.asserted_by,
                            claim.polarity,
                            claim.modality,
                            quote_for_support,
                        ),
                    )
                    with tenant_tx(self.db, tenant_id) as conn:
                        ReviewTaskRepo(conn, tenant_id).create_once(
                            kind="support_check",
                            target_type="ticket",
                            target_id=review_target_id,
                            payload={
                                "raw_item_id": str(raw_item_id),
                                "segment_id": segment.segment_id,
                                "claim": claim.to_contract_dict(),
                                "spans": gate1.verified_spans,
                                "support": support.to_dict(),
                                "reason": "unsupported claim routed to review",
                            },
                        )
                continue

            if (
                support.status == "partial"
                and settings.partial_support_policy == "discard"
            ):
                result.discarded += 1
                self._log_failures(
                    tenant_id,
                    raw_item_id,
                    None,
                    segment.segment_id,
                    findings,
                )
                continue

            persisted_id, is_new = self._persist_claim(
                tenant_id=tenant_id,
                raw=raw,
                segment=segment,
                claim=claim,
                verified_spans=gate1.verified_spans,
                support=support,
                settings=settings,
                account_id=account_id,
                person_id=person_id,
                extraction_outcome=outcome,
                repair_outcome=gate1.repair_outcome,
                repaired=gate1.repaired,
                findings=findings,
                occurred_at=occurred_at,
                identity_ambiguous=identity_ambiguous,
            )
            if persisted_id is not None:
                result.persisted_claim_ids.append(str(persisted_id))
                if not is_new:
                    result.duplicate_claims += 1
        self._flag_item_cardinality(tenant_id, raw_item_id)
        return result

    def _ensure_components(self, settings: AccountingSettings) -> None:
        del settings
        if self.extractor is None:
            if self.gateway is None:
                self.gateway = HTTPGatewayClient.from_env()
            self.extractor = LLMClaimExtractor(self.gateway)
        if self.relevance_filter is None:
            self.relevance_filter = RelevanceFilter(gateway=self.gateway)
        if self.support_checker is None:
            self.support_checker = SupportChecker(gateway=self.gateway)

    def _load_ticket_payload(self, tenant_id: UUID, raw: Row) -> dict[str, Any]:
        decrypt_key: bytes | None = None
        subject_key_id = raw.get("subject_key_id")
        if subject_key_id:
            with tenant_tx(self.db, tenant_id) as conn:
                factory = self.key_service_factory or (
                    lambda c, tid: LocalKeyService(c, tenant_id=tid)
                )
                decrypt_key = factory(conn, tenant_id).unwrap(
                    tenant_id, UUID(str(subject_key_id))
                )
        get_kwargs: dict[str, Any] = {"expected_hash": raw["content_hash"]}
        if decrypt_key is not None:
            get_kwargs["decrypt_key"] = decrypt_key
        content = self.store.get(raw["s3_uri"], **get_kwargs)
        if isinstance(content, dict):
            return content
        text = content.decode("utf-8") if isinstance(content, bytes) else str(content)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return {"body": text}
        if isinstance(payload, dict):
            return payload
        return {"body": text}

    def _store_segments(
        self,
        tenant_id: UUID,
        raw_item_id: UUID,
        segments: list[TicketSegment],
    ) -> list[TicketSegment]:
        stored: list[TicketSegment] = []
        with tenant_tx(self.db, tenant_id) as conn:
            repo = TicketSegmentRepo(conn, tenant_id)
            for segment in segments:
                row = repo.insert(
                    raw_item_id=raw_item_id,
                    segment_id=segment.segment_id,
                    thread_key=segment.thread_key,
                    message_index=segment.message_index,
                    channel=segment.channel,
                    author_role=segment.author_role,
                    occurred_at=segment.occurred_at,
                    text_version=segment.text_version,
                    cleaning_version=segment.cleaning_version,
                    redaction_policy_version=segment.redaction_policy_version,
                    raw_char_start=segment.raw_char_start,
                    raw_char_end=segment.raw_char_end,
                    cleaned_text=segment.cleaned_text,
                    redacted_text=segment.redacted_text,
                    offset_map=[chunk.to_dict() for chunk in segment.offset_map],
                    content_hash=segment_content_hash(segment),
                )
                if row is not None:
                    stored.append(_row_to_segment(row))
                else:
                    stored.append(segment)
        return stored

    def _record_relevance(
        self,
        *,
        tenant_id: UUID,
        raw_item_id: UUID,
        relevance: RelevanceResult,
        source_type: str | None,
        response: GatewayResponse | None,
        settings: AccountingSettings,
    ) -> None:
        model = relevance.model if response is not None else None
        input_tokens = response.input_tokens if response is not None else 0
        output_tokens = response.output_tokens if response is not None else 0
        latency = response.latency_ms if response is not None else 0.0
        cost = estimate_cost_usd(
            input_tokens,
            output_tokens,
            model or settings.relevance_model,
        )
        with tenant_tx(self.db, tenant_id) as conn:
            TicketRelevanceRepo(conn, tenant_id).record(
                raw_item_id=raw_item_id,
                decision=relevance.decision,
                method=relevance.method,
                score=relevance.score,
                reason=relevance.reason,
                model=relevance.model,
                source_type=source_type,
            )
            UnderstandingMetricsRepo(conn, tenant_id).record(
                task="relevance",
                model=model,
                item_count=1,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=latency,
                cost_usd=cost,
                metadata={"method": relevance.method, "decision": relevance.decision},
            )

    def _record_extraction_metric(
        self,
        *,
        tenant_id: UUID,
        outcome: ExtractionOutcome,
        task: str,
        metadata: dict[str, Any],
        settings: AccountingSettings,
    ) -> None:
        usage = outcome.usage
        input_tokens = int(
            str(usage.get("inputTokens", usage.get("input_tokens", 0)) or 0)
        )
        output_tokens = int(
            str(usage.get("outputTokens", usage.get("output_tokens", 0)) or 0)
        )
        model = outcome.model or settings.extraction_model
        cost = estimate_cost_usd(input_tokens, output_tokens, model)
        with tenant_tx(self.db, tenant_id) as conn:
            UnderstandingMetricsRepo(conn, tenant_id).record(
                task=task,
                model=model,
                item_count=1,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=outcome.latency_ms,
                cost_usd=cost,
                metadata=metadata,
            )

    def _record_extraction_parse_error_metric(
        self,
        *,
        tenant_id: UUID,
        error: ExtractionParseError,
        task: str,
        metadata: dict[str, Any],
        settings: AccountingSettings,
    ) -> None:
        input_tokens = int(
            str(error.usage.get("inputTokens", error.usage.get("input_tokens", 0)) or 0)
        )
        output_tokens = int(
            str(
                error.usage.get("outputTokens", error.usage.get("output_tokens", 0))
                or 0
            )
        )
        model = error.model or settings.extraction_model
        cost = estimate_cost_usd(input_tokens, output_tokens, model)
        with tenant_tx(self.db, tenant_id) as conn:
            UnderstandingMetricsRepo(conn, tenant_id).record(
                task=task,
                model=model,
                item_count=1,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=error.latency_ms,
                cost_usd=cost,
                metadata=metadata,
            )

    def _record_support_metric(
        self,
        *,
        tenant_id: UUID,
        segment_id: str,
        support: SupportResult,
        response: GatewayResponse | None,
        settings: AccountingSettings,
    ) -> None:
        input_tokens = response.input_tokens if response is not None else 0
        output_tokens = response.output_tokens if response is not None else 0
        latency = (
            response.latency_ms if response is not None else (support.latency_ms or 0.0)
        )
        model = (
            response.model if response is not None else support.model
        ) or settings.support_model
        cost = estimate_cost_usd(input_tokens, output_tokens, model)
        with tenant_tx(self.db, tenant_id) as conn:
            UnderstandingMetricsRepo(conn, tenant_id).record(
                task="support",
                model=model if response is not None or support.model else None,
                item_count=1,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                latency_ms=latency,
                cost_usd=cost,
                metadata={
                    "segment_id": segment_id,
                    "support_status": support.status,
                    "method": support.method,
                },
            )

    def _gate1(
        self,
        *,
        tenant_id: UUID,
        raw_item_id: UUID,
        segment: TicketSegment,
        claim: ExtractedClaim,
        segments_by_id: dict[str, TicketSegment],
        settings: AccountingSettings,
    ) -> Gate1Outcome:
        del raw_item_id
        gateway_views: dict[str, tuple[str, Any]] = {}

        def verify(
            candidate: ExtractedClaim,
            *,
            repaired: bool,
        ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
            verified: list[dict[str, Any]] = []
            failure_codes: list[str] = []
            failed_quotes: list[str] = []
            if candidate.abstained:
                return verified, ["ERR-01"], failed_quotes
            if not candidate.spans:
                return verified, ["ERR-01"], failed_quotes
            for span in candidate.spans:
                segment_id = str(span.get("segment_id") or "")
                quote = span.get("quote")
                if segment_id not in segments_by_id:
                    failure_codes.append("ERR-13")
                    failed_quotes.append(str(quote or ""))
                    continue
                if not isinstance(quote, str) or not quote.strip():
                    failure_codes.append("ERR-01")
                    failed_quotes.append(str(quote or ""))
                    continue
                stored = segments_by_id[segment_id]
                matched = _find_stored_quote(quote, stored, gateway_views)
                if matched is None:
                    failure_codes.append("ERR-01")
                    failed_quotes.append(quote)
                    continue
                match, exact_quote = matched
                if not exact_quote:
                    failure_codes.append("ERR-01")
                    failed_quotes.append(quote)
                    continue
                raw_start, raw_end = stored.map_to_raw(match.char_start, match.char_end)
                verified.append(
                    VerifiedSpan(
                        segment_id=segment_id,
                        quote=exact_quote,
                        model_quote=quote,
                        char_start=match.char_start,
                        char_end=match.char_end,
                        raw_char_start=raw_start,
                        raw_char_end=raw_end,
                        text_version=stored.text_version,
                        normalisation_policy_version=NORMALISATION_POLICY_VERSION,
                        repaired=repaired,
                    ).to_dict()
                )
            if failure_codes:
                # A claim only passes when every supplied span is verified.
                return verified, failure_codes, failed_quotes
            return verified, [], failed_quotes

        verified, codes, failed_quotes = verify(claim, repaired=False)
        if verified and not codes:
            return Gate1Outcome(
                verified_spans=verified,
                failure_codes=[],
                failed_quotes=[],
            )

        repair_key = _stable_key(
            "repair",
            segment.segment_id,
            claim.claim_type,
            claim.statement,
            *failed_quotes[:2],
        )
        try:
            repair_outcome = self.extractor.repair(  # type: ignore[union-attr]
                tenant_id=str(tenant_id),
                segment_id=segment.segment_id,
                text=segment.redacted_text,
                claim=claim,
                failed_quotes=failed_quotes,
                settings=settings,
                idempotency_key=repair_key,
            )
        except ExtractionParseError as exc:
            self._record_extraction_parse_error_metric(
                tenant_id=tenant_id,
                error=exc,
                task="extraction",
                metadata={"segment_id": segment.segment_id, "stage": "repair"},
                settings=settings,
            )
            return Gate1Outcome(
                verified_spans=[],
                failure_codes=sorted(set(codes or ["ERR-01"])),
                failed_quotes=[
                    *(failed_quotes or []),
                    f"repair failed: {str(exc)[:200]}",
                ],
            )
        except GatewayError:
            raise
        except ValueError as exc:
            return Gate1Outcome(
                verified_spans=[],
                failure_codes=sorted(set(codes or ["ERR-01"])),
                failed_quotes=[
                    *(failed_quotes or []),
                    f"repair failed: {str(exc)[:200]}",
                ],
            )
        repaired_claim = repair_outcome.claim
        verified, repair_codes, repair_failed = verify(repaired_claim, repaired=True)
        if verified and not repair_codes:
            return Gate1Outcome(
                verified_spans=verified,
                failure_codes=[],
                failed_quotes=[],
                repaired=True,
                repair_outcome=repair_outcome,
                repaired_claim=repaired_claim,
            )
        return Gate1Outcome(
            verified_spans=[],
            failure_codes=sorted(set(codes + repair_codes or ["ERR-01"])),
            failed_quotes=[*failed_quotes, *repair_failed],
            repaired=True,
            repair_outcome=repair_outcome,
            repaired_claim=repaired_claim,
        )

    def _persist_claim(
        self,
        *,
        tenant_id: UUID,
        raw: Row,
        segment: TicketSegment,
        claim: ExtractedClaim,
        verified_spans: list[dict[str, Any]],
        support: SupportResult,
        settings: AccountingSettings,
        account_id: UUID | None,
        person_id: UUID | None,
        extraction_outcome: ExtractionOutcome,
        repair_outcome: ExtractionOutcome | None,
        repaired: bool,
        findings: list[FailureFinding],
        occurred_at: Any,
        identity_ambiguous: bool,
    ) -> tuple[UUID | None, bool]:
        identity_status = (
            "resolved"
            if account_id is not None and person_id is not None
            else "partial"
            if account_id is not None or person_id is not None
            else "unresolved"
        )
        provenance = {
            "raw_item_id": str(raw["id"]),
            "segment_id": segment.segment_id,
            "text_version": segment.text_version,
            "cleaning_version": segment.cleaning_version,
            "redaction_policy_version": segment.redaction_policy_version,
            "normalisation_policy_version": NORMALISATION_POLICY_VERSION,
            "extraction_prompt_version": EXTRACTION_PROMPT_VERSION,
            "support_prompt_version": SUPPORT_PROMPT_VERSION,
            "extractor": {
                "model": extraction_outcome.model,
                "usage": extraction_outcome.usage,
                "repaired": repaired,
                "repair_model": (
                    repair_outcome.model if repair_outcome is not None else None
                ),
                "repair_usage": (
                    repair_outcome.usage if repair_outcome is not None else None
                ),
                "raw_payload": claim.raw_payload,
            },
            "support": support.to_dict(),
            "subject_ids": {
                "account_id": str(account_id) if account_id else None,
                "person_id": str(person_id) if person_id else None,
            },
            "speaker_person_id": str(person_id) if person_id else None,
            "identity": {
                "status": identity_status,
                "ambiguous": identity_ambiguous,
            },
        }
        with tenant_tx(self.db, tenant_id) as conn:
            repo = ClaimsRepo(conn, tenant_id)
            inserted = repo.insert(
                raw_item_id=UUID(str(raw["id"])),
                claim_type=claim.claim_type,
                statement=claim.statement,
                spans=verified_spans,
                asserted_by=claim.asserted_by,
                polarity=claim.polarity,
                modality=claim.modality,
                abstained=False,
                account_id=account_id,
                person_id=person_id,
                source_type=raw.get("source_type"),
                occurred_at=occurred_at,
                impact_value=claim.impact_value,
                impact_unit=claim.impact_unit,
                need_ref=_parse_uuid_or_none(claim.need_ref),
                extraction_version=EXTRACTION_VERSION,
                model=extraction_outcome.model or settings.extraction_model,
                prompt_version=EXTRACTION_PROMPT_VERSION,
                normalisation_policy_version=NORMALISATION_POLICY_VERSION,
                support_status=support.status,
                support_score=support.score,
                support_method=support.method,
                provenance=provenance,
            )
            review_payload = {
                "claim": claim.to_contract_dict(),
                "spans": verified_spans,
                "support": support.to_dict(),
                "reason": "partial support routed to review",
            }
            if inserted is None:
                existing = repo.get_existing(
                    raw_item_id=UUID(str(raw["id"])),
                    extraction_version=EXTRACTION_VERSION,
                    claim_type=claim.claim_type,
                    spans=verified_spans,
                )
                if existing is not None and support.status == "partial":
                    # Recover a missing review task for an existing claim.
                    ReviewTaskRepo(conn, tenant_id).create_once(
                        kind="support_check",
                        target_type="claim",
                        target_id=existing["id"],
                        payload=review_payload,
                    )
                return (
                    existing["id"] if existing is not None else None,
                    False,
                )
            claim_id = inserted["id"]
            if support.status == "partial":
                # Create the review task in the same transaction as the claim.
                ReviewTaskRepo(conn, tenant_id).create_once(
                    kind="support_check",
                    target_type="claim",
                    target_id=claim_id,
                    payload=review_payload,
                )
            failure_repo = UnderstandingFailureRepo(conn, tenant_id)
            for finding in findings:
                failure_repo.record_once(
                    raw_item_id=UUID(str(raw["id"])),
                    claim_id=claim_id,
                    segment_id=segment.segment_id,
                    error_code=finding.code,
                    detector=finding.detector,
                    detail=finding.detail,
                )
            return claim_id, True

    def _log_failures(
        self,
        tenant_id: UUID,
        raw_item_id: UUID,
        claim_id: UUID | None,
        segment_id: str | None,
        findings: list[FailureFinding],
    ) -> None:
        if not findings:
            return
        with tenant_tx(self.db, tenant_id) as conn:
            repo = UnderstandingFailureRepo(conn, tenant_id)
            for finding in findings:
                repo.record_once(
                    raw_item_id=raw_item_id,
                    claim_id=claim_id,
                    segment_id=segment_id,
                    error_code=finding.code,
                    detector=finding.detector,
                    detail=finding.detail,
                )

    def _flag_item_cardinality(self, tenant_id: UUID, raw_item_id: UUID) -> None:
        """Flag items with more than five stored claims for review (P-305)."""
        with tenant_tx(self.db, tenant_id) as conn:
            row = conn.execute(
                """
                SELECT count(*) AS total
                FROM claims
                WHERE tenant_id = %s AND raw_item_id = %s
                """,
                (str(tenant_id), raw_item_id),
            ).fetchone()
            count = int(row["total"]) if row is not None else 0
            if count <= 5:
                return
            ReviewTaskRepo(conn, tenant_id).create_once(
                kind="claim_flag",
                target_type="raw_item",
                target_id=raw_item_id,
                payload={
                    "raw_item_id": str(raw_item_id),
                    "claim_count": count,
                    "threshold": 5,
                    "reason": "claim cardinality above 5 per item",
                },
            )

    def _resolve_directory_ids(
        self,
        tenant_id: UUID,
        metadata: dict[str, Any],
    ) -> tuple[UUID | None, UUID | None, bool]:
        """Resolve unambiguous Account and Person IDs from ticket metadata."""
        ambiguous = False

        def parse_uuid(value: Any) -> UUID | None:
            if not value:
                return None
            try:
                return UUID(str(value))
            except (ValueError, TypeError):
                return None

        account_id = parse_uuid(metadata.get("account_id"))
        person_id = parse_uuid(metadata.get("person_id"))
        with tenant_tx(self.db, tenant_id) as conn:
            accounts = AccountRepo(conn, tenant_id)
            persons = PersonRepo(conn, tenant_id)
            if account_id is not None and accounts.get(account_id) is None:
                account_id = None
            if person_id is not None:
                found_person = persons.list_all()
                if not any(row["id"] == person_id for row in found_person):
                    person_id = None
            if account_id is None:
                external = metadata.get("account_external_id")
                if external:
                    row = accounts.get_by_crm_id(str(external))
                    if row is not None and row.get("archived_at") is None:
                        account_id = row["id"]
            if account_id is None:
                account_name = metadata.get("account_name")
                if account_name:
                    matches = [
                        row
                        for row in accounts.list_all()
                        if str(row["name"]).strip().casefold()
                        == str(account_name).strip().casefold()
                    ]
                    if len(matches) == 1:
                        account_id = matches[0]["id"]
                    elif len(matches) > 1:
                        ambiguous = True
            if account_id is None:
                email = metadata.get("requester_email")
                if email and "@" in str(email):
                    domain = str(email).rsplit("@", 1)[1].strip().casefold()
                    if domain:
                        matches = accounts.find_by_domain(domain)
                        if len(matches) == 1:
                            account_id = matches[0]["id"]
                        elif len(matches) > 1:
                            ambiguous = True
            if person_id is None:
                email = metadata.get("requester_email")
                if email:
                    matches = persons.find_by_email(str(email))
                    if len(matches) == 1:
                        person_id = matches[0]["id"]
                    elif len(matches) > 1:
                        ambiguous = True
            if person_id is None:
                person_name = metadata.get("requester_name")
                if person_name:
                    matches = [
                        row
                        for row in persons.list_all()
                        if row.get("name")
                        and str(row["name"]).strip().casefold()
                        == str(person_name).strip().casefold()
                    ]
                    if len(matches) == 1:
                        person_id = matches[0]["id"]
                    elif len(matches) > 1:
                        ambiguous = True
        return account_id, person_id, ambiguous
