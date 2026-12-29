"""JSON and Markdown report generation."""

import json
from pathlib import Path
from typing import Any

from .normalisation import NORMALISATION_POLICY_VERSION
from .runner import EvaluationReport


def _report_data(report: EvaluationReport) -> dict[str, Any]:
    """Convert an evaluation report into JSON-compatible data."""
    data: dict[str, Any] = {
        "dataset_path": report.dataset_path,
        "normalisation_policy_version": NORMALISATION_POLICY_VERSION,
        "total_examples": report.total_examples,
        "metrics": report.metrics,
        "examples": [
            {
                "example_id": example.example_id,
                "task": example.task,
                "expected": example.expected,
                "predicted": example.predicted,
                "scores": example.scores,
            }
            for example in report.examples
        ],
    }
    if report.dataset_version is not None:
        data["dataset_version"] = report.dataset_version
    return data


def write_json_report(
    report: EvaluationReport,
    output_path: str | Path,
) -> Path:
    """Write a complete evaluation report as JSON."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    path.write_text(
        json.dumps(_report_data(report), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    return path


def render_markdown_report(report: EvaluationReport) -> str:
    """Render aggregate and per-example results as Markdown."""
    lines = [
        "# Evaluation Report",
        "",
        f"- Dataset: `{report.dataset_path}`",
        f"- Normalisation policy: `{NORMALISATION_POLICY_VERSION}`",
        f"- Total examples: {report.total_examples}",
        "",
        "## Aggregate Metrics",
        "",
        "| Metric | Score |",
        "|---|---:|",
    ]

    for name, score in report.metrics.items():
        lines.append(f"| {name} | {score:.4f} |")

    lines.extend(
        [
            "",
            "## Example Results",
            "",
            "| Example | Task | Scores |",
            "|---|---|---|",
        ]
    )

    for example in report.examples:
        scores = ", ".join(
            f"{name}: {score:.4f}" for name, score in example.scores.items()
        )
        lines.append(f"| {example.example_id} | {example.task} | {scores} |")

    lines.extend(["", "## Prediction Details", ""])

    for example in report.examples:
        lines.extend(
            [
                f"### {example.example_id}",
                "",
                "**Expected:**",
                "",
                "```json",
                json.dumps(example.expected, indent=2, ensure_ascii=False),
                "```",
                "",
                "**Predicted:**",
                "",
                "```json",
                json.dumps(example.predicted, indent=2, ensure_ascii=False),
                "```",
                "",
            ]
        )

    return "\n".join(lines)


def write_markdown_report(
    report: EvaluationReport,
    output_path: str | Path,
) -> Path:
    """Write a Markdown evaluation report."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_markdown_report(report),
        encoding="utf-8",
    )
    return path
