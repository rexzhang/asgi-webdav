"""Shared nullable metric comparison and formatting semantics."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from tools.perf.bench import BenchSample

METRIC_IMPROVES_WITH_HIGHER: dict[str, bool] = {
    "rps": True,
    "p99": False,
    "cpu_per_req": False,
    "compression_ratio": True,
}


@dataclass(frozen=True, slots=True)
class MetricComparison:
    ratio: float | None
    verdict: str
    fails: bool


def optional_float(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def round_optional(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None else None


def metric_value(sample: BenchSample, metric: str) -> float | None:
    if metric == "rps":
        return sample.rps
    if metric == "p99":
        return sample.lat_ms_p99
    if metric == "compression_ratio":
        return sample.compression_ratio
    requests = sample.requests or 1
    return sample.server_cpu_s / requests * 1000.0


def _exceeds(value: float, threshold: float) -> bool:
    if math.isclose(value, threshold, rel_tol=1e-9, abs_tol=1e-12):
        return False
    return value > threshold


def classify_ratio(
    metric: str,
    ratio: float | None,
    *,
    highlight_threshold: float,
    fail_threshold: float | None,
) -> MetricComparison:
    if ratio is None:
        return MetricComparison(None, "n/a", False)
    delta = abs(ratio - 1.0)
    if not _exceeds(delta, highlight_threshold):
        verdict = "flat"
    else:
        higher_better = METRIC_IMPROVES_WITH_HIGHER[metric]
        verdict = "improved" if (ratio > 1.0) == higher_better else "regressed"
    fails = (
        verdict == "regressed"
        and fail_threshold is not None
        and _exceeds(delta, fail_threshold)
    )
    return MetricComparison(ratio, verdict, fails)


def compare_values(
    metric: str,
    a: float | None,
    b: float | None,
    *,
    highlight_threshold: float,
    fail_threshold: float | None,
) -> MetricComparison:
    if a is None or b is None or a == 0:
        return MetricComparison(None, "n/a", False)
    return classify_ratio(
        metric,
        b / a,
        highlight_threshold=highlight_threshold,
        fail_threshold=fail_threshold,
    )


def format_ratio(ratio: float | None, digits: int = 3) -> str:
    return "n/a" if ratio is None else f"{ratio:.{digits}f}"


def verdict_label(comparison: MetricComparison) -> str:
    return f"{comparison.verdict} FAIL" if comparison.fails else comparison.verdict
