"""U3 tests: gates, paired stats, calibration, versioned datasets."""

import json

import pytest
from evals.calibration import calibrate_judge, rogan_gladen
from evals.gates import evaluate_gates, render_gate_report
from evals.metrics import exact_quote_rate, get_metric
from evals.normalisation import (
    NORMALISATION_POLICY_VERSION,
    load_versioned_dataset,
)
from evals.stats import (
    cohen_kappa,
    paired_difference_interval,
    wilson_interval,
)


def test_insufficient_gold_set_fails_explicitly():
    result = evaluate_gates(kind="extraction", n=10, exact_quote_rate=1.0)
    assert result["passed"] is False
    size_gate = result["gates"][0]
    assert "insufficient gold set: n < minimum" in size_gate["detail"]
    assert "FAIL" in render_gate_report(result)


def test_gate_failure_on_support_drop_and_quote_rate():
    dropped = evaluate_gates(
        kind="extraction",
        n=500,
        support_lower=0.95,
        paired_diff_lower=-0.03,
        exact_quote_rate=1.0,
    )
    assert dropped["passed"] is False
    names = {g["name"] for g in dropped["gates"] if not g["passed"]}
    assert "paired_candidate_minus_baseline" in names

    fuzzy_quote = evaluate_gates(kind="extraction", n=500, exact_quote_rate=0.99)
    assert fuzzy_quote["passed"] is False


def test_identity_gate_fails_closed_and_enables():
    disabled = evaluate_gates(kind="identity", n=400, identity_auto_link_lower=0.97)
    assert disabled["passed"] is False
    assert disabled["auto_link_disabled"] is True
    enabled = evaluate_gates(kind="identity", n=400, identity_auto_link_lower=0.99)
    assert enabled["passed"] is True
    assert enabled["auto_link_disabled"] is False
    unmeasured = evaluate_gates(kind="identity", n=400)
    assert unmeasured["auto_link_disabled"] is True


def test_paired_interval_is_paired():
    baseline = [True] * 100 + [False] * 20
    candidate = [True] * 115 + [False] * 5
    result = paired_difference_interval(baseline, candidate)
    assert result["n"] == 120
    assert result["discordant_candidate_only"] == 15
    assert result["lower"] <= result["difference"] <= result["upper"]
    with pytest.raises(ValueError):
        paired_difference_interval([True], [True, False])


def test_wilson_and_kappa():
    low, high = wilson_interval(98, 100)
    assert round(low * 100, 1) == 93.0
    assert round(high * 100, 1) == 99.8
    assert cohen_kappa(["a", "b", "a"], ["a", "b", "a"]) == 1.0


def test_exact_quote_metric_rejects_fuzzy_and_bad_offsets():
    metric = get_metric("exact_quote_rate")
    source = {"text": "hello world"}
    assert metric({}, {"quote": "world"}, source) == 1.0
    assert metric({}, {"quote": "word"}, source) == 0.0
    assert (
        exact_quote_rate(
            {},
            {"quotes": ["world"], "offsets": [[6, 11]]},
            source,
        )
        == 1.0
    )
    assert (
        exact_quote_rate(
            {},
            {"quotes": ["world"], "offsets": [[0, 5]]},
            source,
        )
        == 0.0
    )
    # A predictor-supplied source_text cannot establish quote support.
    assert (
        metric(
            {},
            {"source_text": "invented world", "quote": "world"},
            source,
        )
        == 1.0
    )
    assert (
        metric(
            {},
            {"source_text": "invented text", "quote": "invented"},
            source,
        )
        == 0.0
    )


def test_support_gate_requires_measurement():
    missing = evaluate_gates(kind="support", n=500)
    assert missing["passed"] is False
    assert any(
        gate["name"] == "support_rate" and not gate["passed"]
        for gate in missing["gates"]
    )
    present = evaluate_gates(kind="support", n=500, support_lower=0.95)
    assert present["passed"] is True


def test_identity_gate_rejects_non_finite_bounds():
    for bad in (float("nan"), float("inf"), -0.1, 1.1):
        result = evaluate_gates(kind="identity", n=313, identity_auto_link_lower=bad)
        assert result["passed"] is False
        assert result["auto_link_disabled"] is True


def test_paired_interval_depends_on_pairing():
    same_pairing = paired_difference_interval(
        [True] * 50 + [False] * 50,
        [True] * 50 + [False] * 50,
    )
    reversed_pairing = paired_difference_interval(
        [True] * 50 + [False] * 50,
        [False] * 50 + [True] * 50,
    )
    assert same_pairing["difference"] == 0.0
    assert reversed_pairing["difference"] == 0.0
    assert same_pairing["lower"] > reversed_pairing["lower"]
    assert same_pairing["upper"] < reversed_pairing["upper"]


def test_judge_calibration_requires_100_labels_and_corrects():
    short = calibrate_judge([True] * 10, [True] * 10)
    assert short.status.startswith("insufficient")
    assert short.corrected_pass_rate is None
    human = [True] * 50 + [False] * 50
    # Judge sensitivity 0.9, specificity 0.9
    judge = [True] * 45 + [False] * 5 + [True] * 5 + [False] * 45
    report = calibrate_judge(human, judge)
    assert report.status == "calibrated"
    assert report.sensitivity == pytest.approx(0.9)
    assert report.specificity == pytest.approx(0.9)
    assert report.to_dict()["diagnostic_only"] is True
    assert rogan_gladen(0.5, 0.9, 0.9) == pytest.approx(0.5)


def test_versioned_dataset_requires_manifest(tmp_path):
    (tmp_path / "items.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unversioned"):
        load_versioned_dataset(tmp_path)
    manifest = {
        "version": "v1",
        "description": "test",
        "label_date": "2026-01-01",
        "normalisation_policy_version": NORMALISATION_POLICY_VERSION,
        "count": 1,
        "items_file": "items.jsonl",
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    loaded_manifest, lines = load_versioned_dataset(tmp_path)
    assert loaded_manifest["version"] == "v1"
    assert len(lines) == 1
