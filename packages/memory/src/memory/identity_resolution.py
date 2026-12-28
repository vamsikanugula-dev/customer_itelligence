"""Pure identity resolution planning shared by the service and evaluation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from memory.identity import (
    IdentityMatch,
    email_domain,
    fuzzy_account_candidates,
    fuzzy_person_candidates,
    is_public_email_domain,
    normalize_email,
)
from memory.identity_policy import (
    ACCOUNT_DOMAIN_WEIGHT,
    ACCOUNT_NAME_WEIGHT,
    IdentityPolicy,
)

EntityType = Literal["account", "person"]
ResolutionMethod = Literal["deterministic", "fuzzy"]
ResolutionOutcome = Literal["linked", "review"]


@dataclass(frozen=True, slots=True)
class CandidateEntity:
    """One explainable candidate in a review case."""

    entity_type: EntityType
    entity_id: str
    confidence: float
    method: ResolutionMethod
    signal: str
    rationale: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)

    def review_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "confidence": self.confidence,
            "signal": self.signal,
        }
        if self.details:
            payload["details"] = dict(self.details)
        return payload

    def prompt_dict(self) -> dict[str, Any]:
        return {
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "confidence": self.confidence,
            "signal": self.signal,
            "details": dict(self.details),
        }


@dataclass(frozen=True, slots=True)
class ResolutionPlan:
    """Result of deterministic and fuzzy candidate planning."""

    entity_type: EntityType
    outcome: ResolutionOutcome
    method: ResolutionMethod
    entity_id: str | None
    confidence: float
    signal: str | None
    resolution_reason: str
    review_reason: str
    rationale: dict[str, Any]
    candidates: tuple[CandidateEntity, ...] = ()


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _person_details(person: dict[str, Any]) -> dict[str, Any]:
    details = {}
    for key in ("name", "email", "role", "account_id"):
        value = person.get(key)
        if value is not None:
            details[key] = str(value)
    return details


def _account_details(account: dict[str, Any]) -> dict[str, Any]:
    details = {}
    for key in ("name", "domain", "crm_id"):
        value = account.get(key)
        if value is not None:
            details[key] = str(value)
    return details


def _fuzzy_candidate_details(
    match: IdentityMatch,
    lookup: dict[str, dict[str, Any]],
    details_builder: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    record = lookup.get(match.entity_id)
    if record is None:
        return {}
    return details_builder(record)


def plan_person_resolution(
    *,
    email: str | None,
    alias_type: str | None,
    alias_value: str | None,
    name: str | None,
    email_matches: list[dict[str, Any]],
    alias_matches: list[dict[str, Any]],
    directory_persons: list[dict[str, Any]] | None = None,
    load_directory_persons: (Callable[[], list[dict[str, Any]]] | None) = None,
) -> ResolutionPlan:
    """Plan person resolution from deterministic and fuzzy signals."""
    cleaned_email = _clean(email)
    normalized_email = (
        normalize_email(cleaned_email) if cleaned_email is not None else None
    )
    normalized_alias_type = _clean(alias_type)
    normalized_alias_value = _clean(alias_value)
    normalized_name = _clean(name)

    matches_by_id: dict[str, CandidateEntity] = {}

    if normalized_email:
        for person in email_matches:
            person_id = str(person["id"])
            matches_by_id[person_id] = CandidateEntity(
                entity_type="person",
                entity_id=person_id,
                confidence=1.0,
                method="deterministic",
                signal="exact_email",
                rationale={"signal": "exact_email"},
                details=_person_details(person),
            )

    if normalized_alias_type and normalized_alias_value:
        for person in alias_matches:
            person_id = str(person["id"])
            if person_id in matches_by_id:
                continue

            confidence = float(person["confidence"])
            if confidence >= 0.85:
                matches_by_id[person_id] = CandidateEntity(
                    entity_type="person",
                    entity_id=person_id,
                    confidence=confidence,
                    method="deterministic",
                    signal="exact_person_alias",
                    rationale={"signal": "exact_person_alias"},
                    details=_person_details(person),
                )

    matches = list(matches_by_id.values())

    if len(matches) == 1:
        match = matches[0]
        return ResolutionPlan(
            entity_type="person",
            outcome="linked",
            method="deterministic",
            entity_id=match.entity_id,
            confidence=match.confidence,
            signal=match.signal,
            resolution_reason=match.signal,
            review_reason="",
            rationale=dict(match.rationale),
            candidates=(),
        )

    if not matches and normalized_name:
        persons = directory_persons
        if persons is None and load_directory_persons is not None:
            persons = load_directory_persons()
        if persons is None:
            persons = []

        fuzzy_matches = fuzzy_person_candidates(
            name=normalized_name,
            persons=persons,
        )

        if fuzzy_matches:
            lookup = {str(person["id"]): person for person in persons}
            candidates = tuple(
                CandidateEntity(
                    entity_type="person",
                    entity_id=match.entity_id,
                    confidence=match.confidence,
                    method="fuzzy",
                    signal=match.rationale.get("signal", "name_similarity"),
                    rationale=dict(match.rationale),
                    details=_fuzzy_candidate_details(
                        match,
                        lookup,
                        _person_details,
                    ),
                )
                for match in fuzzy_matches
            )

            return ResolutionPlan(
                entity_type="person",
                outcome="review",
                method="fuzzy",
                entity_id=None,
                confidence=candidates[0].confidence,
                signal=None,
                resolution_reason="fuzzy_candidates_require_review",
                review_reason="Fuzzy person candidates require manual review",
                rationale={
                    "reason": "fuzzy_candidates_require_review",
                    "candidate_count": len(candidates),
                    "weights": {"name_similarity": 1.0},
                },
                candidates=candidates,
            )

    reason = "no_person_match" if not matches else "multiple_person_matches"
    review_reason = (
        "No person matches the supplied identifiers"
        if not matches
        else "Multiple people match the supplied identifiers"
    )

    if not matches and normalized_name:
        # Fuzzy matching was attempted and produced no candidates.
        review_reason = "No person matches the supplied identifiers"

    candidates = tuple(matches)
    return ResolutionPlan(
        entity_type="person",
        outcome="review",
        method="deterministic",
        entity_id=None,
        confidence=(
            max(candidate.confidence for candidate in candidates) if candidates else 0.0
        ),
        signal=None,
        resolution_reason=reason,
        review_reason=review_reason,
        rationale={
            "reason": reason,
            "candidate_count": len(candidates),
        },
        candidates=candidates,
    )


def plan_account_resolution(
    *,
    crm_id: str | None,
    email: str | None,
    name: str | None,
    domain: str | None,
    crm_account: dict[str, Any] | None,
    domain_matches: list[dict[str, Any]],
    person_email_matches: list[dict[str, Any]],
    accounts_by_id: dict[str, dict[str, Any]],
    directory_accounts: list[dict[str, Any]] | None = None,
    load_directory_accounts: (Callable[[], list[dict[str, Any]]] | None) = None,
) -> ResolutionPlan:
    """Plan account resolution with CRM ID and exact domain priority."""
    normalized_crm_id = _clean(crm_id)
    cleaned_email = _clean(email)
    normalized_email = (
        normalize_email(cleaned_email) if cleaned_email is not None else None
    )
    normalized_name = _clean(name)
    cleaned_domain = _clean(domain)
    normalized_domain = (
        cleaned_domain.casefold() if cleaned_domain is not None else None
    )

    if normalized_crm_id:
        if crm_account is not None:
            return ResolutionPlan(
                entity_type="account",
                outcome="linked",
                method="deterministic",
                entity_id=str(crm_account["id"]),
                confidence=1.0,
                signal="exact_crm_id",
                resolution_reason="exact_crm_id_match",
                review_reason="",
                rationale={
                    "reason": "exact_crm_id_match",
                    "crm_id": normalized_crm_id,
                },
                candidates=(),
            )

        # Unknown supplied CRM IDs never fall back to fuzzy matching.
        return ResolutionPlan(
            entity_type="account",
            outcome="review",
            method="deterministic",
            entity_id=None,
            confidence=0.0,
            signal=None,
            resolution_reason="no_crm_id_match",
            review_reason="No account matches the supplied CRM ID",
            rationale={
                "reason": "no_crm_id_match",
                "crm_id": normalized_crm_id,
                "domain": normalized_domain,
                "name": normalized_name,
                "candidate_count": 0,
            },
            candidates=(),
        )

    lookup_domain: str | None = None
    resolution_reason: str | None = None
    review_reason: str | None = None

    if normalized_email or normalized_domain:
        lookup_domain = email_domain(normalized_email) if normalized_email else None
        if lookup_domain is None:
            lookup_domain = normalized_domain

        if lookup_domain is None:
            resolution_reason = "invalid_email_domain"
            review_reason = "The supplied email address has an invalid domain"

        elif is_public_email_domain(lookup_domain):
            resolution_reason = "public_email_domain"
            review_reason = "Public email domains cannot identify an account"

        else:
            if len(domain_matches) == 1:
                account = domain_matches[0]
                return ResolutionPlan(
                    entity_type="account",
                    outcome="linked",
                    method="deterministic",
                    entity_id=str(account["id"]),
                    confidence=1.0,
                    signal="unique_corporate_email_domain",
                    resolution_reason="unique_corporate_email_domain",
                    review_reason="",
                    rationale={
                        "reason": "unique_corporate_email_domain",
                        "domain": lookup_domain,
                    },
                    candidates=(),
                )

            if len(domain_matches) > 1:
                candidates = tuple(
                    CandidateEntity(
                        entity_type="account",
                        entity_id=str(item["id"]),
                        confidence=0.0,
                        method="deterministic",
                        signal="ambiguous_corporate_domain",
                        rationale={
                            "signal": "ambiguous_corporate_domain",
                            "domain": lookup_domain,
                        },
                        details=_account_details(item),
                    )
                    for item in domain_matches
                )

                return ResolutionPlan(
                    entity_type="account",
                    outcome="review",
                    method="deterministic",
                    entity_id=None,
                    confidence=0.0,
                    signal=None,
                    resolution_reason="ambiguous_corporate_domain",
                    review_reason=(
                        "Multiple accounts match the corporate email domain"
                    ),
                    rationale={
                        "reason": "ambiguous_corporate_domain",
                        "crm_id": None,
                        "domain": lookup_domain,
                        "name": normalized_name,
                        "candidate_count": len(candidates),
                    },
                    candidates=candidates,
                )

            resolution_reason = "no_corporate_domain_match"
            review_reason = "No account matches the corporate email domain"

    # Co-occurrence signal: a CRM contact belongs to one account.
    if normalized_email and person_email_matches:
        co_occurrence_accounts: dict[str, dict[str, Any]] = {}
        for person in person_email_matches:
            account_id = person.get("account_id")
            if account_id is None:
                continue
            match_account = accounts_by_id.get(str(account_id))
            if match_account is not None:
                co_occurrence_accounts[str(account_id)] = match_account

        if co_occurrence_accounts:
            candidates = tuple(
                CandidateEntity(
                    entity_type="account",
                    entity_id=account_id,
                    confidence=0.90,
                    method="deterministic",
                    signal="co_occurrence_person_account",
                    rationale={
                        "signal": "co_occurrence_person_account",
                        "person_count": len(person_email_matches),
                    },
                    details=_account_details(account),
                )
                for account_id, account in sorted(co_occurrence_accounts.items())
            )

            return ResolutionPlan(
                entity_type="account",
                outcome="review",
                method="deterministic",
                entity_id=None,
                confidence=0.90,
                signal=None,
                resolution_reason="co_occurrence_person_account",
                review_reason=(
                    "Co-occurrence person-account association requires manual review"
                ),
                rationale={
                    "reason": "co_occurrence_person_account",
                    "crm_id": None,
                    "domain": lookup_domain or normalized_domain,
                    "name": normalized_name,
                    "candidate_count": len(candidates),
                },
                candidates=candidates,
            )

    if normalized_name:
        fuzzy_domain = (
            lookup_domain
            if lookup_domain and not is_public_email_domain(lookup_domain)
            else None
        )
        accounts = directory_accounts
        if accounts is None and load_directory_accounts is not None:
            accounts = load_directory_accounts()
        if accounts is None:
            accounts = []

        fuzzy_matches = fuzzy_account_candidates(
            name=normalized_name,
            domain=fuzzy_domain,
            accounts=accounts,
        )

        if fuzzy_matches:
            lookup = {str(account["id"]): account for account in accounts}
            candidates = tuple(
                CandidateEntity(
                    entity_type="account",
                    entity_id=match.entity_id,
                    confidence=match.confidence,
                    method="fuzzy",
                    signal=match.rationale.get("signal", "name_similarity"),
                    rationale=dict(match.rationale),
                    details=_fuzzy_candidate_details(
                        match,
                        lookup,
                        _account_details,
                    ),
                )
                for match in fuzzy_matches
            )

            return ResolutionPlan(
                entity_type="account",
                outcome="review",
                method="fuzzy",
                entity_id=None,
                confidence=candidates[0].confidence,
                signal=None,
                resolution_reason="fuzzy_candidates_require_review",
                review_reason="Fuzzy account candidates require manual review",
                rationale={
                    "reason": "fuzzy_candidates_require_review",
                    "crm_id": None,
                    "domain": lookup_domain or normalized_domain,
                    "name": normalized_name,
                    "candidate_count": len(candidates),
                    "weights": (
                        {
                            "name_similarity": ACCOUNT_NAME_WEIGHT,
                            "domain_match": ACCOUNT_DOMAIN_WEIGHT,
                        }
                        if fuzzy_domain
                        else {"name_similarity": 1.0}
                    ),
                },
                candidates=candidates,
            )

    return ResolutionPlan(
        entity_type="account",
        outcome="review",
        method="deterministic",
        entity_id=None,
        confidence=0.0,
        signal=None,
        resolution_reason=resolution_reason or "no_account_match",
        review_reason=review_reason or "Account could not be resolved",
        rationale={
            "reason": resolution_reason or "no_account_match",
            "crm_id": normalized_crm_id,
            "domain": lookup_domain or normalized_domain,
            "name": normalized_name,
            "candidate_count": 0,
        },
        candidates=(),
    )


def apply_policy(
    plan: ResolutionPlan,
    policy: IdentityPolicy,
) -> ResolutionPlan:
    """Downgrade a planned link to review when policy does not allow it."""
    if plan.outcome != "linked" or plan.entity_id is None:
        return plan

    allowed = policy.auto_link_allowed(
        method=plan.method,
        confidence=plan.confidence,
        signal=plan.signal,
    )

    if allowed:
        return plan

    candidate = CandidateEntity(
        entity_type=plan.entity_type,
        entity_id=plan.entity_id,
        confidence=plan.confidence,
        method=plan.method,
        signal=plan.signal or "unknown",
        rationale=dict(plan.rationale),
    )

    return ResolutionPlan(
        entity_type=plan.entity_type,
        outcome="review",
        method=plan.method,
        entity_id=None,
        confidence=plan.confidence,
        signal=None,
        resolution_reason="policy_requires_review",
        review_reason="Confidence policy requires manual review",
        rationale={
            **plan.rationale,
            "reason": "policy_requires_review",
            "original_reason": plan.resolution_reason,
            "policy": policy.explain(
                method=plan.method,
                confidence=plan.confidence,
                signal=plan.signal,
            ),
        },
        candidates=(candidate,),
    )
