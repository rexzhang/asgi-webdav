from __future__ import annotations

from pathlib import Path

from tools.perf.bench import BenchSample
from tools.perf.py_versions import (
    Flavor,
    MicroBench,
    MicroData,
    PairRow,
    VersionsData,
    _micro_ratios,
    _pair_ratio,
    render_metric_svg,
    render_release_metric_svgs,
)
from tools.perf.report import collect_kpis
from tools.perf.summary import build_compare_report
from tools.perf.trend import render_trend_svg


def _sample(lat: float | None) -> BenchSample:
    return BenchSample(
        "py315",
        "base",
        "w",
        1,
        1.0,
        lat,
        lat,
        1,
        0,
        1.0,
        1.0,
        "driver",
    )


def test_trend_all_null_series_does_not_crash() -> None:
    trend = {
        "metric": "p99",
        "metric_label": "p99 latency",
        "workloads": ["w"],
        "interpreters": ["py315"],
        "concs": [1],
        "baselines": [{"name": "a"}, {"name": "b"}],
        "series": {"w|py315|1": [None, None]},
    }
    svg = render_trend_svg(trend)
    assert svg.startswith("<svg")


def test_report_kpis_all_null_are_unavailable() -> None:
    views = {
        "propfind-rps": {
            "metric": "rps",
            "series": {"propfind-1-1000|py314|16": [None, None]},
        }
    }
    kpis = collect_kpis(views)
    assert any(tile["status"] == "na" for tile in kpis)
    assert all(tile["ratio"] is None for tile in kpis)


def test_py_versions_null_and_zero_paths() -> None:
    assert _pair_ratio(PairRow(_sample(None), _sample(1.0)), "p99") is None
    assert _micro_ratios(
        MicroData(
            old_version="3.14",
            new_version="3.15",
            benches=(MicroBench("zero", 0.0, 1.0), MicroBench("ok", 2.0, 1.0)),
        )
    ) == [0.5]

    data = VersionsData(
        old_flavor=Flavor("py314", "gil", "3.14"),
        new_flavor=Flavor("py315", "gil", "3.15"),
        lima_version="3.15",
        platform="macOS",
        source="source",
        pair_source="source",
        pair_saved="now",
        source_run="run",
        saved_at="now",
        project_line="project",
        sample_total=0,
        old_deps="",
        new_deps="",
        workloads=("w",),
        concs=(1,),
        pairs={},
        lima={},
        micro=None,
        micro_note="",
        warnings=(),
    )
    svg = render_metric_svg(data, "p99")
    assert svg.startswith("<svg")


def test_release_metric_svg_handles_null_rows(tmp_path: Path) -> None:
    rows = [
        {
            "key": {
                "interpreter": "py315",
                "variant": "base",
                "workload": "get-4k",
                "concurrency": 1,
            },
            "a": None,
            "b": None,
            "ratio_b_over_a": None,
        }
    ]
    report = build_compare_report(
        tmp_path / "a",
        tmp_path / "b",
        metric="p99",
        rows=rows,
        highlight_threshold=0.1,
        fail_threshold=0.15,
    )
    charts = render_release_metric_svgs(report)
    assert charts
    assert "n/a" in charts[0][1]
