"""Explainable confidence scoring and review policy for identity resolution.

Only deterministic, exact-identifier signals can link an identity without a
human. Fuzzy, co-occurrence, and LLM outputs always stay in review. An LLM
confidence value can never trigger an automatic link on its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

AUTO_LINK_TARGET_PRECISION = 0.98

ACCOUNT_NAME_WEIGHT = 0.65
ACCOUNT_DOMAIN_WEIGHT = 0.35

AUTO_LINK_SIGNALS = frozenset(
    {
        "exact_crm_id",
        "unique_corporate_email_domain",
        "exact_email",
        "exact_person_alias",
        "exact_account_alias",
    }
)


def account_fuzzy_score(
    *,
    name_score: float,
    domain_match: bool,
    has_domain: bool,
) -> float:
    """Single composite score for correlated account fields.

    Email domain, company name and website are correlated signals, so they
    are combined into one composite comparison (a bounded weighted score)
    instead of independent Fellegi-Sunter log-odds terms. This prevents
    double-counting the same evidence.
    """
    if not 0.0 <= name_score <= 1.0:
        raise ValueError("name_score must be between 0 and 1")

    if has_domain:
        score = ACCOUNT_NAME_WEIGHT * name_score + ACCOUNT_DOMAIN_WEIGHT * float(
            domain_match
        )
    else:
        score = name_score

    return round(score, 4)


@dataclass(frozen=True, slots=True)
class IdentityPolicy:
    """Decision policy that keeps uncertain identities in human review."""

    auto_link_min_confidence: float = 0.85
    auto_link_signals: frozenset[str] = AUTO_LINK_SIGNALS

    def __post_init__(self) -> None:
        if not 0.0 <= self.auto_link_min_confidence <= 1.0:
            raise ValueError("auto_link_min_confidence must be between 0 and 1")

        if not self.auto_link_signals:
            raise ValueError("auto_link_signals must not be empty")

    def auto_link_allowed(
        self,
        *,
        method: str,
        confidence: float,
        signal: str | None,
    ) -> bool:
        """Return True only for supported deterministic exact matches."""
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence must be between 0 and 1")

        if method == "llm":
            # LLM confidence alone must never create an automatic link.
            return False

        if method != "deterministic":
            return False

        if confidence < self.auto_link_min_confidence:
            return False

        return signal in self.auto_link_signals

    def explain(
        self,
        *,
        method: str,
        confidence: float,
        signal: str | None,
    ) -> dict[str, Any]:
        """Return an auditable explanation of the policy decision."""
        return {
            "allowed": self.auto_link_allowed(
                method=method,
                confidence=confidence,
                signal=signal,
            ),
            "method": method,
            "confidence": confidence,
            "signal": signal,
            "auto_link_min_confidence": self.auto_link_min_confidence,
            "supported_auto_link_signals": sorted(self.auto_link_signals),
            "llm_auto_link_allowed": False,
            "target_auto_link_precision": AUTO_LINK_TARGET_PRECISION,
        }
