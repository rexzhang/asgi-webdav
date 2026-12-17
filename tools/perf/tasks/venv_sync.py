"""Synchronize perf virtualenvs inside the Lima VM.

Invoked by the guest scripts with pairs of ``PYTHON VENV`` paths::

    python -m tools.perf.tasks.venv_sync PYTHON VENV [PYTHON VENV ...]

Only stdlib and the light ``tools.perf.envsync`` helpers are imported so a
bare VM interpreter can execute this module from the synced repo.
"""

from __future__ import annotations

import sys
from pathlib import Path

from tools.common.error import ToolError
from tools.perf.envsync import sync_vm_venv


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or len(args) % 2 != 0:
        print(
            "usage: python -m tools.perf.tasks.venv_sync PYTHON VENV [...]",
            file=sys.stderr,
        )
        return 2
    repo_root = Path.cwd()
    try:
        for index in range(0, len(args), 2):
            sync_vm_venv(Path(args[index]), Path(args[index + 1]), repo_root=repo_root)
    except ToolError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("VENV_SYNC_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
