"""Deterministic PII redaction before data crosses the LLM gateway (U2/Task 7)."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?)?"
    r"\d{3}[\s.-]?\d{4}(?!\w)"
)
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
IPV4_RE = re.compile(
    r"\b(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}\b"
)

PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("email", EMAIL_RE, "[REDACTED_EMAIL]"),
    ("ssn", SSN_RE, "[REDACTED_SSN]"),
    ("phone", PHONE_RE, "[REDACTED_PHONE]"),
    ("ipv4", IPV4_RE, "[REDACTED_IP]"),
)
DEFAULT_CATEGORIES = ("email", "phone", "ssn", "ipv4")


@dataclass(frozen=True, slots=True)
class RedactionChunk:
    """A range in redacted text mapped to a range in the input text."""

    start: int
    end: int
    raw_start: int
    raw_end: int
    kind: str = "kept"

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "raw_start": self.raw_start,
            "raw_end": self.raw_end,
            "kind": self.kind,
        }


@dataclass(frozen=True, slots=True)
class RedactionPolicy:
    enabled: bool = True
    categories: tuple[str, ...] = DEFAULT_CATEGORIES

    def __post_init__(self) -> None:
        invalid = set(self.categories) - set(DEFAULT_CATEGORIES)
        if invalid:
            raise ValueError(f"Unknown redaction categories: {sorted(invalid)}")


@dataclass(frozen=True)
class RedactionResult:
    text: str
    counts: dict[str, int]
    offset_map: tuple[RedactionChunk, ...] = field(default_factory=tuple)

    @property
    def redacted(self) -> bool:
        return any(self.counts.values())


def _group_mapping(
    mapping: list[tuple[int, int, str]],
) -> tuple[RedactionChunk, ...]:
    chunks: list[RedactionChunk] = []
    start = 0
    while start < len(mapping):
        raw_start, raw_end, kind = mapping[start]
        end = start + 1
        if kind == "kept":
            while end < len(mapping):
                next_start, next_end, next_kind = mapping[end]
                if next_kind != "kept" or next_start != raw_end:
                    break
                raw_end = next_end
                end += 1
        else:
            while end < len(mapping):
                next_start, next_end, next_kind = mapping[end]
                if (
                    next_kind != "redacted"
                    or next_start != raw_start
                    or next_end != raw_end
                ):
                    break
                end += 1
        chunks.append(
            RedactionChunk(
                start=start,
                end=end,
                raw_start=raw_start,
                raw_end=raw_end,
                kind=kind,
            )
        )
        start = end
    return tuple(chunks)


def _redact_text_only(
    text: str,
    active_policy: RedactionPolicy,
) -> tuple[str, dict[str, int]]:
    if not active_policy.enabled:
        return text, {}
    current = text
    counts: dict[str, int] = {}
    for name, pattern, replacement in PATTERNS:
        if name not in active_policy.categories:
            continue
        current, matched = pattern.subn(replacement, current)
        if matched:
            counts[name] = counts.get(name, 0) + matched
    return current, counts


def redact_text_with_map(
    text: str,
    policy: RedactionPolicy | None = None,
) -> RedactionResult:
    """Redact PII and return an offset map from output to input text."""

    if not isinstance(text, str):
        raise TypeError("text must be a string")
    active_policy = policy or RedactionPolicy()
    if not active_policy.enabled:
        chunks = (RedactionChunk(0, len(text), 0, len(text), "kept"),) if text else ()
        return RedactionResult(text=text, counts={}, offset_map=chunks)

    current = text
    # Each output character stores (input_start, input_end, kind).
    current_map: list[tuple[int, int, str]] = [
        (index, index + 1, "kept") for index in range(len(text))
    ]
    counts: dict[str, int] = {}

    for name, pattern, replacement in PATTERNS:
        if name not in active_policy.categories:
            continue
        matches = list(pattern.finditer(current))
        if not matches:
            continue
        counts[name] = counts.get(name, 0) + len(matches)
        pieces: list[str] = []
        next_map: list[tuple[int, int, str]] = []
        cursor = 0
        for match in matches:
            if match.start() < cursor:
                continue
            for index in range(cursor, match.start()):
                pieces.append(current[index])
                next_map.append(current_map[index])
            if match.start() == match.end():
                continue
            matched_map = current_map[match.start() : match.end()]
            if matched_map:
                raw_start = min(item[0] for item in matched_map)
                raw_end = max(item[1] for item in matched_map)
            else:
                raw_start = raw_end = match.start()
            pieces.append(replacement)
            next_map.extend((raw_start, raw_end, "redacted") for _ in replacement)
            cursor = match.end()
        if cursor < len(current):
            for index in range(cursor, len(current)):
                pieces.append(current[index])
                next_map.append(current_map[index])
        current = "".join(pieces)
        current_map = next_map

    return RedactionResult(
        text=current,
        counts=counts,
        offset_map=_group_mapping(current_map),
    )


def redact_text(
    text: str,
    policy: RedactionPolicy | None = None,
) -> RedactionResult:
    active_policy = policy or RedactionPolicy()
    redacted, counts = _redact_text_only(text, active_policy)
    return RedactionResult(text=redacted, counts=counts)


def redact_structured(
    value: Any,
    policy: RedactionPolicy | None = None,
) -> Any:
    """Recursively redact every string leaf in a JSON-compatible value."""
    active_policy = policy or RedactionPolicy()
    if isinstance(value, str):
        return _redact_text_only(value, active_policy)[0]
    if isinstance(value, dict):
        return {
            key: redact_structured(item, active_policy) for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_structured(item, active_policy) for item in value]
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


def evaluate_redaction(
    goldset: list[dict[str, Any]],
    policy: RedactionPolicy | None = None,
) -> dict[str, Any]:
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
        predicted = redact_text_with_map(text, policy).text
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
