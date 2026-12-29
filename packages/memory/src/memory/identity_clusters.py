"""Entity-centric identity evaluation: B-cubed, lower bounds, PR threshold."""

from __future__ import annotations

import json
import random
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

AUTO_LINK_PRECISION_TARGET = 0.98
MIN_AUTO_LINKED_CLAIMS = 313
WORKED_CHECK = {
    "98/100_95_interval": "93.0%-99.8%",
    "one_sided_95_lower_bound_98pct": {
        "0_errors": 149,
        "1_error": 236,
        "2_errors": 313,
    },
}


def one_sided_lower_bound(successes: int, n: int, alpha: float = 0.05) -> float:
    """Exact one-sided 95% lower bound (Clopper-Pearson)."""
    import math

    if n <= 0 or successes <= 0:
        return 0.0
    if successes >= n:
        return float(alpha ** (1.0 / n))

    def betacf(a: float, b: float, x: float) -> float:
        qab, qap, qam = a + b, a + 1.0, a - 1.0
        c, d = 1.0, 1.0 - qab * x / qap
        d = 1.0 / (d if abs(d) > 1e-30 else 1e-30)
        h = d
        for m in range(1, 201):
            m2 = 2 * m
            aa = m * (b - m) * x / ((qam + m2) * (a + m2))
            d = 1.0 / (1.0 + aa * d if abs(1.0 + aa * d) > 1e-30 else 1e-30)
            c = 1.0 + aa / c if abs(1.0 + aa / c) > 1e-30 else 1e-30
            h *= d * c
            aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
            d = 1.0 / (1.0 + aa * d if abs(1.0 + aa * d) > 1e-30 else 1e-30)
            c = 1.0 + aa / c if abs(1.0 + aa / c) > 1e-30 else 1e-30
            delta = d * c
            h *= delta
            if abs(delta - 1.0) < 3e-12:
                break
        return h

    def regularized_beta(a: float, b: float, x: float) -> float:
        if x <= 0.0:
            return 0.0
        if x >= 1.0:
            return 1.0
        bt = math.exp(
            math.lgamma(a + b)
            - math.lgamma(a)
            - math.lgamma(b)
            + a * math.log(x)
            + b * math.log1p(-x)
        )
        if x < (a + 1.0) / (a + b + 2.0):
            return bt * betacf(a, b, x) / a
        return 1.0 - bt * betacf(b, a, 1.0 - x) / b

    a = float(successes)
    b = float(n - successes + 1)
    low, high = 0.0, 1.0
    for _ in range(120):
        mid = (low + high) / 2
        if regularized_beta(a, b, mid) < alpha:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def _clusters(mapping: dict[str, str]) -> dict[str, set[str]]:
    clusters: dict[str, set[str]] = {}
    for mention, cluster in mapping.items():
        clusters.setdefault(cluster, set()).add(mention)
    return clusters


def b_cubed(
    predicted: dict[str, str],
    truth: dict[str, str],
) -> dict[str, float]:
    """B-cubed precision/recall macro-averaged over clusters."""
    mentions = set(truth)
    if not mentions:
        raise ValueError("Truth mapping must contain at least one mention")
    # Keep only truth mentions, copy (never mutate) predicted, and mark truth
    # mentions that have no prediction.
    filtered_predicted = {
        mention: predicted[mention] for mention in mentions if mention in predicted
    }
    for mention in mentions - set(filtered_predicted):
        filtered_predicted[mention] = f"__unpredicted__:{mention}"
    pred_clusters = _clusters(filtered_predicted)
    truth_clusters = _clusters(truth)

    per_mention_precision: dict[str, float] = {}
    per_mention_recall: dict[str, float] = {}
    for mention in mentions:
        pred_set = pred_clusters[filtered_predicted[mention]]
        truth_set = truth_clusters[truth[mention]]
        overlap = len(pred_set & truth_set)
        per_mention_precision[mention] = overlap / len(pred_set)
        per_mention_recall[mention] = overlap / len(truth_set)

    precision_by_cluster = [
        sum(per_mention_precision[m] for m in members) / len(members)
        for members in pred_clusters.values()
    ]
    recall_by_cluster = [
        sum(per_mention_recall[m] for m in members) / len(members)
        for members in truth_clusters.values()
    ]
    precision = sum(precision_by_cluster) / len(precision_by_cluster)
    recall = sum(recall_by_cluster) / len(recall_by_cluster)
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "b_cubed_precision": round(precision, 6),
        "b_cubed_recall": round(recall, 6),
        "b_cubed_f1": round(f1, 6),
        "mention_precision": round(
            sum(per_mention_precision.values()) / len(mentions), 6
        ),
        "mention_recall": round(sum(per_mention_recall.values()) / len(mentions), 6),
    }


def bootstrap_b_cubed_lower_bounds(
    records: Sequence[dict[str, Any]],
    *,
    resamples: int = 2000,
    seed: int = 0,
) -> dict[str, float]:
    """Bootstrap over sampled clusters (records), one-sided 95% lower bound."""
    if not records:
        raise ValueError("At least one sampled cluster record is required")
    rng = random.Random(seed)
    n = len(records)
    precisions: list[float] = []
    recalls: list[float] = []
    for _ in range(resamples):
        predicted: dict[str, str] = {}
        truth: dict[str, str] = {}
        for index in range(n):
            record = records[rng.randrange(n)]
            suffix = f"__b{index}"
            for mention, cluster in record["truth"].items():
                truth[f"{mention}{suffix}"] = f"{cluster}{suffix}"
            for mention, cluster in record["predicted"].items():
                predicted[f"{mention}{suffix}"] = f"{cluster}{suffix}"
        scores = b_cubed(predicted, truth)
        precisions.append(scores["b_cubed_precision"])
        recalls.append(scores["b_cubed_recall"])
    precisions.sort()
    recalls.sort()
    index = max(0, int(0.05 * resamples) - 1)
    return {
        "b_cubed_precision_lower": round(precisions[index], 6),
        "b_cubed_recall_lower": round(recalls[index], 6),
    }


@dataclass(frozen=True)
class ThresholdDecision:
    threshold: float | None
    auto_link_enabled: bool
    precision_lower: float | None
    auto_linked_count: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "threshold": self.threshold,
            "auto_link_enabled": self.auto_link_enabled,
            "precision_lower": self.precision_lower,
            "auto_linked_count": self.auto_linked_count,
            "reason": self.reason,
        }


def choose_auto_link_threshold(
    links: Sequence[dict[str, Any]],
    *,
    target: float = AUTO_LINK_PRECISION_TARGET,
    minimum_claims: int = MIN_AUTO_LINKED_CLAIMS,
) -> ThresholdDecision:
    """Pick a threshold from the PR curve using one-sided lower bounds.

    Each link is ``{"confidence": float, "correct": bool}``. Fail closed:
    when no threshold reaches the target or the sample is too small,
    auto-link is disabled and everything routes to review.
    """
    if len(links) < minimum_claims:
        return ThresholdDecision(
            threshold=None,
            auto_link_enabled=False,
            precision_lower=None,
            auto_linked_count=0,
            reason=(
                "insufficient identity gold set: "
                f"n < minimum ({len(links)} < {minimum_claims})"
            ),
        )
    confidences = sorted({float(link["confidence"]) for link in links})
    for threshold in confidences:
        selected = [link for link in links if float(link["confidence"]) >= threshold]
        if len(selected) < minimum_claims:
            continue
        correct = sum(1 for link in selected if link["correct"])
        lower = one_sided_lower_bound(correct, len(selected))
        if lower >= target:
            # Ascending scan: return the lowest qualifying threshold.
            return ThresholdDecision(
                threshold=threshold,
                auto_link_enabled=True,
                precision_lower=round(lower, 6),
                auto_linked_count=len(selected),
                reason=(
                    "one-sided 95% lower bound on auto-link precision "
                    f"{lower:.4f} >= {target:.2f}"
                ),
            )
    # Report the strongest lower bound for diagnostics.
    strongest: float | None = None
    for threshold in confidences:
        selected = [link for link in links if float(link["confidence"]) >= threshold]
        if not selected:
            continue
        lower = one_sided_lower_bound(
            sum(1 for link in selected if link["correct"]), len(selected)
        )
        strongest = lower if strongest is None else max(strongest, lower)
    return ThresholdDecision(
        threshold=None,
        auto_link_enabled=False,
        precision_lower=round(strongest, 6) if strongest is not None else None,
        auto_linked_count=0,
        reason=(
            "fail closed: no threshold meets one-sided 95% lower bound "
            f"{target:.2f}; route all non-exact matches to review"
        ),
    )


def load_cluster_goldset(path: str | Path) -> dict[str, Any]:
    dataset = Path(path)
    if not dataset.is_file():
        raise FileNotFoundError(f"Identity cluster gold set not found: {dataset}")
    records: list[dict[str, Any]] = []
    for line_number, line in enumerate(
        dataset.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip():
            continue
        record = json.loads(line)
        for field in ("cluster_id", "truth", "predicted"):
            if field not in record:
                raise ValueError(f"Line {line_number}: missing field {field!r}")
        if not isinstance(record["truth"], dict) or not isinstance(
            record["predicted"], dict
        ):
            raise ValueError(f"Line {line_number}: truth and predicted must be objects")
        records.append(record)
    if not records:
        raise ValueError(f"Identity cluster gold set is empty: {dataset}")
    return {"records": records, "size": len(records)}


def _records_are_entity_disjoint(records: Sequence[dict[str, Any]]) -> bool:
    """Check that entity names and cluster labels stay within one record."""
    seen: set[str] = set()
    for record in records:
        labels = {str(record.get("cluster_id", ""))}
        for mapping_name in ("truth", "predicted"):
            mapping = record.get(mapping_name, {})
            for mention, cluster in mapping.items():
                labels.add(str(mention))
                labels.add(f"{mapping_name}:{cluster}")
        if seen & labels:
            return False
        seen |= labels
    return True


def evaluate_identity_clusters(
    path: str | Path,
    *,
    auto_link_links: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    gold = load_cluster_goldset(path)
    records = gold["records"]
    predicted: dict[str, str] = {}
    truth: dict[str, str] = {}
    for record in records:
        for mention, cluster in record["truth"].items():
            truth[mention] = str(cluster)
            predicted[mention] = str(record["predicted"].get(mention, mention))
    entity_disjoint = _records_are_entity_disjoint(records)
    scores = b_cubed(predicted, truth)
    bounds = bootstrap_b_cubed_lower_bounds(records)
    links = list(auto_link_links or [])
    decision = choose_auto_link_threshold(links)
    mention_count = len(truth)
    return {
        "dataset_size": gold["size"],
        "mention_count": mention_count,
        "entity_disjoint": entity_disjoint,
        "metrics": {**scores, **bounds},
        "worked_check": WORKED_CHECK,
        "threshold_decision": decision.to_dict(),
        "auto_link_disabled": not decision.auto_link_enabled,
        "insufficient_gold_set": mention_count < MIN_AUTO_LINKED_CLAIMS,
        "gates": {
            "sample_size": mention_count >= MIN_AUTO_LINKED_CLAIMS,
            "entity_disjoint": entity_disjoint,
            "auto_link_threshold": decision.auto_link_enabled,
        },
    }
