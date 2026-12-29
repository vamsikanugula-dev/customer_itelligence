"""Statistical helpers for eval gates: paired intervals and B-cubed bounds."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

Z_ONE_SIDED_95 = 1.6448536269514722
Z_TWO_SIDED_95 = 1.959963984540054


def _betacf(a: float, b: float, x: float) -> float:
    max_iter = 200
    eps = 3e-12
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < 1e-30:
        d = 1e-30
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def regularized_beta(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log1p(-x)
    )
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def beta_ppf(p: float, a: float, b: float) -> float:
    """Inverse regularized incomplete beta by bisection."""
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    low, high = 0.0, 1.0
    for _ in range(120):
        mid = (low + high) / 2
        if regularized_beta(a, b, mid) < p:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def clopper_pearson_interval(
    successes: int,
    n: int,
    alpha: float = 0.05,
) -> tuple[float, float]:
    """Exact two-sided Clopper-Pearson binomial confidence interval."""
    if n <= 0:
        return 0.0, 0.0
    lower = 0.0 if successes <= 0 else beta_ppf(alpha / 2, successes, n - successes + 1)
    upper = (
        1.0 if successes >= n else beta_ppf(1 - alpha / 2, successes + 1, n - successes)
    )
    return lower, upper


def wilson_interval(
    successes: int,
    n: int,
    z: float = Z_TWO_SIDED_95,
) -> tuple[float, float]:
    """Backwards-compatible name: exact Clopper-Pearson interval."""
    del z
    return clopper_pearson_interval(successes, n)


def wilson_score_interval(
    successes: int,
    n: int,
    z: float = Z_TWO_SIDED_95,
) -> tuple[float, float]:
    """Wilson score interval used by Newcombe's paired difference method."""
    if n <= 0:
        return 0.0, 0.0
    p = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = z * math.sqrt(max(0.0, p * (1.0 - p) / n + z2 / (4.0 * n * n))) / denom
    return max(0.0, center - half), min(1.0, center + half)


def one_sided_lower_bound(successes: int, n: int, alpha: float = 0.05) -> float:
    """Exact one-sided 95% lower bound (Clopper-Pearson)."""
    if n <= 0 or successes <= 0:
        return 0.0
    return beta_ppf(alpha, successes, n - successes + 1)


def mcnemar_exact_p_value(b: int, c: int) -> float:
    """Exact two-sided McNemar p-value from discordant pair counts."""
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(0, min(b, c) + 1)) / (2**n)
    return min(1.0, 2 * tail)


def paired_difference_interval(
    baseline_scores: Sequence[bool],
    candidate_scores: Sequence[bool],
    confidence: float = 0.95,
) -> dict[str, float | int]:
    """Paired difference (candidate - baseline), Newcombe method 10.

    Uses Wilson score limits and the paired binary phi correlation, so the
    interval changes when the same marginal counts come from different
    pairings.
    """
    if len(baseline_scores) != len(candidate_scores):
        raise ValueError("Paired comparison requires the same items")
    n = len(baseline_scores)
    if n == 0:
        raise ValueError("Paired comparison requires at least one item")
    baseline_bools = [bool(value) for value in baseline_scores]
    candidate_bools = [bool(value) for value in candidate_scores]
    both_pass = sum(
        1
        for base, cand in zip(baseline_bools, candidate_bools, strict=True)
        if base and cand
    )
    baseline_only = sum(
        1
        for base, cand in zip(baseline_bools, candidate_bools, strict=True)
        if base and not cand
    )
    candidate_only = sum(
        1
        for base, cand in zip(baseline_bools, candidate_bools, strict=True)
        if not base and cand
    )
    both_fail = n - both_pass - baseline_only - candidate_only
    b = candidate_only
    c = baseline_only
    baseline_pass = both_pass + baseline_only
    candidate_pass = both_pass + candidate_only
    p1 = baseline_pass / n
    p2 = candidate_pass / n
    alpha = 1 - confidence
    z = 1.959963984540054 if confidence == 0.95 else None
    if z is None:
        from statistics import NormalDist

        z = NormalDist().inv_cdf(1.0 - alpha / 2.0)
    l1, u1 = wilson_score_interval(baseline_pass, n, z)
    l2, u2 = wilson_score_interval(candidate_pass, n, z)
    phi_denom = math.sqrt(
        (both_pass + baseline_only)
        * (candidate_only + both_fail)
        * (both_pass + candidate_only)
        * (baseline_only + both_fail)
    )
    phi = (
        (both_pass * both_fail - baseline_only * candidate_only) / phi_denom
        if phi_denom
        else 0.0
    )
    diff = p2 - p1
    lower = diff - math.sqrt(
        max(
            0.0,
            (p2 - l2) ** 2 - 2.0 * phi * (p2 - l2) * (u1 - p1) + (u1 - p1) ** 2,
        )
    )
    upper = diff + math.sqrt(
        max(
            0.0,
            (u2 - p2) ** 2 - 2.0 * phi * (u2 - p2) * (p1 - l1) + (p1 - l1) ** 2,
        )
    )
    return {
        "n": n,
        "baseline_rate": round(p1, 6),
        "candidate_rate": round(p2, 6),
        "difference": round(diff, 6),
        "lower": round(max(-1.0, lower), 6),
        "upper": round(min(1.0, upper), 6),
        "discordant_candidate_only": b,
        "discordant_baseline_only": c,
        "mcnemar_p": round(mcnemar_exact_p_value(b, c), 6),
        "confidence": confidence,
    }


def bootstrap_mean_lower_bound(
    values: Sequence[float],
    *,
    resamples: int = 2000,
    seed: int = 0,
    confidence: float = 0.95,
) -> float:
    """One-sided bootstrap lower bound over independent clusters."""
    if not values:
        raise ValueError("Bootstrap requires at least one cluster value")
    rng = random.Random(seed)
    n = len(values)
    means = []
    for _ in range(resamples):
        total = 0.0
        for _ in range(n):
            total += values[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    alpha_index = max(0, int((1 - confidence) * resamples) - 1)
    return means[alpha_index]


def cohen_kappa(
    labels_a: Sequence[str],
    labels_b: Sequence[str],
) -> float:
    """Cohen's kappa for two raters over the same items."""
    if len(labels_a) != len(labels_b) or not labels_a:
        raise ValueError("Kappa requires paired non-empty labels")
    n = len(labels_a)
    categories = set(labels_a) | set(labels_b)
    observed = sum(a == b for a, b in zip(labels_a, labels_b, strict=True)) / n
    expected = sum(
        (labels_a.count(cat) / n) * (labels_b.count(cat) / n) for cat in categories
    )
    if expected == 1.0:
        return 1.0
    return (observed - expected) / (1 - expected)
