from __future__ import annotations

from evals.tickets import evaluate_ticket_predictions, verify_exact_quotes


def _example(example_id: str, text: str, expected_relevance: str = "feedback"):
    claim = {
        "claim_type": "pain",
        "statement": text,
        "asserted_by": "customer",
        "polarity": "affirmed",
        "modality": "happened",
        "quote": text,
        "support_status": "supported",
    }
    return {
        "id": example_id,
        "task": "extraction",
        "input": {"text": text, "source": "zendesk"},
        "expected": {
            "relevance": expected_relevance,
            "support_status": "supported",
            "claims": [claim] if expected_relevance == "feedback" else [],
        },
        "metadata": {"source": "zendesk", "human_support": "supported"},
    }


def test_exact_quote_check_rejects_fuzzy_or_offset_mismatch() -> None:
    text = "Customer cannot export report 1 to CSV."
    good = verify_exact_quotes(
        text,
        [
            {
                "spans": [
                    {
                        "quote": text,
                        "char_start": 0,
                        "char_end": len(text),
                    }
                ]
            }
        ],
    )
    assert good["rate"] == 1.0 and good["verified"] == 1
    bad = verify_exact_quotes(
        text,
        [{"spans": [{"quote": "Customer cannot export report 2 to CSV."}]}],
    )
    assert bad["rate"] == 0.0 and bad["violations"]
    mismatch = verify_exact_quotes(
        text,
        [
            {
                "spans": [
                    {
                        "quote": "Customer cannot export report 1 to CSV.",
                        "char_start": 0,
                        "char_end": 5,
                    }
                ]
            }
        ],
    )
    assert mismatch["rate"] == 0.0
    assert mismatch["violations"][0]["reason"] == "offset_mismatch"


def test_ticket_eval_fails_closed_on_small_gold_set() -> None:
    example = _example("e1", "Customer cannot export report 1 to CSV.")
    predicted_claim = {
        "claim_type": "pain",
        "statement": "Customer cannot export report 1 to CSV.",
        "asserted_by": "customer",
        "polarity": "affirmed",
        "modality": "happened",
        "spans": [{"quote": "Customer cannot export report 1 to CSV."}],
        "support_status": "supported",
    }
    result = evaluate_ticket_predictions(
        [example],
        {"e1": {"relevance": "feedback", "claims": [predicted_claim]}},
    )
    assert result["metrics"]["exact_quote_rate"] == 1.0
    assert result["metrics"]["field_accuracy"] == 1.0
    assert result["gates"]["passed"] is False
    names = {gate["name"]: gate["passed"] for gate in result["gates"]["gates"]}
    assert names["extraction_gold_set_size"] is False
    assert names["annotator_kappa"] is False
    assert names["support_rate_lower_bound"] is False


def test_ticket_eval_fails_on_inexact_quote_and_reports_relevance() -> None:
    examples = [
        _example("e1", "Customer cannot export report 1 to CSV."),
        _example("e2", "Out of office reply", expected_relevance="noise"),
    ]
    predictions = {
        "e1": {
            "relevance": "feedback",
            "claims": [
                {
                    "claim_type": "pain",
                    "statement": "Customer cannot export report 1 to CSV.",
                    "asserted_by": "customer",
                    "polarity": "affirmed",
                    "modality": "happened",
                    "spans": [{"quote": "Customer cannot export report 2 to CSV."}],
                    "support_status": "supported",
                }
            ],
        },
        "e2": {"relevance": "noise", "claims": []},
    }
    result = evaluate_ticket_predictions(examples, predictions)
    assert result["metrics"]["exact_quote_rate"] == 0.0
    assert result["metrics"]["relevance"]["per_source"]["zendesk"]["precision"] == 1.0
    assert result["metrics"]["relevance"]["per_source"]["zendesk"]["recall"] == 1.0


def test_ticket_eval_reports_p305_cardinality_and_p307_slices() -> None:
    example = _example("e1", "Customer cannot export report 1 to CSV.")
    claims = []
    for index in range(6):
        claims.append(
            {
                "claim_type": "pain",
                "statement": f"Claim {index}",
                "asserted_by": "customer",
                "polarity": "affirmed",
                "modality": "happened",
                "spans": [{"quote": "Customer cannot export report 1 to CSV."}],
                "support_status": "supported",
            }
        )
    result = evaluate_ticket_predictions(
        [example],
        {"e1": {"relevance": "feedback", "claims": claims}},
    )
    cardinality = result["metrics"]["claims_per_item"]
    assert cardinality["max"] == 6
    assert cardinality["flagged_items"] == ["e1"]
    assert set(result["metrics"]["slices"]) == {
        "source",
        "language",
        "segment",
        "length",
    }
    assert "ERR-02" in result["metrics"]["errors_by_type"]


def test_ticket_eval_requires_matching_evidence_and_counts_unsupported() -> None:
    example = _example("e1", "Customer cannot export report 1 to CSV.")
    bad_evidence = {
        "claim_type": "pain",
        "statement": "Customer cannot export report 1 to CSV.",
        "asserted_by": "customer",
        "polarity": "affirmed",
        "modality": "happened",
        "spans": [{"quote": "CSV"}],
        "support_status": "unsupported",
    }
    result = evaluate_ticket_predictions(
        [example],
        {"e1": {"relevance": "feedback", "claims": [bad_evidence]}},
    )
    assert result["item_support"]["e1"] is False
    assert result["metrics"]["errors_by_type"]["ERR-02"] == 1

    supported_claim = dict(bad_evidence)
    supported_claim["spans"] = [{"quote": "Customer cannot export report 1 to CSV."}]
    supported_claim["support_status"] = "supported"
    good = evaluate_ticket_predictions(
        [example],
        {"e1": {"relevance": "feedback", "claims": [supported_claim]}},
    )
    assert good["item_support"]["e1"] is True
