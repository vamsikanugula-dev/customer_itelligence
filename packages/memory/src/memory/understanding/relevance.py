"""Relevance filter: deterministic rules first, small model on uncertain cases."""

from __future__ import annotations

import re
from typing import Protocol

from .gateway import GatewayClient, GatewayResponse
from .models import (
    AccountingSettings,
    RelevanceResult,
)
from .prompts import (
    build_relevance_messages,
    enforce_prompt_budget,
    parse_relevance_result,
)

NOISE_PATTERNS = (
    r"\bout of (?:the )?office\b",
    r"\bautomatic(?:al)? reply\b",
    r"\bauto[- ]?reply\b",
    r"\bdo not reply\b",
    r"\bno[- ]?reply\b",
    r"\bunsubscribe\b",
    r"\bthis is (?:a )?spam\b",
    r"\bpassword reset requested\b",
    r"\bmarketing communication\b",
)
WEAK_NOISE_PATTERNS = (
    r"\bnewsletter\b",
    r"\bverification code\b",
    r"\bsecurity code\b",
)
AUTO_CONTEXT_PATTERNS = (
    r"\b(?:automated|automatic|system[- ]?generated)\b",
    r"\bdo not reply\b",
    r"\bno[- ]?reply\b",
    r"\bunsubscribe\b",
    r"\byou (?:are receiving|received) this\b",
    r"\bthis is an? (?:automated )?(?:message|email|notification)\b",
)
NOISE_RE = re.compile("|".join(NOISE_PATTERNS), re.IGNORECASE)
WEAK_NOISE_RE = re.compile("|".join(WEAK_NOISE_PATTERNS), re.IGNORECASE)
AUTO_CONTEXT_RE = re.compile("|".join(AUTO_CONTEXT_PATTERNS), re.IGNORECASE)

FEEDBACK_PATTERNS = (
    r"\b(?:bug|error|crash|broken|outage|fail(?:s|ed|ing|ure)?)\b",
    r"\b(?:cannot|can't|can not|doesn't work|does not work|not working|"
    r"unable to|won't|wouldn't)\b",
    r"\b(?:slow|takes? \d+ (?:seconds?|minutes?|hours?)|slowness)\b",
    r"\b(?:feature request|would like|we need|i need|please add|wish|"
    r"missing|request(?:ed)?|improve(?:ment)?)\b",
    r"\b(?:love|hate|great|terrible|frustrat(?:ed|ing)|painful|annoying|"
    r"praise|thank you for)\b",
    r"\b(?:cancel|refund|churn|switch(?:ing)? to|competitor|alternative|"
    r"too expensive|pricing is|overpriced)\b",
    r"\b(?:goal|want to|plan to|need to|struggl(?:e|ing)|workaround|manually copy)\b",
)
FEEDBACK_RE = re.compile("|".join(FEEDBACK_PATTERNS), re.IGNORECASE)


class RelevanceModel(Protocol):
    def classify(
        self,
        *,
        tenant_id: str,
        subject: str | None,
        text: str,
        source: str | None,
        model: str,
        idempotency_key: str,
    ) -> tuple[RelevanceResult, GatewayResponse]:
        """Classify uncertain ticket text with a small model."""


def rule_relevance(subject: str | None, text: str) -> RelevanceResult | None:
    combined = f"{subject or ''}\n{text}".strip()
    if not combined:
        return RelevanceResult(
            decision="noise",
            method="rule",
            score=1.0,
            reason="empty ticket",
            model=None,
        )
    noise_match = bool(NOISE_RE.search(combined)) or (
        bool(WEAK_NOISE_RE.search(combined)) and bool(AUTO_CONTEXT_RE.search(combined))
    )
    feedback_match = bool(FEEDBACK_RE.search(combined))
    if noise_match and feedback_match:
        # Mixed signals are uncertain; let the model or offline fallback decide.
        return None
    if noise_match:
        return RelevanceResult(
            decision="noise",
            method="rule",
            score=0.98,
            reason="matched noise rule",
            model=None,
        )
    if feedback_match:
        return RelevanceResult(
            decision="feedback",
            method="rule",
            score=0.95,
            reason="matched feedback rule",
            model=None,
        )
    return None


class GatewayRelevanceModel:
    """Small gateway model classifier for cases the rules cannot decide."""

    def __init__(self, gateway: GatewayClient, max_tokens: int = 250) -> None:
        self.gateway = gateway
        self.max_tokens = max_tokens

    def classify(
        self,
        *,
        tenant_id: str,
        subject: str | None,
        text: str,
        source: str | None,
        model: str,
        idempotency_key: str,
    ) -> tuple[RelevanceResult, GatewayResponse]:
        messages = build_relevance_messages(subject=subject, text=text, source=source)
        enforce_prompt_budget(messages, 100000)
        response = self.gateway.invoke(
            tenant_id=tenant_id,
            model=model,
            messages=messages,
            max_tokens=self.max_tokens,
            idempotency_key=idempotency_key,
        )
        decision, confidence, reason = parse_relevance_result(response.content)
        result = RelevanceResult(
            decision=decision,  # type: ignore[arg-type]
            method="model",
            score=confidence,
            reason=reason,
            model=response.model or model,
        )
        return result, response


class RelevanceFilter:
    """Rules first, then small model only when rules are uncertain."""

    def __init__(
        self,
        gateway: GatewayClient | None = None,
        model_classifier: RelevanceModel | None = None,
    ) -> None:
        self.model_classifier = model_classifier or (
            GatewayRelevanceModel(gateway) if gateway is not None else None
        )

    def classify(
        self,
        *,
        tenant_id: str,
        subject: str | None,
        text: str,
        source: str | None,
        settings: AccountingSettings,
        idempotency_key: str,
    ) -> tuple[RelevanceResult, GatewayResponse | None]:
        ruled = rule_relevance(subject, text)
        if ruled is not None:
            return ruled, None
        if self.model_classifier is not None:
            try:
                return self.model_classifier.classify(
                    tenant_id=tenant_id,
                    subject=subject,
                    text=text,
                    source=source,
                    model=settings.relevance_model,
                    idempotency_key=idempotency_key,
                )
            except ValueError as exc:
                # A permanent parse failure fails closed into noise. Transient
                # gateway errors propagate so the caller can retry later.
                return (
                    RelevanceResult(
                        decision="noise",
                        method="fallback",
                        score=0.0,
                        reason=f"relevance model failed: {exc}"[:500],
                        model=None,
                    ),
                    None,
                )
        # Offline fallback: unclassified text is noise, never auto-feedback.
        return (
            RelevanceResult(
                decision="noise",
                method="fallback",
                score=0.5,
                reason="no rule matched and no relevance model is configured",
                model=None,
            ),
            None,
        )


def evaluate_relevance(
    examples: list[dict[str, object]],
) -> dict[str, object]:
    """Compute precision/recall per source for relevance predictions."""
    by_source: dict[str, dict[str, int]] = {}
    tp = fp = fn = 0
    for item in examples:
        source = str(item.get("source") or "unknown")
        expected = str(item.get("expected") or "")
        predicted = str(item.get("predicted") or "")
        bucket = by_source.setdefault(source, {"tp": 0, "fp": 0, "fn": 0, "items": 0})
        bucket["items"] += 1
        if expected == "feedback" and predicted == "feedback":
            tp += 1
            bucket["tp"] += 1
        elif predicted == "feedback":
            fp += 1
            bucket["fp"] += 1
        elif expected == "feedback":
            fn += 1
            bucket["fn"] += 1

    def metrics(bucket: dict[str, int]) -> dict[str, float]:
        precision = (
            bucket["tp"] / (bucket["tp"] + bucket["fp"])
            if bucket["tp"] + bucket["fp"]
            else 1.0
        )
        recall = (
            bucket["tp"] / (bucket["tp"] + bucket["fn"])
            if bucket["tp"] + bucket["fn"]
            else 1.0
        )
        return {
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "items": bucket["items"],
        }

    overall = {"tp": tp, "fp": fp, "fn": fn, "items": len(examples)}
    return {
        "overall": metrics(overall),
        "per_source": {
            source: metrics(bucket) for source, bucket in sorted(by_source.items())
        },
    }
