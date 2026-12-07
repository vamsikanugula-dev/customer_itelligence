import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from evals.runner import run_evaluation

DATASET_RECORDS = [
    {
        "id": "ext-001",
        "task": "extraction",
        "input": {"text": "Cannot export CSV"},
        "expected": {"issue": "CSV export failure"},
    },
    {
        "id": "ext-002",
        "task": "extraction",
        "input": {"text": "Dashboard is slow"},
        "expected": {"issue": "Slow dashboard loading"},
    },
    {
        "id": "ext-003",
        "task": "extraction",
        "input": {"text": "Cannot reset password"},
        "expected": {"issue": "Password reset failure"},
    },
]


def create_dataset(directory: str) -> Path:
    path = Path(directory) / "dataset.jsonl"
    lines = [json.dumps(record) for record in DATASET_RECORDS]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_runner_returns_all_example_results():
    with TemporaryDirectory() as directory:
        report = run_evaluation(
            create_dataset(directory),
            lambda data: {"issue": "CSV export failure"},
            ["exact_match"],
        )

    assert report.total_examples == 3
    assert len(report.examples) == 3


def test_runner_calculates_aggregate_score():
    with TemporaryDirectory() as directory:
        report = run_evaluation(
            create_dataset(directory),
            lambda data: {"issue": "CSV export failure"},
            ["exact_match"],
        )

    assert report.metrics["exact_match"] == pytest.approx(1 / 3)


def test_runner_preserves_example_predictions():
    with TemporaryDirectory() as directory:
        report = run_evaluation(
            create_dataset(directory),
            lambda data: {"received": data["text"]},
            ["exact_match"],
        )

    assert report.examples[0].predicted == {"received": "Cannot export CSV"}


def test_runner_calculates_multiple_metrics():
    with TemporaryDirectory() as directory:
        report = run_evaluation(
            create_dataset(directory),
            lambda data: {"issue": "CSV export failure"},
            ["exact_match", "field_accuracy"],
        )

    assert set(report.metrics) == {
        "exact_match",
        "field_accuracy",
    }


def test_runner_rejects_empty_metric_selection():
    with TemporaryDirectory() as directory:
        with pytest.raises(ValueError, match="At least one metric"):
            run_evaluation(
                create_dataset(directory),
                lambda data: {},
                [],
            )


def test_runner_rejects_duplicate_metrics():
    with TemporaryDirectory() as directory:
        with pytest.raises(ValueError, match="duplicates"):
            run_evaluation(
                create_dataset(directory),
                lambda data: {},
                ["exact_match", "exact_match"],
            )


def test_runner_rejects_unknown_metric():
    with TemporaryDirectory() as directory:
        with pytest.raises(ValueError, match="Unknown evaluation metric"):
            run_evaluation(
                create_dataset(directory),
                lambda data: {},
                ["unknown"],
            )


def test_runner_does_not_swallow_predictor_errors():
    def failing_predictor(data):
        raise RuntimeError("Prediction failed")

    with TemporaryDirectory() as directory:
        with pytest.raises(RuntimeError, match="Prediction failed"):
            run_evaluation(
                create_dataset(directory),
                failing_predictor,
                ["exact_match"],
            )


def test_runner_rejects_invalid_metric_score(monkeypatch):
    import evals.runner as runner

    monkeypatch.setattr(
        runner,
        "get_metric",
        lambda name: lambda expected, predicted: float("nan"),
    )

    with TemporaryDirectory() as directory:
        with pytest.raises(ValueError, match="invalid score"):
            runner.run_evaluation(
                create_dataset(directory),
                lambda data: {"issue": "CSV export failure"},
                ["exact_match"],
            )
