import json

import pytest
from evals.dataset import EvaluationExample, load_dataset


def write_jsonl(tmp_path, records):
    path = tmp_path / "dataset.jsonl"
    path.write_text(
        "\n".join(
            record if isinstance(record, str) else json.dumps(record)
            for record in records
        ),
        encoding="utf-8",
    )
    return path


def valid_record(**overrides):
    record = {
        "id": "ext-001",
        "task": "extraction",
        "input": {"text": "CSV export is broken"},
        "expected": {"issue": "CSV export failure"},
    }
    record.update(overrides)
    return record


def test_loads_valid_dataset(tmp_path):
    path = write_jsonl(tmp_path, [valid_record()])

    examples = load_dataset(path)

    assert len(examples) == 1
    assert isinstance(examples[0], EvaluationExample)
    assert examples[0].id == "ext-001"
    assert examples[0].task == "extraction"


def test_metadata_defaults_to_empty_dict(tmp_path):
    examples = load_dataset(write_jsonl(tmp_path, [valid_record()]))

    assert examples[0].metadata == {}


def test_preserves_metadata(tmp_path):
    record = valid_record(metadata={"source": "ticket", "version": "v1"})

    examples = load_dataset(write_jsonl(tmp_path, [record]))

    assert examples[0].metadata == {"source": "ticket", "version": "v1"}


def test_expected_can_be_null(tmp_path):
    examples = load_dataset(write_jsonl(tmp_path, [valid_record(expected=None)]))

    assert examples[0].expected is None


def test_ignores_blank_lines(tmp_path):
    path = write_jsonl(tmp_path, [valid_record(), "", valid_record(id="ext-002")])

    assert len(load_dataset(path)) == 2


def test_rejects_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_dataset(tmp_path / "missing.jsonl")


def test_rejects_empty_dataset(tmp_path):
    path = write_jsonl(tmp_path, ["", "   "])

    with pytest.raises(ValueError, match="empty"):
        load_dataset(path)


def test_rejects_malformed_json(tmp_path):
    path = write_jsonl(tmp_path, ["{invalid json}"])

    with pytest.raises(ValueError, match="Invalid JSON on line 1"):
        load_dataset(path)


def test_rejects_non_object_record(tmp_path):
    path = write_jsonl(tmp_path, [["not", "an", "object"]])

    with pytest.raises(ValueError, match="JSON object"):
        load_dataset(path)


def test_rejects_missing_fields(tmp_path):
    record = {"id": "ext-001", "task": "extraction"}

    with pytest.raises(ValueError, match="missing fields"):
        load_dataset(write_jsonl(tmp_path, [record]))


def test_rejects_unknown_fields(tmp_path):
    record = valid_record(unexpected="value")

    with pytest.raises(ValueError, match="unknown fields"):
        load_dataset(write_jsonl(tmp_path, [record]))


def test_rejects_duplicate_ids(tmp_path):
    path = write_jsonl(
        tmp_path,
        [valid_record(), valid_record(task="identity")],
    )

    with pytest.raises(ValueError, match="duplicate id"):
        load_dataset(path)


def test_rejects_empty_id(tmp_path):
    with pytest.raises(ValueError, match="id"):
        load_dataset(write_jsonl(tmp_path, [valid_record(id=" ")]))


def test_rejects_non_string_task(tmp_path):
    with pytest.raises(ValueError, match="unsupported task"):
        load_dataset(write_jsonl(tmp_path, [valid_record(task=["extraction"])]))


def test_rejects_unsupported_task(tmp_path):
    with pytest.raises(ValueError, match="unsupported task"):
        load_dataset(write_jsonl(tmp_path, [valid_record(task="unknown")]))


def test_rejects_non_object_input(tmp_path):
    with pytest.raises(ValueError, match="input must be a JSON object"):
        load_dataset(write_jsonl(tmp_path, [valid_record(input="text")]))


def test_rejects_non_object_metadata(tmp_path):
    record = valid_record(metadata=["invalid"])

    with pytest.raises(ValueError, match="metadata must be a JSON object"):
        load_dataset(write_jsonl(tmp_path, [record]))
