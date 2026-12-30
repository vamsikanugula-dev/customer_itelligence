"""Task 7 evaluation harness for support tickets and redaction.

Runs the deterministic offline extractor and deterministic/offline support
checker over the versioned gold sets. It measures field accuracy, exact-quote
rate, support lower bound, recall, relevance by source, annotator kappa,
judge calibration, cost per 1,000 items, and p95 latency. It fails closed on
all release gates.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for _path in ("packages/memory/src", "packages/evals/src"):
    _resolved = str(ROOT / _path)
    if _resolved not in sys.path:
        sys.path.insert(0, _resolved)

from evals.dataset import load_dataset  # noqa: E402
from evals.tickets import evaluate_ticket_predictions  # noqa: E402
from memory.redaction import (  # noqa: E402
    RedactionPolicy,
    evaluate_redaction,
    load_redaction_goldset,
)
from memory.understanding.extractors import OfflineRuleExtractor  # noqa: E402
from memory.understanding.models import AccountingSettings  # noqa: E402
from memory.understanding.normalisation import (  # noqa: E402
    NORMALISATION_POLICY_VERSION,
    find_exact_normalised,
)
from memory.understanding.pricing import (  # noqa: E402
    estimate_extraction_cost_per_1000,
)
from memory.understanding.relevance import RelevanceFilter  # noqa: E402
from memory.understanding.support import SupportChecker  # noqa: E402

DEFAULT_DATASET = ROOT / "packages" / "evals" / "datasets" / "tickets" / "v1.jsonl"
DEFAULT_TICKET_MANIFEST = (
    ROOT / "packages" / "evals" / "datasets" / "tickets" / "manifest.json"
)
DEFAULT_REDACTION = ROOT / "packages" / "evals" / "datasets" / "redaction" / "v1.jsonl"
DEFAULT_REDACTION_MANIFEST = (
    ROOT / "packages" / "evals" / "datasets" / "redaction" / "manifest.json"
)
DEFAULT_REPORT = ROOT / "artifacts" / "evals" / "tickets-v1.json"
DEFAULT_MARKDOWN = ROOT / "artifacts" / "evals" / "tickets-v1.md"
DEFAULT_BASELINE = (
    ROOT / "packages" / "evals" / "datasets" / "tickets" / "baseline-v1.json"
)
REDACTION_MIN_RECALL = 1.0
REDACTION_MIN_PRECISION = 1.0


def _load_manifest(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Manifest not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _predict(
    examples: list[Any],
    settings: AccountingSettings,
) -> tuple[dict[str, dict[str, Any]], list[float], list[str]]:
    extractor = OfflineRuleExtractor()
    relevance_filter = RelevanceFilter(gateway=None)
    support_checker = SupportChecker(gateway=None, offline_fallback=True)
    predictions: dict[str, dict[str, Any]] = {}
    latencies_ms: list[float] = []
    attempted_support_methods: list[str] = []
    for example in examples:
        started = time.perf_counter()
        input_data = example.input
        text = str(input_data.get("text") or "")
        subject = input_data.get("subject")
        author_role = input_data.get("author_role")
        source = input_data.get("source")
        relevance, _ = relevance_filter.classify(
            tenant_id="eval-tenant",
            subject=str(subject) if subject is not None else None,
            text=text,
            source=str(source) if source is not None else None,
            settings=settings,
            idempotency_key=f"eval-relevance-{example.id}",
        )
        claims: list[dict[str, Any]] = []
        if relevance.decision != "noise" and text.strip():
            outcome = extractor.extract(
                tenant_id="eval-tenant",
                segment_id=str(input_data.get("segment_id") or example.id),
                text=text,
                author_role=str(author_role) if author_role is not None else None,
                subject=str(subject) if subject is not None else None,
                ticket_context=None,
                settings=settings,
                idempotency_key=f"eval-extract-{example.id}",
            )
            extracted = outcome.claim
            if not extracted.abstained and extracted.spans:
                verified_spans: list[dict[str, Any]] = []
                for span in extracted.spans:
                    quote = str(span.get("quote") or "")
                    match = find_exact_normalised(
                        quote, text, NORMALISATION_POLICY_VERSION
                    )
                    if match is None:
                        verified_spans.append(dict(span))
                        continue
                    verified_spans.append(
                        {
                            "segment_id": str(span.get("segment_id") or ""),
                            "quote": text[match.char_start : match.char_end],
                            "char_start": match.char_start,
                            "char_end": match.char_end,
                            "text_version": "eval-v1",
                            "normalisation_policy_version": (
                                NORMALISATION_POLICY_VERSION
                            ),
                        }
                    )
                quote_text = "\n".join(str(span["quote"]) for span in verified_spans)
                support, _ = support_checker.check(
                    tenant_id="eval-tenant",
                    claim=extracted,
                    quote=quote_text,
                    support_model=settings.support_model,
                    idempotency_key=f"eval-support-{example.id}",
                    author_role=str(author_role) if author_role is not None else None,
                )
                attempted_support_methods.append(support.method)
                if support.status in ("supported", "partial"):
                    claims.append(
                        {
                            "claim_type": extracted.claim_type,
                            "statement": extracted.statement,
                            "asserted_by": extracted.asserted_by,
                            "polarity": extracted.polarity,
                            "modality": extracted.modality,
                            "spans": verified_spans,
                            "support_status": support.status,
                            "support_score": support.score,
                            "support_method": support.method,
                        }
                    )
        predictions[example.id] = {
            "relevance": relevance.decision,
            "claims": claims,
        }
        latencies_ms.append((time.perf_counter() - started) * 1000.0)
    return predictions, latencies_ms, attempted_support_methods


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[index], 4)


def _render_markdown(report: dict[str, Any]) -> str:
    """Render the P-804 evaluation report template."""
    metrics = report["metrics"]
    gates = report["gates"]
    dataset = report["dataset"]
    calibration = metrics["judge_calibration"]
    kappa = metrics["annotator_kappa"]
    verdict = "ship" if gates["passed"] else "reject"
    lines = [
        "# Eval report: C-007 understanding pipeline / Task 7 support tickets",
        f"Date: {dataset.get('label_date') or 'not recorded'}        "
        "Author: automated harness",
        f"Verdict: **{verdict}**",
        "Hypothesis tested: H-007 two-gate grounding on support tickets        "
        f"Baseline version: {dataset.get('version')}        "
        f"Candidate version: {dataset.get('version')}",
        "",
        "## Data",
        "",
        f"Gold set version: {dataset.get('version')} (synthetic: "
        f"{dataset.get('synthetic')})",
        f"Size: **{report['n']}**          How sampled: {dataset.get('how_sampled')}",
        f"Sources: {', '.join(dataset.get('sources') or [])}",
        f"Languages: {', '.join(dataset.get('languages') or [])}",
        f"Tenants: {', '.join(dataset.get('tenants') or [])}",
        f"Normalisation policy: {dataset.get('normalisation_policy_version')}",
        f"Label date: {dataset.get('label_date')}",
        f"Labellers: automated synthetic labels; agreement (kappa) on support: "
        f"{kappa.get('kappa')} (n={kappa.get('n')})",
        "Overlap with prompt examples checked: "
        f"{dataset.get('overlap_with_prompt_examples_checked')}",
        "",
        "## Results (always with interval)",
        "",
        "| Metric | Baseline | Candidate | Paired difference, 95% interval | "
        "Gate | Pass |",
        "|---|---|---|---|---|---|",
    ]
    gate_by_name = {gate["name"]: gate for gate in gates["gates"]}

    def row(
        name: str,
        candidate: str,
        baseline: str,
        paired: str,
        gate_name: str | None,
    ) -> str:
        if gate_name is None:
            gate_text = "not gated"
            passed = "n/a"
        else:
            gate = gate_by_name.get(gate_name)
            gate_text = gate["detail"] if gate else ""
            passed = "PASS" if gate and gate["passed"] else "FAIL"
        return (
            f"| {name} | {baseline} | {candidate} | {paired} | {gate_text} | {passed} |"
        )

    paired = metrics.get("paired_difference") or {}
    paired_text = (
        f"{paired.get('difference')} [{paired.get('lower')}, {paired.get('upper')}]"
        if paired
        else "not measured"
    )
    lines.extend(
        [
            row(
                "Exact-quote rate",
                f"{metrics['exact_quote_rate']:.4f}",
                "n/a",
                "n/a",
                "exact_quote_rate",
            ),
            row(
                "Support rate (quote entails claim)",
                f"{metrics['support_rate']:.4f} "
                f"(lower {metrics['support_lower_bound_95']:.4f})",
                "n/a",
                paired_text,
                "support_rate_lower_bound",
            ),
            row(
                "Claim recall",
                f"{metrics['claim_recall']:.4f}",
                "n/a",
                "n/a",
                "claim_recall_target",
            ),
            row(
                "Field accuracy",
                f"{metrics['field_accuracy']:.4f}",
                "n/a",
                "n/a",
                None,
            ),
            row(
                "Stored-claim precision",
                f"{metrics['stored_claim_precision']:.4f}",
                "n/a",
                "n/a",
                "stored_claim_precision",
            ),
            "",
            f"By field: `{metrics['field_accuracy_by_field']}`",
            "",
            "### Slices (report the worst, not the average)",
            "",
            f"Worst support slice: `{metrics['worst_slice']}`",
            "",
            f"By source, language, segment and length: `{metrics['slices']}`",
            "",
            f"Relevance by source: `{metrics['relevance']}`",
            "",
            "## Judge check (if a model graded anything)",
            "",
            f"Status: {calibration.get('status')}        "
            f"Sensitivity: {calibration.get('sensitivity')}        "
            f"Specificity: {calibration.get('specificity')} on "
            f"{calibration.get('n')} human labels. "
            f"Corrected rate: {calibration.get('corrected_pass_rate')}",
            "",
            "## Errors read by hand (at least 30)",
            "",
            "| Error type (see P-306) | Count | Example ID | Fix |",
            "|---|---|---|---|",
        ]
    )
    errors_by_type = metrics.get("errors_by_type") or {}
    failures = metrics.get("support_failures") or []
    violations = metrics.get("quote_violations") or []
    first_support = failures[0].get("example_id") if failures else ""
    first_quote = violations[0].get("example_id") if violations else ""
    lines.append(
        f"| ERR-01 fabricated quote | {errors_by_type.get('ERR-01', 0)} | "
        f"{first_quote} | repair once, else discard |"
    )
    lines.append(
        f"| ERR-02 misgrounded | {errors_by_type.get('ERR-02', 0)} | "
        f"{first_support} | route to review/discard |"
    )
    lines.append(
        f"| ERR-03 partial support | {errors_by_type.get('ERR-03', 0)} | "
        f"{first_support} | route to review |"
    )
    lines.extend(
        [
            "",
            "## Cost and latency per tenant/task",
            "",
            "| Tenant | Task | Items | Cost per 1,000 USD | p95 ms |",
            "|---|---|---|---|---|",
        ]
    )
    for item in report["throughput_cost"]:
        lines.append(
            f"| {item['tenant_id']} | {item['task']} | {item['items']} | "
            f"{item['cost_per_1000_usd']} | {item['p95_latency_ms']} |"
        )
    lines.extend(
        [
            "",
            f"Redaction gold set: `{report['redaction']}`",
            "",
            "## Gates",
            "",
            "| Gate | Status | Detail |",
            "|---|---|---|",
        ]
    )
    for gate in gates["gates"]:
        lines.append(
            f"| {gate['name']} | {'PASS' if gate['passed'] else 'FAIL'} | "
            f"{gate['detail']} |"
        )
    lines.extend(
        [
            "",
            "## Decision",
            "",
            f"On n={report['n']} items, exact-quote rate is "
            f"{metrics['exact_quote_rate']:.4f} and support rate is "
            f"{metrics['support_rate']:.4f} (one-sided 95% lower bound "
            f"{metrics['support_lower_bound_95']:.4f}); verdict: {verdict}.",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--manifest", default=str(DEFAULT_TICKET_MANIFEST))
    parser.add_argument("--redaction", default=str(DEFAULT_REDACTION))
    parser.add_argument("--redaction-manifest", default=str(DEFAULT_REDACTION_MANIFEST))
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    parser.add_argument("--write-baseline", default="")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    parser.add_argument("--markdown", default=str(DEFAULT_MARKDOWN))
    parser.add_argument("--tenant-id", default="default")
    args = parser.parse_args(argv)

    manifest = _load_manifest(Path(args.manifest))
    redaction_manifest = _load_manifest(Path(args.redaction_manifest))
    examples = load_dataset(args.dataset)

    settings = AccountingSettings(tenant_id=__import__("uuid").UUID(int=0))
    predictions, latencies_ms, attempted_support_methods = _predict(examples, settings)

    baseline_map: dict[str, bool] | None = None
    baseline_claim_recall: float | None = None
    baseline_cost: float | None = None
    baseline_error: str | None = None
    baseline_path = Path(args.baseline)
    if not baseline_path.is_file():
        baseline_error = f"Baseline file not found: {baseline_path}"
    else:
        try:
            baseline_data = json.loads(baseline_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            baseline_error = f"Baseline file could not be read: {exc}"
        else:
            if not isinstance(baseline_data, dict):
                baseline_error = "Baseline file must contain a JSON object"
            else:
                raw_support = baseline_data.get("item_support")
                raw_recall = baseline_data.get("claim_recall")
                raw_cost = baseline_data.get("cost_per_1000_usd")
                missing: list[str] = []
                if not isinstance(raw_support, dict) or not raw_support:
                    missing.append("item_support")
                if isinstance(raw_recall, bool) or not isinstance(
                    raw_recall, (int, float)
                ):
                    missing.append("claim_recall")
                if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)):
                    missing.append("cost_per_1000_usd")
                if missing:
                    baseline_error = (
                        "Baseline file is incomplete; missing: " + ", ".join(missing)
                    )
                else:
                    baseline_map = {
                        str(key): bool(value) for key, value in raw_support.items()
                    }
                    baseline_claim_recall = float(raw_recall)
                    baseline_cost = float(raw_cost)

    example_dicts = [
        {
            "id": example.id,
            "task": example.task,
            "input": example.input,
            "expected": example.expected,
            "metadata": example.metadata,
        }
        for example in examples
    ]
    evaluation = evaluate_ticket_predictions(
        example_dicts,
        predictions,
        baseline_item_support=baseline_map,
        baseline_claim_recall=baseline_claim_recall,
    )

    redaction_gold = load_redaction_goldset(args.redaction)
    redaction_eval = evaluate_redaction(redaction_gold, RedactionPolicy())
    redaction_gates = [
        {
            "name": "redaction_gold_set_size",
            "passed": len(redaction_gold) == int(redaction_manifest.get("count", 0))
            and len(redaction_gold) >= 200,
            "detail": (
                f"items={len(redaction_gold)} "
                f"manifest_count={redaction_manifest.get('count')}"
            ),
        },
        {
            "name": "redaction_measured",
            "passed": redaction_eval["status"] == "measured"
            and redaction_eval["recall"] is not None
            and redaction_eval["precision"] is not None
            and redaction_eval["recall"] >= REDACTION_MIN_RECALL
            and redaction_eval["precision"] >= REDACTION_MIN_PRECISION,
            "detail": (
                f"recall={redaction_eval['recall']} "
                f"(min {REDACTION_MIN_RECALL}) "
                f"precision={redaction_eval['precision']} "
                f"(min {REDACTION_MIN_PRECISION})"
            ),
        },
    ]

    p95_latency = _p95(latencies_ms)
    total_seconds = sum(latencies_ms) / 1000.0
    feedback_items = sum(1 for item in example_dicts if item["expected"].get("claims"))
    extraction_cost = estimate_extraction_cost_per_1000()
    extraction_cost_uplift = estimate_extraction_cost_per_1000(tokenizer_uplift=1.30)
    support_tokens_in = 1200
    support_tokens_out = 120
    support_full_sonnet = round(
        (
            (support_tokens_in / 1_000_000 * 2.00)
            + (support_tokens_out / 1_000_000 * 10.00)
        )
        * 1000,
        4,
    )
    escalation_fraction = sum(
        1 for method in attempted_support_methods if method != "deterministic_exact"
    ) / max(1, len(attempted_support_methods))
    deterministic_fraction = 1.0 - escalation_fraction
    cascade_cost = round(extraction_cost + support_full_sonnet * escalation_fraction, 4)
    throughput_cost = [
        {
            "tenant_id": args.tenant_id,
            "task": "extraction",
            "items": len(examples),
            "cost_per_1000_usd": extraction_cost,
            "cost_per_1000_usd_with_tokenizer_uplift": extraction_cost_uplift,
            "p95_latency_ms": p95_latency,
            "throughput_items_per_second": round(len(examples) / total_seconds, 2)
            if total_seconds > 0
            else None,
            "measured": "offline deterministic harness (no paid model calls)",
        },
        {
            "tenant_id": args.tenant_id,
            "task": "support_cascade",
            "items": feedback_items,
            "cost_per_1000_usd": cascade_cost,
            "cost_per_1000_usd_estimated": cascade_cost,
            "cost_per_1000_usd_full_sonnet": support_full_sonnet,
            "deterministic_fraction": round(deterministic_fraction, 4),
            "judge_escalation_fraction": round(escalation_fraction, 4),
            "p95_latency_ms": p95_latency,
            "measured": "offline deterministic harness (no paid model calls)",
        },
    ]

    gate_result = evaluation["gates"]
    gate_result["gates"].extend(redaction_gates)
    if baseline_error is not None and not args.write_baseline:
        gate_result["gates"].append(
            {
                "name": "baseline_required",
                "passed": False,
                "detail": baseline_error,
            }
        )
    if baseline_cost is not None:
        gate_result["gates"].append(
            {
                "name": "cost_within_15pct_of_baseline",
                "passed": extraction_cost <= baseline_cost * 1.15,
                "detail": (
                    f"cost_per_1000_usd={extraction_cost} "
                    f"baseline={baseline_cost} (max +15%)"
                ),
            }
        )
    gate_result["passed"] = all(gate["passed"] for gate in gate_result["gates"])

    sources = sorted(
        {
            str((item.get("metadata") or {}).get("source") or "unknown")
            for item in example_dicts
        }
    )
    languages = sorted(
        {
            str((item.get("metadata") or {}).get("language") or "unknown")
            for item in example_dicts
        }
    )
    tenants = sorted(
        {
            str((item.get("metadata") or {}).get("tenant") or args.tenant_id)
            for item in example_dicts
        }
    )
    report: dict[str, Any] = {
        "dataset": {
            "version": manifest.get("version"),
            "count": manifest.get("count"),
            "items_loaded": len(examples),
            "normalisation_policy_version": manifest.get(
                "normalisation_policy_version"
            ),
            "label_date": manifest.get("label_date"),
            "sources": sources,
            "languages": languages,
            "tenants": tenants,
            "how_sampled": manifest.get("how_sampled")
            or (
                "synthetic template generator"
                if manifest.get("synthetic")
                else "not recorded"
            ),
            "overlap_with_prompt_examples_checked": manifest.get(
                "overlap_with_prompt_examples_checked", False
            ),
            "synthetic": manifest.get("synthetic", False),
        },
        "n": evaluation["n"],
        "metrics": evaluation["metrics"],
        "gates": gate_result,
        "redaction": redaction_eval,
        "throughput_cost": throughput_cost,
    }

    if args.write_baseline:
        baseline_path = Path(args.write_baseline)
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(
            json.dumps(
                {
                    "version": manifest.get("version"),
                    "claim_recall": evaluation["metrics"]["claim_recall"],
                    "cost_per_1000_usd": extraction_cost,
                    "item_support": evaluation["item_support"],
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    markdown_path = Path(args.markdown)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.write_text(_render_markdown(report), encoding="utf-8")

    print(_render_markdown(report))
    return 0 if gate_result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
