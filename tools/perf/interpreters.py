"""Interpreter discovery and free-threading probing."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from asgi_webdav.runtime import is_gil_reopened
from tools.common.env import REPO_ROOT
from tools.common.error import ToolError
from tools.common.proc import run_argv
from tools.perf.settings import PROBE_TIMEOUT, Settings, scrub_child_env

GIL_REOPENED_MARKER = "GIL-REOPENED"


@dataclass
class Interpreter:
    label: str
    path: Path
    available: bool
    version: str = ""
    free_threaded: bool = False
    gil_enabled: bool | None = None
    uvloop: bool = False
    httptools: bool = False
    profiling_pkg: bool = False
    bonsai: bool = False
    gil_enabled_before_imports: bool | None = None
    env_extra: dict[str, str] = field(default_factory=dict)
    reason: str = ""

    @property
    def gil_reopened(self) -> bool:
        return is_gil_reopened(self.free_threaded, self.gil_enabled)

    def to_meta(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "path": str(self.path),
            "available": self.available,
            "version": self.version,
            "free_threaded": self.free_threaded,
            "gil_enabled": self.gil_enabled,
            "gil_enabled_before_imports": self.gil_enabled_before_imports,
            "gil_reopened": self.gil_reopened,
            "uvloop": self.uvloop,
            "httptools": self.httptools,
            "profiling_pkg": self.profiling_pkg,
            "bonsai": self.bonsai,
            "env_extra": self.env_extra,
            "reason": self.reason,
        }


PROBE_IMPORTS: tuple[str, ...] = (
    "aiofiles",
    "uvloop",
    "httptools",
    "uvicorn",
    "profiling.sampling",
)

_PROBE_SCRIPT = f"""
import importlib.util, json, sys, sysconfig
data = {{
    "version": sys.version.split()[0],
    "free_threaded": bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
}}
try:
    data["gil_enabled_before_imports"] = sys._is_gil_enabled()
except Exception:
    data["gil_enabled_before_imports"] = None
for name in {PROBE_IMPORTS!r}:
    try:
        __import__(name)
        data[name.replace(".", "_")] = True
    except Exception:
        data[name.replace(".", "_")] = False
try:
    data["bonsai"] = importlib.util.find_spec("bonsai") is not None
except Exception:
    data["bonsai"] = False
try:
    data["gil_enabled"] = sys._is_gil_enabled()
except Exception:
    data["gil_enabled"] = None
print(json.dumps(data))
"""


def probe_interpreter(
    label: str, raw_path: str, *, env_extra: dict[str, str] | None = None
) -> Interpreter:
    path = Path(raw_path) if Path(raw_path).is_absolute() else REPO_ROOT / raw_path
    interp = Interpreter(
        label=label, path=path, available=False, env_extra=env_extra or {}
    )
    if not raw_path:
        interp.reason = "not configured"
        return interp
    if not path.exists():
        interp.reason = f"interpreter not found: {path}"
        return interp
    result = run_argv(
        [str(path), "-c", _PROBE_SCRIPT],
        timeout=PROBE_TIMEOUT,
        env={**scrub_child_env(), **(env_extra or {})},
    )
    if result.returncode != 0:
        interp.reason = f"probe failed: {result.stdout[-200:]}"
        return interp
    try:
        data: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as e:
        interp.reason = f"probe output unreadable: {e}"
        return interp
    interp.available = True
    interp.version = str(data.get("version", ""))
    interp.free_threaded = bool(data.get("free_threaded"))
    gil_enabled = data.get("gil_enabled")
    interp.gil_enabled = None if gil_enabled is None else bool(gil_enabled)
    gil_before = data.get("gil_enabled_before_imports")
    interp.gil_enabled_before_imports = None if gil_before is None else bool(gil_before)
    interp.uvloop = bool(data.get("uvloop"))
    interp.httptools = bool(data.get("httptools"))
    interp.profiling_pkg = bool(data.get("profiling_sampling"))
    interp.bonsai = bool(data.get("bonsai"))
    return interp


def discover_interpreters(
    settings: Settings, labels: Sequence[str] | None = None
) -> list[Interpreter]:
    wanted = tuple(labels) if labels else ("py314", "py315", "py315t")
    env_map = {
        "py314": settings.python_314,
        "py315": settings.python_315,
        "py315t": settings.python_315t,
    }
    found: list[Interpreter] = []
    for label in wanted:
        raw = env_map.get(label)
        if raw is None:
            msg = (
                f"unknown interpreter label {label!r}, expected one of {tuple(env_map)}"
            )
            raise ToolError(msg)
        found.append(probe_interpreter(label, raw))
    return found
