"""Run-dir layout, meta files, summary and compare-report serialization."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from tools.common.env import REPO_ROOT
from tools.common.error import ToolError
from tools.perf.bench import BenchSample
from tools.perf.comparison import (
    MetricComparison,
    classify_ratio,
    format_ratio,
    optional_float,
    verdict_label,
)
from tools.perf.interpreters import Interpreter
from tools.perf.settings import Settings
from tools.perf.trend import REPORT_CSS

SCHEMA_VERSION = 1


def _collect_project_info() -> dict[str, Any]:
    """Best-effort project identity: package version + git state.

    Every field degrades to None outside a git checkout (VM tarball copies,
    release archives) — meta writing must never fail because of this.
    """
    project_version: str | None
    try:
        from asgi_webdav import __version__

        project_version = str(__version__)
    except Exception:
        project_version = None

    def _git(argv: list[str]) -> str | None:
        try:
            result = subprocess.run(
                ["git", *argv],
                cwd=str(REPO_ROOT),
                timeout=10,
                text=True,
                capture_output=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    git_commit = _git(["rev-parse", "HEAD"])
    # distinguish "clean checkout" (rc 0, empty output) from "no git"
    try:
        status_result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(REPO_ROOT),
            timeout=10,
            text=True,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        git_dirty = None
    else:
        git_dirty = (
            None if status_result.returncode != 0 else bool(status_result.stdout)
        )
    return {
        "project_version": project_version,
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "git_describe": _git(["describe", "--always", "--dirty"]),
    }


def create_run_dir(settings: Settings, run_dir_opt: str | None) -> Path:
    if run_dir_opt:
        run_dir = Path(run_dir_opt)
        if not run_dir.is_absolute():
            run_dir = REPO_ROOT / run_dir
        run_dir.mkdir(parents=True, exist_ok=True)
        return run_dir
    return settings.log_dir / f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}"


def _build_meta(settings: Settings, interpreters: list[Interpreter]) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        # timezone-aware local time (e.g. 2026-10-11T15:49:24+08:00)
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "platform": sys.platform,
        "python_of_tool": sys.version.split()[0],
        "project": _collect_project_info(),
        "settings": {
            "loadgen": settings.loadgen,
            "duration": settings.duration,
            "repeats": settings.repeats,
            "warmup": settings.warmup,
            "concurrencies": list(settings.concurrencies),
        },
        "interpreters": [i.to_meta() for i in interpreters],
    }


def write_meta(
    run_dir: Path,
    settings: Settings,
    interpreters: list[Interpreter],
    extra: dict[str, Any] | None = None,
) -> None:
    meta = _build_meta(settings, interpreters)
    if extra:
        meta.update(extra)
    (run_dir / "meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )


def load_or_init_meta(run_dir: Path, settings: Settings) -> dict[str, Any]:
    meta_path = run_dir / "meta.json"
    if meta_path.exists():
        return dict(json.loads(meta_path.read_text(encoding="utf-8")))
    meta = _build_meta(settings, [])
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta


def collect_bench_samples(run_dir: Path) -> list[BenchSample]:
    samples: list[BenchSample] = []
    for path in sorted((run_dir / "bench").rglob("sample*.json")):
        try:
            data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            samples.append(BenchSample.from_dict(data))
        except (json.JSONDecodeError, KeyError) as e:
            print(f"warning: skipping unreadable sample {path}: {e}", file=sys.stderr)
    return samples


def _fmt_optional(value: float | None, digits: int) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def write_bench_summary(run_dir: Path, samples: list[BenchSample]) -> None:
    summary = {
        "schema_version": SCHEMA_VERSION,
        "samples": [s.to_dict() for s in samples],
    }
    (run_dir / "summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        "| interpreter | variant | workload | c | median rps | p99 ms | "
        "first byte ms | first body ms | decodable ms | compression ratio | "
        "mismatches | server cpu/sample | errors | unstable |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for sample in sorted(samples, key=lambda s: s.key):
        lines.append(
            f"| {sample.interpreter} | {sample.variant} | {sample.workload} "
            f"| {sample.concurrency} | {sample.rps:.1f} "
            f"| {_fmt_optional(sample.lat_ms_p99, 2)} "
            f"| {_fmt_optional(sample.first_byte_ms_p50, 2)} "
            f"| {_fmt_optional(sample.first_body_ms_p50, 2)} "
            f"| {_fmt_optional(sample.decodable_ms_p50, 2)} "
            f"| {_fmt_optional(sample.compression_ratio, 3)} "
            f"| {sample.mismatches} | {sample.server_cpu_s:.3f} s "
            f"| {sample.errors} | {'yes' if sample.unstable else ''} |"
        )
    (run_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_summary(run_dir: Path) -> list[BenchSample]:
    summary_path = run_dir / "summary.json"
    if not summary_path.exists():
        msg = f"no summary.json under {run_dir}; run the bench first"
        raise ToolError(msg)
    data: dict[str, Any] = json.loads(summary_path.read_text(encoding="utf-8"))
    return [BenchSample.from_dict(item) for item in data["samples"]]


def write_canonical_json(path: Path, data: Any) -> None:
    """Stable serialization for committed artifacts (sorted keys, 2-space
    indent, trailing newline) — repeated promotes produce minimal git diffs.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# compare reports (cross-version comparison, self-contained and archivable)


def _load_meta_summary(run_dir: Path) -> dict[str, Any]:
    """Lightweight side description for compare reports (tolerant)."""
    meta_path = run_dir / "meta.json"
    side: dict[str, Any] = {"source": str(run_dir)}
    if not meta_path.exists():
        return side
    try:
        meta: dict[str, Any] = json.loads(meta_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return side
    side["timestamp"] = meta.get("timestamp")
    side["platform"] = meta.get("platform")
    side["project"] = meta.get("project")
    settings = meta.get("settings")
    if isinstance(settings, dict):
        side["settings"] = {
            k: settings.get(k) for k in ("loadgen", "duration", "repeats", "warmup")
        }
    return side


def _row_comparison(report: dict[str, Any], row: dict[str, Any]) -> MetricComparison:
    verdict = row.get("verdict")
    ratio = optional_float(row.get("ratio_b_over_a"))
    if isinstance(verdict, str):
        return MetricComparison(ratio, verdict, bool(row.get("fail", False)))
    return classify_ratio(
        report["metric"],
        ratio,
        highlight_threshold=report["thresholds"]["highlight"],
        fail_threshold=report["thresholds"]["fail"],
    )


def _fmt_cell(value: Any) -> str:
    return "n/a" if value is None else str(value)


def build_compare_report(
    run_dir_a: Path,
    run_dir_b: Path,
    *,
    metric: str,
    rows: list[dict[str, Any]],
    highlight_threshold: float,
    fail_threshold: float | None,
) -> dict[str, Any]:
    """Assemble the self-contained cross-version comparison report."""
    counts = {
        "improved": 0,
        "regressed": 0,
        "flat": 0,
        "not_comparable": 0,
    }
    for row in rows:
        a = optional_float(row.get("a"))
        b = optional_float(row.get("b"))
        ratio = optional_float(row.get("ratio_b_over_a"))
        if a is None or b is None or a == 0:
            ratio = None
        comparison = classify_ratio(
            metric,
            ratio,
            highlight_threshold=highlight_threshold,
            fail_threshold=fail_threshold,
        )
        row["verdict"] = comparison.verdict
        row["fail"] = comparison.fails
        if comparison.verdict == "n/a":
            counts["not_comparable"] += 1
        else:
            counts[comparison.verdict] += 1
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "metric": metric,
        "thresholds": {
            "highlight": highlight_threshold,
            "fail": fail_threshold,
        },
        "a": _load_meta_summary(run_dir_a),
        "b": _load_meta_summary(run_dir_b),
        "rows": rows,
        "summary": {
            "improved": counts["improved"],
            "regressed": counts["regressed"],
            "flat": counts["flat"],
            "not_comparable": counts["not_comparable"],
            "shared_keys": len(rows),
        },
    }


def render_compare_markdown(report: dict[str, Any]) -> str:
    """Render the report as a self-contained, archivable markdown file."""

    def _side_line(tag: str, side: dict[str, Any]) -> str:
        project = side.get("project") or {}
        identity = (
            f"v{project.get('project_version')}"
            if project.get("project_version")
            else "v?"
        )
        git = project.get("git_describe") or project.get("git_commit") or "(no git)"
        dirty = "+" if project.get("git_dirty") else ""
        return (
            f"- **{tag}**: {side.get('source')}  |  {identity} git:{git}{dirty}"
            f"  |  {side.get('timestamp') or '?'}  |  platform: {side.get('platform') or '?'}"
        )

    summary = report["summary"]
    threshold = report["thresholds"]["highlight"]
    lines = [
        "# Performance comparison report",
        "",
        f"- generated: {report['generated_at']}  |  metric: `{report['metric']}`"
        f"  |  highlight threshold: {threshold:.0%}",
        _side_line("A (baseline)", report["a"]),
        _side_line("B (current)", report["b"]),
        "",
        f"**B vs A: {summary['improved']} improved, "
        f"{summary['regressed']} regressed, {summary['flat']} flat, "
        f"{summary.get('not_comparable', 0)} n/a "
        f"(of {summary['shared_keys']} shared keys)**",
        "",
        "| key | A | B | B/A | verdict |",
        "|---|---:|---:|---:|---|",
    ]
    for row in report["rows"]:
        comparison = _row_comparison(report, row)
        key_info = row["key"]
        name = (
            f"{key_info['interpreter']}/{key_info['variant']}/"
            f"{key_info['workload']}/c{key_info['concurrency']}"
        )
        lines.append(
            f"| {name} | {_fmt_cell(row.get('a'))} | {_fmt_cell(row.get('b'))} "
            f"| {format_ratio(comparison.ratio)} | {verdict_label(comparison)} |"
        )
    if report["a"].get("platform") != report["b"].get("platform"):
        lines += [
            "",
            "> WARNING: the two sides were measured on different platforms — "
            "the comparison is indicative only.",
        ]
    lines += [
        "",
        "Comparison is only meaningful with identical load, fixtures and "
        "machine state.",
    ]
    return "\n".join(lines) + "\n"


def _compare_conclusion_tiles(report: dict[str, Any]) -> str:
    """Trend-style KPI tiles derived from the report rows: the KPI cell,
    per-plane medians, and the biggest moves. No external judgement."""

    metric = report["metric"]
    threshold = report["thresholds"]["highlight"]
    fail_threshold = report["thresholds"]["fail"]

    def _esc_local(text: str) -> str:
        return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _verdict(ratio: float) -> MetricComparison:
        return classify_ratio(
            metric,
            ratio,
            highlight_threshold=threshold,
            fail_threshold=fail_threshold,
        )

    def _tile(label: str, value: str, delta: str, status: str) -> str:
        return (
            f'<div class="tile {status}">'
            f'<div class="label">{_esc_local(label)}</div>'
            f'<div class="value">{_esc_local(value)}</div>'
            f'<div class="delta">{_esc_local(delta)}</div>'
            "</div>"
        )

    planes: dict[str, list[tuple[float, float, dict[str, Any]]]] = {}
    kpi_row: dict[str, Any] | None = None
    for row in report["rows"]:
        ratio = optional_float(row.get("ratio_b_over_a"))
        a = optional_float(row.get("a"))
        b = optional_float(row.get("b"))
        if ratio is None or a is None or b is None:
            continue
        key = row["key"]
        plane = f"{key['interpreter']}/{key['variant']}"
        planes.setdefault(plane, []).append((a, b, key))
        if (
            key["workload"] == "put-4k"
            and key["interpreter"] == "py315"
            and key["variant"] == "base"
            and key["concurrency"] == 1
            and kpi_row is None
        ):
            kpi_row = row

    tiles = ""
    if kpi_row is not None:
        ratio = optional_float(kpi_row.get("ratio_b_over_a"))
        if ratio is not None:
            comparison = _verdict(ratio)
            status = comparison.verdict
            tiles += _tile(
                "KPI put-4k py315 c1",
                f"{kpi_row['a']} → {kpi_row['b']}",
                f"{ratio:.2f}x · {status}",
                status,
            )
    for plane, cells in sorted(planes.items()):
        ratios = sorted(b / a for a, b, _ in cells if a)
        if not ratios:
            continue
        median = ratios[len(ratios) // 2]
        comparison = _verdict(median)
        improved = sum(1 for r in ratios if _verdict(r).verdict == "improved")
        regressed = sum(1 for r in ratios if _verdict(r).verdict == "regressed")
        tiles += _tile(
            plane,
            f"{median:.3f}",
            f"{improved} 升 / {regressed} 降 / "
            f"{len(ratios) - improved - regressed} 平 · 中位 {comparison.verdict}",
            comparison.verdict,
        )
    sortable = [
        (optional_float(row.get("ratio_b_over_a")), row)
        for row in report["rows"]
        if optional_float(row.get("ratio_b_over_a")) is not None
    ]
    if sortable:
        best_ratio, best = max(sortable, key=lambda pair: pair[0] or 0.0)
        worst_ratio, worst = min(sortable, key=lambda pair: pair[0] or 0.0)

        def _name(key: dict[str, Any]) -> str:
            return (
                f"{key['interpreter']}/{key['variant']}/"
                f"{key['workload']}/c{key['concurrency']}"
            )

        if best_ratio is not None and worst_ratio is not None:
            tiles += _tile(
                "最大提升",
                f"{(best_ratio - 1.0) * 100.0:+.1f}%",
                _esc_local(_name(best["key"])),
                "improved",
            )
            tiles += _tile(
                "最大回退",
                f"{(worst_ratio - 1.0) * 100.0:+.1f}%",
                _esc_local(_name(worst["key"])),
                "regressed",
            )
    return f'<nav class="tiles">{tiles}</nav>'


def render_compare_html(
    report: dict[str, Any], charts: list[tuple[str, str]] | None = None
) -> str:
    """Render the comparison report as a self-contained html page.

    Mirrors render_compare_markdown row-for-row; stdlib-only so the html
    is archivable next to its markdown source in ``*-res/``. ``charts``
    (optional) embeds comparison figures as ``[(title, image src)]`` —
    the src paths are relative to the html's location."""

    def _esc(text: str) -> str:
        return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _side_line(tag: str, side: dict[str, Any]) -> str:
        project = side.get("project") or {}
        identity = (
            f"v{project.get('project_version')}"
            if project.get("project_version")
            else "v?"
        )
        git = project.get("git_describe") or project.get("git_commit") or "(no git)"
        dirty = "+" if project.get("git_dirty") else ""
        return (
            f"<li><b>{_esc(tag)}</b>: {_esc(str(side.get('source') or ''))} | "
            f"{_esc(identity)} git:{_esc(str(git))}{_esc(dirty)} | "
            f"{_esc(str(side.get('timestamp') or '?'))} | "
            f"platform: {_esc(str(side.get('platform') or '?'))}</li>"
        )

    summary = report["summary"]
    threshold = report["thresholds"]["highlight"]

    verdict_rows = ""
    for row in report["rows"]:
        comparison = _row_comparison(report, row)
        key_info = row["key"]
        name = (
            f"{key_info['interpreter']}/{key_info['variant']}/"
            f"{key_info['workload']}/c{key_info['concurrency']}"
        )
        verdict_rows += (
            f"<tr><td class='mono'>{_esc(name)}</td>"
            f"<td>{_esc(_fmt_cell(row.get('a')))}</td>"
            f"<td>{_esc(_fmt_cell(row.get('b')))}</td>"
            f"<td>{_esc(format_ratio(comparison.ratio))}</td>"
            f"<td>{_esc(verdict_label(comparison))}</td></tr>"
        )

    warning = ""
    if report["a"].get("platform") != report["b"].get("platform"):
        warning = (
            "<p class='warn'>WARNING: the two sides were measured on different "
            "platforms — the comparison is indicative only.</p>"
        )

    html_text = (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        "<title>Performance comparison report</title>\n"
        f"<style>{REPORT_CSS}</style>\n"
        "<style>\n"
        "body { max-width: 68rem; }\n"
        "h1 { font-size: 1.3rem; }\n"
        "h2 { font-size: 1.05rem; margin: 28px 0 8px; }\n"
        ".warn { color: var(--bad); }\n"
        "</style>\n</head>\n<body>\n"
        "<h1>Performance comparison report</h1>\n"
        f"<p>generated: {_esc(str(report['generated_at']))} | "
        f"metric: <code>{_esc(report['metric'])}</code> | "
        f"highlight threshold: {threshold:.0%}</p>\n"
        "<ul>\n"
        f"{_side_line('A (baseline)', report['a'])}\n"
        f"{_side_line('B (current)', report['b'])}\n"
        "</ul>\n"
        f"<p><b>B vs A: {summary['improved']} improved, "
        f"{summary['regressed']} regressed, {summary['flat']} flat, "
        f"{summary.get('not_comparable', 0)} n/a "
        f"(of {summary['shared_keys']} shared keys)</b></p>\n"
        "<h2>关键结论</h2>\n"
        f"{_compare_conclusion_tiles(report)}\n"
    )
    for chart_title, src in charts or []:
        html_text += (
            f"<h2>{_esc(chart_title)}</h2>\n"
            f"<figure class='plate'><img src='{_esc(src)}' "
            f"alt='{_esc(chart_title)}'></figure>\n"
        )
    html_text += (
        "<h2>逐键判定</h2>\n"
        "<table>\n"
        "<tr><th>key</th><th>A</th><th>B</th><th>B/A</th><th>verdict</th></tr>\n"
        f"{verdict_rows}\n"
        "</table>\n"
        f"{warning}\n"
        "<p>Comparison is only meaningful with identical load, fixtures and "
        "machine state.</p>\n</body>\n</html>\n"
    )
    return html_text
