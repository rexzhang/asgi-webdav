"""Bench run-dir matrix manifests and effective matrix helpers."""

from __future__ import annotations

import json
import math
import os
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tools.common.error import ToolError
from tools.perf.workloads import Workload

if TYPE_CHECKING:
    from tools.perf.config_gen import CompressionOptions

BENCH_MANIFEST_NAME = "matrix.json"
GENERATED_AT_KEY = "generated_at"


@dataclass(frozen=True)
class BenchMatrix:
    workloads: tuple[Workload, ...]
    concurrencies: tuple[int, ...]
    duration: float
    repeats: int
    warmup: int
    cooldown: float


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def is_atomic_temp_name(name: str) -> bool:
    return name.startswith(".") and name.endswith(".tmp")


def validate_bench_matrix(matrix: BenchMatrix) -> None:
    if not matrix.workloads:
        raise ToolError("bench matrix requires at least one workload")
    if not matrix.concurrencies:
        raise ToolError("bench matrix requires at least one concurrency")
    if any(isinstance(value, bool) or value <= 0 for value in matrix.concurrencies):
        raise ToolError("concurrency must be positive")
    if not math.isfinite(matrix.duration) or matrix.duration <= 0:
        raise ToolError("bench duration must be a positive finite number")
    if (
        isinstance(matrix.repeats, bool)
        or not isinstance(matrix.repeats, int)
        or matrix.repeats <= 0
    ):
        raise ToolError("bench repeats must be a positive integer")
    if (
        isinstance(matrix.warmup, bool)
        or not isinstance(matrix.warmup, int)
        or matrix.warmup < 0
    ):
        raise ToolError("bench warmup must be a non-negative integer")
    if not math.isfinite(matrix.cooldown) or matrix.cooldown < 0:
        raise ToolError("bench cooldown must be a non-negative finite number")


def bench_manifest_data(
    *,
    label: str,
    variants: Sequence[str],
    workloads: Sequence[str],
    concurrencies: Sequence[int],
    compression_worker_count: int | None,
    compression_options: CompressionOptions | None = None,
    quick: bool,
    loadgen: str,
    duration: float,
    repeats: int,
    warmup: int,
    cooldown: float,
    generated_at: str | None = None,
) -> dict[str, Any]:
    from tools.perf.config_gen import (
        CompressionOptions,
        resolve_compression_worker_count,
    )

    effective_compression = compression_options or CompressionOptions()
    return {
        "label": label,
        "variants": list(variants),
        "workloads": list(workloads),
        "concurrencies": list(concurrencies),
        "worker_count": resolve_compression_worker_count(compression_worker_count),
        "compression_level": effective_compression.level.value,
        "compression_min_length": effective_compression.content_minimum_length,
        "quick": quick,
        "loadgen": loadgen,
        "duration": duration,
        "repeats": repeats,
        "warmup": warmup,
        "cooldown": cooldown,
        GENERATED_AT_KEY: generated_at or _utc_now(),
    }


def bench_manifest_for_matrix(
    matrix: BenchMatrix,
    *,
    label: str,
    variants: Sequence[str],
    compression_worker_count: int | None,
    compression_options: CompressionOptions | None = None,
    quick: bool,
    loadgen: str,
    generated_at: str | None = None,
) -> dict[str, Any]:
    return bench_manifest_data(
        label=label,
        variants=variants,
        workloads=[workload.name for workload in matrix.workloads],
        concurrencies=matrix.concurrencies,
        compression_worker_count=compression_worker_count,
        compression_options=compression_options,
        quick=quick,
        loadgen=loadgen,
        duration=matrix.duration,
        repeats=matrix.repeats,
        warmup=matrix.warmup,
        cooldown=matrix.cooldown,
        generated_at=generated_at,
    )


def manifest_params(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in manifest.items() if key != GENERATED_AT_KEY}


def validate_manifest_generated_at(manifest: Mapping[str, Any]) -> datetime:
    value = manifest.get(GENERATED_AT_KEY)
    if not isinstance(value, str):
        raise ToolError("bench manifest missing valid generated_at")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ToolError(f"bench manifest has invalid generated_at: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ToolError(f"bench manifest generated_at must be UTC: {value!r}")
    return parsed


def bench_manifest_path(run_dir: Path, label: str) -> Path:
    return run_dir / "bench" / label / BENCH_MANIFEST_NAME


def _has_bench_samples(run_dir: Path, label: str) -> bool:
    label_dir = run_dir / "bench" / label
    if not label_dir.is_dir():
        return False
    return any(path.is_file() for path in label_dir.rglob("sample*.json"))


def check_bench_manifest(run_dir: Path, label: str, manifest: dict[str, Any]) -> None:
    path = bench_manifest_path(run_dir, label)
    if not path.exists():
        if _has_bench_samples(run_dir, label):
            raise ToolError(
                f"run dir {run_dir} has bench samples for {label} without a "
                "matrix manifest; use a fresh --run-dir"
            )
        return
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError(f"invalid bench manifest for {label}: {path}: {exc}") from exc
    if not isinstance(existing, dict):
        raise ToolError(f"invalid bench manifest for {label}: {path}: not an object")
    if manifest_params(existing) != manifest_params(manifest):
        raise ToolError(
            f"run dir {run_dir} already has a different bench matrix for "
            f"{label}; use a fresh --run-dir"
        )


def write_bench_manifest(run_dir: Path, label: str, manifest: dict[str, Any]) -> None:
    path = bench_manifest_path(run_dir, label)
    payload = manifest_params(manifest)
    payload[GENERATED_AT_KEY] = manifest.get(GENERATED_AT_KEY) or _utc_now()
    atomic_write_text(path, json.dumps(payload, sort_keys=True, indent=2) + "\n")
