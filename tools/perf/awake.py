"""Prevent macOS system sleep while performance measurements run."""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import ParamSpec, TypeVar

from tools.common.error import ToolError

_P = ParamSpec("_P")
_R = TypeVar("_R")
_STARTUP_PROBE_SECONDS = 0.2
_STOP_TIMEOUT_SECONDS = 5.0
_guard: subprocess.Popen[bytes] | None = None
_guard_depth = 0


def _start_guard() -> subprocess.Popen[bytes]:
    binary = shutil.which("caffeinate")
    if binary is None:
        raise ToolError("caffeinate not found; cannot prevent macOS sleep")
    proc = subprocess.Popen(
        [binary, "-dims", "-w", str(os.getpid())],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    time.sleep(_STARTUP_PROBE_SECONDS)
    returncode = proc.poll()
    if returncode is not None:
        stderr_pipe = proc.stderr
        detail = (
            stderr_pipe.read().decode("utf-8", errors="replace").strip()
            if stderr_pipe is not None
            else ""
        )
        if stderr_pipe is not None:
            stderr_pipe.close()
        raise ToolError(
            f"caffeinate exited immediately ({returncode}): {detail or 'no stderr'}"
        )
    return proc


def _stop_guard(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=_STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=_STOP_TIMEOUT_SECONDS)
    if proc.stderr is not None:
        proc.stderr.close()


@contextmanager
def keep_awake() -> Iterator[None]:
    """Hold a caffeinate assertion for the current scope on macOS."""
    global _guard, _guard_depth
    if sys.platform != "darwin":
        yield
        return
    if _guard is not None:
        _guard_depth += 1
        try:
            yield
        finally:
            _guard_depth -= 1
        return
    proc = _start_guard()
    _guard = proc
    _guard_depth = 1
    try:
        yield
    finally:
        _guard_depth -= 1
        if _guard_depth == 0:
            _guard = None
            _stop_guard(proc)


def keep_awake_command(func: Callable[_P, _R]) -> Callable[_P, _R]:
    """Decorate a CLI command so it executes inside keep_awake()."""

    @functools.wraps(func)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with keep_awake():
            return func(*args, **kwargs)

    return wrapper
