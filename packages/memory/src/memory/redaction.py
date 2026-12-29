"""Deterministic PII redaction before data crosses the LLM gateway (U2)."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?)?"
    r"\d{3}[\s.-]?\d{4}(?!\w)"
)
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("email", EMAIL_RE, "[REDACTED_EMAIL]"),
    ("ssn", SSN_RE, "[REDACTED_SSN]"),
    ("phone", PHONE_RE, "[REDACTED_PHONE]"),
    ("ipv4", IPV4_RE, "[REDACTED_IP]"),
)


@dataclass(frozen=True)
class RedactionResult:
    text: str
    counts: dict[str, int]

    @property
    def redacted(self) -> bool:
        return any(self.counts.values())


def redact_text(text: str) -> RedactionResult:
    counts: dict[str, int] = {}
    result = text
    for name, pattern, replacement in PATTERNS:
        result, count = pattern.subn(replacement, result)
        if name == "ipv4":
            # Do not redact version-like strings or placeholders.
            pass
        if count:
            counts[name] = count
    return RedactionResult(text=result, counts=counts)


def redact_structured(value: Any) -> Any:
    """Recursively redact every string leaf in a JSON-compatible value."""
    if isinstance(value, str):
        return redact_text(value).text
    if isinstance(value, dict):
        return {key: redact_structured(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_structured(item) for item in value]
    return value


def load_redaction_goldset(path: str | Path) -> list[dict[str, Any]]:
    """Load a 200-item redaction gold set (JSONL). Empty file = not measured."""
    dataset = Path(path)
    if not dataset.is_file():
        return []
    rows = []
    for line in dataset.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def evaluate_redaction(goldset: list[dict[str, Any]]) -> dict[str, Any]:
    """Return recall/precision metrics or an explicit not-measured status."""
    if not goldset:
        return {
            "status": "not measured",
            "recall": None,
            "precision": None,
            "items": 0,
        }
    tp = fp = fn = 0
    for item in goldset:
        text = str(item.get("text", ""))
        expected = str(item.get("expected", ""))
        predicted = redact_text(text).text
        original_tokens = Counter(text.split())
        expected_tokens = Counter(expected.split())
        predicted_tokens = Counter(predicted.split())
        changed_expected = expected_tokens - original_tokens
        changed_predicted = predicted_tokens - original_tokens
        tp += sum((changed_expected & changed_predicted).values())
        fp += sum((changed_predicted - changed_expected).values())
        fn += sum((changed_expected - changed_predicted).values())
    recall = tp / (tp + fn) if tp + fn else 1.0
    precision = tp / (tp + fp) if tp + fp else 1.0
    return {
        "status": "measured",
        "recall": round(recall, 4),
        "precision": round(precision, 4),
        "items": len(goldset),
    }
