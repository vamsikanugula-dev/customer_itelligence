import pytest
from evals.metrics import (
    METRICS,
    exact_match,
    field_accuracy,
    get_metric,
    label_f1,
    label_precision,
    label_recall,
)


def test_exact_match_identical_objects():
    assert exact_match({"issue": "login"}, {"issue": "login"}) == 1.0


def test_exact_match_different_objects():
    assert exact_match({"issue": "login"}, {"issue": "logout"}) == 0.0


def test_exact_match_detects_missing_fields():
    assert exact_match({"a": 1, "b": 2}, {"a": 1}) == 0.0


def test_exact_match_does_not_treat_boolean_as_integer():
    assert exact_match({"active": True}, {"active": 1}) == 0.0


def test_field_accuracy_all_fields_correct():
    expected = {"issue": "login", "priority": "high"}
    assert field_accuracy(expected, expected) == 1.0


def test_field_accuracy_partial_match():
    expected = {"issue": "login", "priority": "high"}
    predicted = {"issue": "login", "priority": "low"}
    assert field_accuracy(expected, predicted) == 0.5


def test_field_accuracy_penalizes_missing_fields():
    assert field_accuracy({"a": 1, "b": 2}, {"a": 1}) == 0.5


def test_field_accuracy_penalizes_extra_fields():
    assert field_accuracy({"a": 1}, {"a": 1, "b": 2}) == 0.5


def test_field_accuracy_nested_objects():
    expected = {"customer": {"name": "Sam", "tier": "pro"}}
    predicted = {"customer": {"name": "Sam", "tier": "free"}}
    assert field_accuracy(expected, predicted) == 0.5


def test_field_accuracy_empty_objects():
    assert field_accuracy({}, {}) == 1.0


def test_field_accuracy_non_object_values():
    assert field_accuracy("expected", "wrong") == 0.0


def test_label_precision():
    assert label_precision(["login", "export"], ["login", "billing"]) == 0.5


def test_label_recall():
    assert label_recall(["login", "export"], ["login", "billing"]) == 0.5


def test_label_f1():
    assert label_f1(["login", "export"], ["login", "billing"]) == 0.5


def test_label_metrics_perfect_match():
    labels = ["login", "export"]
    assert label_precision(labels, labels) == 1.0
    assert label_recall(labels, labels) == 1.0
    assert label_f1(labels, labels) == 1.0


def test_label_metrics_both_empty():
    assert label_precision([], []) == 1.0
    assert label_recall([], []) == 1.0
    assert label_f1([], []) == 1.0


def test_label_metrics_no_overlap():
    assert label_precision(["a"], ["b"]) == 0.0
    assert label_recall(["a"], ["b"]) == 0.0
    assert label_f1(["a"], ["b"]) == 0.0


def test_label_metrics_remove_duplicates():
    assert label_precision(["a"], ["a", "a"]) == 1.0
    assert label_recall(["a", "b"], ["a", "a"]) == 0.5


def test_label_metrics_reject_non_string_labels():
    with pytest.raises(TypeError):
        label_precision(["a"], ["a", 1])


def test_label_metrics_reject_non_collection():
    with pytest.raises(TypeError):
        label_recall(["a"], "a")


def test_metric_registry_contains_all_metrics():
    assert set(METRICS) == {
        "exact_match",
        "field_accuracy",
        "label_precision",
        "label_recall",
        "label_f1",
        "exact_quote_rate",
        "support_rate",
        "claim_recall",
    }


def test_get_metric_returns_registered_metric():
    assert get_metric("exact_match") is exact_match


def test_get_metric_rejects_unknown_metric():
    with pytest.raises(ValueError, match="Unknown evaluation metric"):
        get_metric("unknown")
