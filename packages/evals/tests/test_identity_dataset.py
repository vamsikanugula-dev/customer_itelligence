from pathlib import Path

from evals.dataset import load_dataset

DATASET = Path(__file__).resolve().parents[1] / "datasets" / "identity" / "v1.jsonl"


def test_identity_gold_dataset_loads_with_harness():
    examples = load_dataset(DATASET)

    assert len(examples) >= 100
    assert all(example.task == "identity" for example in examples)
    assert all(
        isinstance(example.expected, dict)
        and "entity_id" in example.expected
        and "outcome" in example.expected
        for example in examples
    )
