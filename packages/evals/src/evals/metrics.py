"""Deterministic evaluation metrics for structured model outputs."""

from collections.abc import Callable
from typing import Any

Metric = Callable[[Any, Any], float]


def _json_equal(left: Any, right: Any) -> bool:
    """Compare JSON values without treating booleans as numbers."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right

    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )

    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )

    return type(left) is type(right) and left == right


def exact_match(expected: Any, predicted: Any) -> float:
    """Return 1.0 when complete outputs match, otherwise 0.0."""
    return float(_json_equal(expected, predicted))


def _flatten_fields(value: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten JSON objects into dot-separated leaf paths."""
    if not isinstance(value, dict):
        return {prefix or "$": value}

    if not value:
        return {prefix or "$": {}}

    flattened: dict[str, Any] = {}

    for key, child in value.items():
        path = f"{prefix}.{key}" if prefix else key

        if isinstance(child, dict):
            flattened.update(_flatten_fields(child, path))
        else:
            flattened[path] = child

    return flattened


def field_accuracy(expected: Any, predicted: Any) -> float:
    """Calculate exact leaf-field accuracy, penalizing missing/extra fields."""
    expected_fields = _flatten_fields(expected)
    predicted_fields = _flatten_fields(predicted)
    all_paths = expected_fields.keys() | predicted_fields.keys()

    if not all_paths:
        return 1.0

    correct = sum(
        1
        for path in all_paths
        if path in expected_fields
        and path in predicted_fields
        and _json_equal(expected_fields[path], predicted_fields[path])
    )

    return correct / len(all_paths)


def _label_set(value: Any) -> set[str]:
    """Validate and normalize a collection of labels."""
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise TypeError("Labels must be a list, tuple, or set of strings.")

    if not all(isinstance(label, str) for label in value):
        raise TypeError("Every label must be a string.")

    return set(value)


def label_precision(expected: Any, predicted: Any) -> float:
    """Calculate precision over unique predicted labels."""
    expected_set = _label_set(expected)
    predicted_set = _label_set(predicted)

    if not predicted_set:
        return 1.0 if not expected_set else 0.0

    return len(expected_set & predicted_set) / len(predicted_set)


def label_recall(expected: Any, predicted: Any) -> float:
    """Calculate recall over unique expected labels."""
    expected_set = _label_set(expected)
    predicted_set = _label_set(predicted)

    if not expected_set:
        return 1.0 if not predicted_set else 0.0

    return len(expected_set & predicted_set) / len(expected_set)


def label_f1(expected: Any, predicted: Any) -> float:
    """Calculate the harmonic mean of precision and recall."""
    precision = label_precision(expected, predicted)
    recall = label_recall(expected, predicted)

    if precision + recall == 0:
        return 0.0

    return 2 * precision * recall / (precision + recall)


METRICS: dict[str, Metric] = {
    "exact_match": exact_match,
    "field_accuracy": field_accuracy,
    "label_precision": label_precision,
    "label_recall": label_recall,
    "label_f1": label_f1,
}


def get_metric(name: str) -> Metric:
    """Retrieve a registered metric by name."""
    try:
        return METRICS[name]
    except KeyError:
        raise ValueError(f"Unknown evaluation metric: {name}") from None
