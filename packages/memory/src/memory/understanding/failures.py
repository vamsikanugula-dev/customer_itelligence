"""Failure taxonomy detectors (P-306) for Task 7."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .models import ExtractedClaim

NUMBER_RE = re.compile(
    r"(?<!\w)[+-]?\d+(?:[.,]\d+)?\s*(?:%|percent|seconds?|secs?|minutes?|mins?|hours?|days?|weeks?|months?|years?|users?|accounts?|dollars?|\$)?",
    re.IGNORECASE,
)
NEGATION_RE = re.compile(
    r"\b(?:not|no|never|cannot|can't|can not|don't|doesn't|didn't|isn't|aren't|"
    r"won't|wouldn't|shouldn't|couldn't|without|none|neither|nor|hardly)\b",
    re.IGNORECASE,
)
HYPOTHETICAL_RE = re.compile(
    r"\b(?:would|could|might|may|if|suppose|wish|hope)\b", re.IGNORECASE
)
REPEATED_RE = re.compile(
    r"\b(?:always|every|each|repeatedly|again|daily|weekly|often)\b", re.IGNORECASE
)
HAPPENED_RE = re.compile(
    r"\b(?:happened|yesterday|last week|last month|today|ago|was|were|did)\b",
    re.IGNORECASE,
)
QUANTIFIER_RE = re.compile(
    r"\b(?:all|every|always|never|none|everyone|entire)\b", re.IGNORECASE
)
FIRST_PERSON_RE = re.compile(r"\b(?:i|we|my|our|us|me)\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class FailureFinding:
    code: str
    detector: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "detector": self.detector,
            "detail": dict(self.detail),
        }


def _numbers(text: str) -> set[str]:
    return {
        match.group(0).strip().lower().replace(" ", "")
        for match in NUMBER_RE.finditer(text)
    }


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.casefold()))


def detect_claim_failures(
    *,
    claim: ExtractedClaim,
    quote: str,
    author_role: str | None = None,
    known_segment_ids: set[str] | None = None,
    gate1_failed_codes: list[str] | None = None,
    occurred_at: datetime | None = None,
    identity_ambiguous: bool = False,
) -> list[FailureFinding]:
    """Run deterministic detectors and return labelled failure findings."""

    findings: list[FailureFinding] = []
    if identity_ambiguous:
        findings.append(
            FailureFinding(
                code="ERR-07",
                detector="identity_ambiguity",
                detail={"signal": "multiple_directory_candidates"},
            )
        )
    if occurred_at is None:
        findings.append(
            FailureFinding(
                code="ERR-10",
                detector="freshness_check",
                detail={"signal": "missing_occurred_at"},
            )
        )
    for code in gate1_failed_codes or []:
        findings.append(
            FailureFinding(
                code=code,
                detector="gate1_exact_quote",
                detail={"quote": quote[:200]},
            )
        )

    if known_segment_ids is not None:
        for span in claim.spans:
            segment_id = str(span.get("segment_id") or "")
            if segment_id and segment_id not in known_segment_ids:
                findings.append(
                    FailureFinding(
                        code="ERR-13",
                        detector="segment_id_check",
                        detail={"segment_id": segment_id},
                    )
                )

    quote_negated = bool(NEGATION_RE.search(quote))
    statement_negated = bool(NEGATION_RE.search(claim.statement)) or (
        claim.polarity == "negated"
    )
    if quote_negated != statement_negated:
        findings.append(
            FailureFinding(
                code="ERR-04",
                detector="negation_signal",
                detail={
                    "statement_polarity": claim.polarity,
                    "quote_has_negation": quote_negated,
                },
            )
        )

    statement_numbers = _numbers(claim.statement)
    quote_numbers = _numbers(quote)
    missing_numbers = sorted(statement_numbers - quote_numbers)
    if missing_numbers:
        findings.append(
            FailureFinding(
                code="ERR-08",
                detector="numeric_check",
                detail={"missing_numbers": missing_numbers},
            )
        )

    if claim.modality in ("happened", "happens_repeatedly"):
        if HYPOTHETICAL_RE.search(quote) and not (
            HAPPENED_RE.search(quote) or REPEATED_RE.search(quote)
        ):
            findings.append(
                FailureFinding(
                    code="ERR-05",
                    detector="modality_signal",
                    detail={
                        "claim_modality": claim.modality,
                        "signal": "hypothetical_quote",
                    },
                )
            )
        if (
            claim.modality == "happened"
            and REPEATED_RE.search(quote)
            and not HAPPENED_RE.search(quote)
        ):
            findings.append(
                FailureFinding(
                    code="ERR-05",
                    detector="modality_signal",
                    detail={
                        "claim_modality": claim.modality,
                        "signal": "repeated_quote",
                    },
                )
            )
        if (
            claim.modality == "happens_repeatedly"
            and not REPEATED_RE.search(quote)
            and HAPPENED_RE.search(quote)
        ):
            findings.append(
                FailureFinding(
                    code="ERR-05",
                    detector="modality_signal",
                    detail={
                        "claim_modality": claim.modality,
                        "signal": "single_occurrence_quote",
                    },
                )
            )

    if author_role:
        normalized_role = author_role.casefold()
        if (
            normalized_role == "customer"
            and FIRST_PERSON_RE.search(quote)
            and claim.asserted_by not in ("customer", "prospect")
        ):
            findings.append(
                FailureFinding(
                    code="ERR-06",
                    detector="attribution_signal",
                    detail={
                        "author_role": author_role,
                        "asserted_by": claim.asserted_by,
                    },
                )
            )
        if normalized_role in (
            "our_staff_about_customer",
            "agent",
            "staff",
            "admin",
        ) and claim.asserted_by in ("customer", "prospect"):
            findings.append(
                FailureFinding(
                    code="ERR-06",
                    detector="attribution_signal",
                    detail={
                        "author_role": author_role,
                        "asserted_by": claim.asserted_by,
                    },
                )
            )

    statement_quantifiers = set(QUANTIFIER_RE.findall(claim.statement.casefold()))
    quote_words = _words(quote)
    extra_quantifiers = sorted(statement_quantifiers - quote_words)
    if extra_quantifiers:
        findings.append(
            FailureFinding(
                code="ERR-09",
                detector="overgeneralisation_signal",
                detail={"quantifiers_not_in_quote": extra_quantifiers},
            )
        )

    # Deduplicate while preserving order.
    unique: dict[tuple[str, str], FailureFinding] = {}
    for finding in findings:
        unique.setdefault((finding.code, finding.detector), finding)
    return list(unique.values())
