"""Run the HTTP bench matrix for ONE interpreter inside the lima VM.

Invoked by the ``vm bench`` shell script under the target venv python::

    python -m tools.perf.tasks.bench_one venv-py315t py315t-lima \
        [--run-root PATH] [--quick]

Results land in ``<run-root>/bench/`` as ``sample.json`` / ``raw-*.json``
files and are fetched back by the CLI. Without ``--run-root`` the historical
``vm-results`` root is used for direct/manual runs.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from tools.perf.bench import BenchContext, run_bench_for_interpreter
from tools.perf.config_gen import (
    resolve_compression_options,
    resolve_compression_worker_count,
)
from tools.perf.fixtures import ensure_fixtures
from tools.perf.interpreters import probe_interpreter
from tools.perf.matrix import BenchMatrix, validate_bench_matrix
from tools.perf.settings import Settings
from tools.perf.workloads import resolve_concurrencies, resolve_workloads


def _parse_run_root(args: list[str]) -> Path:
    run_root = Path("vm-results")
    if "--run-root" in args:
        index = args.index("--run-root")
        if index + 1 >= len(args):
            raise ValueError("--run-root requires a path")
        run_root = Path(args[index + 1])
    return run_root


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(
            "usage: python -m tools.perf.tasks.bench_one VENV_NAME LABEL "
            "[--run-root PATH] [--quick]"
        )
        return 2
    label = argv[2]
    quick = "--quick" in argv[3:]
    try:
        run_root = _parse_run_root(argv[3:])
    except ValueError as exc:
        print(f"bench_one: {exc}")
        return 2

    settings = Settings.load_guest_bench()
    ensure_fixtures(settings.fixtures_dir)
    interp = probe_interpreter(label, sys.executable)
    if not interp.available:
        print(f"bench_one: interpreter probe failed: {interp.reason}")
        return 1

    raw_workloads = os.environ.get("TOOLS_PERF_WORKLOADS", "")
    workload_names = tuple(raw_workloads.split(",")) if raw_workloads else ()
    workloads = resolve_workloads(workload_names, quick=quick)
    concurrencies = resolve_concurrencies(
        (
            settings.concurrencies
            if "TOOLS_PERF_CONCURRENCIES" in os.environ or not quick
            else ()
        ),
        default=settings.concurrencies,
        quick=quick,
    )
    duration = (
        2.0 if quick and "TOOLS_PERF_DURATION" not in os.environ else settings.duration
    )
    repeats = (
        1 if quick and "TOOLS_PERF_REPEATS" not in os.environ else settings.repeats
    )
    warmup = 0 if quick and "TOOLS_PERF_WARMUP" not in os.environ else settings.warmup
    raw_worker_count = os.environ.get("TOOLS_PERF_COMPRESSION_WORKER_COUNT", "")
    try:
        explicit_worker_count = int(raw_worker_count) if raw_worker_count else None
        compression_worker_count = resolve_compression_worker_count(
            explicit_worker_count
        )
    except ValueError as exc:
        print(
            "bench_one: TOOLS_PERF_COMPRESSION_WORKER_COUNT must be a valid "
            f"integer, got {raw_worker_count!r}: {exc}"
        )
        return 2
    raw_compression_level = os.environ.get("TOOLS_PERF_COMPRESSION_LEVEL", "")
    raw_compression_min_length = os.environ.get("TOOLS_PERF_COMPRESSION_MIN_LENGTH", "")
    try:
        explicit_min_length = (
            int(raw_compression_min_length) if raw_compression_min_length else None
        )
        compression_options = resolve_compression_options(
            level=raw_compression_level or None,
            content_minimum_length=explicit_min_length,
        )
    except ValueError as exc:
        print(
            "bench_one: TOOLS_PERF_COMPRESSION_LEVEL/"
            "TOOLS_PERF_COMPRESSION_MIN_LENGTH must be valid: "
            f"level={raw_compression_level!r}, "
            f"min_length={raw_compression_min_length!r}: {exc}"
        )
        return 2
    matrix = BenchMatrix(
        workloads=workloads,
        concurrencies=concurrencies,
        duration=duration,
        repeats=repeats,
        warmup=warmup,
        cooldown=settings.cooldown,
    )
    validate_bench_matrix(matrix)

    ctx = BenchContext(
        settings=settings, run_dir=run_root, loadgen="driver", samples=[]
    )
    run_bench_for_interpreter(
        ctx,
        interp,
        variants=("base",),
        matrix=matrix,
        compression_worker_count=compression_worker_count,
        compression_options=compression_options,
        quick=quick,
    )

    expected = len(workloads) * len(concurrencies)
    if len(ctx.samples) != expected:
        print(
            f"bench_one: incomplete matrix: {len(ctx.samples)}/{expected} "
            f"samples written under {run_root}"
        )
        return 1
    print(f"bench_one: {len(ctx.samples)} samples written under {run_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
