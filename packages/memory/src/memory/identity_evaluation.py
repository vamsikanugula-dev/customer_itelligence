"""Gold-dataset evaluation for identity resolution stages."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memory.identity import (
    email_domain,
    is_public_email_domain,
    name_similarity,
    normalize_email,
)
from memory.identity_llm import (
    AdjudicationCandidate,
    AdjudicationEvidence,
    AdjudicationRequest,
    AdjudicationResult,
    IdentityAdjudicator,
    LLMGatewayConfig,
    build_adjudication_request_key,
    validate_adjudication_result,
)
from memory.identity_policy import (
    AUTO_LINK_TARGET_PRECISION,
    IdentityPolicy,
    account_fuzzy_score,
)
from memory.identity_resolution import (
    ResolutionPlan,
    apply_policy,
    plan_account_resolution,
    plan_person_resolution,
)

RESOLVER_VERSION = "identity-v1"


class OfflineHeuristicAdjudicator:
    """Deterministic offline stand-in for the gateway LLM in evaluations."""

    model = "offline-heuristic-v1"

    def adjudicate(self, request: AdjudicationRequest) -> AdjudicationResult:
        evidence = request.evidence
        evidence_name = evidence.name or evidence.alias_value or ""
        explicit_domain = (
            evidence.domain.strip().casefold() or None if evidence.domain else None
        )
        lookup_domain = email_domain(evidence.email) if evidence.email else None
        if lookup_domain is None:
            lookup_domain = explicit_domain
        has_domain = bool(lookup_domain and not is_public_email_domain(lookup_domain))

        scored: list[tuple[float, str]] = []
        for candidate in request.candidates:
            details = candidate.details
            candidate_name = str(details.get("name") or "")

            if evidence.entity_type == "account":
                name_score = (
                    name_similarity(evidence_name, candidate_name)
                    if evidence_name
                    else 0.0
                )
                candidate_domain = details.get("domain")
                domain_match = bool(
                    has_domain
                    and candidate_domain
                    and str(candidate_domain).strip().casefold() == lookup_domain
                )
                if candidate.signal == "co_occurrence_person_account":
                    score = max(
                        name_score,
                        account_fuzzy_score(
                            name_score=name_score,
                            domain_match=domain_match,
                            has_domain=has_domain,
                        ),
                    )
                else:
                    score = account_fuzzy_score(
                        name_score=name_score,
                        domain_match=domain_match,
                        has_domain=has_domain,
                    )
            else:
                candidate_email = details.get("email")
                email_match = bool(
                    evidence.email
                    and candidate_email
                    and normalize_email(str(candidate_email))
                    == normalize_email(evidence.email)
                )
                name_score = (
                    name_similarity(evidence_name, candidate_name)
                    if evidence_name
                    else 0.0
                )
                score = max(name_score, 0.95 if email_match else 0.0)

            scored.append((round(score, 4), candidate.entity_id))

        scored.sort(key=lambda item: item[0], reverse=True)

        if not scored or scored[0][0] < 0.78:
            return AdjudicationResult(
                decision="abstain",
                selected_entity_id=None,
                confidence=0.0,
                reason="offline heuristic: weak evidence",
                model=self.model,
            )

        if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.05:
            return AdjudicationResult(
                decision="abstain",
                selected_entity_id=None,
                confidence=scored[0][0],
                reason="offline heuristic: tied candidates",
                model=self.model,
            )

        return AdjudicationResult(
            decision="select",
            selected_entity_id=scored[0][1],
            confidence=min(scored[0][0], 1.0),
            reason="offline heuristic: best candidate match",
            model=self.model,
        )


def load_identity_examples(path: str | Path) -> list[dict[str, Any]]:
    """Load and validate an identity evaluation JSONL dataset."""
    dataset_path = Path(path)
    if not dataset_path.is_file():
        raise FileNotFoundError(f"Dataset not found: {dataset_path}")

    examples: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    with dataset_path.open("r", encoding="utf-8") as file:
        for line_number, line in enumerate(file, start=1):
            if not line.strip():
                continue

            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSON on line {line_number}: {exc.msg}"
                ) from exc

            if not isinstance(record, dict):
                raise ValueError(f"Line {line_number}: record must be an object")

            for field in ("id", "task", "input", "expected"):
                if field not in record:
                    raise ValueError(f"Line {line_number}: missing field {field!r}")

            example_id = record["id"]
            if not isinstance(example_id, str) or not example_id.strip():
                raise ValueError(f"Line {line_number}: invalid id")
            if example_id in seen_ids:
                raise ValueError(f"Line {line_number}: duplicate id")
            if record["task"] != "identity":
                raise ValueError(f"Line {line_number}: task must be 'identity'")
            if not isinstance(record["input"], dict):
                raise ValueError(f"Line {line_number}: input must be an object")
            if not isinstance(record["expected"], dict):
                raise ValueError(f"Line {line_number}: expected must be an object")

            seen_ids.add(example_id)
            examples.append(record)

    if not examples:
        raise ValueError(f"Dataset is empty: {dataset_path}")

    return examples


def _plan_example(
    example: dict[str, Any],
    policy: IdentityPolicy,
) -> ResolutionPlan:
    input_data = example["input"]
    entity_type = input_data["entity_type"]
    evidence = input_data.get("evidence", {})
    accounts = [dict(item) for item in input_data.get("accounts", [])]
    persons = [dict(item) for item in input_data.get("persons", [])]

    crm_id = evidence.get("crm_id")
    email = evidence.get("email")
    alias_type = evidence.get("alias_type")
    alias_value = evidence.get("alias_value")
    name = evidence.get("name")
    domain = evidence.get("domain")

    normalized_crm_id = crm_id.strip() if crm_id else None
    normalized_email = normalize_email(email) if email and email.strip() else None
    normalized_domain = domain.strip().casefold() if domain and domain.strip() else None
    normalized_alias_type = alias_type.strip() if alias_type else None
    normalized_alias_value = alias_value.strip() if alias_value else None

    if entity_type == "account":
        crm_account = next(
            (
                account
                for account in accounts
                if normalized_crm_id and account.get("crm_id") == normalized_crm_id
            ),
            None,
        )
        lookup_domain = email_domain(normalized_email) if normalized_email else None
        if lookup_domain is None:
            lookup_domain = normalized_domain
        domain_matches = [
            account
            for account in accounts
            if lookup_domain
            and not is_public_email_domain(lookup_domain)
            and account.get("domain")
            and str(account["domain"]).strip().casefold() == lookup_domain
        ]
        person_email_matches = [
            person
            for person in persons
            if normalized_email
            and person.get("email")
            and normalize_email(str(person["email"])) == normalized_email
        ]
        accounts_by_id = {str(account["id"]): account for account in accounts}
        plan = plan_account_resolution(
            crm_id=crm_id,
            email=email,
            name=name,
            domain=domain,
            crm_account=crm_account,
            domain_matches=domain_matches,
            directory_accounts=accounts,
            person_email_matches=person_email_matches,
            accounts_by_id=accounts_by_id,
        )
    else:
        email_matches = [
            person
            for person in persons
            if normalized_email
            and person.get("email")
            and normalize_email(str(person["email"])) == normalized_email
        ]
        alias_matches: list[dict[str, Any]] = []
        if normalized_alias_type and normalized_alias_value:
            for person in persons:
                for alias in person.get("aliases", []):
                    if (
                        str(alias.get("alias_type", "")).strip()
                        == normalized_alias_type
                        and str(alias.get("alias_value", "")).strip()
                        == normalized_alias_value
                    ):
                        alias_matches.append(
                            {
                                **person,
                                "confidence": float(alias.get("confidence", 1.0)),
                            }
                        )
        plan = plan_person_resolution(
            email=email,
            alias_type=alias_type,
            alias_value=alias_value,
            name=name,
            email_matches=email_matches,
            alias_matches=alias_matches,
            directory_persons=persons,
        )

    return apply_policy(plan, policy)


def _run_adjudication(
    example: dict[str, Any],
    plan: ResolutionPlan,
    adjudicator: IdentityAdjudicator,
) -> tuple[str | None, str | None]:
    """Return (selected_entity_id, error_type) from the adjudicator."""
    evidence_input = example["input"].get("evidence", {})
    candidates = tuple(
        AdjudicationCandidate(
            entity_type=candidate.entity_type,
            entity_id=candidate.entity_id,
            confidence=candidate.confidence,
            signal=candidate.signal,
            details=dict(candidate.details),
        )
        for candidate in plan.candidates
    )
    evidence = AdjudicationEvidence(
        entity_type=example["input"]["entity_type"],
        evidence_id=str(example["id"]),
        crm_id=evidence_input.get("crm_id"),
        email=evidence_input.get("email"),
        alias_type=evidence_input.get("alias_type"),
        alias_value=evidence_input.get("alias_value"),
        name=evidence_input.get("name"),
        domain=evidence_input.get("domain"),
    )
    adjudicator_config = getattr(adjudicator, "config", None)
    model: str | None = None
    max_tokens: int | None = None
    if isinstance(adjudicator_config, LLMGatewayConfig):
        model = adjudicator_config.model
        max_tokens = adjudicator_config.max_tokens
    else:
        raw_model = getattr(adjudicator, "model", None)
        if isinstance(raw_model, str):
            model = raw_model

    request = AdjudicationRequest(
        tenant_id="evaluation-tenant",
        evidence=evidence,
        candidates=candidates,
        request_key=build_adjudication_request_key(
            tenant_id="evaluation-tenant",
            evidence_id=str(example["id"]),
            candidate_ids=[candidate.entity_id for candidate in plan.candidates],
            resolver_version=RESOLVER_VERSION,
            evidence=evidence.as_dict(),
            candidates=[candidate.as_dict() for candidate in candidates],
            model=model,
            max_tokens=max_tokens,
        ),
    )

    try:
        raw_result = adjudicator.adjudicate(request)
        result = validate_adjudication_result(
            raw_result,
            {candidate.entity_id for candidate in plan.candidates},
        )
    except Exception as exc:
        return None, type(exc).__name__

    if result.decision == "select":
        return result.selected_entity_id, None
    return None, "abstained"


@dataclass(frozen=True)
class StageMetrics:
    predictions: int
    auto_linked: int
    precision: float
    recall: float
    f1: float
    prediction_coverage: float
    auto_link_coverage: float
    review_rate: float

    def to_dict(self) -> dict[str, float | int]:
        return {
            "predictions": self.predictions,
            "auto_linked": self.auto_linked,
            "precision": self.precision,
            "recall": self.recall,
            "f1": self.f1,
            "prediction_coverage": self.prediction_coverage,
            "auto_link_coverage": self.auto_link_coverage,
            "review_rate": self.review_rate,
        }


@dataclass(frozen=True)
class IdentityEvaluationReport:
    dataset_path: str
    dataset_size: int
    stages: dict[str, StageMetrics]
    adjudicator: str | None
    target_auto_link_precision: float
    meets_auto_link_precision_target: bool
    examples: list[dict[str, Any]]

    @property
    def auto_link_precision(self) -> float:
        return self.stages["pipeline"].precision

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_path": self.dataset_path,
            "dataset_size": self.dataset_size,
            "adjudicator": self.adjudicator,
            "stages": {
                name: metrics.to_dict() for name, metrics in self.stages.items()
            },
            "auto_link_precision": self.auto_link_precision,
            "auto_link_coverage": (self.stages["pipeline"].auto_link_coverage),
            "review_rate": self.stages["pipeline"].review_rate,
            "target_auto_link_precision": (self.target_auto_link_precision),
            "meets_auto_link_precision_target": (self.meets_auto_link_precision_target),
        }


def _stage_metrics(
    *,
    expected_ids: list[str | None],
    predicted_ids: list[str | None],
    auto_link_flags: list[bool],
) -> StageMetrics:
    total = len(expected_ids)
    true_positives = 0
    false_positives = 0
    false_negatives = 0
    predictions = 0

    for expected, predicted in zip(expected_ids, predicted_ids, strict=True):
        if predicted is not None:
            predictions += 1
            if expected is not None and predicted == expected:
                true_positives += 1
            else:
                false_positives += 1
            if expected is not None and predicted != expected:
                false_negatives += 1
        elif expected is not None:
            false_negatives += 1

    precision = (
        true_positives / (true_positives + false_positives)
        if true_positives + false_positives
        else 0.0
    )
    recall = (
        true_positives / (true_positives + false_negatives)
        if true_positives + false_negatives
        else 1.0
    )
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    auto_linked = sum(1 for flag in auto_link_flags if flag)

    return StageMetrics(
        predictions=predictions,
        auto_linked=auto_linked,
        precision=round(precision, 6),
        recall=round(recall, 6),
        f1=round(f1, 6),
        prediction_coverage=round(predictions / total, 6),
        auto_link_coverage=round(auto_linked / total, 6),
        review_rate=round((total - auto_linked) / total, 6),
    )


def evaluate_identity_dataset(
    dataset_path: str | Path,
    adjudicator: IdentityAdjudicator | None = None,
    policy: IdentityPolicy | None = None,
) -> IdentityEvaluationReport:
    """Evaluate deterministic, fuzzy, LLM, and pipeline stages separately."""
    active_policy = policy or IdentityPolicy()
    examples = load_identity_examples(dataset_path)

    expected_ids: list[str | None] = []
    deterministic_predictions: list[str | None] = []
    fuzzy_predictions: list[str | None] = []
    llm_predictions: list[str | None] = []
    pipeline_predictions: list[str | None] = []

    deterministic_auto: list[bool] = []
    fuzzy_auto: list[bool] = []
    llm_auto: list[bool] = []
    pipeline_auto: list[bool] = []

    results: list[dict[str, Any]] = []

    for example in examples:
        expected = example["expected"]
        expected_id = expected.get("entity_id")
        expected_ids.append(expected_id)

        plan = _plan_example(example, active_policy)

        deterministic_prediction: str | None = None
        if plan.outcome == "linked":
            deterministic_prediction = plan.entity_id
        elif plan.method == "deterministic" and len(plan.candidates) == 1:
            deterministic_prediction = plan.candidates[0].entity_id
        deterministic_predictions.append(deterministic_prediction)

        fuzzy_prediction: str | None = None
        if plan.method == "fuzzy" and plan.candidates:
            fuzzy_prediction = plan.candidates[0].entity_id
        fuzzy_predictions.append(fuzzy_prediction)

        llm_prediction: str | None = None
        adjudication_error: str | None = None
        if adjudicator is not None and plan.candidates:
            llm_prediction, adjudication_error = _run_adjudication(
                example,
                plan,
                adjudicator,
            )
        llm_predictions.append(llm_prediction)

        pipeline_linked = plan.outcome == "linked"
        pipeline_predictions.append(plan.entity_id if pipeline_linked else None)

        deterministic_auto.append(pipeline_linked)
        fuzzy_auto.append(False)
        llm_auto.append(False)
        pipeline_auto.append(pipeline_linked)

        results.append(
            {
                "id": example["id"],
                "category": example.get("metadata", {}).get("category"),
                "expected": expected,
                "plan_outcome": plan.outcome,
                "plan_method": plan.method,
                "candidate_count": len(plan.candidates),
                "deterministic_prediction": deterministic_prediction,
                "fuzzy_prediction": fuzzy_prediction,
                "llm_prediction": llm_prediction,
                "adjudication_error": adjudication_error,
                "pipeline_prediction": (plan.entity_id if pipeline_linked else None),
            }
        )

    stages = {
        "deterministic": _stage_metrics(
            expected_ids=expected_ids,
            predicted_ids=deterministic_predictions,
            auto_link_flags=deterministic_auto,
        ),
        "fuzzy": _stage_metrics(
            expected_ids=expected_ids,
            predicted_ids=fuzzy_predictions,
            auto_link_flags=fuzzy_auto,
        ),
        "llm": _stage_metrics(
            expected_ids=expected_ids,
            predicted_ids=llm_predictions,
            auto_link_flags=llm_auto,
        ),
        "pipeline": _stage_metrics(
            expected_ids=expected_ids,
            predicted_ids=pipeline_predictions,
            auto_link_flags=pipeline_auto,
        ),
    }

    matches_target = stages["pipeline"].precision >= AUTO_LINK_TARGET_PRECISION

    return IdentityEvaluationReport(
        dataset_path=str(dataset_path),
        dataset_size=len(examples),
        stages=stages,
        adjudicator=(type(adjudicator).__name__ if adjudicator is not None else None),
        target_auto_link_precision=AUTO_LINK_TARGET_PRECISION,
        meets_auto_link_precision_target=matches_target,
        examples=results,
    )
