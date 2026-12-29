import json
from pathlib import Path
from tempfile import TemporaryDirectory

from evals.report import (
    render_markdown_report,
    write_json_report,
    write_markdown_report,
)
from evals.runner import run_evaluation


def make_report():
    with TemporaryDirectory() as directory:
        dataset = Path(directory) / "dataset.jsonl"
        dataset.write_text(
            '{"id":"ext-001","task":"extraction",'
            '"input":{"text":"Cannot export CSV"},'
            '"expected":{"issue":"CSV export failure"}}\n',
            encoding="utf-8",
        )

        return run_evaluation(
            dataset,
            lambda data: {"issue": "CSV export failure"},
            ["exact_match", "field_accuracy"],
        )


def test_json_report_contains_aggregate_metrics():
    report = make_report()

    with TemporaryDirectory() as directory:
        output = write_json_report(report, Path(directory) / "report.json")
        data = json.loads(output.read_text(encoding="utf-8"))

    assert data["total_examples"] == 1
    assert data["metrics"]["exact_match"] == 1.0
    assert "dataset_version" not in data


def test_json_report_uses_manifest_version(tmp_path):
    dataset_dir = tmp_path / "gold" / "v2"
    dataset_dir.mkdir(parents=True)
    items = dataset_dir / "items.jsonl"
    items.write_text(
        '{"id":"ext-001","task":"extraction",'
        '"input":{"text":"Cannot export CSV"},'
        '"expected":{"issue":"CSV export failure"}}\n',
        encoding="utf-8",
    )
    manifest = {
        "version": "v2",
        "description": "test",
        "label_date": "2026-01-01",
        "normalisation_policy_version": "nfkc_ws_punct_v1",
        "count": 1,
        "items_file": "items.jsonl",
    }
    (dataset_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    report = run_evaluation(
        items,
        lambda data: {"issue": "CSV export failure"},
        ["exact_match"],
    )
    output = write_json_report(report, tmp_path / "report.json")
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["dataset_version"] == "v2"


def test_json_report_contains_prediction_details():
    report = make_report()

    with TemporaryDirectory() as directory:
        output = write_json_report(report, Path(directory) / "report.json")
        data = json.loads(output.read_text(encoding="utf-8"))

    assert data["examples"][0]["predicted"] == {"issue": "CSV export failure"}


def test_json_report_creates_parent_directories():
    report = make_report()

    with TemporaryDirectory() as directory:
        output = write_json_report(
            report,
            Path(directory) / "nested" / "report.json",
        )

        assert output.is_file()


def test_markdown_report_contains_aggregate_metrics():
    report = make_report()
    markdown = render_markdown_report(report)

    assert "# Evaluation Report" in markdown
    assert "exact_match" in markdown
    assert "1.0000" in markdown


def test_markdown_report_contains_prediction_details():
    report = make_report()
    markdown = render_markdown_report(report)

    assert "## Prediction Details" in markdown
    assert "CSV export failure" in markdown
    assert "**Expected:**" in markdown
    assert "**Predicted:**" in markdown


def test_markdown_report_can_be_written():
    report = make_report()

    with TemporaryDirectory() as directory:
        output = write_markdown_report(
            report,
            Path(directory) / "report.md",
        )

        assert output.is_file()
        assert "# Evaluation Report" in output.read_text(encoding="utf-8")
