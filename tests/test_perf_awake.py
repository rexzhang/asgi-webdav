from __future__ import annotations

import os
import shutil
import subprocess
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tools.common.error import ToolError
from tools.perf import awake


class _FakePipe:
    def __init__(self, data: bytes = b"") -> None:
        self.data = data
        self.closed = False

    def read(self) -> bytes:
        return self.data

    def close(self) -> None:
        self.closed = True


class _FakeProc:
    def __init__(
        self,
        *,
        returncode: int | None = None,
        stderr: _FakePipe | None = None,
        wait_errors: list[Exception | None] | None = None,
    ) -> None:
        self.returncode = returncode
        self.stderr = stderr
        self.wait_errors = list(wait_errors or [])
        self.terminated = False
        self.killed = False
        self.wait_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        effect = self.wait_errors.pop(0) if self.wait_errors else None
        if isinstance(effect, Exception):
            raise effect
        return 0 if self.returncode is None else self.returncode

    def kill(self) -> None:
        self.killed = True


@pytest.fixture(autouse=True)
def _reset_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(awake, "_guard", None)
    monkeypatch.setattr(awake, "_guard_depth", 0)


def test_keep_awake_is_noop_off_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(awake, "sys", SimpleNamespace(platform="linux"))
    called = False

    def fake_start() -> Any:
        nonlocal called
        called = True
        return _FakeProc()

    monkeypatch.setattr(awake, "_start_guard", fake_start)
    with awake.keep_awake():
        pass
    assert not called
    assert awake._guard is None
    assert awake._guard_depth == 0


def test_keep_awake_starts_once_and_cleans_up_nested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(awake, "sys", SimpleNamespace(platform="darwin"))
    proc = _FakeProc()
    started: list[_FakeProc] = []
    stopped: list[_FakeProc] = []

    def fake_start() -> Any:
        started.append(proc)
        return proc

    def fake_stop(target: Any) -> None:
        stopped.append(target)

    monkeypatch.setattr(awake, "_start_guard", fake_start)
    monkeypatch.setattr(awake, "_stop_guard", fake_stop)

    proc_as_popen = cast(subprocess.Popen[bytes], proc)
    with awake.keep_awake():
        assert awake._guard is proc_as_popen
        assert awake._guard_depth == 1
        with awake.keep_awake():
            assert awake._guard is proc_as_popen
            assert awake._guard_depth == 2
        assert awake._guard_depth == 1
        assert stopped == []
    assert awake._guard is None
    assert awake._guard_depth == 0
    assert started == [proc]
    assert stopped == [proc]


def test_keep_awake_command_runs_inside_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(awake, "sys", SimpleNamespace(platform="darwin"))
    events: list[str] = []

    def fake_start() -> Any:
        events.append("start")
        return _FakeProc()

    def fake_stop(target: Any) -> None:
        events.append("stop")

    monkeypatch.setattr(awake, "_start_guard", fake_start)
    monkeypatch.setattr(awake, "_stop_guard", fake_stop)

    @awake.keep_awake_command
    def sample(value: int) -> int:
        events.append("body")
        return value + 1

    assert sample(2) == 3
    assert events == ["start", "body", "stop"]


def test_start_guard_missing_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(ToolError, match="caffeinate not found"):
        awake._start_guard()


def test_start_guard_immediate_exit_reads_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/caffeinate")
    pipe = _FakePipe(b"permission denied\n")
    proc = _FakeProc(returncode=1, stderr=pipe)
    captured: list[list[str]] = []

    def fake_popen(argv: list[str], **kwargs: Any) -> Any:
        captured.append(argv)
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    with pytest.raises(ToolError, match="permission denied"):
        awake._start_guard()
    assert captured == [["/usr/bin/caffeinate", "-dims", "-w", str(os.getpid())]]
    assert pipe.closed


def test_start_guard_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/caffeinate")
    proc = _FakeProc()
    expected = cast(subprocess.Popen[bytes], proc)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: proc)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    result = awake._start_guard()
    assert result is expected


def test_stop_guard_already_exited_and_terminates() -> None:
    pipe = _FakePipe()
    exited = _FakeProc(returncode=0, stderr=pipe)
    awake._stop_guard(cast(subprocess.Popen[bytes], exited))
    assert not exited.terminated
    assert pipe.closed

    running = _FakeProc()
    awake._stop_guard(cast(subprocess.Popen[bytes], running))
    assert running.terminated
    assert running.wait_calls == 1
    assert not running.killed


def test_stop_guard_kills_on_timeout() -> None:
    proc = _FakeProc(wait_errors=[subprocess.TimeoutExpired("caffeinate", 5.0), None])
    awake._stop_guard(cast(subprocess.Popen[bytes], proc))
    assert proc.terminated
    assert proc.killed
    assert proc.wait_calls == 2
