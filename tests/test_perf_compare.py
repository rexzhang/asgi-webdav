from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from tools.perf import cli as cli_module
from tools.perf.bench import BenchSample
from tools.perf.comparison import (
    classify_ratio,
    compare_values,
    format_ratio,
    metric_value,
    optional_float,
    round_optional,
    verdict_label,
)
from tools.perf.summary import (
    build_compare_report,
    render_compare_html,
    render_compare_markdown,
)


def _key(name: str = "get-4k") -> dict[str, Any]:
    return {
        "interpreter": "py315",
        "variant": "base",
        "workload": name,
        "concurrency": 1,
    }


def _sample(lat_ms_p99: float | None = 10.0) -> BenchSample:
    return BenchSample(
        "py315",
        "base",
        "get-4k",
        1,
        100.0,
        5.0,
        lat_ms_p99,
        10,
        0,
        1.0,
        2.0,
        "driver",
    )


def _write_run(path: Path, sample: BenchSample) -> None:
    path.mkdir(parents=True, exist_ok=True)
    data = {"schema_version": 1, "samples": [sample.to_dict()]}
    (path / "summary.json").write_text(json.dumps(data) + "\n", encoding="utf-8")


def test_compare_values_null_zero_and_threshold_boundaries() -> None:
    assert (
        compare_values(
            "rps", None, 1.0, highlight_threshold=0.1, fail_threshold=None
        ).verdict
        == "n/a"
    )
    assert (
        compare_values(
            "rps", 0.0, 1.0, highlight_threshold=0.1, fail_threshold=None
        ).verdict
        == "n/a"
    )
    assert format_ratio(None) == "n/a"

    improved = compare_values(
        "rps", 100.0, 120.0, highlight_threshold=0.1, fail_threshold=0.15
    )
    assert improved.verdict == "improved"
    assert not improved.fails

    regressed = compare_values(
        "p99", 100.0, 116.0, highlight_threshold=0.1, fail_threshold=0.15
    )
    assert regressed.verdict == "regressed"
    assert regressed.fails

    boundary = compare_values(
        "p99", 100.0, 115.0, highlight_threshold=0.1, fail_threshold=0.15
    )
    assert boundary.verdict == "regressed"
    assert not boundary.fails


def test_comparison_helpers_cover_metric_paths_and_flat() -> None:
    sample = _sample(10.0)
    assert metric_value(sample, "rps") == 100.0
    assert metric_value(sample, "p99") == 10.0
    assert metric_value(sample, "cpu_per_req") == 200.0
    assert metric_value(sample, "compression_ratio") is None
    sample.compression_ratio = 4.5
    assert metric_value(sample, "compression_ratio") == 4.5
    ratio_improved = compare_values(
        "compression_ratio",
        2.0,
        3.0,
        highlight_threshold=0.1,
        fail_threshold=None,
    )
    assert ratio_improved.verdict == "improved"
    assert optional_float(None) is None
    assert optional_float("1.5") == 1.5
    assert round_optional(None, 3) is None
    assert round_optional(1.2345, 2) == 1.23
    flat = classify_ratio("rps", 1.0, highlight_threshold=0.1, fail_threshold=0.15)
    assert flat.verdict == "flat"
    failed = compare_values(
        "p99", 100.0, 120.0, highlight_threshold=0.1, fail_threshold=0.15
    )
    assert verdict_label(failed) == "regressed FAIL"


def test_compare_report_null_rows_renderers_and_accounting(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = [
        {"key": _key("fast"), "a": 100.0, "b": 120.0, "ratio_b_over_a": 1.2},
        {"key": _key("missing"), "a": None, "b": 120.0, "ratio_b_over_a": None},
        {"key": _key("zero"), "a": 0.0, "b": 1.0, "ratio_b_over_a": None},
    ]
    report = build_compare_report(
        tmp_path / "a",
        tmp_path / "b",
        metric="rps",
        rows=rows,
        highlight_threshold=0.1,
        fail_threshold=0.15,
    )
    summary = report["summary"]
    assert summary["improved"] == 1
    assert summary["not_comparable"] == 2
    assert (
        summary["improved"]
        + summary["regressed"]
        + summary["flat"]
        + summary["not_comparable"]
        == summary["shared_keys"]
    )
    assert rows[0]["verdict"] == "improved"
    assert rows[1]["verdict"] == "n/a"
    assert rows[2]["verdict"] == "n/a"
    markdown = render_compare_markdown(report)
    assert "n/a" in markdown
    assert "2 n/a" in markdown
    html = render_compare_html(report)
    assert "n/a" in html

    all_null_rows: list[dict[str, Any]] = [
        {"key": _key("a"), "a": None, "b": None, "ratio_b_over_a": None},
        {"key": _key("b"), "a": 0.0, "b": 1.0, "ratio_b_over_a": None},
    ]
    all_null = build_compare_report(
        tmp_path / "a",
        tmp_path / "b",
        metric="rps",
        rows=all_null_rows,
        highlight_threshold=0.1,
        fail_threshold=0.15,
    )
    assert all_null["summary"]["not_comparable"] == 2
    assert "n/a" in render_compare_html(all_null)
    assert "n/a" in render_compare_markdown(all_null)


def test_compare_cli_null_rows_markdown_and_json(tmp_path: Path) -> None:
    run_a = tmp_path / "run-a"
    run_b = tmp_path / "run-b"
    _write_run(run_a, _sample(lat_ms_p99=None))
    _write_run(run_b, _sample(lat_ms_p99=None))
    runner = CliRunner()
    markdown = runner.invoke(
        cli_module.cli,
        [
            "compare",
            str(run_a),
            str(run_b),
            "--metric",
            "p99",
            "--fail-threshold",
            "0.15",
        ],
    )
    assert markdown.exit_code == 0
    assert "n/a" in markdown.output
    assert "summary:" in markdown.output

    as_json = runner.invoke(
        cli_module.cli,
        [
            "compare",
            str(run_a),
            str(run_b),
            "--metric",
            "p99",
            "--fail-threshold",
            "0.15",
            "--format",
            "json",
        ],
    )
    assert as_json.exit_code == 0
    payload = json.loads(as_json.output[as_json.output.index("{") :])
    assert payload["rows"][0]["ratio_b_over_a"] is None
    assert payload["summary"]["not_comparable"] == 1
