"""Runtime interpreter and GIL information shared by server diagnostics and perf tools."""

from __future__ import annotations

import re
import sys
import sysconfig
from dataclasses import dataclass
from logging import getLogger
from typing import Any

logger = getLogger(__name__)

RUNTIME_LOG_PREFIX = "Runtime:"
_RUNTIME_LOG_PATTERN = re.compile(
    rf"{re.escape(RUNTIME_LOG_PREFIX)} "
    r"python=(?P<python>\S+) "
    r"free_threaded=(?P<free_threaded>True|False) "
    r"gil_enabled=(?P<gil_enabled>True|False|None)"
)


@dataclass(frozen=True, slots=True)
class RuntimeInfo:
    python: str
    free_threaded: bool
    gil_enabled: bool | None = None

    def to_meta(self) -> dict[str, Any]:
        return {
            "python": self.python,
            "free_threaded": self.free_threaded,
            "gil_enabled": self.gil_enabled,
        }

    def to_log_line(self) -> str:
        return (
            f"{RUNTIME_LOG_PREFIX} python={self.python} "
            f"free_threaded={self.free_threaded} "
            f"gil_enabled={self.gil_enabled}"
        )


def is_gil_reopened(free_threaded: bool, gil_enabled: bool | None) -> bool:
    return free_threaded and gil_enabled is True


def get_runtime_info() -> RuntimeInfo:
    """Return interpreter/GIL information after module imports completed."""
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    gil_getter = getattr(sys, "_is_gil_enabled", None)
    gil_enabled: bool | None = None
    if callable(gil_getter):
        try:
            gil_enabled = bool(gil_getter())
        except Exception:
            # Diagnostic probing must never break server startup.
            gil_enabled = None
    return RuntimeInfo(
        python=sys.version.split()[0],
        free_threaded=free_threaded,
        gil_enabled=gil_enabled,
    )


def log_runtime_info() -> None:
    info = get_runtime_info()
    logger.info(info.to_log_line())
    if is_gil_reopened(info.free_threaded, info.gil_enabled):
        logger.warning(
            f"free-threaded build but GIL is enabled after imports: python={info.python}"
        )


def parse_runtime_log(log_text: str) -> RuntimeInfo | None:
    """Parse the server startup Runtime line from a server log."""
    for line in log_text.splitlines():
        match = _RUNTIME_LOG_PATTERN.search(line)
        if match is None:
            continue
        raw_gil = match.group("gil_enabled")
        return RuntimeInfo(
            python=match.group("python"),
            free_threaded=match.group("free_threaded") == "True",
            gil_enabled=None if raw_gil == "None" else raw_gil == "True",
        )
    return None
