import pytest
from evals import cli
from evals.runner import EvaluationReport


def make_report():
    return EvaluationReport(
        dataset_path="dataset.jsonl",
        total_examples=2,
        metrics={"exact_match": 0.95},
        examples=[],
    )


def test_parser_supports_run_command():
    parser = cli.build_parser()

    args = parser.parse_args(
        [
            "run",
            "--dataset",
            "data.jsonl",
            "--predictor",
            "example:predict",
            "--metrics",
            "exact_match",
        ]
    )

    assert args.command == "run"
    assert args.dataset == "data.jsonl"
    assert args.metrics == ["exact_match"]


def test_parser_supports_baseline_create():
    parser = cli.build_parser()

    args = parser.parse_args(
        [
            "baseline",
            "create",
            "--dataset",
            "data.jsonl",
            "--predictor",
            "example:predict",
            "--metrics",
            "exact_match",
            "--output",
            "baseline.json",
            "--allowed-drop",
            "exact_match=0.02",
        ]
    )

    assert args.command == "baseline"
    assert args.baseline_command == "create"
    assert args.allowed_drop == ["exact_match=0.02"]


def test_parser_supports_baseline_check():
    parser = cli.build_parser()

    args = parser.parse_args(
        [
            "baseline",
            "check",
            "--dataset",
            "data.jsonl",
            "--predictor",
            "example:predict",
            "--metrics",
            "exact_match",
            "--baseline",
            "baseline.json",
        ]
    )

    assert args.baseline_command == "check"
    assert args.baseline == "baseline.json"


def test_parse_allowed_drops():
    result = cli._parse_allowed_drops(
        [
            "exact_match=0.02",
            "field_accuracy=0.05",
        ]
    )

    assert result == {
        "exact_match": 0.02,
        "field_accuracy": 0.05,
    }


@pytest.mark.parametrize(
    "values",
    [
        ["invalid"],
        ["=0.02"],
        ["exact_match="],
        ["exact_match=abc"],
        ["exact_match=0.02", "exact_match=0.03"],
    ],
)
def test_parse_allowed_drops_rejects_invalid_values(values):
    with pytest.raises(ValueError):
        cli._parse_allowed_drops(values)


def test_load_predictor_rejects_invalid_reference():
    with pytest.raises(ValueError, match="module:function"):
        cli._load_predictor("invalid-reference")


def test_load_predictor_rejects_missing_function():
    with pytest.raises(AttributeError):
        cli._load_predictor("evals.metrics:missing_function")


def test_run_command_writes_requested_reports(tmp_path, monkeypatch, capsys):
    report = make_report()
    monkeypatch.setattr(cli, "_evaluate", lambda args: report)

    json_path = tmp_path / "result.json"
    markdown_path = tmp_path / "result.md"

    result = cli.main(
        [
            "run",
            "--dataset",
            "dataset.jsonl",
            "--predictor",
            "example:predict",
            "--metrics",
            "exact_match",
            "--json-report",
            str(json_path),
            "--markdown-report",
            str(markdown_path),
        ]
    )

    output = capsys.readouterr().out

    assert result == 0
    assert json_path.is_file()
    assert markdown_path.is_file()
    assert "Examples evaluated: 2" in output


def test_baseline_check_returns_zero_when_comparison_passes(
    monkeypatch,
    capsys,
):
    report = make_report()
    comparison = type(
        "Comparison",
        (),
        {
            "passed": True,
            "comparisons": {},
        },
    )()

    monkeypatch.setattr(cli, "_evaluate", lambda args: report)
    monkeypatch.setattr(
        cli,
        "compare_with_baseline",
        lambda report, path: comparison,
    )

    result = cli.main(
        [
            "baseline",
            "check",
            "--dataset",
            "dataset.jsonl",
            "--predictor",
            "example:predict",
            "--metrics",
            "exact_match",
            "--baseline",
            "baseline.json",
        ]
    )

    assert result == 0
    assert "No metric regressions detected." in capsys.readouterr().out


def test_baseline_check_returns_one_when_regression_detected(
    monkeypatch,
    capsys,
):
    report = make_report()
    comparison = type(
        "Comparison",
        (),
        {
            "passed": False,
            "comparisons": {},
        },
    )()

    monkeypatch.setattr(cli, "_evaluate", lambda args: report)
    monkeypatch.setattr(
        cli,
        "compare_with_baseline",
        lambda report, path: comparison,
    )

    result = cli.main(
        [
            "baseline",
            "check",
            "--dataset",
            "dataset.jsonl",
            "--predictor",
            "example:predict",
            "--metrics",
            "exact_match",
            "--baseline",
            "baseline.json",
        ]
    )

    assert result == 1
    assert "Regression detected." in capsys.readouterr().out


def test_main_returns_two_for_invalid_predictor(monkeypatch, capsys):
    monkeypatch.setattr(
        cli,
        "_load_predictor",
        lambda reference: (_ for _ in ()).throw(ValueError("Invalid predictor")),
    )

    result = cli.main(
        [
            "run",
            "--dataset",
            "dataset.jsonl",
            "--predictor",
            "bad:predict",
            "--metrics",
            "exact_match",
        ]
    )

    assert result == 2
    assert "Invalid predictor" in capsys.readouterr().err
