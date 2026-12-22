"""The asgi-webdav server-under-test subprocess management."""

from __future__ import annotations

import http.client
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from tools.common.env import REPO_ROOT
from tools.perf.interpreters import Interpreter
from tools.perf.logs import compress_log, warn_on_failure
from tools.perf.settings import scrub_child_env

READY_TIMEOUT = 30.0
BASIC_AUTH_VALUE = "Basic dXNlcm5hbWU6cGFzc3dvcmQ="  # username:password
DAV_HEADER = "DAV"
ALLOW_HEADER = "Allow"
OPTIONS_METHOD = "OPTIONS"
DAV_CLASS_READ_ONLY = "1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def parse_cputime(text: str) -> float:
    """Parse ps cputime output like '0:03.41' or '1:02:03.40'."""
    seconds = 0.0
    for part in text.strip().split(":"):
        try:
            seconds = seconds * 60.0 + float(part)
        except ValueError:
            return 0.0
    return seconds


def _parse_kib(value: str) -> int | None:
    fields = value.split()
    if not fields:
        return None
    try:
        return int(fields[0])
    except ValueError:
        return None


def _parse_proc_resources(text: str) -> tuple[int | None, str | None, int | None]:
    peak_kib: int | None = None
    current_kib: int | None = None
    threads: int | None = None
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if not separator:
            continue
        if key == "VmHWM":
            peak_kib = _parse_kib(value)
        elif key == "VmRSS":
            current_kib = _parse_kib(value)
        elif key == "Threads":
            try:
                threads = int(value.split()[0])
            except (ValueError, IndexError):
                threads = None
    if peak_kib is not None:
        return peak_kib, "peak", threads
    if current_kib is not None:
        return current_kib, "current", threads
    return None, None, threads


def _read_proc_resources(pid: int) -> tuple[int | None, str | None, int | None]:
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None, None
    return _parse_proc_resources(text)


def _ps_output(args: list[str]) -> str:
    try:
        result = subprocess.run(
            ["ps", *args],
            timeout=10,
            text=True,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout


def _is_thread_row(line: str, pid: int) -> bool:
    fields = line.split()
    if not fields:
        return False
    pid_text = str(pid)
    if fields[0] == pid_text:
        return True
    return len(fields) >= 2 and fields[1] == pid_text


def _read_ps_resources(pid: int) -> tuple[int | None, int | None]:
    rss_text = _ps_output(["-o", "rss=", "-p", str(pid)]).strip()
    try:
        rss_kib: int | None = int(rss_text) if rss_text else None
    except ValueError:
        rss_kib = None
    thread_rows = [
        line
        for line in _ps_output(["-M", "-p", str(pid)]).splitlines()
        if _is_thread_row(line, pid)
    ]
    threads = len(thread_rows) if thread_rows else None
    return rss_kib, threads


def _probe_ready(port: int) -> bool:
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
        conn.request(
            OPTIONS_METHOD,
            "/",
            headers={"Authorization": BASIC_AUTH_VALUE},
        )
        response = conn.getresponse()
        status = response.status
        dav_header = response.getheader(DAV_HEADER)
        allow_header = response.getheader(ALLOW_HEADER)
        body = response.read()
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        if conn is not None:
            conn.close()

    if status != 200 or body:
        return False
    dav_classes = {
        item.strip() for item in (dav_header or "").split(",") if item.strip()
    }
    if DAV_CLASS_READ_ONLY not in dav_classes:
        return False
    allowed_methods = {
        item.strip().upper() for item in (allow_header or "").split(",") if item.strip()
    }
    return OPTIONS_METHOD in allowed_methods


class ServerHandle:
    """The asgi-webdav server under test (uvicorn subprocess)."""

    def __init__(
        self,
        interp: Interpreter,
        config_path: Path,
        log_path: Path,
        *,
        env_extra: dict[str, str] | None = None,
    ) -> None:
        self.port = _free_port()
        self.log_path = log_path
        self.cpu_start = 0.0
        env = scrub_child_env()
        env.update(interp.env_extra)
        if env_extra:
            env.update(env_extra)
        argv = [
            str(interp.path),
            "-m",
            "asgi_webdav",
            "serve",
            "-c",
            str(config_path),
            "-H",
            "127.0.0.1",
            "-P",
            str(self.port),
        ]
        log_file = log_path.open("w", encoding="utf-8")
        self.process = subprocess.Popen(
            argv,
            cwd=str(REPO_ROOT),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        log_file.close()

    def wait_ready(self, timeout: float = READY_TIMEOUT) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                return False
            if _probe_ready(self.port):
                self.cpu_start = self._read_cpu()
                return True
            time.sleep(0.15)
        return False

    def cpu_seconds(self) -> float:
        return max(0.0, self._read_cpu() - self.cpu_start)

    def resource_snapshot(self) -> dict[str, Any]:
        pid = self.process.pid
        rss_kib, rss_kind, threads = _read_proc_resources(pid)
        if rss_kib is None and threads is None:
            rss_kib, threads = _read_ps_resources(pid)
            rss_kind = "current" if rss_kib is not None else None
        return {
            "platform": sys.platform,
            "rss_kib": rss_kib,
            "rss_kind": rss_kind,
            "threads": threads,
        }

    def _read_cpu(self) -> float:
        try:
            result = subprocess.run(
                ["ps", "-o", "cputime=", "-p", str(self.process.pid)],
                timeout=10,
                text=True,
                capture_output=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            return 0.0
        return parse_cputime(result.stdout)

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        warn_on_failure(compress_log(self.log_path))
