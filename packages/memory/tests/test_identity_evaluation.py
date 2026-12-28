import os
import subprocess
import sys
from pathlib import Path

from memory.identity_evaluation import (
    OfflineHeuristicAdjudicator,
    _plan_example,
    _stage_metrics,
    evaluate_identity_dataset,
    load_identity_examples,
)
from memory.identity_llm import (
    AdjudicationCandidate,
    AdjudicationEvidence,
    AdjudicationRequest,
)
from memory.identity_policy import IdentityPolicy

ROOT = Path(__file__).resolve().parents[3]
DATASET = ROOT / "packages" / "evals" / "datasets" / "identity" / "v1.jsonl"


def test_gold_identity_dataset_is_large_enough_and_labeled():
    examples = load_identity_examples(DATASET)

    assert len(examples) >= 100
    assert all(example["task"] == "identity" for example in examples)
    assert all(
        "entity_id" in example["expected"] and "outcome" in example["expected"]
        for example in examples
    )

    categories = {example.get("metadata", {}).get("category") for example in examples}
    for required in (
        "account_crm_exact",
        "account_domain_unique",
        "account_domain_ambiguous",
        "account_fuzzy_name",
        "account_unknown_crm_with_name",
        "account_cooccurrence",
        "person_email_exact",
        "person_alias_exact",
        "person_fuzzy_name",
    ):
        assert required in categories


def test_identity_pipeline_evaluation_meets_auto_link_precision_target():
    report = evaluate_identity_dataset(
        DATASET,
        adjudicator=OfflineHeuristicAdjudicator(),
    )

    assert report.dataset_size >= 100
    assert set(report.stages) == {
        "deterministic",
        "fuzzy",
        "llm",
        "pipeline",
    }
    assert report.meets_auto_link_precision_target is True
    assert report.auto_link_precision >= 0.98
    assert report.stages["pipeline"].auto_link_coverage > 0.0
    assert report.stages["pipeline"].review_rate > 0.0

    # Fuzzy and LLM stages never auto-link under the review policy.
    assert report.stages["fuzzy"].auto_link_coverage == 0.0
    assert report.stages["llm"].auto_link_coverage == 0.0
    assert report.stages["deterministic"].precision == 1.0
    assert report.stages["fuzzy"].precision == 1.0
    assert report.stages["llm"].precision == 1.0


def test_offline_adjudicator_normalizes_explicit_domain():
    request = AdjudicationRequest(
        tenant_id="evaluation-tenant",
        evidence=AdjudicationEvidence(
            entity_type="account",
            evidence_id="e-1",
            name="Acme Corporation",
            domain=" ACME.COM ",
        ),
        candidates=(
            AdjudicationCandidate(
                entity_type="account",
                entity_id="account-1",
                confidence=0.9,
                signal="fuzzy",
                details={"name": "Acme Corporation", "domain": "acme.com"},
            ),
        ),
        request_key="test-key",
    )

    result = OfflineHeuristicAdjudicator().adjudicate(request)

    assert result.decision == "select"
    assert result.selected_entity_id == "account-1"


def test_stage_metrics_counts_wrong_selection_as_false_negative():
    metrics = _stage_metrics(
        expected_ids=["a"],
        predicted_ids=["b"],
        auto_link_flags=[False],
    )

    assert metrics.precision == 0.0
    assert metrics.recall == 0.0


def test_identity_evaluation_is_deterministic():
    first = evaluate_identity_dataset(
        DATASET,
        adjudicator=OfflineHeuristicAdjudicator(),
    ).to_dict()
    second = evaluate_identity_dataset(
        DATASET,
        adjudicator=OfflineHeuristicAdjudicator(),
    ).to_dict()

    assert first == second


def test_identity_plan_example_uses_domain_when_email_is_invalid():
    example = {
        "id": "e-1",
        "task": "identity",
        "input": {
            "entity_type": "account",
            "evidence": {
                "email": "not-an-email",
                "domain": "acme.example",
            },
            "accounts": [
                {
                    "id": "acct-1",
                    "crm_id": "crm-1",
                    "name": "Acme",
                    "domain": "acme.example",
                }
            ],
            "persons": [],
        },
        "expected": {"entity_id": "acct-1", "outcome": "linked"},
    }

    plan = _plan_example(example, IdentityPolicy())

    assert plan.outcome == "linked"
    assert plan.entity_id == "acct-1"


def test_evaluate_identity_cli_rejects_unconfigured_gateway():
    env = {
        **os.environ,
        "GATEWAY_JWT_SECRET": "",
        "PYTHONPATH": str(ROOT / "packages" / "memory" / "src"),
    }
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "evaluate_identity.py"),
            "--adjudicator",
            "gateway",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "--adjudicator gateway requires GATEWAY_JWT_SECRET" in result.stderr
