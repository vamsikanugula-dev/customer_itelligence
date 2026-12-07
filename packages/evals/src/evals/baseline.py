"""Versioned evaluation baselines and regression detection."""

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .runner import EvaluationReport

BASELINE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class MetricComparison:
    """Comparison of one metric against its baseline."""

    metric: str
    baseline_score: float
    current_score: float
    allowed_drop: float
    actual_drop: float
    passed: bool


@dataclass(frozen=True)
class ComparisonResult:
    """Result of comparing an evaluation against a baseline."""

    baseline_path: str
    dataset_hash: str
    passed: bool
    comparisons: dict[str, MetricComparison]


def _dataset_hash(dataset_path: str) -> str:
    """Calculate a SHA-256 fingerprint of the dataset file."""
    path = Path(dataset_path)

    if not path.is_file():
        raise FileNotFoundError(f"Dataset file does not exist: {path}")

    digest = hashlib.sha256()

    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def _validate_score(name: str, score: Any) -> float:
    """Validate a metric score."""
    if (
        not isinstance(score, (int, float))
        or isinstance(score, bool)
        or not math.isfinite(score)
        or not 0.0 <= score <= 1.0
    ):
        raise ValueError(f"Invalid score for metric {name!r}: {score!r}")

    return float(score)


def create_baseline(
    report: EvaluationReport,
    output_path: str | Path,
    allowed_drops: dict[str, float] | None = None,
) -> Path:
    """Create a baseline without overwriting an existing baseline."""
    if report.total_examples <= 0:
        raise ValueError("Cannot create a baseline from an empty report.")

    dataset_hash = _dataset_hash(report.dataset_path)
    thresholds = allowed_drops or {}

    unknown_metrics = set(thresholds) - set(report.metrics)
    if unknown_metrics:
        raise ValueError(
            f"Thresholds supplied for unknown metrics: {sorted(unknown_metrics)}"
        )

    metrics = {
        name: _validate_score(name, score) for name, score in report.metrics.items()
    }

    validated_thresholds = {}
    for name in metrics:
        threshold = thresholds.get(name, 0.0)

        if (
            not isinstance(threshold, (int, float))
            or isinstance(threshold, bool)
            or not math.isfinite(threshold)
            or not 0.0 <= threshold <= 1.0
        ):
            raise ValueError(f"Invalid allowed drop for metric {name!r}: {threshold!r}")

        validated_thresholds[name] = float(threshold)

    baseline = {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "dataset_hash": dataset_hash,
        "total_examples": report.total_examples,
        "metrics": metrics,
        "allowed_drops": validated_thresholds,
    }

    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Exclusive creation prevents accidental baseline replacement.
    with path.open("x", encoding="utf-8") as file:
        json.dump(baseline, file, indent=2, ensure_ascii=False)
        file.write("\n")

    return path


def load_baseline(baseline_path: str | Path) -> dict[str, Any]:
    """Load and validate a baseline file."""
    path = Path(baseline_path)

    if not path.is_file():
        raise FileNotFoundError(f"Baseline does not exist: {path}")

    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("Baseline contains invalid JSON.") from exc

    if not isinstance(baseline, dict):
        raise ValueError("Baseline must contain a JSON object.")

    required = {
        "schema_version",
        "created_at",
        "dataset_hash",
        "total_examples",
        "metrics",
        "allowed_drops",
    }

    if set(baseline) != required:
        raise ValueError("Baseline has missing or unexpected fields.")

    if baseline["schema_version"] != BASELINE_SCHEMA_VERSION:
        raise ValueError("Unsupported baseline schema version.")

    if (
        not isinstance(baseline["dataset_hash"], str)
        or len(baseline["dataset_hash"]) != 64
        or any(
            character not in "0123456789abcdef"
            for character in baseline["dataset_hash"]
        )
    ):
        raise ValueError("Baseline contains an invalid dataset hash.")

    if (
        not isinstance(baseline["total_examples"], int)
        or isinstance(baseline["total_examples"], bool)
        or baseline["total_examples"] <= 0
    ):
        raise ValueError("Baseline contains an invalid example count.")

    if not isinstance(baseline["metrics"], dict) or not baseline["metrics"]:
        raise ValueError("Baseline metrics must be a non-empty object.")

    if not isinstance(baseline["allowed_drops"], dict):
        raise ValueError("Baseline allowed_drops must be an object.")

    if set(baseline["metrics"]) != set(baseline["allowed_drops"]):
        raise ValueError("Baseline metrics and thresholds do not match.")

    for name, score in baseline["metrics"].items():
        if not isinstance(name, str) or not name:
            raise ValueError("Baseline contains an invalid metric name.")
        _validate_score(name, score)

    for name, threshold in baseline["allowed_drops"].items():
        if (
            not isinstance(threshold, (int, float))
            or isinstance(threshold, bool)
            or not math.isfinite(threshold)
            or not 0.0 <= threshold <= 1.0
        ):
            raise ValueError(f"Baseline contains an invalid threshold for {name!r}.")

    if not isinstance(baseline["created_at"], str):
        raise ValueError("Baseline contains an invalid creation timestamp.")

    try:
        datetime.fromisoformat(baseline["created_at"])
    except ValueError as exc:
        raise ValueError("Baseline contains an invalid creation timestamp.") from exc

    return baseline


def compare_with_baseline(
    report: EvaluationReport,
    baseline_path: str | Path,
) -> ComparisonResult:
    """Compare an evaluation report against a stored baseline."""
    baseline = load_baseline(baseline_path)

    current_hash = _dataset_hash(report.dataset_path)

    if current_hash != baseline["dataset_hash"]:
        raise ValueError("Dataset fingerprint differs from the baseline.")

    if report.total_examples != baseline["total_examples"]:
        raise ValueError("Dataset example count differs from the baseline.")

    if set(report.metrics) != set(baseline["metrics"]):
        raise ValueError("Current metrics differ from the baseline metrics.")

    comparisons = {}

    for name, current_value in report.metrics.items():
        current = _validate_score(name, current_value)
        previous = float(baseline["metrics"][name])
        allowed_drop = float(baseline["allowed_drops"][name])
        actual_drop = previous - current

        comparisons[name] = MetricComparison(
            metric=name,
            baseline_score=previous,
            current_score=current,
            allowed_drop=allowed_drop,
            actual_drop=actual_drop,
            passed=actual_drop <= allowed_drop,
        )

    return ComparisonResult(
        baseline_path=str(baseline_path),
        dataset_hash=current_hash,
        passed=all(item.passed for item in comparisons.values()),
        comparisons=comparisons,
    )
