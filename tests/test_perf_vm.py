from __future__ import annotations

import gzip
import io
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tools.common.error import ToolError
from tools.perf import vm as vm_module
from tools.perf.logs import LogArchiveResult, LogBatchResult
from tools.perf.vm import _merge_vm_results, _run_vm_script_and_fetch


def _write_tar(path: Path, entries: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))


def _settings() -> Any:
    return SimpleNamespace(vm_name="vm")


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
