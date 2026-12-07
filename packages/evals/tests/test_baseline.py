import json

import pytest
from evals.baseline import (
    compare_with_baseline,
    create_baseline,
    load_baseline,
)
from evals.runner import EvaluationReport


@pytest.fixture
def dataset(tmp_path):
    path = tmp_path / "dataset.jsonl"
    path.write_text(
        '{"id":"ext-001","task":"extraction",'
        '"input":{"text":"CSV export fails"},'
        '"expected":{"issue":"CSV export failure"}}\n',
        encoding="utf-8",
    )
    return path


def make_report(dataset, metrics=None):
    return EvaluationReport(
        dataset_path=str(dataset),
        total_examples=1,
        metrics=metrics
        or {
            "exact_match": 0.95,
            "field_accuracy": 0.90,
        },
        examples=[],
    )


def test_creates_versioned_baseline(tmp_path, dataset):
    report = make_report(dataset)
    path = create_baseline(report, tmp_path / "baseline.json")

    baseline = load_baseline(path)

    assert baseline["schema_version"] == 1
    assert baseline["total_examples"] == 1
    assert baseline["metrics"]["exact_match"] == 0.95
    assert len(baseline["dataset_hash"]) == 64


def test_baseline_defaults_to_zero_allowed_drop(tmp_path, dataset):
    path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
    )

    baseline = load_baseline(path)

    assert baseline["allowed_drops"] == {
        "exact_match": 0.0,
        "field_accuracy": 0.0,
    }


def test_baseline_stores_custom_thresholds(tmp_path, dataset):
    path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
        {"exact_match": 0.02},
    )

    baseline = load_baseline(path)

    assert baseline["allowed_drops"] == {
        "exact_match": 0.02,
        "field_accuracy": 0.0,
    }


def test_does_not_overwrite_existing_baseline(tmp_path, dataset):
    path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
    )
    original = path.read_text(encoding="utf-8")

    with pytest.raises(FileExistsError):
        create_baseline(make_report(dataset), path)

    assert path.read_text(encoding="utf-8") == original


def test_detects_metric_regression(tmp_path, dataset):
    baseline_path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
    )

    current = make_report(
        dataset,
        {"exact_match": 0.90, "field_accuracy": 0.90},
    )

    result = compare_with_baseline(current, baseline_path)

    assert not result.passed
    assert not result.comparisons["exact_match"].passed
    assert result.comparisons["field_accuracy"].passed


def test_accepts_improved_metrics(tmp_path, dataset):
    baseline_path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
    )

    current = make_report(
        dataset,
        {"exact_match": 0.98, "field_accuracy": 0.95},
    )

    result = compare_with_baseline(current, baseline_path)

    assert result.passed


def test_accepts_drop_at_threshold_boundary(tmp_path, dataset):
    baseline_path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
        {"exact_match": 0.02},
    )

    current = make_report(
        dataset,
        {"exact_match": 0.93, "field_accuracy": 0.90},
    )

    result = compare_with_baseline(current, baseline_path)

    assert result.passed
    assert result.comparisons["exact_match"].actual_drop == pytest.approx(0.02)


def test_rejects_drop_beyond_threshold(tmp_path, dataset):
    baseline_path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
        {"exact_match": 0.02},
    )

    current = make_report(
        dataset,
        {"exact_match": 0.92, "field_accuracy": 0.90},
    )

    result = compare_with_baseline(current, baseline_path)

    assert not result.passed


def test_rejects_changed_dataset_content(tmp_path, dataset):
    baseline_path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
    )

    dataset.write_text(
        '{"id":"ext-002","task":"extraction",'
        '"input":{"text":"Different example"},'
        '"expected":{"issue":"Different issue"}}\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="fingerprint"):
        compare_with_baseline(make_report(dataset), baseline_path)


def test_rejects_different_metric_set(tmp_path, dataset):
    baseline_path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
    )

    current = make_report(
        dataset,
        {"exact_match": 0.95},
    )

    with pytest.raises(ValueError, match="metrics"):
        compare_with_baseline(current, baseline_path)


def test_rejects_missing_baseline(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_baseline(tmp_path / "missing.json")


def test_rejects_malformed_baseline(tmp_path):
    path = tmp_path / "baseline.json"
    path.write_text("{invalid", encoding="utf-8")

    with pytest.raises(ValueError, match="invalid JSON"):
        load_baseline(path)


def test_rejects_unsupported_schema_version(tmp_path, dataset):
    path = create_baseline(
        make_report(dataset),
        tmp_path / "baseline.json",
    )

    data = json.loads(path.read_text(encoding="utf-8"))
    data["schema_version"] = 999
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ValueError, match="schema version"):
        load_baseline(path)


def test_rejects_invalid_threshold(tmp_path, dataset):
    with pytest.raises(ValueError, match="allowed drop"):
        create_baseline(
            make_report(dataset),
            tmp_path / "baseline.json",
            {"exact_match": 1.5},
        )


def test_rejects_unknown_threshold_metric(tmp_path, dataset):
    with pytest.raises(ValueError, match="unknown metrics"):
        create_baseline(
            make_report(dataset),
            tmp_path / "baseline.json",
            {"unknown_metric": 0.1},
        )


def test_rejects_empty_report(tmp_path, dataset):
    report = EvaluationReport(
        dataset_path=str(dataset),
        total_examples=0,
        metrics={"exact_match": 1.0},
        examples=[],
    )

    with pytest.raises(ValueError, match="empty report"):
        create_baseline(report, tmp_path / "baseline.json")
