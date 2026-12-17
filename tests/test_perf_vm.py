from __future__ import annotations

import gzip
import io
import json
import tarfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from tools.common.error import ToolError
from tools.perf import awake as awake_module
from tools.perf import baseline as baseline_module
from tools.perf import vm as vm_module
from tools.perf.bench import BenchSample, BenchSampleKey
from tools.perf.compat import write_compat_summary
from tools.perf.logs import LogArchiveResult, LogBatchResult
from tools.perf.settings import Settings
from tools.perf.vm import (
    VM_BENCH_VARIANTS,
    VmRunResult,
    _bench_concurrencies,
    _clear_vm_bench_results,
    _merge_vm_results,
    _run_vm_script_and_fetch,
    _sync_vm_venvs,
    _vm_venv_sync_script,
    expected_vm_bench_keys,
    vm_bench_timeout,
)
from tools.perf.workloads import DEFAULT_WORKLOADS, QUICK_WORKLOADS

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


def _write_tar(path: Path, entries: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))


def _settings(concurrencies: tuple[int, ...] = (1,)) -> Settings:
    return Settings(
        python_314="",
        python_315="",
        python_315t="",
        loadgen="auto",
        duration=1.0,
        repeats=1,
        warmup=0,
        concurrencies=concurrencies,
        cooldown=0.0,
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
    run_dir: Path, label: str, workload: str, concurrency: int = 1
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
        0,
        1.0,
        0.1,
        "driver",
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
    stale_fetch = run_dir / "vm-fetch"
    stale_fetch.mkdir()
    (stale_fetch / "old.txt").write_text("old", encoding="utf-8")
    stale_tgz = run_dir / "vm-fetch-compat.tgz"
    stale_tgz.write_bytes(b"stale")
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

    assert not stale_fetch.exists()
    assert not stale_tgz.exists()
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


def test_run_vm_script_and_fetch_returns_timeout_result(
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
        if len(calls) == 1:
            raise ToolError("command timed out")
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
    assert result.error is not None and "timeout" in result.error
    assert not result.ok
    assert scripts and not scripts[0].exists()
    assert "no results tarball fetched" in capsys.readouterr().out
    assert any(call[0] == "guest" and "pkill" in call for call in calls)


def test_run_vm_script_and_fetch_returns_nonzero_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        if argv[:2] == ["limactl", "cp"]:
            _write_tar(Path(argv[-1]), {"compat/sample.json": b"{}"})
            return SimpleNamespace(returncode=0, stdout="")
        if argv[0] == "guest" and argv[1] == "bash" and argv[2] == "/tmp/compat.sh":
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
    quick = expected_vm_bench_keys(_settings(), True)
    assert len(quick) == len(VM_BENCH_VARIANTS) * len(QUICK_WORKLOADS)
    assert all(key[0] in VM_LABELS for key in quick)

    full = expected_vm_bench_keys(_settings((1, 4)), False)
    assert len(full) == len(VM_BENCH_VARIANTS) * len(DEFAULT_WORKLOADS) * 2
    assert isinstance(next(iter(full)), tuple)
    key: BenchSampleKey = (VM_LABELS[-1], "base", DEFAULT_WORKLOADS[0], 1)
    assert len(key) == 4


def test_bench_concurrencies() -> None:
    assert _bench_concurrencies(_settings((2, 8)), True) == (1,)
    assert _bench_concurrencies(_settings((2, 8)), False) == (2, 8)


def test_vm_bench_timeout_quick_and_full_combos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vm_module, "VM_BENCH_TIMEOUT_FLOOR", 0.0)
    monkeypatch.setattr(vm_module, "_FIXED_OVERHEAD_S", 0.0)
    monkeypatch.setattr(vm_module, "_PER_COMBO_OVERHEAD_S", 0.0)
    settings = _settings((1, 4))
    per_combo_quick = 2.0
    per_combo_full = (1 + min(3, settings.repeats)) * min(5.0, settings.duration)
    assert vm_bench_timeout(settings, True) == (
        len(VM_BENCH_VARIANTS) * len(QUICK_WORKLOADS) * per_combo_quick
    )
    assert vm_bench_timeout(settings, False) == (
        len(VM_BENCH_VARIANTS)
        * len(DEFAULT_WORKLOADS)
        * len(settings.concurrencies)
        * per_combo_full
    )
    monkeypatch.setattr(vm_module, "VM_BENCH_TIMEOUT_FLOOR", 999999.0)
    assert vm_bench_timeout(settings, True) == 999999.0


def _write_quick_samples(
    run_dir: Path, *, skip: set[tuple[str, str]] | None = None
) -> None:
    for label in VM_LABELS:
        for workload in QUICK_WORKLOADS:
            if skip and (label, workload) in skip:
                continue
            _write_sample(run_dir, label, workload)


def _prepare_vm_bench(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner: Any
) -> tuple[Path, list[Path]]:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    settings = _settings()
    monkeypatch.setattr(Settings, "load", lambda: settings)
    monkeypatch.setattr(vm_module, "ensure_vm", lambda *args, **kwargs: None)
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
    ) -> VmRunResult:
        return VmRunResult(
            exit_code=1,
            timed_out=False,
            tarball_fetched=True,
            error="vm bench reported failure (exit 1)",
        )

    run_dir, saved = _prepare_vm_bench(monkeypatch, tmp_path, runner)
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
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    settings = _settings((2, 8))
    captured: list[str] = []
    monkeypatch.setattr(Settings, "load", lambda: settings)
    monkeypatch.setattr(vm_module, "ensure_vm", lambda *args, **kwargs: None)
    monkeypatch.setattr(vm_module, "_sync_vm_venvs", lambda *args, **kwargs: None)
    monkeypatch.setattr(vm_module, "create_run_dir", lambda *args, **kwargs: run_dir)
    monkeypatch.setattr(vm_module, "load_or_init_meta", lambda *args, **kwargs: {})
    monkeypatch.setattr(awake_module, "keep_awake", lambda: nullcontext())

    def runner(
        settings_arg: Settings,
        script: str,
        run_dir_arg: Path,
        kind: str,
        *,
        timeout: float,
    ) -> VmRunResult:
        captured.append(script)
        return VmRunResult(
            exit_code=1,
            timed_out=False,
            tarball_fetched=True,
            error="vm bench reported failure (exit 1)",
        )

    monkeypatch.setattr(vm_module, "_run_vm_script_and_fetch", runner)
    result = CliRunner().invoke(vm_module.vm, ["bench"])
    assert result.exit_code != 0
    assert captured
    assert "export TOOLS_PERF_CONCURRENCIES=2,8" in captured[0]
    expected = expected_vm_bench_keys(settings, False)
    assert all(key[3] in (2, 8) for key in expected)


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
    ) -> VmRunResult:
        (run_dir_arg / "compat").mkdir(parents=True, exist_ok=True)
        return VmRunResult(exit_code=0, timed_out=False, tarball_fetched=True)

    monkeypatch.setattr(vm_module, "_run_vm_script_and_fetch", fake_run)
    result = CliRunner().invoke(vm_module.vm, ["compat", "--quick"])
    assert result.exit_code == 0, result.output
    assert synced == [settings]
    assert (run_dir / "compat" / "summary.md").is_file()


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
    _clear_vm_bench_results(tmp_path)
    for label in VM_LABELS:
        assert not (tmp_path / "bench" / label).exists()
    assert (tmp_path / "bench" / HOST_LABEL).exists()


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
