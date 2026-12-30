"""Task 7 ticket extraction, support, relevance, and annotation evaluation."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .calibration import calibrate_judge
from .gates import evaluate_gates
from .metrics import claim_recall
from .stats import (
    cohen_kappa,
    one_sided_lower_bound,
    paired_difference_interval,
)

CLAIM_FIELDS = (
    "claim_type",
    "statement",
    "asserted_by",
    "polarity",
    "modality",
    "quote",
)


def support_status_is_supported(claim: dict[str, Any]) -> bool:
    return str(claim.get("support_status") or "supported") == "supported"


def _claim_quote(claim: dict[str, Any]) -> str:
    spans = claim.get("spans")
    if isinstance(spans, list) and spans:
        first = spans[0]
        if isinstance(first, dict):
            return str(first.get("quote") or "")
    return str(claim.get("quote") or "")


def verify_exact_quotes(
    source_text: str,
    claims: list[dict[str, Any]],
) -> dict[str, Any]:
    """Code-enforced exact quote check for stored claims (no fuzzy match)."""

    violations: list[dict[str, Any]] = []
    total = 0
    verified = 0
    for index, claim in enumerate(claims):
        spans = claim.get("spans")
        if not isinstance(spans, list) or not spans:
            total += 1
            violations.append({"claim_index": index, "reason": "missing_span"})
            continue
        for span_index, span in enumerate(spans):
            if not isinstance(span, dict):
                total += 1
                violations.append(
                    {
                        "claim_index": index,
                        "span_index": span_index,
                        "reason": "invalid_span",
                    }
                )
                continue
            total += 1
            quote = span.get("quote")
            if not isinstance(quote, str) or not quote:
                violations.append(
                    {
                        "claim_index": index,
                        "span_index": span_index,
                        "reason": "empty_quote",
                    }
                )
                continue
            start = span.get("char_start")
            end = span.get("char_end")
            if isinstance(start, int) and isinstance(end, int):
                if not (
                    0 <= start < end <= len(source_text)
                    and source_text[start:end] == quote
                ):
                    violations.append(
                        {
                            "claim_index": index,
                            "span_index": span_index,
                            "reason": "offset_mismatch",
                            "quote": quote[:120],
                        }
                    )
                    continue
            elif quote not in source_text:
                violations.append(
                    {
                        "claim_index": index,
                        "span_index": span_index,
                        "reason": "not_exact_substring",
                        "quote": quote[:120],
                    }
                )
                continue
            verified += 1
    rate = (verified / total) if total else 1.0
    return {
        "rate": rate,
        "verified": verified,
        "total": total,
        "violations": violations,
    }


def _field_accuracy(
    expected_claims: list[dict[str, Any]],
    predicted_claims: list[dict[str, Any]],
) -> tuple[float, dict[str, float]]:
    if not expected_claims and not predicted_claims:
        return 1.0, {}
    correct = 0
    total = 0
    by_field: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for index in range(max(len(expected_claims), len(predicted_claims))):
        expected = expected_claims[index] if index < len(expected_claims) else {}
        predicted = predicted_claims[index] if index < len(predicted_claims) else {}
        for field in CLAIM_FIELDS:
            expected_value = (
                _claim_quote(expected) if field == "quote" else expected.get(field)
            )
            predicted_value = (
                _claim_quote(predicted) if field == "quote" else predicted.get(field)
            )
            total += 1
            matched = expected_value == predicted_value
            if matched:
                correct += 1
                by_field[field][0] += 1
            by_field[field][1] += 1
    return (
        correct / total if total else 0.0,
        {
            field: round(values[0] / values[1], 4)
            for field, values in sorted(by_field.items())
            if values[1]
        },
    )


def _relevance_metrics(
    examples: list[dict[str, Any]],
) -> dict[str, Any]:
    by_source: dict[str, dict[str, int]] = {}
    for example in examples:
        source = str(example.get("metadata", {}).get("source") or "unknown")
        expected = str(example.get("expected", {}).get("relevance") or "feedback")
        predicted = str(example.get("predicted_relevance") or "noise")
        bucket = by_source.setdefault(source, {"tp": 0, "fp": 0, "fn": 0, "items": 0})
        bucket["items"] += 1
        if expected == "feedback" and predicted == "feedback":
            bucket["tp"] += 1
        elif predicted == "feedback":
            bucket["fp"] += 1
        elif expected == "feedback":
            bucket["fn"] += 1

    def ratio(bucket: dict[str, int]) -> dict[str, float]:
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

    total = {
        "tp": sum(b["tp"] for b in by_source.values()),
        "fp": sum(b["fp"] for b in by_source.values()),
        "fn": sum(b["fn"] for b in by_source.values()),
        "items": sum(b["items"] for b in by_source.values()),
    }
    return {
        "overall": ratio(total),
        "per_source": {
            source: ratio(bucket) for source, bucket in sorted(by_source.items())
        },
    }


def _length_bucket(length: int) -> str:
    if length < 200:
        return "short"
    if length <= 800:
        return "medium"
    return "long"


def _slice_values(metadata: dict[str, Any], source_text: str) -> dict[str, str]:
    return {
        "source": str(metadata.get("source") or "unknown"),
        "language": str(metadata.get("language") or "unknown"),
        "segment": str(metadata.get("segment") or "unknown"),
        "length": _length_bucket(len(source_text)),
    }


def evaluate_ticket_predictions(
    examples: list[dict[str, Any]],
    predictions: dict[str, dict[str, Any]],
    *,
    baseline_item_support: dict[str, bool] | None = None,
    baseline_claim_recall: float | None = None,
) -> dict[str, Any]:
    """Compute extraction/support/relevance metrics and fail-closed gates.

    Each example has ``input``, ``expected``, ``metadata``. Each prediction
    has ``relevance`` and ``claims`` (claims contain evidence.claim.v2 spans).
    """

    evaluated: list[dict[str, Any]] = []
    expected_all: list[dict[str, Any]] = []
    predicted_all: list[dict[str, Any]] = []
    support_human: list[bool] = []
    support_judge: list[bool] = []
    support_detail: list[dict[str, Any]] = []
    field_totals: list[float] = []
    field_by_field: dict[str, list[float]] = defaultdict(list)
    quote_violations: list[dict[str, Any]] = []
    quote_total = 0
    quote_verified = 0
    candidate_item_support: list[bool] = []
    baseline_pairs: list[bool] = []
    recall_values: list[float] = []
    matched_stored = 0
    stored_total = 0
    annotator_a: list[str] = []
    annotator_b: list[str] = []
    slice_support: dict[str, dict[str, list[bool]]] = defaultdict(
        lambda: defaultdict(list)
    )
    claims_per_item: list[int] = []
    item_support: dict[str, bool] = {}

    for example in examples:
        example_id = str(example["id"])
        input_data = example["input"]
        expected = example["expected"] or {}
        metadata = example.get("metadata") or {}
        source_text = str(input_data.get("text") or "")
        prediction = predictions.get(example_id) or {
            "relevance": "noise",
            "claims": [],
        }
        expected_claims = list(expected.get("claims") or [])
        predicted_claims = [
            claim
            for claim in (prediction.get("claims") or [])
            if isinstance(claim, dict)
        ]
        stored_claims = [
            claim
            for claim in predicted_claims
            if claim.get("support_status", "supported") in ("supported", "partial")
        ]
        claims_per_item.append(len(stored_claims))
        example_slices = _slice_values(metadata, source_text)

        quote_result = verify_exact_quotes(source_text, stored_claims)
        quote_total += quote_result["total"]
        quote_verified += quote_result["verified"]
        for violation in quote_result["violations"]:
            quote_violations.append({"example_id": example_id, **violation})

        field_score, per_field = _field_accuracy(expected_claims, predicted_claims)
        field_totals.append(field_score)
        for field, score in per_field.items():
            field_by_field[field].append(score)
        recall = claim_recall(expected_claims, stored_claims)
        recall_values.append(recall)
        expected_keys = {
            (item.get("claim_type"), item.get("statement"))
            for item in expected_claims
            if isinstance(item, dict)
        }
        stored_keys = {
            (item.get("claim_type"), item.get("statement"))
            for item in stored_claims
            if isinstance(item, dict)
        }
        stored_total += len(stored_claims)
        matched_stored += len(expected_keys & stored_keys)
        for claim in expected_claims:
            expected_all.append(claim)
        for claim in predicted_claims:
            predicted_all.append(claim)
        expected_relevance = str(expected.get("relevance") or "feedback")

        expected_support_status = str(
            expected.get("support_status")
            or metadata.get("human_support")
            or (
                expected_claims[0].get("support_status")
                if expected_claims
                else "supported"
            )
            or "supported"
        )
        if expected_claims:
            claim_outcomes: list[bool] = []
            for claim in stored_claims:
                status = str(claim.get("support_status") or "supported")
                # Only a prediction aligned to a labelled gold claim with
                # matching verified evidence inherits that human support label.
                matched_gold = next(
                    (
                        gold
                        for gold in expected_claims
                        if isinstance(gold, dict)
                        and gold.get("claim_type") == claim.get("claim_type")
                        and gold.get("statement") == claim.get("statement")
                    ),
                    None,
                )
                claim_human_supported = False
                if matched_gold is not None:
                    predicted_quote = _claim_quote(claim).strip()
                    gold_quote = _claim_quote(matched_gold).strip()
                    if predicted_quote and predicted_quote == gold_quote:
                        claim_support_status = str(
                            matched_gold.get("support_status")
                            or expected_support_status
                        )
                        claim_human_supported = claim_support_status == "supported"
                claim_outcomes.append(claim_human_supported)
                support_detail.append(
                    {
                        "example_id": example_id,
                        "status": status,
                        "human_supported": claim_human_supported,
                    }
                )
                support_human.append(claim_human_supported)
                support_judge.append(status == "supported")
                for dimension, value in example_slices.items():
                    slice_support[dimension][value].append(claim_human_supported)
            support_success = bool(stored_claims) and all(claim_outcomes)
            candidate_item_support.append(support_success)
            item_support[example_id] = support_success
            if baseline_item_support is not None:
                baseline_pairs.append(
                    bool(baseline_item_support.get(example_id, False))
                )
        else:
            # Claims emitted for noise examples are unsupported additions and
            # must enter the support denominator and failure list.
            if stored_claims:
                for claim in stored_claims:
                    status = str(claim.get("support_status") or "supported")
                    support_detail.append(
                        {
                            "example_id": example_id,
                            "status": status,
                            "human_supported": False,
                        }
                    )
                    support_human.append(False)
                    support_judge.append(status == "supported")
                    for dimension, value in example_slices.items():
                        slice_support[dimension][value].append(False)
            candidate_item_support.append(False)
            item_support[example_id] = False
            if baseline_item_support is not None:
                baseline_pairs.append(
                    bool(baseline_item_support.get(example_id, False))
                )

        if isinstance(metadata.get("annotator_a"), str) and isinstance(
            metadata.get("annotator_b"), str
        ):
            annotator_a.append(metadata["annotator_a"])
            annotator_b.append(metadata["annotator_b"])
        evaluated.append(
            {
                "id": example_id,
                "source": metadata.get("source"),
                "expected_relevance": expected_relevance,
                "predicted_relevance": prediction.get("relevance"),
                "expected_claims": expected_claims,
                "predicted_claims": predicted_claims,
                "stored_claims": stored_claims,
                "field_accuracy": round(field_score, 4),
                "claim_recall": round(recall, 4),
                "quote_check": quote_result,
            }
        )

    stored_support_successes = 0
    stored_support_total = 0
    failed_slices: list[dict[str, Any]] = []
    for detail in support_detail:
        stored_support_total += 1
        if detail["human_supported"]:
            stored_support_successes += 1
        else:
            failed_slices.append(detail)
    support_rate = (
        stored_support_successes / stored_support_total if stored_support_total else 0.0
    )
    support_lower = one_sided_lower_bound(
        stored_support_successes, stored_support_total
    )
    worst_slice: dict[str, Any] | None = None
    slices: dict[str, dict[str, dict[str, Any]]] = {}
    for dimension, values in sorted(slice_support.items()):
        slices[dimension] = {}
        for value, labels in sorted(values.items()):
            rate = sum(labels) / len(labels) if labels else 0.0
            entry = {
                "slice": f"{dimension}:{value}",
                "n": len(labels),
                "support_rate": round(rate, 4),
            }
            slices[dimension][value] = entry
            if worst_slice is None or rate < worst_slice["support_rate"]:
                worst_slice = entry
    exact_quote_rate = quote_verified / quote_total if quote_total else 0.0
    relevance = _relevance_metrics(
        [
            {
                "metadata": example.get("metadata") or {},
                "expected": example.get("expected") or {},
                "predicted_relevance": (predictions.get(str(example["id"])) or {}).get(
                    "relevance", "noise"
                ),
            }
            for example in examples
        ]
    )
    overall_field_accuracy = (
        sum(field_totals) / len(field_totals) if field_totals else 0.0
    )
    claim_recall_value = (
        sum(recall_values) / len(recall_values) if recall_values else 0.0
    )
    stored_claim_precision = matched_stored / stored_total if stored_total else 0.0
    annotation: dict[str, Any]
    if len(annotator_a) >= 30:
        kappa = cohen_kappa(annotator_a, annotator_b)
        annotation = {
            "status": "measured",
            "n": len(annotator_a),
            "kappa": round(kappa, 4),
            "meets_minimum": kappa >= 0.6,
        }
    else:
        annotation = {
            "status": "insufficient double-labelled items",
            "n": len(annotator_a),
            "kappa": None,
            "meets_minimum": False,
        }
    calibration = calibrate_judge(support_human, support_judge).to_dict()

    paired_lower: float | None = None
    paired_detail: dict[str, Any] | None = None
    if baseline_item_support is not None:
        feedback_pairs = [
            (baseline, candidate)
            for baseline, candidate in zip(
                baseline_pairs, candidate_item_support, strict=False
            )
        ]
        if feedback_pairs:
            paired_detail = paired_difference_interval(
                [pair[0] for pair in feedback_pairs],
                [pair[1] for pair in feedback_pairs],
            )
            paired_lower = float(paired_detail["lower"])

    distribution: dict[str, int] = {}
    for count in claims_per_item:
        key = str(count)
        distribution[key] = distribution.get(key, 0) + 1
    flagged_items = [
        str(example["id"])
        for example, count in zip(examples, claims_per_item, strict=True)
        if count > 5
    ]
    errors_by_type: dict[str, int] = {
        "ERR-01": len(quote_violations),
        "ERR-02": sum(
            1
            for claim in predicted_all
            if str(claim.get("support_status") or "supported") == "unsupported"
        ),
        "ERR-03": sum(1 for detail in support_detail if detail["status"] == "partial"),
    }

    gate_result = evaluate_gates(
        kind="extraction",
        n=len(examples),
        support_rate=support_rate,
        support_lower=support_lower,
        paired_diff_lower=paired_lower,
        exact_quote_rate=exact_quote_rate,
    )
    extra_gates = [
        {
            "name": "claim_recall_target",
            "passed": claim_recall_value >= 0.85,
            "detail": f"claim_recall={claim_recall_value:.4f} (target 0.85)",
        },
        {
            "name": "stored_claim_precision",
            "passed": stored_claim_precision >= 0.85,
            "detail": (
                f"stored_claim_precision={stored_claim_precision:.4f} (min 0.85)"
            ),
        },
        {
            "name": "annotator_kappa",
            "passed": bool(annotation["meets_minimum"]),
            "detail": (
                f"kappa={annotation['kappa']} n={annotation['n']} (min 0.60, n >= 30)"
            ),
        },
    ]
    if baseline_claim_recall is not None:
        extra_gates.append(
            {
                "name": "claim_recall_vs_baseline",
                "passed": claim_recall_value >= baseline_claim_recall - 0.03,
                "detail": (
                    f"claim_recall={claim_recall_value:.4f} "
                    f"baseline={baseline_claim_recall:.4f} (max drop 0.03)"
                ),
            }
        )
    gate_result["gates"].extend(extra_gates)
    gate_result["passed"] = all(gate["passed"] for gate in gate_result["gates"])

    return {
        "n": len(examples),
        "item_support": item_support,
        "metrics": {
            "field_accuracy": round(overall_field_accuracy, 4),
            "field_accuracy_by_field": {
                field: round(sum(values) / len(values), 4)
                for field, values in sorted(field_by_field.items())
                if values
            },
            "exact_quote_rate": round(exact_quote_rate, 4),
            "exact_quote_verified": quote_verified,
            "exact_quote_total": quote_total,
            "support_rate": round(support_rate, 4),
            "support_successes": stored_support_successes,
            "support_total": stored_support_total,
            "support_lower_bound_95": round(support_lower, 4),
            "worst_slice": worst_slice,
            "slices": slices,
            "claims_per_item": {
                "distribution": dict(sorted(distribution.items())),
                "max": max(claims_per_item) if claims_per_item else 0,
                "mean": round(sum(claims_per_item) / len(claims_per_item), 4)
                if claims_per_item
                else 0.0,
                "threshold": 5,
                "flagged_items": flagged_items,
                "flagged_count": len(flagged_items),
            },
            "errors_by_type": errors_by_type,
            "claim_recall": round(claim_recall_value, 4),
            "stored_claim_precision": round(stored_claim_precision, 4),
            "relevance": relevance,
            "judge_calibration": calibration,
            "annotator_kappa": annotation,
            "paired_difference": paired_detail,
            "quote_violations": quote_violations[:20],
            "support_failures": failed_slices[:20],
        },
        "gates": gate_result,
        "examples": evaluated,
    }
