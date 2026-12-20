"""Compatibility check: pytest suite + smoke load + env collection."""

from __future__ import annotations

import http.client
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from asgi_webdav.runtime import is_gil_reopened, parse_runtime_log
from tools.common.env import REPO_ROOT
from tools.common.proc import run_argv
from tools.perf.bench import BenchContext
from tools.perf.config_gen import build_config_dict, config_to_toml, fs_uri_for
from tools.perf.interpreters import GIL_REOPENED_MARKER, Interpreter
from tools.perf.loadgen import run_driver_load
from tools.perf.logs import read_log_text
from tools.perf.server import BASIC_AUTH_VALUE, ServerHandle
from tools.perf.settings import scrub_child_env
from tools.perf.workloads import PROPFIND_ALLPROP_BODY, Workload

PYTEST_TIMEOUT = 2400.0
PUT_4K_BODY = b"a" * 4096
PUT_STRESS_BODY = b"b" * 4096
CONTENT_LENGTH_HEADER = "Content-Length"
ACCEPT_ENCODING_HEADER = "Accept-Encoding"
IDENTITY_ENCODING = "identity"


@dataclass(frozen=True, slots=True)
class ResourceContentResult:
    content_verified: bool = False
    content_length: int | None = None
    content_error: str | None = None

    def to_meta(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "content_verified": self.content_verified,
            "content_length": self.content_length,
        }
        if self.content_error is not None:
            data["content_error"] = self.content_error
        return data


def verify_resource_content(
    port: int, path: str, expected: bytes
) -> ResourceContentResult:
    """GET a written resource and verify status, Content-Length, and body."""
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        conn.request(
            "GET",
            path,
            headers={
                "Authorization": BASIC_AUTH_VALUE,
                ACCEPT_ENCODING_HEADER: IDENTITY_ENCODING,
            },
        )
        response = conn.getresponse()
        status = response.status
        body = response.read()
        raw_length = response.getheader(CONTENT_LENGTH_HEADER)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return ResourceContentResult(
            content_error=f"content verification request failed: {exc}"
        )
    finally:
        if conn is not None:
            conn.close()

    try:
        content_length = int(raw_length) if raw_length is not None else None
    except ValueError:
        content_length = None
    if status != 200:
        return ResourceContentResult(
            content_length=content_length,
            content_error=f"content verification GET status={status}",
        )
    if content_length != len(expected):
        return ResourceContentResult(
            content_length=content_length,
            content_error=(
                f"content-length mismatch: header={raw_length!r} "
                f"expected={len(expected)}"
            ),
        )
    if body != expected:
        return ResourceContentResult(
            content_length=content_length,
            content_error=(
                f"content mismatch: got {len(body)} bytes, expected {len(expected)}"
            ),
        )
    return ResourceContentResult(content_verified=True, content_length=content_length)


def compat_pytest(interp: Interpreter) -> dict[str, Any]:
    result = run_argv(
        [
            str(interp.path),
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-q",
            # the bench venvs install core deps only; the webhdfs extra
            # (httpx2 + httpx2-kerberos) is out of compat scope
            "--ignore=tests/test_provider_webhdfs.py",
        ],
        timeout=PYTEST_TIMEOUT,
        cwd=REPO_ROOT,
        env=scrub_child_env(),
    )
    text = result.stdout
    failed_match = re.search(r"(\d+) failed", text)
    passed_match = re.search(r"(\d+) passed", text)
    return {
        "exit_code": result.returncode,
        "failed": int(failed_match.group(1)) if failed_match else 0,
        "passed": int(passed_match.group(1)) if passed_match else 0,
        "tail": text[-400:],
    }


def compat_smoke(
    ctx: BenchContext, interp: Interpreter, *, per_workload: float
) -> dict[str, Any]:

    config = build_config_dict(
        "base", fixtures_fs_uri=fs_uri_for(ctx.settings.fixtures_dir)
    )
    config_path = ctx.run_dir / f"compat-config-{interp.label}.toml"
    config_path.write_text(config_to_toml(config), encoding="utf-8")
    log_path = ctx.run_dir / f"compat-server-{interp.label}.log"
    server = ServerHandle(interp, config_path, log_path)
    results: dict[str, Any] = {}
    try:
        if not server.wait_ready():
            results["error"] = "server failed to start"
            return results
        smoke_workloads = (
            Workload("options", "OPTIONS", "/", expected_status=200),
            Workload("get-4k", "GET", "/fs/4k.bin", expected_status=200),
            Workload(
                "put-4k",
                "PUT",
                "/fs/put-4k.bin",
                body=PUT_4K_BODY.decode("ascii"),
                content_type="application/octet-stream",
            ),
            Workload(
                "propfind-1-100",
                "PROPFIND",
                "/fs/dir-100",
                body=PROPFIND_ALLPROP_BODY,
                content_type="application/xml",
                headers=(("Depth", "1"),),
                expected_status=207,
            ),
            # free-threading stress: concurrent writes into one file path
            Workload(
                "put-stress",
                "PUT",
                "/fs/put-stress.bin",
                body=PUT_STRESS_BODY.decode("ascii"),
                content_type="application/octet-stream",
            ),
        )
        for workload in smoke_workloads:
            raw = run_driver_load(
                workload, server.port, 4, duration=per_workload, count=None
            )
            status_counts = raw.get("status_counts", {})
            entry: dict[str, Any] = {
                "requests": int(raw.get("requests", 0)),
                "errors": int(raw.get("errors", 0)),
                "status_counts": status_counts,
            }
            expected_body = (
                workload.body.encode("ascii")
                if workload.method == "PUT" and workload.body is not None
                else None
            )
            validation_failed = False
            if expected_body is not None:
                unexpected_status = [key for key in status_counts if key != "2xx"]
                if unexpected_status:
                    entry["status_error"] = (
                        f"unexpected status classes: {status_counts}"
                    )
                    validation_failed = True
                verification = verify_resource_content(
                    server.port, workload.path, expected_body
                )
                entry.update(verification.to_meta())
                if not verification.content_verified:
                    validation_failed = True
            if validation_failed:
                entry["errors"] = int(entry["errors"]) + 1
            results[workload.name] = entry
        # uvicorn prefers uvloop when importable; the warning-level banner
        # does not name the loop, so record the inferred one
        results["event_loop"] = "uvloop" if interp.uvloop else "asyncio"
    finally:
        server.stop()
    runtime_info = parse_runtime_log(read_log_text(log_path))
    if runtime_info is None:
        results["server_runtime"] = None
        return results
    runtime = runtime_info.to_meta()
    if runtime_info.gil_enabled != interp.gil_enabled:
        runtime["errors"] = 1
        runtime["error"] = (
            "server runtime mismatch probe: "
            f"server free_threaded={runtime_info.free_threaded} "
            f"gil_enabled={runtime_info.gil_enabled}; "
            f"probe free_threaded={interp.free_threaded} "
            f"gil_enabled={interp.gil_enabled}"
        )
    results["server_runtime"] = runtime
    return results


def collect_compat_entries(run_dir: Path) -> dict[str, dict[str, Any]]:
    compat_dir = run_dir / "compat"
    entries: dict[str, dict[str, Any]] = {}
    if compat_dir.exists():
        for path in sorted(compat_dir.glob("*.json")):
            try:
                entries[path.stem] = dict(json.loads(path.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                continue
    return entries


def write_compat_summary(run_dir: Path, entries: dict[str, dict[str, Any]]) -> None:
    lines = [
        "| interpreter | pytest | smoke errors | loop | FT | gil_enabled |",
        "|---|---|---:|---|---|---|",
    ]
    for label, data in entries.items():
        pytest_part = data.get("pytest", {})
        smoke = data.get("smoke", {})
        smoke_errors = sum(
            int(v.get("errors", 0))
            for k, v in smoke.items()
            if isinstance(v, dict) and k != "event_loop"
        )
        meta = data.get("probe", {})
        pytest_cell = (
            "n/a"
            if "exit_code" not in pytest_part
            else (
                "ok"
                if pytest_part["exit_code"] == 0
                else f"FAILED({pytest_part.get('failed', '?')})"
            )
        )
        gil_reopened = meta.get("gil_reopened")
        if gil_reopened is None:
            gil_reopened = is_gil_reopened(
                bool(meta.get("free_threaded")),
                meta.get("gil_enabled"),
            )
        gil_cell = str(meta.get("gil_enabled", "?"))
        if gil_reopened:
            gil_cell = f"{gil_cell} {GIL_REOPENED_MARKER}"
        lines.append(
            f"| {label} | {pytest_cell} | {smoke_errors} "
            f"| {smoke.get('event_loop', '?')} | {meta.get('free_threaded', '?')} "
            f"| {gil_cell} |"
        )
    (run_dir / "compat").mkdir(parents=True, exist_ok=True)
    (run_dir / "compat" / "summary.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# profile (Tachyon run mode)
