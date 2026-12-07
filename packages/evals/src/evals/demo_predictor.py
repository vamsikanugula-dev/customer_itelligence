"""Deterministic predictor for evaluation-harness smoke tests.

This is test infrastructure only, not a production extraction model.
"""

from typing import Any


def predict(input_data: dict[str, Any]) -> dict[str, str]:
    """Return a deterministic issue label for the smoke-test examples."""
    text = input_data.get("text", "").lower()

    if "export" in text and "csv" in text:
        return {"issue": "CSV export failure"}

    if "dashboard" in text and "load" in text:
        return {"issue": "Slow dashboard loading"}

    if "password" in text and "reset" in text:
        return {"issue": "Password reset failure"}

    return {"issue": "Unknown issue"}
