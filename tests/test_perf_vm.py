from __future__ import annotations

import gzip
import io
import json
import os
import shutil
import signal
import tarfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from asgi_webdav.constants import DEFAULT_COMPRESSION_WORKER_COUNT
from tools.common.error import ToolError
from tools.common.proc import CommandTimeoutError
from tools.perf import awake as awake_module
from tools.perf import baseline as baseline_module
from tools.perf import vm as vm_module
from tools.perf.bench import BenchSample, BenchSampleKey
from tools.perf.compat import write_compat_summary
from tools.perf.config_gen import (
    build_config_dict,
    config_to_toml,
    perf_compression_worker_count,
    resolve_compression_options,
)
from tools.perf.loadgen import estimate_load_timeout
from tools.perf.logs import LogArchiveResult, LogBatchResult
from tools.perf.matrix import (
    BenchMatrix,
    bench_manifest_data,
    bench_manifest_for_matrix,
    write_bench_manifest,
)
from tools.perf.settings import Settings
from tools.perf.tasks import vm_runner as vm_runner_module
from tools.perf.vm import (
    VM_BENCH_VARIANTS,
    GuestRun,
    VmRunResult,
    _archive_tracked_repo,
    _clear_vm_bench_results,
    _is_private_archive_path,
    _merge_valid_bench_results,
    _merge_vm_results,
    _resolve_vm_bench_matrix,
    _run_vm_script_and_fetch,
    _sync_vm_venvs,
    _vm_venv_sync_script,
    expected_vm_bench_keys,
    vm_bench_timeout,
)
from tools.perf.workloads import (
    COMPRESSION_BOUNDARY_WORKLOADS,
    DEFAULT_WORKLOADS,
    QUICK_WORKLOADS,
    resolve_workloads,
)

FIRST_VARIANT = VM_BENCH_VARIANTS[0]
VM_LABELS = tuple(variant.label for variant in VM_BENCH_VARIANTS)
SAMPLE_WORKLOAD = "get-4k"
HOST_LABEL = "py315"
EXPECTED_VM_VARIANTS: tuple[tuple[str, str, str], ...] = (
    ("venv-py315", "py315-lima", "/opt/py315/bin/python3.15"),
    ("venv-py315t", "py315t-lima", "/opt/py315t/bin/python3.15t"),
)
SETUP_SCRIPT_PREFIX = "/tmp/perf-vm-setup-"
SETUP_SCRIPT_SUFFIX = ".sh"
SETUP_SCRIPT_REMOTE = "/tmp/setup.sh"
VENV_SCRIPT_REMOTE = "/tmp/venv.sh"
SETUP_STDOUT = "SETUP_OK\nVENV_OK\n"
VM_SETUP_DONE = "vm setup complete (GIL/FT)"
COMPAT_EVENT_LOOP = "uvloop"
COMPAT_ONE_COMMAND = "compat_one"
COMPAT_SUMMARY_HEADER = (
    "| interpreter | pytest | smoke errors | loop | FT | gil_enabled |"
)
COMPAT_SUMMARY_SEPARATOR = "|---|---|---:|---|---|---|"
DEFAULT_WORKER_COUNT = DEFAULT_COMPRESSION_WORKER_COUNT
PARALLEL_WORKER_COUNT = DEFAULT_COMPRESSION_WORKER_COUNT + 1
GZIP_WORKLOAD = "get-4k-text-gzip"
GUEST_FIXTURES_URI = "file:///guest/perf/fixtures/fs"
VM_GUEST_CPUS = 4
VM_DEFAULT_WORKER_COUNT = perf_compression_worker_count(VM_GUEST_CPUS)
PROPFIND_GZIP_WORKLOAD = "propfind-1-1000-gzip"
STREAM_GZIP_WORKLOAD = "get-64m-text-gzip-stream"


def _write_tar(path: Path, entries: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))


def _settings(
    concurrencies: tuple[int, ...] = (1,),
    *,
    duration: float = 1.0,
    repeats: int = 1,
    warmup: int = 0,
    cooldown: float = 0.0,
    loadgen: str = "auto",
) -> Settings:
    return Settings(
        python_314="",
        python_315="",
        python_315t="",
        loadgen=loadgen,
        duration=duration,
        repeats=repeats,
        warmup=warmup,
        concurrencies=concurrencies,
        cooldown=cooldown,
        fixtures_dir=Path("output/perf/fixtures"),
        log_dir=Path("output/perf"),
        sampling_rate="10khz",
        profile_duration=1.0,
        vm_name="vm",
        vm_template="template",
        vm_disk=1,
        apt_mirror="",
    )


def _write_sample(
    run_dir: Path,
    label: str,
    workload: str,
    concurrency: int = 1,
    *,
    errors: int = 0,
    mismatches: int = 0,
) -> None:
    sample = BenchSample(
        label,
        "base",
        workload,
        concurrency,
        1.0,
        1.0,
        2.0,
        10,
        errors,
        1.0,
        0.1,
        "driver",
        mismatches=mismatches,
    )
    path = (
        run_dir
        / "bench"
        / label
        / "base"
        / workload
        / f"c{concurrency}"
        / "sample.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sample.to_dict()), encoding="utf-8")


def test_merge_vm_results_is_binary_safe_and_skips_dirs(tmp_path: Path) -> None:
    local_dir = tmp_path / "vm-fetch" / "compat"
    nested = local_dir / "nested"
    nested.mkdir(parents=True)
    archive_bytes = gzip.compress(b"archived log bytes")
    (local_dir / "sample.log.gz").write_bytes(archive_bytes)
    (local_dir / "nested" / "data.json").write_text("{}", encoding="utf-8")
    (local_dir / "empty-dir").mkdir()
    run_dir = tmp_path / "run"

    _merge_vm_results(local_dir, run_dir, "compat")

    assert (run_dir / "compat" / "sample.log.gz").read_bytes() == archive_bytes
    assert (run_dir / "compat" / "nested" / "data.json").read_text(
        encoding="utf-8"
    ) == "{}"
    _merge_vm_results(tmp_path / "missing", run_dir, "compat")


def test_run_vm_script_and_fetch_merges_and_archives_residual_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    archive_bytes = gzip.compress(b"already archived\n")
    raw_bytes = b"raw residual log\n"
    scripts: list[Path] = []

    def fake_vm_cp(local: Path, remote: str, vm_name: str) -> None:
        scripts.append(local)

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        if argv[:2] == ["limactl", "cp"]:
            _write_tar(
                Path(argv[-1]),
                {
                    "compat/sample.log.gz": archive_bytes,
                    "compat/raw.log": raw_bytes,
                },
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", fake_vm_cp)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)

    _run_vm_script_and_fetch(_settings(), "echo hi", run_dir, "compat", timeout=5.0)

    assert (run_dir / "compat" / "sample.log.gz").read_bytes() == archive_bytes
    assert not (run_dir / "compat" / "raw.log").exists()
    assert (
        gzip.decompress((run_dir / "compat" / "raw.log.gz").read_bytes()) == raw_bytes
    )
    assert not (run_dir / "vm-fetch").exists()
    assert not (run_dir / "vm-fetch-compat.tgz").exists()
    assert scripts and not scripts[0].exists()


def test_run_vm_script_and_fetch_warns_on_residual_archive_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    failed = LogArchiveResult(
        path=run_dir / "compat" / "raw.log",
        status="failed",
        error="disk full",
    )
    batch = LogBatchResult(
        dry_run=False,
        compressed=0,
        skipped=0,
        failed=1,
        raw_bytes=0,
        compressed_bytes=0,
        failures=(failed,),
    )

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        if argv[:2] == ["limactl", "cp"]:
            _write_tar(Path(argv[-1]), {"compat/raw.log": b"raw"})
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", lambda *a, **k: None)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)
    monkeypatch.setattr(vm_module, "archive_logs", lambda *a, **k: batch)

    _run_vm_script_and_fetch(_settings(), "echo hi", run_dir, "compat", timeout=5.0)

    assert "disk full" in capsys.readouterr().err


def test_run_vm_script_and_fetch_cleans_up_when_fetch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    scripts: list[Path] = []

    def fake_vm_cp(local: Path, remote: str, vm_name: str) -> None:
        scripts.append(local)

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        if argv[:2] == ["limactl", "cp"]:
            raise ToolError("fetch failed")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", fake_vm_cp)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)

    with pytest.raises(ToolError, match="fetch failed"):
        _run_vm_script_and_fetch(_settings(), "echo hi", run_dir, "compat", timeout=5.0)

    assert not list(run_dir.glob(".vm-fetch-*"))
    assert scripts and not scripts[0].exists()


def test_run_vm_script_and_fetch_handles_empty_tarball(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", lambda *a, **k: None)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)

    _run_vm_script_and_fetch(_settings(), "echo hi", run_dir, "compat", timeout=5.0)

    assert "no results tarball fetched" in capsys.readouterr().out


def _runner_command_index(argv: list[str], action: str) -> bool:
    return (
        len(argv) >= 4
        and argv[:3] == ["guest", "bash", "-c"]
        and (f"vm_runner {action}" in argv[3])
    )


def test_run_vm_script_and_fetch_timeout_cancel_error_skips_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    calls: list[list[str]] = []
    scripts: list[Path] = []

    def fake_vm_cp(local: Path, remote: str, vm_name: str) -> None:
        scripts.append(local)

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        if _runner_command_index(argv, "run"):
            raise CommandTimeoutError("command timed out")
        if _runner_command_index(argv, "cancel"):
            return SimpleNamespace(
                returncode=1,
                stdout=json.dumps({"status": "error", "reason": "identity mismatch"}),
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", fake_vm_cp)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)

    result = _run_vm_script_and_fetch(
        _settings(), "echo hi", run_dir, "compat", timeout=5.0
    )

    assert result.timed_out is True
    assert result.exit_code is None
    assert result.tarball_fetched is False
    assert result.error is not None
    assert "timeout" in result.error
    assert "identity mismatch" in result.error
    assert not result.ok
    assert scripts and not scripts[0].exists()
    assert not any(_runner_command_index(argv, "pack") for argv in calls)
    assert not any(argv[:2] == ["limactl", "cp"] for argv in calls)
    assert not any("pkill" in str(argv) for argv in calls)
    assert "no results tarball fetched" not in capsys.readouterr().out


def test_run_vm_script_and_fetch_timeout_not_started_preserves_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    calls: list[list[str]] = []

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        if _runner_command_index(argv, "run"):
            raise CommandTimeoutError("command timed out")
        if _runner_command_index(argv, "cancel"):
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"status": "not_started"})
            )
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", lambda *a, **k: None)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)

    result = _run_vm_script_and_fetch(
        _settings(), "echo hi", run_dir, "bench", timeout=5.0
    )
    assert result.timed_out is True
    assert result.tarball_fetched is False
    assert result.error is not None
    assert "had not started" in result.error
    assert not any(_runner_command_index(argv, "pack") for argv in calls)
    assert not any(argv[:2] == ["limactl", "cp"] for argv in calls)
    assert not any(argv[:3] == ["guest", "rm", "-rf"] for argv in calls)


def test_run_vm_script_and_fetch_timeout_pack_failure_skips_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    calls: list[list[str]] = []

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        if _runner_command_index(argv, "run"):
            raise CommandTimeoutError("command timed out")
        if _runner_command_index(argv, "cancel"):
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"status": "terminated"})
            )
        if _runner_command_index(argv, "pack"):
            return SimpleNamespace(returncode=1, stdout="archive failed")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", lambda *a, **k: None)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)

    result = _run_vm_script_and_fetch(
        _settings(), "echo hi", run_dir, "bench", timeout=5.0
    )
    assert result.timed_out is True
    assert result.tarball_fetched is False
    assert result.error is not None and "pack failed" in result.error
    assert any(_runner_command_index(argv, "pack") for argv in calls)
    assert not any(argv[:2] == ["limactl", "cp"] for argv in calls)
    assert not any(argv[:3] == ["guest", "rm", "-rf"] for argv in calls)


def test_run_vm_script_and_fetch_timeout_terminated_packs_then_fetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    calls: list[list[str]] = []

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        if _runner_command_index(argv, "run"):
            raise CommandTimeoutError("command timed out")
        if _runner_command_index(argv, "cancel"):
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"status": "terminated"})
            )
        if _runner_command_index(argv, "pack"):
            return SimpleNamespace(returncode=0, stdout=json.dumps({"status": "ok"}))
        if argv[:2] == ["limactl", "cp"]:
            _write_tar(Path(argv[-1]), {"compat/sample.json": b"{}"})
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", lambda *a, **k: None)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)

    result = _run_vm_script_and_fetch(
        _settings(), "echo hi", run_dir, "compat", timeout=5.0
    )
    assert result.timed_out is True
    assert result.tarball_fetched is True
    assert result.error is not None and "timeout" in result.error
    assert (run_dir / "compat" / "sample.json").is_file()
    assert any(_runner_command_index(argv, "pack") for argv in calls)
    assert any(argv[:2] == ["limactl", "cp"] for argv in calls)
    assert any(argv[:3] == ["guest", "rm", "-rf"] for argv in calls)


def test_run_vm_script_and_fetch_launch_failure_skips_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    calls: list[list[str]] = []

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        if _runner_command_index(argv, "run"):
            raise ToolError("command not found")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", lambda *a, **k: None)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)
    result = _run_vm_script_and_fetch(
        _settings(), "echo hi", run_dir, "compat", timeout=5.0
    )
    assert result.timed_out is False
    assert result.tarball_fetched is False
    assert result.error is not None and "launch failed" in result.error
    assert not any(_runner_command_index(argv, "cancel") for argv in calls)
    assert not any(_runner_command_index(argv, "pack") for argv in calls)
    assert not any(argv[:2] == ["limactl", "cp"] for argv in calls)


def test_run_vm_script_and_fetch_returns_nonzero_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        if argv[:2] == ["limactl", "cp"]:
            _write_tar(Path(argv[-1]), {"compat/sample.json": b"{}"})
            return SimpleNamespace(returncode=0, stdout="")
        if _runner_command_index(argv, "run"):
            return SimpleNamespace(returncode=1, stdout="")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", lambda *a, **k: None)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)

    result = _run_vm_script_and_fetch(
        _settings(), "echo hi", run_dir, "compat", timeout=5.0
    )
    assert result.exit_code == 1
    assert result.tarball_fetched is True
    assert result.error is not None and "reported failure" in result.error
    assert not result.ok


def test_vm_run_result_ok_property() -> None:
    assert VmRunResult(0, False, True).ok
    assert not VmRunResult(1, False, True).ok
    assert not VmRunResult(0, True, True).ok
    assert not VmRunResult(0, False, False).ok
    assert not VmRunResult(0, False, True, error="failed").ok


def test_expected_vm_bench_keys_quick_and_full() -> None:
    quick_matrix = _resolve_vm_bench_matrix(_settings(), True)
    quick = expected_vm_bench_keys(quick_matrix)
    assert len(quick) == len(VM_BENCH_VARIANTS) * len(QUICK_WORKLOADS)
    assert all(key[0] in VM_LABELS for key in quick)

    full_matrix = _resolve_vm_bench_matrix(_settings((1, 4)), False)
    full = expected_vm_bench_keys(full_matrix)
    assert len(full) == len(VM_BENCH_VARIANTS) * len(DEFAULT_WORKLOADS) * 2
    assert isinstance(next(iter(full)), tuple)
    key: BenchSampleKey = (VM_LABELS[-1], "base", DEFAULT_WORKLOADS[0], 1)
    assert len(key) == 4


def test_resolve_vm_bench_matrix_clamps_and_validates() -> None:
    full = _resolve_vm_bench_matrix(
        _settings((2, 8), duration=10.0, repeats=5, warmup=2, cooldown=1.0),
        False,
    )
    assert full.duration == 5.0
    assert full.repeats == 3
    assert full.warmup == 2
    assert full.cooldown == 1.0
    assert full.concurrencies == (2, 8)
    assert [workload.name for workload in full.workloads] == list(DEFAULT_WORKLOADS)

    quick = _resolve_vm_bench_matrix(
        _settings((2, 8), duration=10.0, repeats=5, warmup=2), True
    )
    assert quick.duration == 2.0
    assert quick.repeats == 1
    assert quick.warmup == 0
    assert quick.concurrencies == (1,)
    assert [workload.name for workload in quick.workloads] == list(QUICK_WORKLOADS)

    invalid_settings = (
        _settings(()),
        _settings(duration=0.0),
        _settings(duration=float("nan")),
        _settings(repeats=0),
        _settings(warmup=-1),
        _settings(cooldown=-1.0),
        _settings(cooldown=float("inf")),
    )
    for settings in invalid_settings:
        with pytest.raises(ToolError):
            _resolve_vm_bench_matrix(settings, False)


def test_resolve_vm_bench_matrix_explicit_timing_overrides_clamp() -> None:
    matrix = _resolve_vm_bench_matrix(
        _settings((1,), duration=1.0, repeats=1, warmup=0),
        False,
        duration=10.0,
        repeats=5,
        warmup=1,
    )
    assert matrix.duration == 10.0
    assert matrix.repeats == 5
    assert matrix.warmup == 1


def test_vm_bench_timeout_quick_and_full_combos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vm_module, "VM_BENCH_TIMEOUT_FLOOR", 0.0)
    monkeypatch.setattr(vm_module, "_FIXED_OVERHEAD_S", 0.0)
    monkeypatch.setattr(vm_module, "_PER_COMBO_OVERHEAD_S", 0.0)
    quick_matrix = _resolve_vm_bench_matrix(_settings(), True)
    full_matrix = _resolve_vm_bench_matrix(_settings((1, 4)), False)
    quick_expected = sum(
        len(VM_BENCH_VARIANTS)
        * estimate_load_timeout(workload, concurrency, quick_matrix.duration)
        for workload in quick_matrix.workloads
        for concurrency in quick_matrix.concurrencies
    )
    full_expected = sum(
        len(VM_BENCH_VARIANTS)
        * estimate_load_timeout(workload, concurrency, full_matrix.duration)
        for workload in full_matrix.workloads
        for concurrency in full_matrix.concurrencies
    )
    assert vm_bench_timeout(quick_matrix) == quick_expected
    assert vm_bench_timeout(full_matrix) == full_expected
    monkeypatch.setattr(vm_module, "VM_BENCH_TIMEOUT_FLOOR", 999999.0)
    assert vm_bench_timeout(quick_matrix) == 999999.0


def test_vm_bench_timeout_bounded_for_default_matrix() -> None:
    matrix = _resolve_vm_bench_matrix(_settings((1, 4, 16)), False)
    timeout = vm_bench_timeout(matrix)
    assert timeout < 2 * 60 * 60


def _write_quick_samples(
    run_dir: Path, *, skip: set[tuple[str, str]] | None = None
) -> None:
    for label in VM_LABELS:
        for workload in QUICK_WORKLOADS:
            if skip and (label, workload) in skip:
                continue
            _write_sample(run_dir, label, workload)


def _prepare_vm_bench(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    runner: Any,
    *,
    settings: Settings | None = None,
    guest_cpu_count: int = VM_GUEST_CPUS,
) -> tuple[Path, list[Path]]:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    settings = settings or _settings()
    monkeypatch.setattr(Settings, "load", lambda: settings)
    monkeypatch.setattr(vm_module, "ensure_vm", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        vm_module, "_guest_cpu_count", lambda *args, **kwargs: guest_cpu_count
    )
    monkeypatch.setattr(vm_module, "_sync_vm_venvs", lambda *args, **kwargs: None)
    monkeypatch.setattr(vm_module, "create_run_dir", lambda *args, **kwargs: run_dir)
    monkeypatch.setattr(vm_module, "load_or_init_meta", lambda *args, **kwargs: {})
    monkeypatch.setattr(awake_module, "keep_awake", lambda: nullcontext())
    saved: list[Path] = []
    monkeypatch.setattr(
        baseline_module, "try_auto_save_baseline", lambda path: saved.append(path)
    )
    monkeypatch.setattr(vm_module, "_run_vm_script_and_fetch", runner)
    return run_dir, saved


def test_vm_bench_auto_saves_only_when_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def runner(
        settings: Settings,
        script: str,
        run_dir: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        _write_quick_samples(run_dir)
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    run_dir, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner)
    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code == 0, result.output
    assert saved == [run_dir]
    assert (run_dir / "summary.json").is_file()


def test_vm_bench_rejects_failed_run_and_clears_stale_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def runner(
        settings: Settings,
        script: str,
        run_dir: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        return VmRunResult(
            exit_code=1,
            timed_out=False,
            tarball_fetched=True,
            error="vm bench reported failure (exit 1)",
        )

    run_dir, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner)
    matrix = _resolve_vm_bench_matrix(_settings(), True)
    manifest = bench_manifest_for_matrix(
        matrix,
        label=FIRST_VARIANT.label,
        variants=("base",),
        compression_worker_count=VM_DEFAULT_WORKER_COUNT,
        quick=True,
        loadgen="driver",
    )
    write_bench_manifest(run_dir, FIRST_VARIANT.label, manifest)
    stale = (
        run_dir
        / "bench"
        / FIRST_VARIANT.label
        / "base"
        / SAMPLE_WORKLOAD
        / "c1"
        / "sample.json"
    )
    stale.parent.mkdir(parents=True)
    stale.write_text("{}", encoding="utf-8")

    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    message = str(result.exception)
    assert "reported failure" in message
    assert "expected sample(s) missing" in message
    assert not stale.exists()
    assert saved == []
    assert (run_dir / "summary.json").is_file()


def test_vm_bench_rejects_missing_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def runner(
        settings: Settings,
        script: str,
        run_dir: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        _write_quick_samples(run_dir, skip={(VM_LABELS[-1], SAMPLE_WORKLOAD)})
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    _, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner)
    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    message = str(result.exception)
    assert "incomplete" in message
    assert "expected sample(s) missing" in message
    assert VM_LABELS[-1] in message
    assert saved == []


def test_vm_bench_no_tarball_failure_includes_missing_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def runner(
        settings: Settings,
        script: str,
        run_dir: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        return VmRunResult(
            exit_code=0,
            timed_out=False,
            tarball_fetched=False,
            error="vm bench: no results tarball fetched",
        )

    _, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner)
    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    message = str(result.exception)
    assert "no results tarball fetched" in message
    assert "expected sample(s) missing" in message
    assert saved == []


def test_vm_bench_exports_effective_concurrencies_to_guest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings((2, 8))
    captured: list[str] = []
    guest_runs: list[GuestRun] = []

    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        guest_run: GuestRun | None = None,
        **kwargs: Any,
    ) -> VmRunResult:
        captured.append(script)
        if guest_run is not None:
            guest_runs.append(guest_run)
        return VmRunResult(
            exit_code=1,
            timed_out=False,
            tarball_fetched=True,
            error="vm bench reported failure (exit 1)",
        )

    _prepare_vm_bench(monkeypatch, tmp_path, runner, settings=settings)
    result = CliRunner().invoke(vm_module.vm, ["bench"])
    assert result.exit_code != 0
    assert captured
    assert "export TOOLS_PERF_CONCURRENCIES=2,8" in captured[0]
    assert expected_vm_bench_keys(_resolve_vm_bench_matrix(settings, False))
    assert len(guest_runs) == 1
    assert "--run-root" in captured[0]
    assert guest_runs[0].root in captured[0]
    assert "vm_runner pack" in captured[0]
    assert "|| exit 3" in captured[0]
    assert (
        f'export TOOLS_PERF_COMPRESSION_WORKER_COUNT="{VM_DEFAULT_WORKER_COUNT}"'
        in captured[0]
    )
    assert 'export TOOLS_PERF_COMPRESSION_LEVEL="recommend"' in captured[0]
    assert 'export TOOLS_PERF_COMPRESSION_MIN_LENGTH="1024"' in captured[0]


def test_vm_bench_custom_matrix_exports_options_and_skips_auto_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings((1, 4))
    captured: list[str] = []

    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        captured.append(script)
        for label in VM_LABELS:
            _write_sample(run_dir_arg, label, GZIP_WORKLOAD, 2)
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    _, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner, settings=settings)
    result = CliRunner().invoke(
        vm_module.vm,
        [
            "bench",
            "-w",
            GZIP_WORKLOAD,
            "-c",
            "2",
            "--compression-worker-count",
            str(PARALLEL_WORKER_COUNT),
            "--compression-level",
            "fast",
            "--compression-min-length",
            "4096",
        ],
    )
    assert result.exit_code == 0, result.output
    assert saved == []
    assert captured
    assert captured[0].count(f'export TOOLS_PERF_WORKLOADS="{GZIP_WORKLOAD}"') == 1
    assert "export TOOLS_PERF_CONCURRENCIES=2" in captured[0]
    assert (
        f'export TOOLS_PERF_COMPRESSION_WORKER_COUNT="{PARALLEL_WORKER_COUNT}"'
        in captured[0]
    )
    assert 'export TOOLS_PERF_COMPRESSION_LEVEL="fast"' in captured[0]
    assert 'export TOOLS_PERF_COMPRESSION_MIN_LENGTH="4096"' in captured[0]
    assert "export TOOLS_PERF_WARMUP=0" in captured[0]
    assert "export TOOLS_PERF_COOLDOWN=0.0" in captured[0]


def test_vm_bench_explicit_timing_options_export_to_guest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings((1,), duration=1.0, repeats=1, warmup=0)
    captured: list[str] = []

    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        captured.append(script)
        for label in VM_LABELS:
            _write_sample(run_dir_arg, label, GZIP_WORKLOAD, 1)
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    _, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner, settings=settings)
    result = CliRunner().invoke(
        vm_module.vm,
        [
            "bench",
            "-w",
            GZIP_WORKLOAD,
            "-c",
            "1",
            "--duration",
            "10",
            "--repeats",
            "5",
            "--warmup",
            "1",
        ],
    )
    assert result.exit_code == 0, result.output
    assert saved == []
    assert "export TOOLS_PERF_DURATION=10.0" in captured[0]
    assert "export TOOLS_PERF_REPEATS=5" in captured[0]
    assert "export TOOLS_PERF_WARMUP=1" in captured[0]


def test_vm_bench_rejects_timing_options_with_quick() -> None:
    result = CliRunner().invoke(
        vm_module.vm,
        ["bench", "--quick", "--duration", "10"],
    )
    assert result.exit_code != 0
    assert "cannot be used with --quick" in result.output


def test_vm_bench_rejects_suite_conflicts_before_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    side_effects: list[str] = []
    monkeypatch.setattr(
        Settings,
        "load",
        lambda: side_effects.append("settings"),
    )
    monkeypatch.setattr(
        vm_module, "ensure_vm", lambda *args, **kwargs: side_effects.append("vm")
    )
    for args in (
        ["bench", "--suite", "compression", "--quick"],
        ["bench", "--suite", "compression", "-w", GZIP_WORKLOAD],
    ):
        result = CliRunner().invoke(vm_module.vm, args)
        assert result.exit_code == 2
        assert "cannot be combined" in result.output
        assert "Traceback" not in result.output
    assert side_effects == []


def test_resolve_vm_bench_matrix_supports_suite() -> None:
    matrix = _resolve_vm_bench_matrix(
        _settings(), False, (), (), suite="compression-boundary"
    )
    assert [workload.name for workload in matrix.workloads] == list(
        COMPRESSION_BOUNDARY_WORKLOADS
    )
    with pytest.raises(ToolError, match="cannot be combined"):
        _resolve_vm_bench_matrix(
            _settings(), False, (GZIP_WORKLOAD,), (), suite="compression"
        )
    with pytest.raises(ToolError, match="--quick"):
        _resolve_vm_bench_matrix(_settings(), True, (), (), suite="compression")
    with pytest.raises(ToolError, match="unknown workload suite"):
        _resolve_vm_bench_matrix(_settings(), False, (), (), suite="missing")


def test_vm_bench_suite_exports_workloads_to_guest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings((1,))
    captured: list[str] = []

    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        captured.append(script)
        for label in VM_LABELS:
            for workload in COMPRESSION_BOUNDARY_WORKLOADS:
                _write_sample(run_dir_arg, label, workload, 1)
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    _, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner, settings=settings)
    result = CliRunner().invoke(
        vm_module.vm,
        ["bench", "--suite", "compression-boundary"],
    )
    assert result.exit_code == 0, result.output
    assert saved == []
    assert captured
    expected_workloads = ",".join(COMPRESSION_BOUNDARY_WORKLOADS)
    assert f'export TOOLS_PERF_WORKLOADS="{expected_workloads}"' in captured[0]
    assert "export TOOLS_PERF_CONCURRENCIES=1" in captured[0]


def test_merge_valid_bench_results_preserves_resources_json(tmp_path: Path) -> None:
    matrix = _one_workload_matrix()
    expected_keys = expected_vm_bench_keys(matrix)
    expected_manifests = {
        label: bench_manifest_for_matrix(
            matrix,
            label=label,
            variants=("base",),
            compression_worker_count=None,
            quick=False,
            loadgen="driver",
        )
        for label in VM_LABELS
    }
    extracted = tmp_path / "extracted"
    run_dir = tmp_path / "run"
    for label in VM_LABELS:
        label_dir = _write_label_tree(extracted, label, matrix)
        combo_dir = label_dir / "base" / GZIP_WORKLOAD / "c1"
        (combo_dir / "resources.json").write_text(
            json.dumps({"threads": 2, "rss_kib": 100}), encoding="utf-8"
        )
    errors = _merge_valid_bench_results(
        extracted, run_dir, expected_manifests, expected_keys, None
    )
    assert errors == []
    merged_resource = (
        run_dir
        / "bench"
        / VM_LABELS[0]
        / "base"
        / GZIP_WORKLOAD
        / "c1"
        / "resources.json"
    )
    assert merged_resource.is_file()
    assert json.loads(merged_resource.read_text(encoding="utf-8")) == {
        "threads": 2,
        "rss_kib": 100,
    }


def test_vm_bench_validates_timing_before_starting_vm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []

    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(
        vm_module,
        "ensure_vm",
        lambda *args, **kwargs: started.append("ensure_vm"),
    )
    result = CliRunner().invoke(
        vm_module.vm,
        ["bench", "--duration", "0"],
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    assert started == []


def test_vm_bench_save_baseline_opt_in_for_custom_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        for label in VM_LABELS:
            _write_sample(run_dir_arg, label, GZIP_WORKLOAD, 1)
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    run_dir, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner)
    result = CliRunner().invoke(
        vm_module.vm,
        [
            "bench",
            "-w",
            GZIP_WORKLOAD,
            "--compression-worker-count",
            str(DEFAULT_WORKER_COUNT),
            "--save-baseline",
        ],
    )
    assert result.exit_code == 0, result.output
    assert saved == [run_dir]


def test_vm_bench_rejects_existing_manifest_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        nonlocal called
        called = True
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    run_dir, _ = _prepare_vm_bench(monkeypatch, tmp_path, runner)
    existing = bench_manifest_data(
        label=VM_LABELS[0],
        variants=("base",),
        workloads=list(QUICK_WORKLOADS),
        concurrencies=(1,),
        compression_worker_count=2,
        quick=True,
        loadgen="driver",
        duration=2.0,
        repeats=1,
        warmup=0,
        cooldown=0.0,
    )
    write_bench_manifest(run_dir, VM_LABELS[0], existing)
    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    assert "different bench matrix" in str(result.exception)
    assert not called
    assert (run_dir / "bench" / VM_LABELS[0] / "matrix.json").exists()


def test_vm_bench_rejects_errors_and_mismatches_in_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        for label in VM_LABELS:
            for workload in QUICK_WORKLOADS:
                _write_sample(
                    run_dir_arg,
                    label,
                    workload,
                    errors=(
                        1
                        if (label, workload) == (VM_LABELS[0], QUICK_WORKLOADS[0])
                        else 0
                    ),
                )
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    _, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner)
    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    assert "errors/mismatches" in str(result.exception)
    assert saved == []


def test_tracked_archive_excludes_private_and_keeps_worktree_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "tools" / "perf").mkdir(parents=True)
    (repo / "tools" / "perf" / "ok.py").write_text("modified\n", encoding="utf-8")
    (repo / "deploy.toml").write_text("private\n", encoding="utf-8")
    (repo / ".env").write_text("private\n", encoding="utf-8")
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text("private\n", encoding="utf-8")

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        assert argv[:2] == ["git", "-C"]
        return SimpleNamespace(
            returncode=0,
            stdout=("tools/perf/ok.py\0deploy.toml\0.env\0" ".claude/settings.json\0"),
        )

    monkeypatch.setattr(vm_module, "run_argv", fake_run)
    archive = tmp_path / "repo.tar.gz"
    _archive_tracked_repo(repo, archive)

    assert _is_private_archive_path("deploy.toml")
    assert _is_private_archive_path(".env")
    assert _is_private_archive_path(".claude/settings.json")
    assert not _is_private_archive_path("tools/perf/ok.py")
    with tarfile.open(archive, "r:gz") as tar:
        assert tar.getnames() == ["tools/perf/ok.py"]
        member = tar.extractfile("tools/perf/ok.py")
        assert member is not None
        assert member.read() == b"modified\n"


def test_tracked_archive_rejects_missing_worktree_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(
        vm_module,
        "run_argv",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="missing.py\0",
        ),
    )
    with pytest.raises(ToolError, match="missing"):
        _archive_tracked_repo(repo, tmp_path / "repo.tar.gz")


def test_sync_vm_venvs_copies_script_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[tuple[str, str, Path]] = []
    calls: list[list[str]] = []

    def fake_cp(local: Path, remote: str, vm_name: str) -> None:
        captured.append((local.read_text(encoding="utf-8"), remote, local))

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="VENV_SYNC_OK\n")

    monkeypatch.setattr(vm_module, "vm_cp_checked", fake_cp)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run)

    target = FIRST_VARIANT.sync_target
    _sync_vm_venvs(_settings(), (target,))

    assert len(captured) == 1
    script, remote, local = captured[0]
    assert remote == "/tmp/venv-sync.sh"
    assert "tools.perf.tasks.venv_sync" in script
    assert f'"{target[0]}" "{target[1]}"' in script
    assert calls == [["guest", "bash", "/tmp/venv-sync.sh"]]
    assert not local.exists()

    generated = _vm_venv_sync_script((target,))
    assert "repo copy missing; run 'vm sync-repo' first" in generated


def test_sync_vm_venvs_failure_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts: list[Path] = []

    def fake_cp(local: Path, remote: str, vm_name: str) -> None:
        scripts.append(local)

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=1, stdout="sync failed")

    monkeypatch.setattr(vm_module, "vm_cp_checked", fake_cp)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run)

    with pytest.raises(ToolError, match="VM venv sync failed"):
        _sync_vm_venvs(_settings(), (("p", "v"),))
    assert scripts and not scripts[0].exists()


def test_vm_compat_syncs_venvs_before_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    settings = _settings()
    synced: list[Settings] = []
    scripts: list[str] = []
    monkeypatch.setattr(Settings, "load", lambda: settings)
    monkeypatch.setattr(vm_module, "ensure_vm", lambda *args, **kwargs: None)
    monkeypatch.setattr(vm_module, "_sync_vm_venvs", lambda s: synced.append(s))
    monkeypatch.setattr(vm_module, "create_run_dir", lambda *args, **kwargs: run_dir)
    monkeypatch.setattr(vm_module, "load_or_init_meta", lambda *args, **kwargs: {})
    monkeypatch.setattr(awake_module, "keep_awake", lambda: nullcontext())

    def fake_run(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        scripts.append(script)
        (run_dir_arg / "compat").mkdir(parents=True, exist_ok=True)
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    monkeypatch.setattr(vm_module, "_run_vm_script_and_fetch", fake_run)
    result = CliRunner().invoke(vm_module.vm, ["compat", "--quick"])
    assert result.exit_code == 0, result.output
    assert synced == [settings]
    assert (run_dir / "compat" / "summary.md").is_file()
    assert scripts
    assert "vm_runner pack" in scripts[0]
    assert "--kind compat" in scripts[0]
    assert "pkill" not in scripts[0]


def test_vm_setup_runs_scripts_and_reports_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    calls: list[list[str]] = []
    monkeypatch.setattr(Settings, "load", lambda: settings)
    monkeypatch.setattr(vm_module, "ensure_vm", lambda *args, **kwargs: None)
    monkeypatch.setattr(awake_module, "keep_awake", lambda: nullcontext())
    monkeypatch.setattr(vm_module, "vm_cp_checked", lambda *args, **kwargs: None)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=SETUP_STDOUT)

    monkeypatch.setattr(vm_module, "run_argv", fake_run)
    result = CliRunner().invoke(vm_module.vm, ["setup"])
    assert result.exit_code == 0, result.output
    assert VM_SETUP_DONE in result.output
    copy_call = calls[0]
    assert copy_call[:2] == ["limactl", "cp"]
    assert copy_call[2].startswith(SETUP_SCRIPT_PREFIX)
    assert copy_call[2].endswith(SETUP_SCRIPT_SUFFIX)
    assert copy_call[3] == f"{settings.vm_name}:{SETUP_SCRIPT_REMOTE}"
    assert calls[1:] == [
        ["guest", "bash", SETUP_SCRIPT_REMOTE],
        ["guest", "bash", VENV_SCRIPT_REMOTE],
    ]


def test_write_compat_summary_renders_probe_columns(tmp_path: Path) -> None:
    entries = {
        FIRST_VARIANT.label: {
            "probe": {"free_threaded": False, "gil_enabled": True},
            "pytest": {"exit_code": 0, "passed": 1},
            "smoke": {"event_loop": COMPAT_EVENT_LOOP},
        }
    }
    write_compat_summary(tmp_path, entries)
    lines = (
        (tmp_path / "compat" / "summary.md").read_text(encoding="utf-8").splitlines()
    )
    assert lines == [
        COMPAT_SUMMARY_HEADER,
        COMPAT_SUMMARY_SEPARATOR,
        f"| {FIRST_VARIANT.label} | ok | 0 | {COMPAT_EVENT_LOOP} | False | True |",
    ]


def test_clear_vm_bench_results_removes_old_vm_samples(tmp_path: Path) -> None:
    for label in (*VM_LABELS, HOST_LABEL):
        _write_sample(tmp_path, label, SAMPLE_WORKLOAD)
        (tmp_path / f"config-{label}-base.toml").write_text("", encoding="utf-8")
    host_stall = tmp_path / f"config-{HOST_LABEL}-stall.toml"
    host_stall.write_text("", encoding="utf-8")
    _clear_vm_bench_results(tmp_path)
    for label in VM_LABELS:
        assert not (tmp_path / "bench" / label).exists()
        assert not (tmp_path / f"config-{label}-base.toml").exists()
    assert (tmp_path / "bench" / HOST_LABEL).exists()
    assert (tmp_path / f"config-{HOST_LABEL}-base.toml").exists()
    assert host_stall.exists()


def test_clear_vm_bench_results_fails_when_removal_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    label_dir = tmp_path / "bench" / VM_LABELS[0]
    label_dir.mkdir(parents=True)
    monkeypatch.setattr(shutil, "rmtree", lambda *a, **k: None)
    with pytest.raises(ToolError, match="failed to clear old bench results"):
        _clear_vm_bench_results(tmp_path)


def test_vm_venv_targets_and_setup_script_derive_from_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        tuple(
            (variant.venv, variant.label, variant.build_python)
            for variant in VM_BENCH_VARIANTS
        )
        == EXPECTED_VM_VARIANTS
    )
    setup_script = vm_module._venv_setup_script()
    for variant in VM_BENCH_VARIANTS:
        python, venv = variant.sync_target
        assert python == f"$HOME/{variant.venv}/bin/python"
        assert venv == f"$HOME/{variant.venv}"
        assert f"mkvenv {variant.build_python} ~/{variant.venv}" in setup_script
        assert f'"{python}" "{venv}"' in setup_script

    captured: list[str] = []

    def fake_cp(local: Path, remote: str, vm_name: str) -> None:
        captured.append(local.read_text(encoding="utf-8"))

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=0, stdout="VENV_SYNC_OK\n")

    monkeypatch.setattr(vm_module, "vm_cp_checked", fake_cp)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run)
    _sync_vm_venvs(_settings())
    assert captured
    for venv, label, build_python in EXPECTED_VM_VARIANTS:
        assert f'"$HOME/{venv}/bin/python" "$HOME/{venv}"' in captured[0]
        assert f"{build_python} -c" in vm_module._VM_SETUP_SH
        assert label in vm_module._VM_COMPAT_SH
    assert captured[0].count('"$HOME/') == 2 * len(EXPECTED_VM_VARIANTS)
    assert vm_module._VM_COMPAT_SH.count(COMPAT_ONE_COMMAND) == len(
        EXPECTED_VM_VARIANTS
    )


def _one_workload_matrix() -> BenchMatrix:
    return BenchMatrix(
        workloads=resolve_workloads((GZIP_WORKLOAD,), quick=False),
        concurrencies=(1,),
        duration=1.0,
        repeats=1,
        warmup=0,
        cooldown=0.0,
    )


def _write_label_tree(
    root: Path,
    label: str,
    matrix: BenchMatrix,
    *,
    worker_count: int | None = None,
    compression_options: Any = None,
) -> Path:
    label_dir = root / "bench" / label
    label_dir.mkdir(parents=True, exist_ok=True)
    manifest = bench_manifest_for_matrix(
        matrix,
        label=label,
        variants=("base",),
        compression_worker_count=worker_count,
        compression_options=compression_options,
        quick=False,
        loadgen="driver",
    )
    (label_dir / "matrix.json").write_text(json.dumps(manifest), encoding="utf-8")
    config = build_config_dict(
        "base",
        fixtures_fs_uri=GUEST_FIXTURES_URI,
        compression_worker_count=worker_count,
        compression_options=compression_options,
    )
    (label_dir / "config-base.toml").write_text(
        config_to_toml(config), encoding="utf-8"
    )
    for workload in matrix.workloads:
        for concurrency in matrix.concurrencies:
            _write_sample(root, label, workload.name, concurrency)
    return label_dir


def test_merge_valid_bench_results_checks_compression_options(tmp_path: Path) -> None:
    options = resolve_compression_options(level="fast", content_minimum_length=4096)
    matrix = _one_workload_matrix()
    expected_keys = expected_vm_bench_keys(matrix)
    expected_manifests = {
        label: bench_manifest_for_matrix(
            matrix,
            label=label,
            variants=("base",),
            compression_worker_count=None,
            compression_options=options,
            quick=False,
            loadgen="driver",
        )
        for label in VM_LABELS
    }
    extracted = tmp_path / "extracted"
    run_dir = tmp_path / "run"
    for label in VM_LABELS:
        _write_label_tree(extracted, label, matrix, compression_options=options)

    errors = _merge_valid_bench_results(
        extracted, run_dir, expected_manifests, expected_keys, None, options
    )
    assert errors == []
    assert (run_dir / "bench" / VM_LABELS[0] / "matrix.json").is_file()

    extracted_bad = tmp_path / "extracted-bad"
    bad_dir = _write_label_tree(
        extracted_bad, VM_LABELS[0], matrix, compression_options=options
    )
    default_config = build_config_dict("base", fixtures_fs_uri=GUEST_FIXTURES_URI)
    (bad_dir / "config-base.toml").write_text(
        config_to_toml(default_config), encoding="utf-8"
    )
    run_dir_bad = tmp_path / "run-bad"
    errors_bad = _merge_valid_bench_results(
        extracted_bad,
        run_dir_bad,
        {VM_LABELS[0]: expected_manifests[VM_LABELS[0]]},
        expected_keys,
        None,
        options,
    )
    assert any(
        VM_LABELS[0] in error
        and "does not match requested bench configuration" in error
        for error in errors_bad
    )
    assert not (run_dir_bad / "bench" / VM_LABELS[0]).exists()


def test_merge_valid_bench_results_filters_invalid_labels_and_keeps_host(
    tmp_path: Path,
) -> None:
    matrix = _one_workload_matrix()
    expected_keys = expected_vm_bench_keys(matrix)
    expected_manifests = {
        label: bench_manifest_for_matrix(
            matrix,
            label=label,
            variants=("base",),
            compression_worker_count=None,
            quick=False,
            loadgen="driver",
        )
        for label in VM_LABELS
    }
    extracted = tmp_path / "extracted"
    run_dir = tmp_path / "run"
    _write_sample(run_dir, HOST_LABEL, GZIP_WORKLOAD)
    _write_label_tree(extracted, VM_LABELS[0], matrix)
    invalid_dir = _write_label_tree(extracted, VM_LABELS[1], matrix)
    (invalid_dir / "config-base.toml").unlink()

    errors = _merge_valid_bench_results(
        extracted, run_dir, expected_manifests, expected_keys, None
    )
    assert any(
        VM_LABELS[1] in error and "missing config-base.toml" in error
        for error in errors
    )
    assert (
        run_dir / "bench" / VM_LABELS[0] / "base" / GZIP_WORKLOAD / "c1" / "sample.json"
    ).is_file()
    assert (run_dir / "bench" / VM_LABELS[0] / "matrix.json").is_file()
    assert not (run_dir / "bench" / VM_LABELS[1]).exists()
    assert (
        run_dir / "bench" / HOST_LABEL / "base" / GZIP_WORKLOAD / "c1" / "sample.json"
    ).is_file()


@pytest.mark.parametrize(
    "case",
    [
        "missing_timestamp",
        "invalid_timestamp",
        "manifest_mismatch",
        "missing_config",
        "bad_config",
        "unexpected_sample",
        "duplicate_sample",
        "bad_sample",
    ],
)
def test_merge_valid_bench_results_rejects_invalid_label_evidence(
    tmp_path: Path, case: str
) -> None:
    matrix = _one_workload_matrix()
    expected_keys = expected_vm_bench_keys(matrix)
    expected_manifests = {
        label: bench_manifest_for_matrix(
            matrix,
            label=label,
            variants=("base",),
            compression_worker_count=None,
            quick=False,
            loadgen="driver",
        )
        for label in VM_LABELS
    }
    extracted = tmp_path / "extracted"
    label_dir = _write_label_tree(extracted, VM_LABELS[0], matrix)
    manifest_path = label_dir / "matrix.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if case == "missing_timestamp":
        manifest.pop("generated_at")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    elif case == "invalid_timestamp":
        manifest["generated_at"] = "not-a-utc-timestamp"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    elif case == "manifest_mismatch":
        manifest["duration"] = 99.0
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    elif case == "missing_config":
        (label_dir / "config-base.toml").unlink()
    elif case == "bad_config":
        (label_dir / "config-base.toml").write_text("broken = true\n", encoding="utf-8")
    elif case == "unexpected_sample":
        _write_sample(extracted, VM_LABELS[0], GZIP_WORKLOAD, 2)
    elif case == "duplicate_sample":
        sample_dir = label_dir / "base" / GZIP_WORKLOAD / "c1"
        (sample_dir / "sample-dup.json").write_text(
            (sample_dir / "sample.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    elif case == "bad_sample":
        sample_path = label_dir / "base" / GZIP_WORKLOAD / "c1" / "sample.json"
        sample_path.write_text("{broken", encoding="utf-8")
    run_dir = tmp_path / "run"
    errors = _merge_valid_bench_results(
        extracted, run_dir, expected_manifests, expected_keys, None
    )
    assert any(VM_LABELS[0] in error for error in errors)
    assert not (run_dir / "bench" / VM_LABELS[0]).exists()


def test_merge_valid_bench_results_allows_partial_samples_for_diagnostics(
    tmp_path: Path,
) -> None:
    matrix = _one_workload_matrix()
    expected_keys = expected_vm_bench_keys(matrix)
    expected_manifests = {
        label: bench_manifest_for_matrix(
            matrix,
            label=label,
            variants=("base",),
            compression_worker_count=None,
            quick=False,
            loadgen="driver",
        )
        for label in VM_LABELS
    }
    extracted = tmp_path / "extracted"
    label_dir = _write_label_tree(extracted, VM_LABELS[0], matrix)
    _write_label_tree(extracted, VM_LABELS[1], matrix)
    (label_dir / "base" / GZIP_WORKLOAD / "c1" / "sample.json").unlink()
    run_dir = tmp_path / "run"
    errors = _merge_valid_bench_results(
        extracted, run_dir, expected_manifests, expected_keys, None
    )
    assert errors == []
    assert (run_dir / "bench" / VM_LABELS[0] / "matrix.json").is_file()
    assert not (
        run_dir / "bench" / VM_LABELS[0] / "base" / GZIP_WORKLOAD / "c1"
    ).exists()


def test_vm_bench_rejects_invalid_effective_settings_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    side_effects: list[str] = []
    monkeypatch.setattr(
        vm_module, "ensure_vm", lambda *a, **k: side_effects.append("ensure_vm")
    )

    def create_run_dir_stub(*args: Any, **kwargs: Any) -> Path:
        side_effects.append("run_dir")
        return tmp_path

    monkeypatch.setattr(vm_module, "create_run_dir", create_run_dir_stub)
    for settings in (
        _settings(()),
        _settings(duration=0.0),
        _settings(duration=float("nan")),
        _settings(repeats=0),
        _settings(warmup=-1),
        _settings(cooldown=-1.0),
    ):
        side_effects.clear()
        monkeypatch.setattr(Settings, "load", lambda s=settings: s)
        result = CliRunner().invoke(vm_module.vm, ["bench"])
        assert result.exit_code != 0
        assert isinstance(result.exception, ToolError)
        assert side_effects == []


def test_vm_bench_rejects_invalid_concurrency_and_worker_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    side_effects: list[str] = []
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(
        vm_module, "ensure_vm", lambda *a, **k: side_effects.append("ensure_vm")
    )

    def create_run_dir_stub(*args: Any, **kwargs: Any) -> Path:
        side_effects.append("run_dir")
        return tmp_path

    monkeypatch.setattr(vm_module, "create_run_dir", create_run_dir_stub)
    bad_concurrency = CliRunner().invoke(vm_module.vm, ["bench", "-c", "0"])
    assert bad_concurrency.exit_code != 0
    assert isinstance(bad_concurrency.exception, ToolError)
    assert side_effects == []

    invalid_worker = CliRunner().invoke(
        vm_module.vm,
        ["bench", "--compression-worker-count", str(PARALLEL_WORKER_COUNT + 999)],
    )
    assert invalid_worker.exit_code == 2
    assert "compression-worker-count" in invalid_worker.output
    assert "Traceback" not in invalid_worker.output
    assert side_effects == []

    for args in (
        ["bench", "--compression-level", "unknown"],
        ["bench", "--compression-min-length", "-1"],
    ):
        invalid_option = CliRunner().invoke(vm_module.vm, args)
        assert invalid_option.exit_code == 2
        assert "Traceback" not in invalid_option.output
    assert side_effects == []


def test_vm_bench_ignores_host_samples_for_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        _write_quick_samples(run_dir_arg)
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    prepared, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner)
    _write_sample(prepared, HOST_LABEL, QUICK_WORKLOADS[0], errors=5, mismatches=4)
    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code == 0, result.output
    assert saved == [prepared]
    assert (prepared / "summary.json").is_file()


def test_vm_bench_rejects_unexpected_and_duplicate_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def extra_runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        _write_quick_samples(run_dir_arg)
        _write_sample(run_dir_arg, VM_LABELS[0], QUICK_WORKLOADS[0], 2)
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    _, saved = _prepare_vm_bench(monkeypatch, tmp_path, extra_runner)
    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    assert "unexpected sample" in str(result.exception)
    assert saved == []


def test_vm_bench_rejects_duplicate_sample_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def duplicate_runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        _write_quick_samples(run_dir_arg)
        sample_dir = (
            run_dir_arg / "bench" / VM_LABELS[0] / "base" / QUICK_WORKLOADS[0] / "c1"
        )
        (sample_dir / "sample-dup.json").write_text(
            (sample_dir / "sample.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    _, saved = _prepare_vm_bench(monkeypatch, tmp_path, duplicate_runner)
    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    assert "duplicate sample keys" in str(result.exception)
    assert saved == []


def test_vm_runner_pack_excludes_atomic_temp_files(tmp_path: Path) -> None:
    root = tmp_path / "guest-run"
    label_dir = root / "bench" / VM_LABELS[0]
    label_dir.mkdir(parents=True)
    (label_dir / "matrix.json").write_text("{}", encoding="utf-8")
    (label_dir / "config-base.toml").write_text("", encoding="utf-8")
    (label_dir / ".matrix.json.123.tmp").write_text("partial", encoding="utf-8")
    result = vm_runner_module._pack_command(root, "bench", None)
    assert result == {"status": "ok"}
    with tarfile.open(root / "archive.tgz", "r:gz") as tar:
        names = tar.getnames()
    assert any(name.endswith("matrix.json") for name in names)
    assert any(name.endswith("config-base.toml") for name in names)
    assert not any(".tmp" in name for name in names)
    assert not list(root.glob(".*.tmp"))


def test_vm_runner_cancel_before_start_blocks_late_run(tmp_path: Path) -> None:
    root = tmp_path / "guest-run"
    assert vm_runner_module._cancel_command(root, "run-1", 0.1) == {
        "status": "not_started"
    }
    assert (root / "cancelled").is_file()
    assert vm_runner_module._run_command(root, "run-1", "/nonexistent") == 87
    assert not (root / "state.json").exists()


def test_vm_runner_cancel_terminates_only_verified_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "guest-run"
    root.mkdir()
    state = {
        "run_id": "run-1",
        "pgid": 4242,
        "leader_pid": 4242,
        "leader_start": "start-1",
        "script": "/tmp/run.sh",
    }
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
    group = [4242, 4243]

    monkeypatch.setattr(
        vm_runner_module,
        "_proc_stat",
        lambda pid: ("S", 4242, "start-1") if pid == 4242 else None,
    )
    monkeypatch.setattr(vm_runner_module, "_group_pids", lambda pgid: list(group))
    monkeypatch.setattr(
        vm_runner_module,
        "_proc_run_id",
        lambda pid: "run-1" if pid in group else "other-run",
    )
    killed: list[tuple[int, int]] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        killed.append((pgid, sig))
        group.clear()

    monkeypatch.setattr(os, "killpg", fake_killpg)
    result = vm_runner_module._cancel_command(root, "run-1", 0.1)
    assert result == {"status": "terminated"}
    assert killed == [(4242, signal.SIGTERM)]


def test_vm_runner_cancel_rejects_identity_mismatch_and_unverified_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "guest-run"
    root.mkdir()
    state = {
        "run_id": "run-1",
        "pgid": 4242,
        "leader_pid": 4242,
        "leader_start": "start-1",
    }
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda *a: killed.append(a))
    monkeypatch.setattr(
        vm_runner_module, "_proc_stat", lambda pid: ("S", 4242, "other-start")
    )
    monkeypatch.setattr(vm_runner_module, "_group_pids", lambda pgid: [4242])
    mismatch = vm_runner_module._cancel_command(root, "run-1", 0.1)
    assert mismatch["status"] == "error"
    assert "identity mismatch" in mismatch["reason"]
    assert killed == []

    monkeypatch.setattr(
        vm_runner_module, "_proc_stat", lambda pid: ("S", 4242, "start-1")
    )
    monkeypatch.setattr(vm_runner_module, "_group_pids", lambda pgid: [4242, 9999])
    monkeypatch.setattr(
        vm_runner_module,
        "_proc_run_id",
        lambda pid: "run-1" if pid == 4242 else "other-run",
    )
    unverified = vm_runner_module._cancel_command(root, "run-1", 0.1)
    assert unverified["status"] == "error"
    assert "cannot verify identity" in unverified["reason"]
    assert killed == []


def test_vm_runner_cancel_escalates_to_sigkill_when_writer_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "guest-run"
    root.mkdir()
    state = {
        "run_id": "run-1",
        "pgid": 4343,
        "leader_pid": 4342,
        "leader_start": "start-1",
    }
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
    group = [4343]
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(vm_runner_module, "_proc_stat", lambda pid: None)
    monkeypatch.setattr(vm_runner_module, "_group_pids", lambda pgid: list(group))
    monkeypatch.setattr(
        vm_runner_module, "_proc_run_id", lambda pid: "run-1" if pid in group else None
    )

    def fake_killpg(pgid: int, sig: int) -> None:
        killed.append((pgid, sig))
        if sig == signal.SIGKILL:
            group.clear()

    monkeypatch.setattr(os, "killpg", fake_killpg)
    result = vm_runner_module._cancel_command(root, "run-1", 0.0)
    assert result == {"status": "terminated"}
    assert killed == [(4343, signal.SIGTERM), (4343, signal.SIGKILL)]


def test_run_vm_script_and_fetch_rejects_corrupt_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    calls: list[list[str]] = []

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        if argv[:2] == ["limactl", "cp"]:
            Path(argv[-1]).write_bytes(b"not a gzip archive")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(vm_module, "vm_cp_checked", lambda *a, **k: None)
    monkeypatch.setattr(vm_module, "guest_argv", lambda vm, args: ["guest", *args])
    monkeypatch.setattr(vm_module, "run_argv", fake_run_argv)
    result = _run_vm_script_and_fetch(
        _settings(), "echo hi", run_dir, "bench", timeout=5.0
    )
    assert result.tarball_fetched is False
    assert result.error is not None and "invalid results archive" in result.error
    assert not any(argv[:3] == ["guest", "rm", "-rf"] for argv in calls)


def test_vm_bench_rejects_existing_samples_without_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
        **kwargs: Any,
    ) -> VmRunResult:
        nonlocal called
        called = True
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    run_dir, _ = _prepare_vm_bench(monkeypatch, tmp_path, runner)
    sample = (
        run_dir
        / "bench"
        / VM_LABELS[0]
        / "base"
        / SAMPLE_WORKLOAD
        / "c1"
        / "sample.json"
    )
    sample.parent.mkdir(parents=True)
    sample.write_text("{}", encoding="utf-8")
    result = CliRunner().invoke(vm_module.vm, ["bench", "--quick"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    assert "without a matrix manifest" in str(result.exception)
    assert not called
    assert sample.exists()
