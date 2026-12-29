"""Eval gate configuration and verdicts (U3)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

GOLD_SET_MINIMUMS = {
    "extraction": 500,
    "support": 500,
    "identity": 313,
    "smoke": 30,
}

SUPPORT_MIN_LOWER_BOUND = 0.90
PAIRED_DROP_LIMIT = -0.02
ANSWER_FAITHFULNESS_MIN = 0.95
CITATION_PRECISION_MIN = 0.95
CITATION_RECALL_MIN = 1.0
IDENTITY_AUTO_LINK_MIN_LOWER_BOUND = 0.98


@dataclass
class GateVerdict:
    name: str
    passed: bool
    detail: str
    advisory: dict[str, Any] = field(default_factory=dict)


def evaluate_gates(
    *,
    kind: str = "extraction",
    n: int | None = None,
    support_rate: float | None = None,
    support_lower: float | None = None,
    paired_diff_lower: float | None = None,
    exact_quote_rate: float | None = None,
    answer_faithfulness: float | None = None,
    citation_precision: float | None = None,
    citation_recall: float | None = None,
    identity_auto_link_lower: float | None = None,
) -> dict[str, Any]:
    """Evaluate release gates. Insufficient data always fails closed."""
    verdicts: list[GateVerdict] = []
    minimum = GOLD_SET_MINIMUMS.get(kind, 500)

    if n is None or n < minimum:
        verdicts.append(
            GateVerdict(
                name=f"{kind}_gold_set_size",
                passed=False,
                detail=f"insufficient gold set: n < minimum ({n} < {minimum})",
            )
        )
    else:
        verdicts.append(
            GateVerdict(
                name=f"{kind}_gold_set_size",
                passed=True,
                detail=f"n={n} >= minimum={minimum}",
            )
        )

    if exact_quote_rate is not None:
        verdicts.append(
            GateVerdict(
                name="exact_quote_rate",
                passed=exact_quote_rate == 1.0,
                detail=f"exact_quote_rate={exact_quote_rate:.4f} (must equal 1.0)",
            )
        )

    if kind == "support" or support_rate is not None or support_lower is not None:
        if support_lower is None or not math.isfinite(support_lower):
            verdicts.append(
                GateVerdict(
                    name="support_rate",
                    passed=False,
                    detail="support lower bound is not measured",
                )
            )
        elif not 0.0 <= support_lower <= 1.0:
            verdicts.append(
                GateVerdict(
                    name="support_rate",
                    passed=False,
                    detail=(f"support_lower={support_lower!r} is outside [0, 1]"),
                )
            )
        else:
            verdicts.append(
                GateVerdict(
                    name="support_rate_lower_bound",
                    passed=support_lower >= SUPPORT_MIN_LOWER_BOUND,
                    detail=(
                        f"support_lower={support_lower:.4f} "
                        f"(min {SUPPORT_MIN_LOWER_BOUND:.2f})"
                    ),
                )
            )

    if paired_diff_lower is not None:
        verdicts.append(
            GateVerdict(
                name="paired_candidate_minus_baseline",
                passed=paired_diff_lower >= PAIRED_DROP_LIMIT,
                detail=(
                    f"paired_lower={paired_diff_lower:.4f} "
                    f"(min {PAIRED_DROP_LIMIT:.2f})"
                ),
            )
        )

    if answer_faithfulness is not None:
        verdicts.append(
            GateVerdict(
                name="answer_faithfulness",
                passed=answer_faithfulness >= ANSWER_FAITHFULNESS_MIN,
                detail=(
                    f"answer_faithfulness={answer_faithfulness:.4f} "
                    f"(min {ANSWER_FAITHFULNESS_MIN:.2f})"
                ),
            )
        )

    if citation_precision is not None:
        verdicts.append(
            GateVerdict(
                name="citation_precision",
                passed=citation_precision >= CITATION_PRECISION_MIN,
                detail=(
                    f"citation_precision={citation_precision:.4f} "
                    f"(min {CITATION_PRECISION_MIN:.2f})"
                ),
            )
        )

    if citation_recall is not None:
        verdicts.append(
            GateVerdict(
                name="citation_recall",
                passed=citation_recall >= CITATION_RECALL_MIN,
                detail=(f"citation_recall={citation_recall:.4f} (must be 1.0)"),
            )
        )

    auto_link_disabled = False
    if kind == "identity":
        if identity_auto_link_lower is None:
            verdicts.append(
                GateVerdict(
                    name="identity_auto_link_precision",
                    passed=False,
                    detail=(
                        "identity auto-link lower bound is not measured; "
                        "auto-link disabled"
                    ),
                )
            )
            auto_link_disabled = True
        elif (
            not math.isfinite(identity_auto_link_lower)
            or not 0.0 <= identity_auto_link_lower <= 1.0
        ):
            verdicts.append(
                GateVerdict(
                    name="identity_auto_link_precision",
                    passed=False,
                    detail=(
                        "identity auto-link lower bound is invalid "
                        f"({identity_auto_link_lower!r}); auto-link disabled"
                    ),
                )
            )
            auto_link_disabled = True
        elif identity_auto_link_lower < IDENTITY_AUTO_LINK_MIN_LOWER_BOUND:
            verdicts.append(
                GateVerdict(
                    name="identity_auto_link_precision",
                    passed=False,
                    detail=(
                        f"auto-link lower bound "
                        f"{identity_auto_link_lower:.4f} < "
                        f"{IDENTITY_AUTO_LINK_MIN_LOWER_BOUND:.2f}; "
                        "auto-link disabled, route to review"
                    ),
                )
            )
            auto_link_disabled = True
        else:
            verdicts.append(
                GateVerdict(
                    name="identity_auto_link_precision",
                    passed=True,
                    detail=(
                        f"auto-link lower bound "
                        f"{identity_auto_link_lower:.4f} >= "
                        f"{IDENTITY_AUTO_LINK_MIN_LOWER_BOUND:.2f}"
                    ),
                )
            )

    passed = all(verdict.passed for verdict in verdicts)
    return {
        "kind": kind,
        "n": n,
        "minimum": minimum,
        "passed": passed,
        "auto_link_disabled": auto_link_disabled,
        "gates": [
            {"name": v.name, "passed": v.passed, "detail": v.detail} for v in verdicts
        ],
    }


def render_gate_report(result: dict[str, Any]) -> str:
    lines = [
        f"## Release gates ({result['kind']})",
        "",
        f"Verdict: **{'PASS' if result['passed'] else 'FAIL'}**",
        f"Gold set size: n={result['n']} (minimum {result['minimum']})",
        "",
        "| Gate | Status | Detail |",
        "|---|---|---|",
    ]
    for gate in result["gates"]:
        status = "PASS" if gate["passed"] else "FAIL"
        lines.append(f"| {gate['name']} | {status} | {gate['detail']} |")
    if result.get("auto_link_disabled"):
        lines.extend(
            [
                "",
                "**Auto-link is disabled.** Route all non-exact matches to "
                "the review queue.",
            ]
        )
    return "\n".join(lines) + "\n"
