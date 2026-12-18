"""Load generators: the stdlib driver subprocess and oha."""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tools.common.error import ToolError
from tools.common.proc import run_argv
from tools.perf.settings import PROBE_TIMEOUT, Settings, scrub_child_env
from tools.perf.workloads import Workload

DRIVER_REQUEST_TIMEOUT_S = 30.0
LOADGEN_PROCESS_TIMEOUT_MIN_S = 120.0
LOADGEN_PROCESS_TIMEOUT_MARGIN_S = 5.0
REGULAR_DURATION_GRACE_S = 5.0
REGULAR_COUNT_REQUEST_BUDGET_S = 2.0
REGULAR_COUNT_TIMEOUT_CAP_S = 60.0
COMPRESSION_COUNT_REQUEST_BUDGET_S = 5.0
COMPRESSION_COUNT_TIMEOUT_CAP_S = 120.0


def _count_waves(count_mode: int, concurrency: int) -> int:
    return math.ceil(count_mode / max(1, concurrency))


def estimate_load_timeout(
    workload: Workload, concurrency: int, duration: float
) -> float:
    if workload.driver_only:
        if workload.count_mode is None:
            return duration + 2.0 * DRIVER_REQUEST_TIMEOUT_S
        waves = _count_waves(workload.count_mode, concurrency)
        return min(
            COMPRESSION_COUNT_TIMEOUT_CAP_S,
            max(
                duration + 2.0 * DRIVER_REQUEST_TIMEOUT_S,
                waves * COMPRESSION_COUNT_REQUEST_BUDGET_S,
            ),
        )
    if workload.count_mode is None:
        return duration + REGULAR_DURATION_GRACE_S
    waves = _count_waves(workload.count_mode, concurrency)
    return min(
        REGULAR_COUNT_TIMEOUT_CAP_S,
        waves * REGULAR_COUNT_REQUEST_BUDGET_S + REGULAR_DURATION_GRACE_S,
    )


def _process_timeout(workload: Workload, concurrency: int, duration: float) -> float:
    return max(
        LOADGEN_PROCESS_TIMEOUT_MIN_S,
        estimate_load_timeout(workload, concurrency, duration)
        + LOADGEN_PROCESS_TIMEOUT_MARGIN_S,
    )


def _json_get(
    data: dict[str, Any], *keys: str, default: float | None = None
) -> float | None:
    for key in keys:
        if key in data:
            try:
                return float(data[key])
            except (TypeError, ValueError):
                continue
    return default


def _ms_from_seconds(value: float | None) -> float | None:
    return None if value is None else value * 1000.0


def normalize_loadgen_output(raw: dict[str, Any], loadgen: str) -> dict[str, Any]:
    """Map oha/driver JSON onto one shape (tolerant to version drift)."""
    if loadgen == "oha":
        # oha >= 1.16 nests the numbers under "summary"; older versions put
        # them at the top level — read both
        summary = raw.get("summary", raw)
        status = raw.get("statusCodeDistribution", {})
        errors_4xx_up = sum(
            int(v) for k, v in status.items() if str(k).isdigit() and int(k) >= 400
        )
        percentiles = raw.get("latencyPercentiles", {})
        # oha 1.16 has no request count field: derive it from the status
        # distribution, falling back to rps * duration
        total_requests = sum(int(v) for v in status.values() if str(v).isdigit())
        requests_per_sec = _json_get(summary, "requestsPerSec", default=0.0) or 0.0
        total_duration = _json_get(summary, "total", default=0.0) or 0.0
        if total_requests == 0:
            total_requests = int(requests_per_sec * total_duration)
        success_rate = _json_get(summary, "successRate", default=1.0)
        if success_rate is None:
            success_rate = 1.0
        errors_total = int(round(total_requests * (1.0 - min(1.0, success_rate))))
        # oha reports latencies in seconds; we standardize on milliseconds
        return {
            "loadgen": "oha",
            "requests": total_requests,
            "errors": max(errors_total, errors_4xx_up),
            "rps": requests_per_sec,
            "lat_ms_p50": _ms_from_seconds(_json_get(percentiles, "p50")),
            "lat_ms_p99": _ms_from_seconds(_json_get(percentiles, "p99")),
            "duration": total_duration,
            "status_counts": {str(k): int(v) for k, v in status.items()},
            "raw": raw,
        }
    return {"loadgen": "driver", **raw}


def run_driver_load(
    workload: Workload,
    port: int,
    concurrency: int,
    *,
    duration: float,
    count: int | None,
    env_extra: dict[str, str] | None = None,
    extra_headers: Sequence[tuple[str, str]] = (),
) -> dict[str, Any]:
    argv = [
        sys.executable,
        str(Path(__file__).resolve().parent / "tasks" / "driver.py"),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--method",
        workload.method,
        "--path",
        workload.path,
        "-c",
        str(concurrency),
        "--auth",
        "username:password",
        "--timeout",
        str(int(DRIVER_REQUEST_TIMEOUT_S)),
    ]
    if count is not None:
        argv += ["--requests", str(count)]
    else:
        argv += ["--duration", f"{duration}"]
    if workload.body is not None:
        argv += ["--body", workload.body]
    if workload.accept_encoding is not None:
        argv += ["--accept-encoding", workload.accept_encoding]
    if workload.expected_status is not None:
        argv += ["--expect-status", str(workload.expected_status)]
    if workload.expected_content_encoding is not None:
        argv += ["--expect-content-encoding", workload.expected_content_encoding]
    if workload.decode_probe_every > 0:
        argv += ["--decode-probe-every", str(workload.decode_probe_every)]
    for key, value in (*workload.headers, *extra_headers):
        argv += ["--header", f"{key}: {value}"]
    result = run_argv(
        argv,
        timeout=_process_timeout(workload, concurrency, duration),
        env={**scrub_child_env(), **(env_extra or {})},
    )
    if result.returncode != 0:
        msg = f"driver failed: {result.stdout[-500:]}"
        raise ToolError(msg)
    data: dict[str, Any] = json.loads(result.stdout)
    return normalize_loadgen_output(data, "driver")


def run_oha_load(
    workload: Workload,
    port: int,
    concurrency: int,
    *,
    duration: float,
    count: int | None,
) -> dict[str, Any]:
    argv = [
        "oha",
        "-m",
        workload.method,
        "-c",
        str(concurrency),
        "--output-format",
        "json",
        "-a",
        "username:password",
        "-H",
        "Accept-Encoding: gzip, deflate",
    ]
    if count is not None:
        argv += ["-n", str(count)]
    else:
        argv += ["-z", f"{duration}s"]
    if workload.body is not None:
        argv += ["-d", workload.body, "-T", workload.content_type or "text/plain"]
    for key, value in workload.headers:
        argv += ["-H", f"{key}: {value}"]
    argv.append(f"http://127.0.0.1:{port}{workload.path}")
    result = run_argv(argv, timeout=_process_timeout(workload, concurrency, duration))
    if result.returncode != 0:
        msg = f"oha failed: {result.stdout[-500:]}"
        raise ToolError(msg)
    try:
        data: dict[str, Any] = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        msg = f"oha output not JSON: {e}: {result.stdout[:200]}"
        raise ToolError(msg) from None
    return normalize_loadgen_output(data, "oha")


def explicit_loadgen_selection(settings: Settings, requested: str) -> str:
    if requested != "auto":
        return requested
    return settings.loadgen


def validate_driver_only_loadgen(
    settings: Settings, requested: str, workloads: Sequence[Workload]
) -> None:
    explicit = explicit_loadgen_selection(settings, requested)
    if explicit == "oha" and any(workload.driver_only for workload in workloads):
        raise ToolError(
            "compression workloads require the stdlib driver; "
            "do not select oha explicitly"
        )


def resolve_loadgen(settings: Settings, requested: str) -> str:
    if requested != "auto":
        return requested
    if settings.loadgen != "auto":
        return settings.loadgen
    try:
        probe = run_argv(["oha", "--version"], timeout=PROBE_TIMEOUT)
    except ToolError:
        return "driver"
    return "oha" if probe.returncode == 0 else "driver"


# ---------------------------------------------------------------------------
# run dirs / meta / summaries
