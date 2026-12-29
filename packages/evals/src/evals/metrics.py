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


def exact_quote_rate(
    expected: Any,
    predicted: Any,
    input_data: dict[str, Any] | None = None,
) -> float:
    """Code-computed exact quote support against the dataset source text.

    Fuzzy alignment never counts, and a ``source_text`` returned by the
    predictor is ignored. The source text must come from the dataset input.
    """
    del expected
    if not isinstance(predicted, dict) or not isinstance(input_data, dict):
        return 0.0
    source = input_data.get("text")
    if not isinstance(source, str):
        return 0.0
    quotes = predicted.get("quotes")
    if quotes is None:
        quotes = [predicted.get("quote")]
    if (
        not isinstance(quotes, list)
        or not quotes
        or not all(isinstance(q, str) and q for q in quotes)
    ):
        return 0.0
    # Predicted spans must be exact and non-overlapping in the source text.
    offsets = predicted.get("offsets")
    if offsets is not None:
        if not isinstance(offsets, list) or len(offsets) != len(quotes):
            return 0.0
        intervals: list[tuple[int, int]] = []
        for quote, offset in zip(quotes, offsets, strict=True):
            if not isinstance(offset, (list, tuple)) or len(offset) != 2:
                return 0.0
            start, end = offset
            if (
                isinstance(start, bool)
                or isinstance(end, bool)
                or not isinstance(start, int)
                or not isinstance(end, int)
            ):
                return 0.0
            if start < 0 or end <= start or end > len(source):
                return 0.0
            if source[start:end] != quote:
                return 0.0
            intervals.append((start, end))
        intervals.sort()
        for previous, current in zip(intervals, intervals[1:], strict=False):
            if current[0] < previous[1]:
                return 0.0
        return 1.0
    return float(all(quote in source for quote in quotes))


def support_rate(expected: Any, predicted: Any) -> float:
    """Human or calibrated judge support label."""
    if isinstance(predicted, dict):
        value = predicted.get("supported")
    else:
        value = predicted
    return float(bool(value) is True)


def claim_recall(expected: Any, predicted: Any) -> float:
    """Recall of planted claims by type and statement key."""
    if not isinstance(expected, list) or not isinstance(predicted, list):
        raise TypeError("claim_recall expects lists of claims")
    expected_keys = {
        (item.get("claim_type"), item.get("statement"))
        for item in expected
        if isinstance(item, dict)
    }
    predicted_keys = {
        (item.get("claim_type"), item.get("statement"))
        for item in predicted
        if isinstance(item, dict)
    }
    if not expected_keys:
        return 1.0 if not predicted_keys else 0.0
    return len(expected_keys & predicted_keys) / len(expected_keys)


METRICS: dict[str, Metric] = {
    "exact_match": exact_match,
    "field_accuracy": field_accuracy,
    "label_precision": label_precision,
    "label_recall": label_recall,
    "label_f1": label_f1,
    "exact_quote_rate": exact_quote_rate,
    "support_rate": support_rate,
    "claim_recall": claim_recall,
}


def get_metric(name: str) -> Metric:
    """Retrieve a registered metric by name."""
    try:
        return METRICS[name]
    except KeyError:
        raise ValueError(f"Unknown evaluation metric: {name}") from None
