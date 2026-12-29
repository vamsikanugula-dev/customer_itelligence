"""Command-line interface for the evaluation harness."""

import argparse
import importlib
import sys
from collections.abc import Callable, Sequence
from typing import Any, cast

from .baseline import compare_with_baseline, create_baseline
from .gates import evaluate_gates, render_gate_report
from .normalisation import NORMALISATION_POLICY_VERSION
from .report import write_json_report, write_markdown_report
from .runner import EvaluationReport, Predictor, run_evaluation


def _load_predictor(reference: str) -> Predictor:
    """Load a predictor using the module:function syntax."""
    if ":" not in reference:
        raise ValueError("Predictor must use the format 'module:function'.")

    module_name, function_name = reference.split(":", maxsplit=1)

    if not module_name or not function_name:
        raise ValueError("Predictor must use the format 'module:function'.")

    module = importlib.import_module(module_name)
    predictor: Any = getattr(module, function_name)

    if not callable(predictor):
        raise TypeError(f"Predictor {reference!r} is not callable.")

    return cast(Predictor, predictor)


def _parse_allowed_drops(values: list[str]) -> dict[str, float]:
    """Parse metric threshold arguments in metric=value format."""
    thresholds: dict[str, float] = {}

    for value in values:
        if "=" not in value:
            raise ValueError(f"Invalid threshold {value!r}; expected metric=value.")

        name, raw_threshold = value.split("=", maxsplit=1)

        if not name or not raw_threshold:
            raise ValueError(f"Invalid threshold: {value!r}")

        if name in thresholds:
            raise ValueError(f"Duplicate threshold for metric {name!r}.")

        try:
            thresholds[name] = float(raw_threshold)
        except ValueError as exc:
            raise ValueError(f"Threshold for {name!r} must be numeric.") from exc

    return thresholds


def _add_evaluation_arguments(parser: argparse.ArgumentParser) -> None:
    """Add arguments shared by evaluation commands."""
    parser.add_argument(
        "--dataset",
        required=True,
        help="Path to the JSONL evaluation dataset.",
    )
    parser.add_argument(
        "--predictor",
        required=True,
        help="Predictor reference in module:function format.",
    )
    parser.add_argument(
        "--metrics",
        nargs="+",
        required=True,
        help="Metric names to calculate.",
    )


def _evaluate(args: argparse.Namespace) -> EvaluationReport:
    """Load the predictor and execute the evaluation."""
    predictor = _load_predictor(args.predictor)

    return run_evaluation(
        dataset_path=args.dataset,
        predictor=predictor,
        metric_names=args.metrics,
    )


def _print_metrics(metrics: dict[str, float]) -> None:
    """Print aggregate metric scores."""
    print("\nEvaluation metrics:")

    for name, score in metrics.items():
        print(f"  {name}: {score:.4f}")


def _run_command(args: argparse.Namespace) -> int:
    report = _evaluate(args)
    _print_metrics(report.metrics)
    print(f"\nExamples evaluated: {report.total_examples}")

    if args.json_report:
        path = write_json_report(report, args.json_report)
        print(f"JSON report: {path}")

    if args.markdown_report:
        path = write_markdown_report(report, args.markdown_report)
        print(f"Markdown report: {path}")

    return 0


def _create_baseline_command(args: argparse.Namespace) -> int:
    report = _evaluate(args)
    thresholds = _parse_allowed_drops(args.allowed_drop)

    path = create_baseline(
        report,
        args.output,
        allowed_drops=thresholds,
    )

    _print_metrics(report.metrics)
    print(f"\nBaseline created: {path}")
    return 0


def _check_baseline_command(args: argparse.Namespace) -> int:
    report = _evaluate(args)
    result = compare_with_baseline(report, args.baseline)

    _print_metrics(report.metrics)
    print("\nBaseline comparison:")

    for name, comparison in result.comparisons.items():
        status = "PASS" if comparison.passed else "FAIL"
        print(
            f"  [{status}] {name}: "
            f"baseline={comparison.baseline_score:.4f}, "
            f"current={comparison.current_score:.4f}, "
            f"allowed_drop={comparison.allowed_drop:.4f}"
        )

    if result.passed:
        print("\nNo metric regressions detected.")
        return 0

    print("\nRegression detected.")
    return 1


def _gate_command(args: argparse.Namespace) -> int:
    report = _evaluate(args)
    metrics = report.metrics
    result = evaluate_gates(
        kind=args.kind,
        n=report.total_examples,
        support_rate=metrics.get("support_rate"),
        support_lower=(args.support_lower if args.support_lower is not None else None),
        paired_diff_lower=args.paired_diff_lower,
        exact_quote_rate=metrics.get("exact_quote_rate"),
        answer_faithfulness=metrics.get("answer_faithfulness"),
        citation_precision=metrics.get("citation_precision"),
        citation_recall=metrics.get("citation_recall"),
        identity_auto_link_lower=args.identity_auto_link_lower,
    )
    result["normalisation_policy_version"] = NORMALISATION_POLICY_VERSION
    _print_metrics(metrics)
    print()
    print(render_gate_report(result))
    if args.json_report:
        import json
        from pathlib import Path

        path = Path(args.json_report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0 if result["passed"] else 1


def build_parser() -> argparse.ArgumentParser:
    """Build the evaluation CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="evals",
        description="Customer Intelligence evaluation harness.",
    )

    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
    )

    gate_parser = subparsers.add_parser(
        "gate",
        help="Run an evaluation and fail closed on gate verdicts.",
    )
    _add_evaluation_arguments(gate_parser)
    gate_parser.add_argument(
        "--kind",
        choices=("extraction", "support", "identity", "smoke"),
        default="extraction",
    )
    gate_parser.add_argument("--support-lower", type=float, default=None)
    gate_parser.add_argument("--paired-diff-lower", type=float, default=None)
    gate_parser.add_argument("--identity-auto-link-lower", type=float, default=None)
    gate_parser.add_argument("--json-report", default="")
    gate_parser.set_defaults(handler=_gate_command)

    run_parser = subparsers.add_parser(
        "run",
        help="Run an evaluation dataset.",
    )
    _add_evaluation_arguments(run_parser)
    run_parser.add_argument(
        "--json-report",
        help="Optional JSON report output path.",
    )
    run_parser.add_argument(
        "--markdown-report",
        help="Optional Markdown report output path.",
    )
    run_parser.set_defaults(handler=_run_command)

    baseline_parser = subparsers.add_parser(
        "baseline",
        help="Create or check evaluation baselines.",
    )
    baseline_subparsers = baseline_parser.add_subparsers(
        dest="baseline_command",
        required=True,
    )

    create_parser = baseline_subparsers.add_parser(
        "create",
        help="Create a new immutable baseline.",
    )
    _add_evaluation_arguments(create_parser)
    create_parser.add_argument(
        "--output",
        required=True,
        help="Output path for the new baseline JSON.",
    )
    create_parser.add_argument(
        "--allowed-drop",
        action="append",
        default=[],
        metavar="METRIC=VALUE",
        help="Maximum permitted metric drop; may be repeated.",
    )
    create_parser.set_defaults(handler=_create_baseline_command)

    check_parser = baseline_subparsers.add_parser(
        "check",
        help="Check an evaluation against an existing baseline.",
    )
    _add_evaluation_arguments(check_parser)
    check_parser.add_argument(
        "--baseline",
        required=True,
        help="Path to the baseline JSON.",
    )
    check_parser.set_defaults(handler=_check_baseline_command)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute the CLI and return its process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        handler: Callable[[argparse.Namespace], int] = args.handler
        return handler(args)
    except (OSError, ValueError, ImportError, AttributeError, TypeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
