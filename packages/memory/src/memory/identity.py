"""Identity resolution utilities."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Literal

from memory.identity_policy import account_fuzzy_score

FREE_EMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "yahoo.com",
        "yahoo.co.in",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "icloud.com",
        "proton.me",
        "protonmail.com",
        "aol.com",
    }
)


def normalize_email(email: str) -> str:
    return email.strip().casefold()


def email_domain(email: str) -> str | None:
    normalized = normalize_email(email)
    if normalized.count("@") != 1:
        return None

    domain = normalized.rsplit("@", 1)[1]
    if not domain or "." not in domain:
        return None

    return domain


def is_public_email_domain(domain: str) -> bool:
    return domain.strip().casefold() in FREE_EMAIL_DOMAINS


def normalize_name(name: str) -> str:
    normalized = name.casefold().strip()
    normalized = re.sub(r"[^\w\s]", " ", normalized)
    return " ".join(normalized.split())


def name_similarity(left: str, right: str) -> float:
    normalized_left = normalize_name(left)
    normalized_right = normalize_name(right)

    if not normalized_left or not normalized_right:
        return 0.0

    return SequenceMatcher(
        None,
        normalized_left,
        normalized_right,
    ).ratio()


@dataclass(frozen=True, slots=True)
class IdentityMatch:
    entity_type: Literal["account", "person"]
    entity_id: str
    method: Literal["deterministic", "fuzzy", "llm", "manual"]
    confidence: float
    rationale: dict[str, str]


class IdentityResolver:
    """Resolve identities using exact, tenant-scoped identifiers."""

    def __init__(self, account_repo: Any, person_repo: Any) -> None:
        self.accounts = account_repo
        self.persons = person_repo

    def resolve_person_by_email(self, email: str) -> list[IdentityMatch]:
        normalized = normalize_email(email)
        if not normalized or normalized.count("@") != 1:
            return []

        matches = self.persons.find_by_email(normalized)

        return [
            IdentityMatch(
                entity_type="person",
                entity_id=str(person["id"]),
                method="deterministic",
                confidence=1.0,
                rationale={"signal": "exact_email"},
            )
            for person in matches
        ]

    def resolve_person_by_alias(
        self,
        alias_type: str,
        alias_value: str,
    ) -> list[IdentityMatch]:
        matches = self.persons.find_by_alias(alias_type, alias_value)

        return [
            IdentityMatch(
                entity_type="person",
                entity_id=str(person["id"]),
                method="deterministic",
                confidence=float(person["confidence"]),
                rationale={"signal": "exact_person_alias"},
            )
            for person in matches
        ]

    def resolve_account_by_crm_id(self, crm_id: str) -> IdentityMatch | None:
        account = self.accounts.get_by_crm_id(crm_id)
        if account is None or account.get("archived_at") is not None:
            return None

        return IdentityMatch(
            entity_type="account",
            entity_id=str(account["id"]),
            method="deterministic",
            confidence=1.0,
            rationale={"signal": "exact_crm_id"},
        )

    def resolve_account_by_email_domain(
        self,
        email: str,
    ) -> IdentityMatch | None:
        """Resolve an account only when its corporate email domain is unique."""
        domain = email_domain(email)

        if domain is None or is_public_email_domain(domain):
            return None

        matches = self.accounts.find_by_domain(domain)

        if len(matches) != 1:
            return None

        account = matches[0]

        return IdentityMatch(
            entity_type="account",
            entity_id=str(account["id"]),
            method="deterministic",
            confidence=1.0,
            rationale={"signal": "unique_corporate_email_domain"},
        )

    def resolve_account_by_alias(
        self,
        alias_type: str,
        alias_value: str,
    ) -> list[IdentityMatch]:
        matches = self.accounts.find_by_alias(alias_type, alias_value)

        return [
            IdentityMatch(
                entity_type="account",
                entity_id=str(account["id"]),
                method="deterministic",
                confidence=float(account["confidence"]),
                rationale={"signal": "exact_account_alias"},
            )
            for account in matches
        ]


def fuzzy_account_candidates(
    name: str,
    domain: str | None,
    accounts: list[dict[str, Any]],
    threshold: float = 0.80,
) -> list[IdentityMatch]:
    """Rank account candidates using normalized names and domains."""
    if not 0 <= threshold <= 1:
        raise ValueError("threshold must be between 0 and 1")

    normalized_domain = domain.strip().casefold() if domain else None
    matches = []

    for account in accounts:
        account_name = account.get("name") or ""
        account_domain = account.get("domain")

        name_score = name_similarity(name, account_name)
        domain_match = bool(
            normalized_domain
            and account_domain
            and normalized_domain == account_domain.strip().casefold()
            and not is_public_email_domain(normalized_domain)
        )

        score = account_fuzzy_score(
            name_score=name_score,
            domain_match=domain_match,
            has_domain=bool(
                normalized_domain and not is_public_email_domain(normalized_domain)
            ),
        )

        if score < threshold:
            continue

        matches.append(
            IdentityMatch(
                entity_type="account",
                entity_id=str(account["id"]),
                method="fuzzy",
                confidence=round(score, 4),
                rationale={
                    "signal": "name_and_domain" if domain_match else "name_similarity",
                    "name_score": str(round(name_score, 4)),
                    "domain_match": str(domain_match),
                },
            )
        )

    return sorted(
        matches,
        key=lambda match: match.confidence,
        reverse=True,
    )


def fuzzy_person_candidates(
    name: str,
    persons: list[dict[str, Any]],
    threshold: float = 0.85,
) -> list[IdentityMatch]:
    """Rank person candidates using normalized name similarity."""
    if not 0 <= threshold <= 1:
        raise ValueError("threshold must be between 0 and 1")

    matches = []

    for person in persons:
        person_name = person.get("name") or ""
        score = name_similarity(name, person_name)

        if score < threshold:
            continue

        matches.append(
            IdentityMatch(
                entity_type="person",
                entity_id=str(person["id"]),
                method="fuzzy",
                confidence=round(score, 4),
                rationale={
                    "signal": "name_similarity",
                    "name_score": str(round(score, 4)),
                },
            )
        )

    return sorted(
        matches,
        key=lambda match: match.confidence,
        reverse=True,
    )
