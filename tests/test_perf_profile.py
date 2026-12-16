from __future__ import annotations

import gzip
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tools.common.error import ToolError
from tools.perf import profile as profile_module
from tools.perf.profile import run_profile
from tools.perf.workloads import Workload


def _profile_settings(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        fixtures_dir=tmp_path / "fixtures",
        sampling_rate="10khz",
    )


def _profile_interpreter() -> SimpleNamespace:
    return SimpleNamespace(
        label="py315",
        path=Path("python"),
        profiling_pkg=True,
        free_threaded=False,
        env_extra={},
    )


def _noop_run_argv(*args: Any, **kwargs: Any) -> None:
    return None


def _patch_profile_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(profile_module, "_probe_ready", lambda port: False)
    monkeypatch.setattr(profile_module, "_kill_port_listeners", lambda port: None)
    monkeypatch.setattr(profile_module, "run_argv", _noop_run_argv)


class _FakeProcess:
    returncode = 0

    def poll(self) -> int:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        return 0


@pytest.mark.parametrize(
    ("log_content", "expected_suffix"),
    [("profile output\n", "profiler.log.gz"), ("", "profiler.log")],
)
def test_profile_failure_archives_log_and_reports_existing_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_content: str,
    expected_suffix: str,
) -> None:
    def fake_popen(argv: list[str], **kwargs: Any) -> _FakeProcess:
        stream = kwargs["stdout"]
        stream.write(log_content)
        stream.flush()
        return _FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    _patch_profile_runtime(monkeypatch)
    settings = _profile_settings(tmp_path)
    interp = _profile_interpreter()

    with pytest.raises(ToolError) as exc_info:
        run_profile(
            settings,  # type: ignore[arg-type]
            tmp_path,
            interp,  # type: ignore[arg-type]
            Workload("unit", "GET", "/"),
            mode="wall",
            duration=1.0,
            native=False,
            opcodes=False,
            async_aware=False,
        )

    message = str(exc_info.value)
    assert expected_suffix in message
    out_dir = tmp_path / "profile-wall-unit"
    if expected_suffix.endswith(".gz"):
        assert (out_dir / "profiler.log.gz").exists()
        assert not (out_dir / "profiler.log").exists()
    else:
        assert (out_dir / "profiler.log").exists()


def test_profile_success_archives_main_and_async_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_content = "profile output\n"

    def fake_popen(argv: list[str], **kwargs: Any) -> _FakeProcess:
        stream = kwargs["stdout"]
        stream.write(log_content)
        stream.flush()
        out_file = Path(argv[argv.index("-o") + 1])
        out_file.write_bytes(b"profile-data")
        return _FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    _patch_profile_runtime(monkeypatch)

    out_dir = run_profile(
        _profile_settings(tmp_path),  # type: ignore[arg-type]
        tmp_path,
        _profile_interpreter(),  # type: ignore[arg-type]
        Workload("unit", "GET", "/"),
        mode="wall",
        duration=1.0,
        native=False,
        opcodes=False,
        async_aware=True,
    )

    assert out_dir == tmp_path / "profile-wall-unit"
    for log_name in ("profiler.log.gz", "profiler-async.log.gz"):
        archive = out_dir / log_name
        assert archive.exists()
        assert not (out_dir / log_name.removesuffix(".gz")).exists()
        assert gzip.decompress(archive.read_bytes()).decode("utf-8") == log_content


def test_profile_async_failure_reports_archived_log_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_content = "async profile output\n"

    class _AsyncFailingProcess(_FakeProcess):
        def __init__(self, returncode: int) -> None:
            self.returncode = returncode

    def fake_popen(argv: list[str], **kwargs: Any) -> _FakeProcess:
        stream = kwargs["stdout"]
        stream.write(log_content)
        stream.flush()
        out_file = Path(argv[argv.index("-o") + 1])
        out_file.write_bytes(b"profile-data")
        return _AsyncFailingProcess(1 if "--async-aware" in argv else 0)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    _patch_profile_runtime(monkeypatch)

    with pytest.raises(ToolError) as exc_info:
        run_profile(
            _profile_settings(tmp_path),  # type: ignore[arg-type]
            tmp_path,
            _profile_interpreter(),  # type: ignore[arg-type]
            Workload("unit", "GET", "/"),
            mode="wall",
            duration=1.0,
            native=False,
            opcodes=False,
            async_aware=True,
        )

    message = str(exc_info.value)
    assert "async profiler failed" in message
    assert "profiler-async.log.gz" in message
    out_dir = tmp_path / "profile-wall-unit"
    assert (out_dir / "profiler-async.log.gz").exists()
    assert not (out_dir / "profiler-async.log").exists()
