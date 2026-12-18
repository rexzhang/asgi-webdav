"""Guest-side process-group launcher, recovery and archive helper for VM perf."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tools.perf.matrix import is_atomic_temp_name

RUN_ID_ENV = "TOOLS_PERF_RUN_ID"
LOCK_FILE = "state.lock"
STATE_FILE = "state.json"
CANCEL_FILE = "cancelled"
START_FILE = "start"
ARCHIVE_FILE = "archive.tgz"
KILL_WAIT_S = 5.0


def _atomic_write(path: Path, text: str) -> None:
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    with (root / LOCK_FILE).open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _state_path(root: Path) -> Path:
    return root / STATE_FILE


def _read_state(root: Path) -> dict[str, Any] | None:
    path = _state_path(root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _proc_stat(pid: int) -> tuple[str, int, str] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    close = raw.rfind(")")
    if close < 0:
        return None
    fields = raw[close + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        return fields[0], int(fields[2]), fields[19]
    except ValueError:
        return None


def _proc_run_id(pid: int) -> str | None:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    prefix = f"{RUN_ID_ENV}=".encode()
    for item in raw.split(b"\0"):
        if item.startswith(prefix):
            return item[len(prefix) :].decode("utf-8", errors="replace")
    return None


def _proc_pids() -> Iterator[int]:
    try:
        entries = Path("/proc").iterdir()
    except OSError:
        return
    for entry in entries:
        if entry.name.isdigit():
            yield int(entry.name)


def _group_pids(pgid: int) -> list[int]:
    pids: list[int] = []
    for pid in _proc_pids():
        info = _proc_stat(pid)
        if info is None:
            continue
        state_char, process_group, _ = info
        if process_group == pgid and state_char not in ("Z", "X"):
            pids.append(pid)
    return pids


def _verified_group_members(state: dict[str, Any]) -> tuple[list[int], str | None]:
    pgid = int(state["pgid"])
    run_id = state["run_id"]
    leader_pid = int(state["leader_pid"])
    leader_start = state["leader_start"]
    leader_info = _proc_stat(leader_pid)
    if leader_info is not None:
        _, process_group, start = leader_info
        if process_group != pgid or start != leader_start:
            return [], "run process-group leader identity mismatch"
    members: list[int] = []
    for pid in _group_pids(pgid):
        if pid == leader_pid and leader_info is not None:
            _, process_group, start = leader_info
            if process_group == pgid and start == leader_start:
                members.append(pid)
                continue
        if _proc_run_id(pid) == run_id:
            members.append(pid)
            continue
        return [], f"cannot verify identity of process {pid} in group {pgid}"
    return members, None


def _wait_start_identity(pid: int) -> str | None:
    for _ in range(50):
        info = _proc_stat(pid)
        if info is not None:
            return info[2]
        time.sleep(0.01)
    return None


def _run_command(root: Path, run_id: str, script: str) -> int:
    root.mkdir(parents=True, exist_ok=True)
    gate = root / START_FILE
    with _locked(root):
        if (root / CANCEL_FILE).exists():
            print("vm_runner: run cancelled before start", file=sys.stderr)
            return 87
        if _state_path(root).exists():
            print("vm_runner: state already exists for this run", file=sys.stderr)
            return 2
        gate.unlink(missing_ok=True)
        env = dict(os.environ)
        env[RUN_ID_ENV] = run_id
        command = [
            "bash",
            "-c",
            'while [ ! -e "$1" ]; do sleep 0.01; done; exec bash "$2"',
            "vm-runner",
            str(gate),
            script,
        ]
        process = subprocess.Popen(command, env=env, start_new_session=True)
        leader_start = _wait_start_identity(process.pid)
        if leader_start is None:
            process.kill()
            process.wait()
            print("vm_runner: could not read leader start identity", file=sys.stderr)
            return 2
        state = {
            "run_id": run_id,
            "pgid": process.pid,
            "leader_pid": process.pid,
            "leader_start": leader_start,
            "script": script,
        }
        _atomic_write(_state_path(root), json.dumps(state, sort_keys=True) + "\n")
        _atomic_write(gate, "started\n")
    return process.wait()


def _live_exists(pgid: int, state: dict[str, Any]) -> tuple[bool, str | None]:
    members, error = _verified_group_members(state)
    if error is not None:
        return False, error
    return bool(members), None


def _stop_group(pgid: int, state: dict[str, Any], timeout: float) -> dict[str, Any]:
    members, error = _verified_group_members(state)
    if error is not None:
        return {"status": "error", "reason": error}
    if not members:
        return {"status": "already_exited"}
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return {"status": "already_exited"}
    except OSError as exc:
        return {"status": "error", "reason": f"SIGTERM failed: {exc}"}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive, error = _live_exists(pgid, state)
        if error is not None:
            return {"status": "error", "reason": error}
        if not alive:
            return {"status": "terminated"}
        time.sleep(0.1)
    members, error = _verified_group_members(state)
    if error is not None:
        return {"status": "error", "reason": error}
    if not members:
        return {"status": "terminated"}
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return {"status": "terminated"}
    except OSError as exc:
        return {"status": "error", "reason": f"SIGKILL failed: {exc}"}
    kill_deadline = time.monotonic() + KILL_WAIT_S
    while time.monotonic() < kill_deadline:
        alive, error = _live_exists(pgid, state)
        if error is not None:
            return {"status": "error", "reason": error}
        if not alive:
            return {"status": "terminated"}
        time.sleep(0.1)
    return {"status": "error", "reason": f"process group {pgid} did not exit"}


def _cancel_command(root: Path, run_id: str, timeout: float) -> dict[str, Any]:
    with _locked(root):
        _atomic_write(root / CANCEL_FILE, "cancelled\n")
        state = _read_state(root)
    if state is None:
        return {"status": "not_started"}
    if state.get("run_id") != run_id:
        return {"status": "error", "reason": "run id mismatch in state"}
    try:
        pgid = int(state["pgid"])
        int(state["leader_pid"])
        if not isinstance(state.get("leader_start"), str):
            raise ValueError("missing leader_start")
    except (KeyError, TypeError, ValueError) as exc:
        return {"status": "error", "reason": f"invalid state: {exc}"}
    return _stop_group(pgid, state, timeout)


def _pack_command(root: Path, kind: str, source_root: str | None) -> dict[str, Any]:
    base = Path(source_root).expanduser() if source_root else root
    source = base / kind
    if not source.is_dir():
        return {"status": "error", "reason": f"missing source directory: {source}"}
    archive = root / ARCHIVE_FILE
    tmp_path = root / f".{ARCHIVE_FILE}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with tarfile.open(tmp_path, "w:gz") as tar:
            tar.add(source, arcname=kind, recursive=False)
            for item in sorted(source.rglob("*")):
                rel = item.relative_to(source)
                if any(is_atomic_temp_name(part) for part in rel.parts):
                    continue
                tar.add(item, arcname=str(Path(kind) / rel), recursive=False)
        tmp_path.replace(archive)
    except OSError as exc:
        return {"status": "error", "reason": f"archive failed: {exc}"}
    finally:
        tmp_path.unlink(missing_ok=True)
    return {"status": "ok"}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="guest perf VM run helper")
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--root", required=True)
    run_parser.add_argument("--run-id", required=True)
    run_parser.add_argument("--script", required=True)
    cancel_parser = sub.add_parser("cancel")
    cancel_parser.add_argument("--root", required=True)
    cancel_parser.add_argument("--run-id", required=True)
    cancel_parser.add_argument("--timeout", type=float, default=30.0)
    pack_parser = sub.add_parser("pack")
    pack_parser.add_argument("--root", required=True)
    pack_parser.add_argument("--kind", required=True)
    pack_parser.add_argument("--source-root", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    root = Path(args.root)
    if args.command == "run":
        return _run_command(root, args.run_id, args.script)
    if args.command == "cancel":
        result = _cancel_command(root, args.run_id, args.timeout)
        print(json.dumps(result, sort_keys=True))
        return (
            0
            if result.get("status") in {"not_started", "terminated", "already_exited"}
            else 1
        )
    if args.command == "pack":
        result = _pack_command(root, args.kind, args.source_root)
        print(json.dumps(result, sort_keys=True))
        return 0 if result.get("status") == "ok" else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
