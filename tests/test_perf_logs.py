from __future__ import annotations

import gzip
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from tools.common.error import ToolError
from tools.perf import cli as cli_module
from tools.perf import logs as logs_module
from tools.perf import server as server_module
from tools.perf.logs import (
    LogArchiveResult,
    LogBatchResult,
    archive_logs,
    compress_log,
    find_log_path,
    is_log_artifact,
    iter_log_text,
    read_log_text,
    warn_on_failure,
)
from tools.perf.server import ServerHandle
from tools.perf.settings import Settings

SAMPLE_TEXT = "line one\nline two\r\nline three\n"
SAMPLE_BYTES = SAMPLE_TEXT.encode()
STALE_TEXT = b"stale archive"
STALE_ARCHIVE = gzip.compress(STALE_TEXT, mtime=0)
OLD_AGE_S = 3600.0


def _write_log(
    path: Path, text: str = SAMPLE_TEXT, *, age_s: float = OLD_AGE_S
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if age_s:
        stamp = time.time() - age_s
        os.utime(path, (stamp, stamp))
    return path


def test_compress_log_round_trip_replaces_archive_and_removes_source(
    tmp_path: Path,
) -> None:
    raw = tmp_path / "sample.log"
    archive = tmp_path / f"{raw.name}.gz"
    raw.write_text(SAMPLE_TEXT, encoding="utf-8")
    archive.write_bytes(STALE_ARCHIVE)

    result = compress_log(raw)

    assert result.status == "compressed"
    assert result.path == raw
    assert result.raw_bytes == len(SAMPLE_BYTES)
    assert result.compressed_bytes == archive.stat().st_size
    assert result.error is None
    assert not raw.exists()
    decompressed = gzip.decompress(archive.read_bytes())
    assert decompressed == SAMPLE_BYTES
    assert decompressed != STALE_TEXT


def test_compress_log_skips_missing_empty_and_small_files(tmp_path: Path) -> None:
    missing = tmp_path / "missing.log"
    assert compress_log(missing).status == "skipped"

    empty = tmp_path / "empty.log"
    empty.write_text("", encoding="utf-8")
    assert compress_log(empty).status == "skipped"
    assert empty.exists()

    small = _write_log(tmp_path / "small.log", "tiny", age_s=0)
    assert compress_log(small, min_size=5).status == "skipped"
    assert small.exists()
    assert not (tmp_path / "small.log.gz").exists()

    assert compress_log(small, min_size=4).status == "compressed"
    assert (tmp_path / "small.log.gz").exists()

    archive_only = tmp_path / "archive-only.log.gz"
    original_archive = gzip.compress(STALE_TEXT, mtime=0)
    archive_only.write_bytes(original_archive)
    assert compress_log(tmp_path / "archive-only.log").status == "skipped"
    assert archive_only.read_bytes() == original_archive
    assert not (tmp_path / "archive-only.log").exists()


def test_compress_log_rejects_non_log_source_and_preserves_archive(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "existing.log.gz"
    original_archive = gzip.compress(STALE_TEXT, mtime=0)
    archive.write_bytes(original_archive)

    result = compress_log(archive)

    assert result.status == "failed"
    assert result.error is not None
    assert ".log" in result.error
    assert archive.read_bytes() == original_archive
    assert list(tmp_path.glob("*.tmp-*")) == []


def test_is_log_artifact_suffixes() -> None:
    assert is_log_artifact(Path("server.log"))
    assert is_log_artifact(Path("server.log.gz"))
    assert not is_log_artifact(Path("server.json"))


def test_compress_log_stat_failure_preserves_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _write_log(tmp_path / "stat-fail.log")
    original_stat = Path.stat

    def failing_stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == raw:
            raise OSError("stat failed")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    result = compress_log(raw)
    monkeypatch.undo()

    assert result.status == "failed"
    assert result.error == "stat failed"
    assert raw.exists()


def test_compress_log_write_failure_cleans_temp_and_keeps_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _write_log(tmp_path / "write-fail.log")
    original_open = Path.open

    def failing_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self == raw:
            raise OSError("open failed")
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    result = compress_log(raw)

    assert result.status == "failed"
    assert result.error == "open failed"
    assert raw.exists()
    assert not (tmp_path / "write-fail.log.gz").exists()
    assert list(tmp_path.glob("write-fail.log.gz.tmp-*")) == []


def test_compress_log_detects_concurrent_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _write_log(tmp_path / "changing.log")
    original_write = gzip.GzipFile.write
    mutated = False

    def mutating_write(self: gzip.GzipFile, data: bytes) -> int:
        nonlocal mutated
        written = original_write(self, data)
        if not mutated:
            mutated = True
            current = raw.stat()
            os.utime(
                raw,
                ns=(
                    current.st_atime_ns,
                    current.st_mtime_ns + 1_000_000_000,
                ),
            )
        return written

    monkeypatch.setattr(gzip.GzipFile, "write", mutating_write)
    result = compress_log(raw)

    assert result.status == "failed"
    assert result.error == "source log changed during compression"
    assert raw.exists()
    assert not (tmp_path / "changing.log.gz").exists()
    assert list(tmp_path.glob("changing.log.gz.tmp-*")) == []


def test_read_and_iter_log_text_raw_archive_and_missing(tmp_path: Path) -> None:
    missing = tmp_path / "missing.log"
    assert find_log_path(missing) is None
    assert find_log_path(tmp_path / "missing.log.gz") is None
    assert read_log_text(missing) == ""
    assert list(iter_log_text(missing)) == []

    raw = _write_log(tmp_path / "both.log", "raw line\n", age_s=0)
    archive = tmp_path / "both.log.gz"
    archive.write_bytes(gzip.compress(b"archived line\n"))
    assert find_log_path(raw) == raw
    assert read_log_text(raw) == "raw line\n"
    assert list(iter_log_text(raw)) == ["raw line"]
    assert read_log_text(archive) == "archived line\n"

    assert compress_log(raw).status == "compressed"
    assert find_log_path(raw) == archive
    assert read_log_text(raw) == "raw line\n"
    assert list(iter_log_text(raw)) == ["raw line"]

    archive_only = tmp_path / "archive-only.log.gz"
    archive_only.write_bytes(gzip.compress(b"a\r\nb\n"))
    assert find_log_path(tmp_path / "archive-only.log") == archive_only
    assert list(iter_log_text(archive_only)) == ["a", "b"]


def test_warn_on_failure_only_prints_failures(
    capsys: pytest.CaptureFixture[str],
) -> None:
    skipped = LogArchiveResult(path=Path("skip.log"), status="skipped")
    warn_on_failure(skipped)
    assert capsys.readouterr().err == ""

    failed = LogArchiveResult(path=Path("bad.log"), status="failed", error="disk full")
    warn_on_failure(failed)
    captured = capsys.readouterr()
    assert "bad.log" in captured.err
    assert "disk full" in captured.err


def test_archive_logs_dry_run_min_size_recent_and_recursive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: 10_000.0)
    nested = _write_log(tmp_path / "nested" / "a.log", "a" * 20)
    root_log = _write_log(tmp_path / "b.log", "b" * 20)
    tiny = _write_log(tmp_path / "tiny.log", "x", age_s=60.0)
    recent = _write_log(tmp_path / "recent.log", "recent", age_s=0)
    (tmp_path / "dir.log").mkdir()
    (tmp_path / "ignored.txt").write_text("ignored", encoding="utf-8")

    dry = archive_logs(tmp_path, min_size=2, dry_run=True)
    assert dry.dry_run is True
    assert dry.compressed == 2
    assert dry.skipped == 2
    assert dry.raw_bytes == len("a" * 20) + len("b" * 20)
    assert dry.compressed_bytes == 0
    assert dry.failures == ()
    assert nested.exists() and root_log.exists() and recent.exists()

    flat = archive_logs(tmp_path, recursive=False, min_size=2)
    assert flat.compressed == 1
    assert flat.skipped == 2
    assert nested.exists()
    assert not root_log.exists()
    assert (tmp_path / "b.log.gz").exists()

    result = archive_logs(tmp_path, min_size=2)
    assert result.compressed == 1
    assert result.skipped == 2
    assert result.failed == 0
    assert result.raw_bytes == len("a" * 20)
    assert result.compressed_bytes == (tmp_path / "nested" / "a.log.gz").stat().st_size
    assert result.failures == ()
    assert not nested.exists()
    assert tiny.exists()
    assert recent.exists()
    assert archive_logs(tmp_path, min_size=2).compressed == 0
    assert archive_logs(tmp_path / "missing").compressed == 0


def test_archive_logs_stat_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = _write_log(tmp_path / "bad.log", "x", age_s=10.0)
    original_stat = Path.stat

    def failing_stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == bad:
            raise OSError("stat error")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    normal = archive_logs(tmp_path, skip_recent_seconds=0.0)
    assert normal.failed == 1
    assert normal.failures[0].error == "stat error"
    dry = archive_logs(tmp_path, skip_recent_seconds=0.0, dry_run=True)
    assert dry.failed == 1
    assert dry.failures == ()


def test_archive_logs_records_compress_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = _write_log(tmp_path / "bad.log", "x", age_s=10.0)
    failed = LogArchiveResult(path=bad, status="failed", error="compress failed")
    monkeypatch.setattr(logs_module, "compress_log", lambda path, **kwargs: failed)

    result = archive_logs(tmp_path, skip_recent_seconds=0.0)

    assert result.failed == 1
    assert result.failures == (failed,)


class _StoppedProcess:
    def poll(self) -> int:
        return 0


def test_server_stop_archives_log_idempotently(tmp_path: Path) -> None:
    raw = tmp_path / "server.log"
    raw.write_text(SAMPLE_TEXT, encoding="utf-8")
    handle = object.__new__(ServerHandle)
    handle.process = _StoppedProcess()  # type: ignore[assignment]
    handle.log_path = raw

    handle.stop()
    handle.stop()

    assert not raw.exists()
    archive = tmp_path / "server.log.gz"
    assert archive.exists()
    assert gzip.decompress(archive.read_bytes()) == SAMPLE_BYTES


def test_server_stop_warns_on_archive_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw = tmp_path / "server.log"
    raw.write_text(SAMPLE_TEXT, encoding="utf-8")
    handle = object.__new__(ServerHandle)
    handle.process = _StoppedProcess()  # type: ignore[assignment]
    handle.log_path = raw
    monkeypatch.setattr(
        server_module,
        "compress_log",
        lambda path: LogArchiveResult(path=path, status="failed", error="boom"),
    )

    handle.stop()

    assert "boom" in capsys.readouterr().err


def test_logs_compress_cli_dry_run_success_and_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "perf"
    _write_log(root / "old.log", "old log text")
    recent = _write_log(root / "nested" / "recent.log", "recent log", age_s=0)
    monkeypatch.setattr(Settings, "load", lambda: SimpleNamespace(log_dir=root))

    runner = CliRunner()
    dry = runner.invoke(cli_module.cli, ["logs", "compress", "--dry-run"])
    assert dry.exit_code == 0
    assert "1 candidate(s)" in dry.output
    assert (root / "old.log").exists()
    assert recent.exists()

    forced = runner.invoke(cli_module.cli, ["logs", "compress", "--dry-run", "--force"])
    assert forced.exit_code == 0
    assert "2 candidate(s)" in forced.output

    result = runner.invoke(cli_module.cli, ["logs", "compress", "--min-size", "5"])
    assert result.exit_code == 0
    assert "compressed=1" in result.output
    assert "skipped=1" in result.output
    assert "ratio=" in result.output
    assert not (root / "old.log").exists()
    assert (root / "old.log.gz").exists()
    assert recent.exists()

    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    monkeypatch.setattr(Settings, "load", lambda: SimpleNamespace(log_dir=empty_root))
    empty = runner.invoke(cli_module.cli, ["logs", "compress"])
    assert empty.exit_code == 0
    assert "ratio=n/a" in empty.output


def test_logs_compress_cli_invalid_path(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli_module.cli, ["logs", "compress", str(tmp_path / "missing")]
    )
    assert isinstance(result.exception, ToolError)
    assert "not a directory" in str(result.exception)


def test_logs_compress_cli_nonzero_exit_on_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "perf"
    root.mkdir()
    failure = LogArchiveResult(path=root / "bad.log", status="failed", error="boom")
    batch = LogBatchResult(
        dry_run=False,
        compressed=0,
        skipped=0,
        failed=1,
        raw_bytes=0,
        compressed_bytes=0,
        failures=(failure,),
    )
    monkeypatch.setattr(Settings, "load", lambda: SimpleNamespace(log_dir=root))
    monkeypatch.setattr(cli_module, "archive_logs", lambda *a, **k: batch)
    monkeypatch.setattr(sys, "argv", ["tools.perf", "logs", "compress"])

    assert cli_module.main() == 2
    captured = capsys.readouterr()
    assert "bad.log" in captured.err
    assert "1 log file(s) failed to archive" in captured.err
