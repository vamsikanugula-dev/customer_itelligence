"""Gate 2 support check with deterministic cascade before the judge model."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

from .failures import (
    HAPPENED_RE,
    HYPOTHETICAL_RE,
    NEGATION_RE,
    NUMBER_RE,
    REPEATED_RE,
)
from .gateway import GatewayClient, GatewayError, GatewayResponse
from .models import (
    ExtractedClaim,
    SupportResult,
)
from .prompts import (
    build_support_messages,
    enforce_prompt_budget,
    parse_support_result,
)

STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "then",
        "so",
        "to",
        "of",
        "in",
        "on",
        "at",
        "by",
        "for",
        "from",
        "with",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "am",
        "do",
        "does",
        "did",
        "have",
        "has",
        "had",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "we",
        "i",
        "you",
        "they",
        "our",
        "my",
        "their",
        "very",
        "can",
        "could",
        "would",
        "should",
        "will",
        "just",
        "about",
        "than",
        "too",
        "also",
    }
)


def _content_tokens(text: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[^\W_]+", text.casefold())
        if token not in STOPWORDS and len(token) > 1
    }


def _numbers(text: str) -> set[str]:
    return {
        match.group(0).strip().lower().replace(" ", "")
        for match in NUMBER_RE.finditer(text)
    }


def _numeric_values(text: str) -> set[float]:
    values: set[float] = set()
    for match in NUMBER_RE.finditer(text):
        number = re.match(r"[+-]?\d+(?:[.,]\d+)?", match.group(0).strip())
        if number is not None:
            try:
                values.add(float(number.group(0).replace(",", ".")))
            except ValueError:
                continue
    return values


def _impact_signal(claim: ExtractedClaim, quote: str) -> str | None:
    if claim.impact_value is not None:
        try:
            expected = float(claim.impact_value)
        except (TypeError, ValueError):
            return "invalid_impact_value"
        if not any(abs(value - expected) <= 1e-9 for value in _numeric_values(quote)):
            return "impact_value_not_in_quote"
    if claim.impact_unit is not None:
        unit = str(claim.impact_unit).strip().casefold()
        if unit and unit not in quote.casefold():
            return "impact_unit_not_in_quote"
    return None


@dataclass(frozen=True, slots=True)
class DeterministicSignal:
    decision: str  # "supported" or "needs_judge"
    signals: tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""
    score: float = 0.0


def _ordered_token_match(statement: str, quote: str) -> bool:
    """True when statement tokens appear consecutively, in order, in quote."""

    statement_tokens = re.findall(r"[^\W_]+", statement.casefold())
    quote_tokens = re.findall(r"[^\W_]+", quote.casefold())
    if not statement_tokens or len(statement_tokens) > len(quote_tokens):
        return False
    width = len(statement_tokens)
    return any(
        quote_tokens[index : index + width] == statement_tokens
        for index in range(len(quote_tokens) - width + 1)
    )


def _attribution_conflict(author_role: str | None, asserted_by: str) -> bool:
    if not author_role:
        return False
    role = author_role.casefold()
    if role in ("our_staff_about_customer", "agent", "staff", "admin"):
        return asserted_by in ("customer", "prospect")
    if role in ("customer", "requester", "end-user", "end_user", "prospect"):
        return asserted_by == "our_staff_about_customer"
    return False


def deterministic_signal(
    claim: ExtractedClaim,
    quote: str,
    *,
    author_role: str | None = None,
) -> DeterministicSignal:
    """Cheap negation/number/modality signals and exact containment pass."""

    if _attribution_conflict(author_role, claim.asserted_by):
        return DeterministicSignal(
            decision="needs_judge",
            signals=("attribution_signal",),
            reason=(
                f"author role {author_role!r} contradicts "
                f"asserted_by {claim.asserted_by!r}"
            ),
        )
    signals: list[str] = []
    quote_negated = bool(NEGATION_RE.search(quote))
    statement_negated = bool(NEGATION_RE.search(claim.statement)) or (
        claim.polarity == "negated"
    )
    if quote_negated != statement_negated:
        signals.append("polarity_signal")
    missing_numbers = sorted(_numbers(claim.statement) - _numbers(quote))
    if missing_numbers:
        signals.append("numeric_signal")
    if _impact_signal(claim, quote) is not None:
        signals.append("impact_signal")
    if claim.modality in ("happened", "happens_repeatedly"):
        if HYPOTHETICAL_RE.search(quote) and not (
            HAPPENED_RE.search(quote) or REPEATED_RE.search(quote)
        ):
            signals.append("modality_signal")
        if (
            claim.modality == "happened"
            and REPEATED_RE.search(quote)
            and not HAPPENED_RE.search(quote)
        ):
            signals.append("modality_signal")
        if (
            claim.modality == "happens_repeatedly"
            and not REPEATED_RE.search(quote)
            and HAPPENED_RE.search(quote)
        ):
            signals.append("modality_signal")
    statement_tokens = _content_tokens(claim.statement)
    quote_tokens = _content_tokens(quote)
    if not statement_tokens:
        return DeterministicSignal(
            decision="needs_judge",
            signals=tuple(signals),
            reason="statement has no content tokens",
        )
    overlap = len(statement_tokens & quote_tokens) / len(statement_tokens)
    if signals:
        return DeterministicSignal(
            decision="needs_judge",
            signals=tuple(sorted(set(signals))),
            reason="deterministic failure signal(s): " + ", ".join(signals),
            score=overlap,
        )
    if _ordered_token_match(claim.statement, quote):
        return DeterministicSignal(
            decision="supported",
            signals=(),
            reason="ordered contiguous statement match",
            score=1.0,
        )
    return DeterministicSignal(
        decision="needs_judge",
        signals=(),
        reason=f"statement token overlap {overlap:.2f}",
        score=overlap,
    )


class SupportJudge(Protocol):
    def check(
        self,
        *,
        tenant_id: str,
        claim: ExtractedClaim,
        quote: str,
        support_model: str,
        idempotency_key: str,
        author_role: str | None = None,
    ) -> tuple[SupportResult, GatewayResponse | None]:
        """Return support status plus optional gateway response."""


class SupportChecker:
    """Run deterministic signals first; call the judge only on uncertain cases."""

    def __init__(
        self,
        gateway: GatewayClient | None = None,
        *,
        max_tokens: int = 300,
        offline_fallback: bool = False,
    ) -> None:
        self.gateway = gateway
        self.max_tokens = max_tokens
        self.offline_fallback = offline_fallback

    def check(
        self,
        *,
        tenant_id: str,
        claim: ExtractedClaim,
        quote: str,
        support_model: str,
        idempotency_key: str,
        author_role: str | None = None,
    ) -> tuple[SupportResult, GatewayResponse | None]:
        signal = deterministic_signal(claim, quote, author_role=author_role)
        if "attribution_signal" in signal.signals:
            return (
                SupportResult(
                    status="unsupported",
                    score=0.0,
                    method="deterministic_attribution",
                    reason=signal.reason,
                ),
                None,
            )
        if signal.decision == "supported":
            return (
                SupportResult(
                    status="supported",
                    score=signal.score,
                    method="deterministic_exact",
                    reason=signal.reason,
                ),
                None,
            )
        if self.gateway is None:
            if not self.offline_fallback:
                return (
                    SupportResult(
                        status="unsupported",
                        score=0.0,
                        method="judge_unavailable",
                        reason="support judge gateway is not configured",
                    ),
                    None,
                )
            return self._offline_fallback(claim, quote, signal)
        messages = build_support_messages(
            statement=claim.statement,
            claim_type=claim.claim_type,
            polarity=claim.polarity,
            modality=claim.modality,
            asserted_by=claim.asserted_by,
            quote=quote,
            impact_value=claim.impact_value,
            impact_unit=claim.impact_unit,
        )
        enforce_prompt_budget(messages, 100000)
        try:
            response = self.gateway.invoke(
                tenant_id=tenant_id,
                model=support_model,
                messages=messages,
                max_tokens=self.max_tokens,
                idempotency_key=idempotency_key,
            )
            status, score, reason = parse_support_result(response.content)
        except GatewayError:
            raise
        except ValueError as exc:
            return (
                SupportResult(
                    status="unsupported",
                    score=0.0,
                    method="judge_error",
                    reason=str(exc)[:500],
                ),
                None,
            )
        if signal.signals:
            reason = f"{reason} [signals: {', '.join(signal.signals)}]".strip()
        if "impact_signal" in signal.signals and status == "supported":
            status = "partial"
            reason = f"{reason} [impact fields not fully supported]".strip()
        return (
            SupportResult(
                status=status,  # type: ignore[arg-type]
                score=score,
                method="llm_cascade",
                reason=reason,
                model=response.model or support_model,
                usage=dict(response.usage),
                latency_ms=response.latency_ms,
            ),
            response,
        )

    @staticmethod
    def _offline_fallback(
        claim: ExtractedClaim,
        quote: str,
        signal: DeterministicSignal,
    ) -> tuple[SupportResult, None]:
        statement_tokens = _content_tokens(claim.statement)
        quote_tokens = _content_tokens(quote)
        overlap = (
            len(statement_tokens & quote_tokens) / len(statement_tokens)
            if statement_tokens
            else 0.0
        )
        if any(
            item in signal.signals
            for item in (
                "polarity_signal",
                "numeric_signal",
                "modality_signal",
                "impact_signal",
            )
        ):
            return (
                SupportResult(
                    status="unsupported",
                    score=0.0,
                    method="offline_heuristic",
                    reason=signal.reason,
                ),
                None,
            )
        if overlap >= 0.8:
            return (
                SupportResult(
                    status="supported",
                    score=round(overlap, 4),
                    method="offline_heuristic",
                    reason=signal.reason,
                ),
                None,
            )
        if overlap >= 0.4:
            return (
                SupportResult(
                    status="partial",
                    score=round(overlap, 4),
                    method="offline_heuristic",
                    reason=signal.reason,
                ),
                None,
            )
        return (
            SupportResult(
                status="unsupported",
                score=round(overlap, 4),
                method="offline_heuristic",
                reason=signal.reason,
            ),
            None,
        )
