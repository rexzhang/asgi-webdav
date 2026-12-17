from __future__ import annotations

from pathlib import Path

from tools.perf.bench import BenchSample
from tools.perf.comparison import format_ratio
from tools.perf.py_versions import (
    LIMA_FLAVORS,
    METRICS,
    NEW_LABEL,
    Flavor,
    MicroBench,
    MicroData,
    PairRow,
    VersionsData,
    _micro_ratios,
    _pair_ratio,
    render_html,
    render_markdown,
    render_metric_svg,
    render_release_metric_svgs,
)
from tools.perf.report import collect_kpis
from tools.perf.summary import build_compare_report
from tools.perf.trend import render_trend_svg

GIL_RPS = 2.0
NOGIL_RPS = 1.0


def _sample(
    lat: float | None, *, label: str = NEW_LABEL, rps: float = 1.0
) -> BenchSample:
    return BenchSample(
        label,
        "base",
        "w",
        1,
        rps,
        lat,
        lat,
        1,
        0,
        1.0,
        1.0,
        "driver",
    )


def _versions_data(
    *,
    lima: dict[tuple[str, int], dict[str, BenchSample]] | None = None,
    sample_total: int = 0,
) -> VersionsData:
    return VersionsData(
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
        sample_total=sample_total,
        old_deps="",
        new_deps="",
        workloads=("w",),
        concs=(1,),
        pairs={},
        lima=lima or {},
        micro=None,
        micro_note="",
        warnings=(),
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

    data = _versions_data()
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


def test_py_versions_lima_axis_has_gil_and_nogil_only() -> None:
    lima = {
        ("w", 1): {
            label: _sample(
                1.0,
                label=label,
                rps=NOGIL_RPS if flavor == "nogil" else GIL_RPS,
            )
            for label, flavor in LIMA_FLAVORS
        }
    }
    data = _versions_data(lima=lima, sample_total=2)
    sections = [(metric, metric, render_metric_svg(data, metric)) for metric in METRICS]
    for _, _, svg in sections:
        assert svg.startswith("<svg")
        assert "3.15 gil" in svg
        assert "3.15 nogil" in svg
    html = render_html(data, sections)
    markdown = render_markdown(data, "micro.svg")
    for _, _, svg in sections:
        assert svg in html
    assert "version definition" in html
    assert "{3.14, 3.15} x {gil, nogil}" in html
    assert "versions = {3.14, 3.15} x {gil, nogil}" in markdown
    assert "| workload | c | gil | nogil | nogil/gil |" in markdown
    assert format_ratio(NOGIL_RPS / GIL_RPS) in markdown
