"""Throughput matrix execution (bench combos and stall detection)."""

from __future__ import annotations

import json
import re
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from tools.perf.config_gen import (
    CompressionOptions,
    build_config_dict,
    config_to_toml,
    fs_uri_for,
    resolve_compression_worker_count,
)
from tools.perf.interpreters import Interpreter
from tools.perf.loadgen import run_driver_load, run_oha_load
from tools.perf.logs import iter_log_text
from tools.perf.matrix import (
    BenchMatrix,
    atomic_write_text,
    bench_manifest_for_matrix,
    check_bench_manifest,
    write_bench_manifest,
)
from tools.perf.server import ServerHandle
from tools.perf.settings import Settings
from tools.perf.workloads import WORKLOAD_TABLE, Workload


def _round_optional(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None else None


def _optional_float(value: object) -> float | None:
    return None if value is None else float(value)  # type: ignore[arg-type]


def _optional_int(value: object) -> int | None:
    return None if value is None else int(value)  # type: ignore[call-overload]


BenchSampleKey = tuple[str, str, str, int]


@dataclass
class BenchSample:
    interpreter: str
    variant: str
    workload: str
    concurrency: int
    rps: float
    lat_ms_p50: float | None
    lat_ms_p99: float | None
    requests: int  # requests from the median-throughput repeat
    errors: int  # total errors across all effective repeats
    duration: float
    server_cpu_s: float  # average server CPU seconds per repeat
    loadgen: str
    unstable: bool = False
    first_byte_ms_p50: float | None = None
    first_byte_ms_p99: float | None = None
    first_body_ms_p50: float | None = None
    first_body_ms_p99: float | None = None
    decodable_ms_p50: float | None = None
    decodable_ms_p99: float | None = None
    mismatches: int = 0  # total mismatches across all effective repeats
    bytes_read: int | None = None
    uncompressed_bytes: int | None = None
    compression_ratio: float | None = None

    @property
    def key(self) -> BenchSampleKey:
        return (self.interpreter, self.variant, self.workload, self.concurrency)

    def to_dict(self) -> dict[str, Any]:
        return {
            "interpreter": self.interpreter,
            "variant": self.variant,
            "workload": self.workload,
            "concurrency": self.concurrency,
            "rps": round(self.rps, 2),
            "lat_ms_p50": _round_optional(self.lat_ms_p50, 3),
            "lat_ms_p99": _round_optional(self.lat_ms_p99, 3),
            "requests": self.requests,
            "errors": self.errors,
            "duration": round(self.duration, 3),
            "server_cpu_s": round(self.server_cpu_s, 3),
            "loadgen": self.loadgen,
            "unstable": self.unstable,
            "first_byte_ms_p50": _round_optional(self.first_byte_ms_p50, 3),
            "first_byte_ms_p99": _round_optional(self.first_byte_ms_p99, 3),
            "first_body_ms_p50": _round_optional(self.first_body_ms_p50, 3),
            "first_body_ms_p99": _round_optional(self.first_body_ms_p99, 3),
            "decodable_ms_p50": _round_optional(self.decodable_ms_p50, 3),
            "decodable_ms_p99": _round_optional(self.decodable_ms_p99, 3),
            "mismatches": self.mismatches,
            "bytes_read": self.bytes_read,
            "uncompressed_bytes": self.uncompressed_bytes,
            "compression_ratio": _round_optional(self.compression_ratio, 4),
        }

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> BenchSample:
        raw_mismatches = item.get("mismatches", 0)
        return cls(
            interpreter=item["interpreter"],
            variant=item["variant"],
            workload=item["workload"],
            concurrency=int(item["concurrency"]),
            rps=float(item["rps"]),
            lat_ms_p50=_optional_float(item["lat_ms_p50"]),
            lat_ms_p99=_optional_float(item["lat_ms_p99"]),
            requests=int(item["requests"]),
            errors=int(item["errors"]),
            duration=float(item["duration"]),
            server_cpu_s=float(item["server_cpu_s"]),
            loadgen=item["loadgen"],
            unstable=bool(item.get("unstable", False)),
            first_byte_ms_p50=_optional_float(item.get("first_byte_ms_p50")),
            first_byte_ms_p99=_optional_float(item.get("first_byte_ms_p99")),
            first_body_ms_p50=_optional_float(item.get("first_body_ms_p50")),
            first_body_ms_p99=_optional_float(item.get("first_body_ms_p99")),
            decodable_ms_p50=_optional_float(item.get("decodable_ms_p50")),
            decodable_ms_p99=_optional_float(item.get("decodable_ms_p99")),
            mismatches=int(raw_mismatches) if raw_mismatches is not None else 0,
            bytes_read=_optional_int(item.get("bytes_read")),
            uncompressed_bytes=_optional_int(item.get("uncompressed_bytes")),
            compression_ratio=_optional_float(item.get("compression_ratio")),
        )


@dataclass
class BenchContext:
    settings: Settings
    run_dir: Path
    loadgen: str
    samples: list[BenchSample]


def bench_one_combo(
    ctx: BenchContext,
    interp: Interpreter,
    server: ServerHandle,
    workload: Workload,
    concurrency: int,
    variant: str,
    *,
    duration: float,
    repeats: int,
    warmup: int,
) -> BenchSample:
    count = workload.count_mode
    use_driver = ctx.loadgen == "driver" or workload.driver_only
    loader: Callable[..., dict[str, Any]] = (
        run_driver_load if use_driver else run_oha_load
    )
    actual_loadgen = "driver" if use_driver else ctx.loadgen
    combos_dir = (
        ctx.run_dir
        / "bench"
        / interp.label
        / variant
        / workload.name
        / f"c{concurrency}"
    )
    combos_dir.mkdir(parents=True, exist_ok=True)
    for index in range(warmup):
        raw = loader(workload, server.port, concurrency, duration=duration, count=count)
        (combos_dir / f"raw-warm-{index}.json").write_text(
            json.dumps(raw.get("raw", raw), indent=2) + "\n", encoding="utf-8"
        )
    # measure the CPU delta AFTER the warmup so server_cpu_s covers only the
    # counted repeats (warmup samples are discarded from rps/p99 as well)
    cpu_before = server.cpu_seconds()
    effective: list[dict[str, Any]] = []
    for index in range(repeats):
        raw = loader(workload, server.port, concurrency, duration=duration, count=count)
        effective.append(raw)
        (combos_dir / f"raw-{index}.json").write_text(
            json.dumps(raw.get("raw", raw), indent=2) + "\n", encoding="utf-8"
        )
    cpu_per_repeat = max(0.0, server.cpu_seconds() - cpu_before) / max(1, repeats)

    rps_list = [item["rps"] for item in effective]
    median_rps = statistics.median(rps_list)
    mad = (
        statistics.median([abs(r - median_rps) for r in rps_list]) / median_rps
        if median_rps > 0
        else 0.0
    )
    median = min(effective, key=lambda item: abs(item["rps"] - median_rps))
    total_errors = sum(int(item.get("errors", 0) or 0) for item in effective)
    total_mismatches = sum(int(item.get("mismatches", 0) or 0) for item in effective)
    bytes_read = _optional_int(median.get("bytes_read"))
    uncompressed_bytes = _optional_int(median.get("uncompressed_bytes"))
    compression_ratio = (
        uncompressed_bytes / bytes_read
        if bytes_read is not None
        and bytes_read > 0
        and uncompressed_bytes is not None
        and uncompressed_bytes > 0
        else None
    )
    sample = BenchSample(
        interpreter=interp.label,
        variant=variant,
        workload=workload.name,
        concurrency=concurrency,
        rps=median_rps,
        lat_ms_p50=_optional_float(median.get("lat_ms_p50")),
        lat_ms_p99=_optional_float(median.get("lat_ms_p99")),
        requests=int(median.get("requests", 0)),
        errors=total_errors,
        duration=float(median.get("duration", 0.0)),
        server_cpu_s=cpu_per_repeat,
        loadgen=actual_loadgen,
        unstable=mad > 0.05,
        first_byte_ms_p50=_optional_float(median.get("first_byte_ms_p50")),
        first_byte_ms_p99=_optional_float(median.get("first_byte_ms_p99")),
        first_body_ms_p50=_optional_float(median.get("first_body_ms_p50")),
        first_body_ms_p99=_optional_float(median.get("first_body_ms_p99")),
        decodable_ms_p50=_optional_float(median.get("decodable_ms_p50")),
        decodable_ms_p99=_optional_float(median.get("decodable_ms_p99")),
        mismatches=total_mismatches,
        bytes_read=bytes_read,
        uncompressed_bytes=uncompressed_bytes,
        compression_ratio=compression_ratio,
    )
    (combos_dir / "sample.json").write_text(
        json.dumps(sample.to_dict(), indent=2) + "\n", encoding="utf-8"
    )
    try:
        resources = server.resource_snapshot()
        (combos_dir / "resources.json").write_text(
            json.dumps(resources, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except Exception:
        # Resource sampling is optional evidence; never fail the benchmark.
        pass
    return sample


def run_bench_for_interpreter(
    ctx: BenchContext,
    interp: Interpreter,
    variants: Sequence[str],
    matrix: BenchMatrix,
    *,
    compression_worker_count: int | None = None,
    compression_options: CompressionOptions | None = None,
    quick: bool = False,
) -> None:
    effective_worker_count = resolve_compression_worker_count(compression_worker_count)
    effective_compression = compression_options or CompressionOptions()
    manifest = bench_manifest_for_matrix(
        matrix,
        label=interp.label,
        variants=variants,
        compression_worker_count=effective_worker_count,
        compression_options=effective_compression,
        quick=quick,
        loadgen=ctx.loadgen,
    )
    check_bench_manifest(ctx.run_dir, interp.label, manifest)
    write_bench_manifest(ctx.run_dir, interp.label, manifest)

    for variant in variants:
        config = build_config_dict(
            variant,
            fixtures_fs_uri=fs_uri_for(ctx.settings.fixtures_dir),
            compression_worker_count=effective_worker_count,
            compression_options=effective_compression,
        )
        config_text = config_to_toml(config)
        config_path = ctx.run_dir / "bench" / interp.label / f"config-{variant}.toml"
        atomic_write_text(config_path, config_text)
        server = ServerHandle(
            interp, config_path, ctx.run_dir / f"server-{interp.label}-{variant}.log"
        )
        try:
            if not server.wait_ready():
                tail = ""
                if server.log_path.exists():
                    tail = server.log_path.read_text(
                        encoding="utf-8", errors="replace"
                    )[-500:]
                click.echo(
                    f"  server failed to start ({interp.label}/{variant}): {tail}"
                )
                return
            for workload in matrix.workloads:
                for concurrency in matrix.concurrencies:
                    sample = bench_one_combo(
                        ctx,
                        interp,
                        server,
                        workload,
                        concurrency,
                        variant,
                        duration=matrix.duration,
                        repeats=matrix.repeats,
                        warmup=matrix.warmup,
                    )
                    ctx.samples.append(sample)
                    p99_text = (
                        f"{sample.lat_ms_p99:.1f}"
                        if sample.lat_ms_p99 is not None
                        else "n/a"
                    )
                    click.echo(
                        f"  {interp.label}/{variant}/{workload.name}/c{concurrency}: "
                        f"{sample.rps:.1f} rps, p99 {p99_text} ms"
                        f"{', UNSTABLE' if sample.unstable else ''}"
                    )
                    time.sleep(matrix.cooldown)
        finally:
            server.stop()


# ---------------------------------------------------------------------------
# stall detection (asyncio debug)


_STALL_RE = re.compile(r"took (\d+\.\d+) seconds")


def run_stall_detection(
    ctx: BenchContext, interp: Interpreter, *, duration: float
) -> None:
    """PYTHONASYNCIODEBUG=1 server + COPY/PROPFIND; grep slow-callback lines."""

    config = build_config_dict(
        "base", fixtures_fs_uri=fs_uri_for(ctx.settings.fixtures_dir)
    )
    config_path = ctx.run_dir / f"config-{interp.label}-stall.toml"
    config_path.write_text(config_to_toml(config), encoding="utf-8")
    log_path = ctx.run_dir / f"server-{interp.label}-stall.log"
    server = ServerHandle(
        interp, config_path, log_path, env_extra={"PYTHONASYNCIODEBUG": "1"}
    )
    try:
        if not server.wait_ready():
            click.echo(f"  stall: server failed to start ({interp.label})")
            return
        destination = f"http://127.0.0.1:{server.port}/fs/copy-dst.bin"
        # a 4KB copy finishes well under the 100ms asyncio-debug threshold;
        # the 64MB payload makes the blocking shutil.* visible
        run_driver_load(
            Workload("copy-64m", "COPY", "/fs/64m.bin"),
            server.port,
            1,
            duration=duration,
            count=None,
            extra_headers=(("Destination", destination),),
        )
        run_driver_load(
            WORKLOAD_TABLE["propfind-1-100"],
            server.port,
            1,
            duration=duration,
            count=None,
        )
    finally:
        server.stop()

    slow_lines: list[float] = []
    for line in iter_log_text(log_path):
        match = _STALL_RE.search(line)
        if match:
            slow_lines.append(float(match.group(1)))
    worst = max(slow_lines, default=0.0)
    out_path = ctx.run_dir / f"stall-{interp.label}.json"
    out_path.write_text(
        json.dumps(
            {
                "interpreter": interp.label,
                "slow_callbacks": len(slow_lines),
                "worst_callback_s": worst,
                "verdict": "blocking calls suspected" if worst >= 0.1 else "clean",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    click.echo(
        f"  stall {interp.label}: {len(slow_lines)} slow callbacks, "
        f"worst {worst:.3f}s -> {out_path.name}"
    )
