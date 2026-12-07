from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ALLOWED_TASKS = {
    "extraction",
    "identity",
    "need_clustering",
    "faithfulness",
}


@dataclass(frozen=True)
class EvaluationExample:
    id: str
    task: str
    input: dict[str, Any]
    expected: Any
    metadata: dict[str, Any]


def load_dataset(path: str | Path) -> list[EvaluationExample]:
    """Load and validate a JSONL evaluation dataset."""
    dataset_path = Path(path)

    if not dataset_path.is_file():
        raise FileNotFoundError(f"Dataset not found: {dataset_path}")

    examples: list[EvaluationExample] = []
    seen_ids: set[str] = set()

    with dataset_path.open("r", encoding="utf-8") as file:
        for line_number, line in enumerate(file, start=1):
            if not line.strip():
                continue

            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSON on line {line_number}: {exc.msg}"
                ) from exc

            if not isinstance(record, dict):
                raise ValueError(
                    f"Line {line_number}: each record must be a JSON object"
                )

            required = {"id", "task", "input", "expected"}
            missing = required - record.keys()
            unknown = record.keys() - (required | {"metadata"})

            if missing:
                raise ValueError(
                    f"Line {line_number}: missing fields: {sorted(missing)}"
                )

            if unknown:
                raise ValueError(
                    f"Line {line_number}: unknown fields: {sorted(unknown)}"
                )

            example_id = record["id"]
            task = record["task"]
            input_data = record["input"]
            metadata = record.get("metadata", {})

            if not isinstance(example_id, str) or not example_id.strip():
                raise ValueError(f"Line {line_number}: id must be a non-empty string")

            if example_id in seen_ids:
                raise ValueError(f"Line {line_number}: duplicate id '{example_id}'")

            if not isinstance(task, str) or task not in ALLOWED_TASKS:
                raise ValueError(f"Line {line_number}: unsupported task '{task}'")

            if not isinstance(input_data, dict):
                raise ValueError(f"Line {line_number}: input must be a JSON object")

            if not isinstance(metadata, dict):
                raise ValueError(f"Line {line_number}: metadata must be a JSON object")

            seen_ids.add(example_id)

            examples.append(
                EvaluationExample(
                    id=example_id,
                    task=task,
                    input=input_data,
                    expected=record["expected"],
                    metadata=metadata,
                )
            )

    if not examples:
        raise ValueError(f"Dataset is empty: {dataset_path}")

    return examples
