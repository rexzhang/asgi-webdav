"""Check and synchronize host/VM virtualenv dependencies before perf runs."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tools.common.error import ToolError
from tools.common.proc import run_argv

REPO_ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS_DIR = "requirements.d"
HOST_REQUIREMENT_FILES = (
    f"{REQUIREMENTS_DIR}/full.txt",
    f"{REQUIREMENTS_DIR}/test.txt",
)
VM_REQUIREMENT_FILES = HOST_REQUIREMENT_FILES
VM_EXCLUDED_PACKAGES = frozenset({"pytest-cov", "uvloop", "httptools"})
REQUIRED_IMPORTS: tuple[str, ...] = (
    "asgi_webdav",
    "asgi_webdav.cli",
    "dataclass_click",
    "click",
    "uvicorn",
    "aiofiles",
    "pytest",
    "httpx2",
)
MARKER_NAME = ".perf-venv-sync.json"
MARKER_SCHEMA_VERSION = 1
PROBE_TIMEOUT = 120.0
INSTALL_TIMEOUT = 1800.0

_PROBE_SCRIPT = (
    "import importlib, sys\n"
    "print(sys.version.split()[0])\n"
    f"for name in {REQUIRED_IMPORTS!r}:\n"
    "    importlib.import_module(name)\n"
)


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    python_version: str
    detail: str


def dependency_fingerprint(repo_root: Path) -> str:
    """Hash dependency declaration files in stable path order."""
    paths = [repo_root / "pyproject.toml", repo_root / "requirements.txt"]
    paths.extend(sorted((repo_root / REQUIREMENTS_DIR).glob("*.txt")))
    digest = hashlib.sha256()
    for path in paths:
        if not path.is_file():
            continue
        digest.update(path.relative_to(repo_root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def venv_root_for(python: Path) -> Path | None:
    """Return the venv root for a configured interpreter path without resolving symlinks."""
    root = python.parent.parent
    return root if (root / "pyvenv.cfg").is_file() else None


def _marker_payload(dependency_digest: str, python_version: str) -> dict[str, object]:
    return {
        "schema_version": MARKER_SCHEMA_VERSION,
        "dependency_digest": dependency_digest,
        "python_version": python_version,
    }


def _marker_matches(marker: Path, digest: str, python_version: str) -> bool:
    try:
        data: object = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return data == _marker_payload(digest, python_version)


def _write_marker(marker: Path, digest: str, python_version: str) -> None:
    marker.write_text(
        json.dumps(_marker_payload(digest, python_version), indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )


def _probe(python: Path, env: dict[str, str] | None) -> ProbeResult:
    result = run_argv(
        [str(python), "-c", _PROBE_SCRIPT],
        timeout=PROBE_TIMEOUT,
        env=env,
    )
    lines = result.stdout.strip().splitlines()
    version = lines[0].strip() if lines else ""
    return ProbeResult(
        ok=result.returncode == 0,
        python_version=version,
        detail=result.stdout.strip()[-500:],
    )


def _run_checked(argv: list[str], *, context: str, env: dict[str, str] | None) -> None:
    result = run_argv(argv, timeout=INSTALL_TIMEOUT, env=env)
    if result.returncode != 0:
        raise ToolError(f"{context} failed: {result.stdout[-1000:]}")


def _install_host(python: Path, repo_root: Path, env: dict[str, str] | None) -> None:
    argv = [
        str(python),
        "-m",
        "pip",
        "install",
        "-q",
        "-e",
        str(repo_root),
    ]
    for requirement in HOST_REQUIREMENT_FILES:
        argv += ["-r", str(repo_root / requirement)]
    _run_checked(argv, context=f"host venv sync for {python}", env=env)


def _requirement_specs(path: Path) -> list[str]:
    specs: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-r "):
            specs.extend(_requirement_specs(path.parent / line[3:].strip()))
        else:
            specs.append(line)
    return specs


def _requirement_name(spec: str) -> str:
    match = re.match(r"[A-Za-z0-9_.-]+", spec)
    return match.group(0).lower() if match else spec.lower()


def vm_requirement_specs(repo_root: Path) -> tuple[str, ...]:
    """Derive the VM test dependency list from repository requirements."""
    specs: list[str] = []
    seen: set[str] = set()
    for requirement in VM_REQUIREMENT_FILES:
        for spec in _requirement_specs(repo_root / requirement):
            if _requirement_name(spec) in VM_EXCLUDED_PACKAGES:
                continue
            if spec in seen:
                continue
            seen.add(spec)
            specs.append(spec)
    return tuple(specs)


def _install_vm_optional(
    python: Path, venv_root: Path, env: dict[str, str] | None
) -> None:
    for flags in ((), ("--no-binary", ":all:")):
        result = run_argv(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "-q",
                *flags,
                "uvloop",
                "httptools",
            ],
            timeout=INSTALL_TIMEOUT,
            env=env,
        )
        if result.returncode == 0:
            return
    print(f"note: uvloop/httptools unavailable for {venv_root}", file=sys.stderr)


def _install_vm(
    python: Path,
    venv_root: Path,
    repo_root: Path,
    env: dict[str, str] | None,
) -> None:
    specs = vm_requirement_specs(repo_root)
    _run_checked(
        [str(python), "-m", "pip", "install", "-q", "-e", str(repo_root), *specs],
        context=f"VM venv sync for {venv_root}",
        env=env,
    )
    _install_vm_optional(python, venv_root, env)


Installer = Callable[[Path, Path, dict[str, str] | None], None]


def _sync_existing_venv(
    python: Path,
    venv_root: Path,
    *,
    repo_root: Path,
    env: dict[str, str] | None,
    install: Installer,
) -> None:
    digest = dependency_fingerprint(repo_root)
    marker = venv_root / MARKER_NAME
    probe = _probe(python, env)
    if probe.ok and _marker_matches(marker, digest, probe.python_version):
        return
    install(python, repo_root, env)
    after = _probe(python, env)
    if not after.ok:
        msg = f"venv dependency check failed for {venv_root}: {after.detail}"
        raise ToolError(msg)
    _write_marker(marker, digest, after.python_version)


def sync_host_venv(
    python: Path,
    *,
    repo_root: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
) -> None:
    """Check and update one host venv before measurement commands."""
    venv_root = venv_root_for(python)
    if venv_root is None:
        probe = _probe(python, env)
        if not probe.ok:
            msg = (
                f"{python} is not a venv and its dependencies are incomplete: "
                f"{probe.detail}; install the missing project dependencies manually "
                "before measuring (the tool does not modify non-venv environments)"
            )
            raise ToolError(msg)
        return
    _sync_existing_venv(
        python,
        venv_root,
        repo_root=repo_root,
        env=env,
        install=_install_host,
    )


def sync_vm_venv(
    python: Path,
    venv_root: Path,
    *,
    repo_root: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
) -> None:
    """Check and update one VM venv before measurement commands."""
    if not (venv_root / "pyvenv.cfg").is_file() or not python.exists():
        msg = f"venv missing: {venv_root}; run vm setup first"
        raise ToolError(msg)

    def install(
        install_python: Path,
        install_repo_root: Path,
        install_env: dict[str, str] | None,
    ) -> None:
        _install_vm(install_python, venv_root, install_repo_root, install_env)

    _sync_existing_venv(
        python,
        venv_root,
        repo_root=repo_root,
        env=env,
        install=install,
    )
