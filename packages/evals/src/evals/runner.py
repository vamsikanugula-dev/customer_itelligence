"""Evaluation runner connecting datasets, predictors, and metrics."""

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .dataset import load_dataset
from .metrics import get_metric
from .normalisation import load_manifest

Predictor = Callable[[dict[str, Any]], Any]


@dataclass(frozen=True)
class ExampleResult:
    """Evaluation results for one dataset example."""

    example_id: str
    task: str
    expected: Any
    predicted: Any
    scores: dict[str, float]


@dataclass(frozen=True)
class EvaluationReport:
    """Aggregated results from an evaluation run."""

    dataset_path: str
    total_examples: int
    metrics: dict[str, float]
    examples: list[ExampleResult]
    dataset_version: str | None = None


def _resolve_dataset_version(dataset_path: str | Path) -> str | None:
    """Read version from a validated manifest next to the dataset file."""
    path = Path(dataset_path)
    if not (path.parent / "manifest.json").is_file():
        return None
    manifest = load_manifest(path.parent)
    return str(manifest["version"])


def run_evaluation(
    dataset_path: str | Path,
    predictor: Predictor,
    metric_names: Sequence[str],
) -> EvaluationReport:
    """Run predictions and calculate aggregate metrics for a dataset."""
    if not metric_names:
        raise ValueError("At least one metric must be selected.")

    if len(set(metric_names)) != len(metric_names):
        raise ValueError("Metric names must not contain duplicates.")

    selected_metrics = {name: get_metric(name) for name in metric_names}

    examples = load_dataset(dataset_path)
    results: list[ExampleResult] = []
    score_totals = dict.fromkeys(metric_names, 0.0)

    for example in examples:
        predicted = predictor(example.input)
        example_scores: dict[str, float] = {}

        for name, metric in selected_metrics.items():
            if name == "exact_quote_rate":
                score = metric(example.expected, predicted, example.input)
            else:
                score = metric(example.expected, predicted)

            if not isinstance(score, (int, float)) or isinstance(score, bool):
                raise TypeError(f"Metric {name!r} must return a numeric score.")

            numeric_score = float(score)

            if not math.isfinite(numeric_score) or not 0.0 <= numeric_score <= 1.0:
                raise ValueError(
                    f"Metric {name!r} returned an invalid score: {score!r}"
                )

            example_scores[name] = numeric_score
            score_totals[name] += numeric_score

        results.append(
            ExampleResult(
                example_id=example.id,
                task=example.task,
                expected=example.expected,
                predicted=predicted,
                scores=example_scores,
            )
        )

    total = len(results)

    aggregate_scores = {
        name: total_score / total for name, total_score in score_totals.items()
    }

    return EvaluationReport(
        dataset_path=str(dataset_path),
        total_examples=total,
        metrics=aggregate_scores,
        examples=results,
        dataset_version=_resolve_dataset_version(dataset_path),
    )
