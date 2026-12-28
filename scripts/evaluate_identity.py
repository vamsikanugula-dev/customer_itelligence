"""Run the identity-resolution gold evaluation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv
from memory.identity_evaluation import (
    OfflineHeuristicAdjudicator,
    evaluate_identity_dataset,
)
from memory.identity_llm import GatewayLLMAdjudicator

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
DEFAULT_DATASET = ROOT / "packages" / "evals" / "datasets" / "identity" / "v1.jsonl"


def markdown_report(report: dict[str, object]) -> str:
    stages = report["stages"]
    assert isinstance(stages, dict)
    lines = [
        "# Identity Resolution Evaluation",
        "",
        f"- Dataset: `{report['dataset_path']}`",
        f"- Examples: {report['dataset_size']}",
        f"- Adjudicator: {report['adjudicator']}",
        f"- Target auto-link precision: {report['target_auto_link_precision']}",
        f"- Meets target: {report['meets_auto_link_precision_target']}",
        "",
        "| Stage | Precision | Recall | F1 | Auto-link coverage | Review rate |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, metrics in stages.items():
        assert isinstance(metrics, dict)
        lines.append(
            f"| {name} | {metrics['precision']:.4f} | "
            f"{metrics['recall']:.4f} | {metrics['f1']:.4f} | "
            f"{metrics['auto_link_coverage']:.4f} | "
            f"{metrics['review_rate']:.4f} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument(
        "--adjudicator",
        choices=("offline", "gateway", "none"),
        default="offline",
    )
    parser.add_argument("--json-report", default="")
    parser.add_argument("--markdown-report", default="")
    parser.add_argument(
        "--fail-on-target",
        action="store_true",
        help="Exit non-zero when the auto-link precision target is missed.",
    )
    args = parser.parse_args()

    adjudicator = None
    if args.adjudicator == "offline":
        adjudicator = OfflineHeuristicAdjudicator()
    elif args.adjudicator == "gateway":
        try:
            adjudicator = GatewayLLMAdjudicator.from_env()
        except ValueError as exc:
            parser.error(f"invalid gateway configuration: {exc}")
        if adjudicator is None:
            parser.error(
                "--adjudicator gateway requires GATEWAY_JWT_SECRET "
                "in the environment or .env"
            )

    report = evaluate_identity_dataset(
        args.dataset,
        adjudicator=adjudicator,
    ).to_dict()

    print(json.dumps(report, indent=2))

    if args.json_report:
        path = Path(args.json_report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(report, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"JSON report: {path}")

    if args.markdown_report:
        path = Path(args.markdown_report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            markdown_report(report),
            encoding="utf-8",
        )
        print(f"Markdown report: {path}")

    if args.fail_on_target and not report["meets_auto_link_precision_target"]:
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
