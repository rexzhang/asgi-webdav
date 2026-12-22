"""Linux leg via a dedicated lima VM (independent, removable)."""

from __future__ import annotations

import json
import shlex
import shutil
import sys
import tarfile
import tempfile
import time
import tomllib
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import click

from asgi_webdav.constants import COMPRESSION_WORKER_COUNT_MAX
from tools.common.env import REPO_ROOT
from tools.common.error import ToolError
from tools.common.lima import ensure_vm, vm_instance
from tools.common.proc import CommandTimeoutError, guest_argv, run_argv
from tools.perf.awake import keep_awake_command
from tools.perf.bench import BenchSample, BenchSampleKey
from tools.perf.compat import collect_compat_entries, write_compat_summary
from tools.perf.config_gen import (
    CompressionOptions,
    build_config_dict,
    config_to_toml,
    resolve_compression_options,
    resolve_compression_worker_count,
    validate_compression_worker_count,
)
from tools.perf.fixtures import ensure_fixtures
from tools.perf.loadgen import estimate_load_timeout
from tools.perf.logs import archive_logs, warn_on_failure
from tools.perf.matrix import (
    BenchMatrix,
    bench_manifest_for_matrix,
    check_bench_manifest,
    is_atomic_temp_name,
    manifest_params,
    validate_bench_matrix,
    validate_manifest_generated_at,
)
from tools.perf.settings import PROBE_TIMEOUT, Settings
from tools.perf.summary import (
    collect_bench_samples,
    create_run_dir,
    load_or_init_meta,
    write_bench_summary,
)
from tools.perf.workloads import (
    WORKLOAD_SUITE_NAMES,
    resolve_concurrencies,
    resolve_workloads,
)

VM_TIMEOUT = 600.0
VM_BUILD_TIMEOUT = 5400.0
# single-load profiling run (perf command); the bench matrix computes its own
VM_BENCH_TIMEOUT = 3600.0
VM_BENCH_TIMEOUT_FLOOR = 1800.0
# calibrated 2026-11-02: full matrix measured ~36s per combo at 4 x 5s runs
# (bench time plus server start and driver spawn overhead)
_PER_COMBO_OVERHEAD_S = 20.0
_FIXED_OVERHEAD_S = 600.0


@dataclass(frozen=True)
class VMBenchVariant:
    venv: str
    label: str
    build_python: str

    @property
    def sync_target(self) -> tuple[str, str]:
        return (f"$HOME/{self.venv}/bin/python", f"$HOME/{self.venv}")


VM_BENCH_VARIANTS: tuple[VMBenchVariant, ...] = (
    VMBenchVariant("venv-py315", "py315-lima", "/opt/py315/bin/python3.15"),
    VMBenchVariant("venv-py315t", "py315t-lima", "/opt/py315t/bin/python3.15t"),
)

_VM_PERF_VARIANT = next(v for v in VM_BENCH_VARIANTS if v.venv == "venv-py315")


@dataclass(frozen=True)
class GuestRun:
    run_id: str
    root: str
    script_path: str
    archive_path: str


@dataclass(frozen=True)
class VmRunResult:
    exit_code: int | None
    timed_out: bool
    tarball_fetched: bool
    error: str | None = None
    merge_errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return (
            not self.timed_out
            and self.exit_code == 0
            and self.tarball_fetched
            and self.error is None
        )


def _resolve_vm_bench_matrix(
    settings: Settings,
    quick: bool,
    workload_names: Sequence[str] = (),
    concurrencies: Sequence[int] = (),
    *,
    suite: str | None = None,
    duration: float | None = None,
    repeats: int | None = None,
    warmup: int | None = None,
) -> BenchMatrix:
    workloads = resolve_workloads(workload_names, quick=quick, suite=suite)
    chosen_concurrencies = resolve_concurrencies(
        concurrencies, default=settings.concurrencies, quick=quick
    )
    raw_duration = (
        2.0 if quick else (settings.duration if duration is None else duration)
    )
    raw_repeats = 1 if quick else (settings.repeats if repeats is None else repeats)
    raw_warmup = 0 if quick else (settings.warmup if warmup is None else warmup)
    validate_bench_matrix(
        BenchMatrix(
            workloads=workloads,
            concurrencies=chosen_concurrencies,
            duration=raw_duration,
            repeats=raw_repeats,
            warmup=raw_warmup,
            cooldown=settings.cooldown,
        )
    )
    matrix = BenchMatrix(
        workloads=workloads,
        concurrencies=chosen_concurrencies,
        duration=(
            2.0
            if quick
            else (raw_duration if duration is not None else min(5.0, raw_duration))
        ),
        repeats=(
            1
            if quick
            else (raw_repeats if repeats is not None else min(3, raw_repeats))
        ),
        warmup=raw_warmup,
        cooldown=settings.cooldown,
    )
    validate_bench_matrix(matrix)
    return matrix


def expected_vm_bench_keys(matrix: BenchMatrix) -> frozenset[BenchSampleKey]:
    """Return the full set of bench sample keys a VM bench run must produce."""
    keys: set[BenchSampleKey] = set()
    for variant in VM_BENCH_VARIANTS:
        for workload in matrix.workloads:
            for concurrency in matrix.concurrencies:
                keys.add((variant.label, "base", workload.name, concurrency))
    return frozenset(keys)


def _clear_vm_bench_results(run_dir: Path) -> None:
    bench_root = run_dir / "bench"
    for variant in VM_BENCH_VARIANTS:
        label_dir = bench_root / variant.label
        if label_dir.exists():
            try:
                shutil.rmtree(label_dir)
            except OSError as exc:
                raise ToolError(
                    f"failed to clear old bench results {label_dir}: {exc}"
                ) from exc
            if label_dir.exists():
                raise ToolError(f"failed to clear old bench results: {label_dir}")
        root_config = run_dir / f"config-{variant.label}-base.toml"
        try:
            root_config.unlink(missing_ok=True)
        except OSError as exc:
            raise ToolError(
                f"failed to clear old bench config {root_config}: {exc}"
            ) from exc
        if root_config.exists():
            raise ToolError(f"failed to clear old bench config: {root_config}")


def vm_bench_timeout(matrix: BenchMatrix) -> float:
    """Timeout for the guest bench script, scaled to the actual matrix."""
    rounds = matrix.warmup + matrix.repeats
    computed = _FIXED_OVERHEAD_S
    for _variant in VM_BENCH_VARIANTS:
        for workload in matrix.workloads:
            for concurrency in matrix.concurrencies:
                computed += (
                    rounds
                    * estimate_load_timeout(workload, concurrency, matrix.duration)
                    + matrix.cooldown
                    + _PER_COMBO_OVERHEAD_S
                )
    return max(VM_BENCH_TIMEOUT_FLOOR, computed)


VM_RUNNER_PYTHON = "/opt/py315/bin/python3.15"
VM_RUNNER_MODULE = "tools.perf.tasks.vm_runner"


def _new_guest_run(kind: str) -> GuestRun:
    run_id = f"{kind}-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
    root = f"/tmp/perf-run-{run_id}"
    return GuestRun(
        run_id=run_id,
        root=root,
        script_path=f"{root}/{kind}.sh",
        archive_path=f"{root}/archive.tgz",
    )


def _guest_cpu_count(settings: Settings) -> int:
    try:
        result = run_argv(guest_argv(settings.vm_name, ["nproc"]), timeout=60.0)
    except ToolError as exc:
        raise ToolError(f"failed to detect guest CPU count: {exc}") from exc
    if result.returncode != 0:
        raise ToolError(
            f"failed to detect guest CPU count: {result.stdout.strip()[-200:]}"
        )
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        raise ToolError("failed to detect guest CPU count: empty output")
    try:
        cpus = int(lines[0])
    except ValueError as exc:
        raise ToolError(
            f"failed to detect guest CPU count: {result.stdout.strip()!r}"
        ) from exc
    if cpus < 1:
        raise ToolError(f"failed to detect guest CPU count: {cpus}")
    return cpus


def _guest_runner_argv(settings: Settings, args: Sequence[str]) -> list[str]:
    command = shlex.join([VM_RUNNER_PYTHON, "-m", VM_RUNNER_MODULE, *args])
    return guest_argv(
        settings.vm_name, ["bash", "-c", f"cd ~/asgi-webdav && {command}"]
    )


def _guest_pack_command(kind: str, root: str) -> str:
    args = ["pack", "--root", root, "--kind", kind]
    if kind != "bench":
        args += ["--source-root", "~/asgi-webdav/vm-results"]
    return shlex.join([VM_RUNNER_PYTHON, "-m", VM_RUNNER_MODULE, *args])


def _pack_guest_run(
    settings: Settings, guest_run: GuestRun, kind: str
) -> tuple[bool, str]:
    args = ["pack", "--root", guest_run.root, "--kind", kind]
    if kind != "bench":
        args += ["--source-root", "~/asgi-webdav/vm-results"]
    try:
        result = run_argv(_guest_runner_argv(settings, args), timeout=120.0)
    except ToolError as exc:
        return False, f"pack failed: {exc}"
    if result.returncode != 0:
        return False, f"pack failed: {result.stdout.strip()[-500:]}"
    return True, ""


def _cancel_guest_run(
    settings: Settings, guest_run: GuestRun, timeout: float
) -> tuple[str | None, str | None]:
    args = [
        "cancel",
        "--root",
        guest_run.root,
        "--run-id",
        guest_run.run_id,
        "--timeout",
        str(timeout),
    ]
    try:
        result = run_argv(_guest_runner_argv(settings, args), timeout=timeout + 30.0)
    except ToolError as exc:
        return None, f"timeout cleanup failed: {exc}"
    if result.returncode != 0:
        return None, f"timeout cleanup failed: {result.stdout.strip()[-500:]}"
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return None, "timeout cleanup failed: empty cancel response"
    try:
        payload = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        return None, f"timeout cleanup failed: invalid cancel response: {exc}"
    if not isinstance(payload, dict):
        return None, "timeout cleanup failed: invalid cancel response"
    status = payload.get("status")
    if status not in {"not_started", "terminated", "already_exited"}:
        reason = payload.get("reason") or status
        return None, f"timeout cleanup failed: {reason}"
    return str(status), None


def _cleanup_guest_run(settings: Settings, guest_run: GuestRun) -> None:
    try:
        run_argv(
            guest_argv(settings.vm_name, ["rm", "-rf", guest_run.root]),
            timeout=60.0,
        )
    except ToolError as exc:
        click.echo(f"warning: failed to clean guest run dir {guest_run.root}: {exc}")


def _validate_bench_config(
    label_dir: Path,
    compression_worker_count: int | None,
    compression_options: CompressionOptions | None = None,
) -> str | None:
    path = label_dir / "config-base.toml"
    if not path.is_file():
        return "missing config-base.toml"
    try:
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return f"invalid config-base.toml: {exc}"
    providers = data.get("provider_mapping")
    uri: str | None = None
    if isinstance(providers, list):
        for provider in providers:
            if (
                isinstance(provider, dict)
                and provider.get("prefix") == "/fs"
                and isinstance(provider.get("uri"), str)
            ):
                uri = provider["uri"]
                break
    if uri is None:
        return "config-base.toml missing /fs provider uri"
    try:
        expected = build_config_dict(
            "base",
            fixtures_fs_uri=uri,
            compression_worker_count=compression_worker_count,
            compression_options=compression_options,
        )
        expected_text = config_to_toml(expected)
    except ValueError as exc:
        return f"invalid config-base.toml: {exc}"
    if text != expected_text:
        return "config-base.toml does not match requested bench configuration"
    return None


def _validate_bench_label_evidence(
    label_dir: Path,
    expected_manifest: dict[str, Any],
    expected_keys: frozenset[BenchSampleKey],
    compression_worker_count: int | None,
    compression_options: CompressionOptions | None = None,
) -> str | None:
    manifest_path = label_dir / "matrix.json"
    if not manifest_path.is_file():
        return "missing matrix manifest"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"invalid matrix manifest: {exc}"
    if not isinstance(manifest, dict):
        return "invalid matrix manifest: not an object"
    try:
        validate_manifest_generated_at(manifest)
    except ToolError as exc:
        return str(exc)
    if manifest_params(manifest) != manifest_params(expected_manifest):
        return "matrix manifest does not match requested matrix"
    config_error = _validate_bench_config(
        label_dir, compression_worker_count, compression_options
    )
    if config_error is not None:
        return config_error
    seen: set[BenchSampleKey] = set()
    for path in sorted(label_dir.rglob("sample*.json")):
        if any(is_atomic_temp_name(part) for part in path.relative_to(label_dir).parts):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            sample = BenchSample.from_dict(data)
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            return f"invalid sample {path.name}: {exc}"
        key = sample.key
        if key in seen:
            return f"duplicate sample key {key}"
        seen.add(key)
        if key not in expected_keys:
            return f"unexpected sample key {key}"
    return None


def _copy_bench_label(source: Path, destination: Path) -> None:
    for item in sorted(source.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(source)
        if any(is_atomic_temp_name(part) for part in rel.parts):
            continue
        target = destination / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)


def _merge_valid_bench_results(
    extracted_root: Path,
    run_dir: Path,
    expected_manifests: dict[str, dict[str, Any]],
    expected_keys: frozenset[BenchSampleKey],
    compression_worker_count: int | None,
    compression_options: CompressionOptions | None = None,
) -> list[str]:
    bench_src = extracted_root / "bench"
    errors: list[str] = []
    for variant in VM_BENCH_VARIANTS:
        label = variant.label
        label_src = bench_src / label
        if not label_src.is_dir():
            errors.append(f"{label}: missing bench results")
            continue
        reason = _validate_bench_label_evidence(
            label_src,
            expected_manifests[label],
            expected_keys,
            compression_worker_count,
            compression_options,
        )
        if reason is not None:
            errors.append(f"{label}: {reason}")
            continue
        _copy_bench_label(label_src, run_dir / "bench" / label)
    return errors


def vm_cp_checked(
    local: Path, remote: str, vm_name: str, *, timeout: float = 120.0
) -> None:
    """limactl cp with verification — cp fails silently under socket races
    (e.g. right after a long guest shell session), leaving a stale remote
    file that then breaks the invoked script."""
    result = run_argv(
        ["limactl", "cp", str(local), f"{vm_name}:{remote}"], timeout=timeout
    )
    if result.returncode != 0:
        msg = f"limactl cp -> {remote!r} failed: {result.stdout[-200:]}"
        raise ToolError(msg)
    probe = run_argv(
        guest_argv(vm_name, ["sh", "-c", f"wc -c < {remote} 2>/dev/null || echo -1"]),
        timeout=60.0,
    )
    local_size = str(local.stat().st_size)
    if probe.stdout.strip() != local_size:
        msg = (
            f"limactl cp -> {remote!r} did not land (local {local_size} bytes, "
            f"remote {probe.stdout.strip()!r}); retry the command"
        )
        raise ToolError(msg)


@click.group()
def vm() -> None:
    """Linux leg via a dedicated lima VM (independent, removable)."""


@vm.command()
def status() -> None:
    settings = Settings.load()
    found = vm_instance(settings.vm_name, timeout=PROBE_TIMEOUT)
    if found is None:
        click.echo(f"{settings.vm_name}: not created")
        return
    click.echo(f"{found[0]}: {found[1]}")
    result = run_argv(
        guest_argv(
            settings.vm_name, ["sh", "-c", "ls /opt 2>/dev/null | tr '\\n' ' '"]
        ),
        timeout=PROBE_TIMEOUT,
    )
    click.echo(f"  built interpreters: {result.stdout.strip() or '(none yet)'}")


@vm.command()
def create() -> None:
    settings = Settings.load()
    ensure_vm(
        settings.vm_name,
        template=settings.vm_template,
        disk_gib=settings.vm_disk,
        create_timeout=VM_TIMEOUT,
        start_timeout=VM_TIMEOUT,
        probe_timeout=PROBE_TIMEOUT,
    )
    click.echo(f"vm ready: {settings.vm_name}")


@vm.command()
@click.option("--yes", is_flag=True, default=False)
def destroy(yes: bool) -> None:
    settings = Settings.load()
    if not yes:
        click.confirm(f"delete VM {settings.vm_name}?", abort=True)
    run_argv(["limactl", "delete", "-f", settings.vm_name], timeout=VM_TIMEOUT)
    click.echo("deleted")


_VM_SETUP_SH = """\
set -eu
export DEBIAN_FRONTEND=noninteractive
APT_MIRROR="{apt_mirror}"
if [ -n "$APT_MIRROR" ]; then
    sed -i "s|deb.debian.org|$APT_MIRROR|g" /etc/apt/sources.list.d/*.sources /etc/apt/sources.list 2>/dev/null || true
fi
sudo apt-get update -qq
sudo apt-get install -y -qq build-essential curl pkg-config libssl-dev zlib1g-dev \\
    libbz2-dev libreadline-dev libsqlite3-dev libffi-dev liblzma-dev \\
    libncurses-dev uuid-dev libzstd-dev linux-perf ca-certificates \\
    libkrb5-dev libldap2-dev libsasl2-dev >/dev/null
cd /tmp
if [ ! -f Python-3.15.0.tgz ]; then
    curl -fsSLO https://www.python.org/ftp/python/3.15.0/Python-3.15.0.tgz
fi
if [ ! -d Python-3.15.0 ]; then
    tar xzf Python-3.15.0.tgz
fi
cd Python-3.15.0
build() {{
    NAME=$1; shift
    BIN="/opt/$NAME/bin/python3.15"
    [ "$NAME" != "py315" ] && BIN="/opt/$NAME/bin/python3.15t"
    if [ -x "$BIN" ] && [ -f "/opt/$NAME/.perf-built-v2" ]; then
        echo "skip build $NAME (exists)"
        return
    fi
    # marker v2: builds must include libzstd (compression.zstd C module)
    sudo rm -rf "/opt/$NAME"
    make distclean >/dev/null 2>&1 || true
    ./configure --prefix="/opt/$NAME" "$@" >/dev/null
    make -j"$(nproc)" >/dev/null
    # /opt is root-owned in the lima guest; passwordless sudo is available
    sudo make altinstall >/dev/null
    sudo touch "/opt/$NAME/.perf-built-v2"
    "$BIN" -c 'from compression import zstd; print("zstd ok")' >/dev/null
    echo "built $NAME"
}}
build py315
build py315t --disable-gil
/opt/py315/bin/python3.15 -c 'import sys; print("gil ok", sys.version)'
/opt/py315t/bin/python3.15t -c 'import sys; assert sys._is_gil_enabled() is False; print("ft ok")'
echo SETUP_OK
"""

_VM_REPO_GUARD_SH = """\
set -eu
if [ ! -d ~/asgi-webdav ]; then
    echo "repo copy missing; run 'vm sync-repo' first" >&2
    exit 1
fi
"""


def _venv_sync_command(targets: Sequence[tuple[str, str]]) -> str:
    args = " \\\n".join(f'    "{python}" "{venv}"' for python, venv in targets)
    return "/opt/py315/bin/python3.15 -m tools.perf.tasks.venv_sync \\\n" f"{args}"


def _venv_setup_script() -> str:
    targets = tuple(variant.sync_target for variant in VM_BENCH_VARIANTS)
    mkvenv_lines = "\n".join(
        f"mkvenv {variant.build_python} ~/{variant.venv}"
        for variant in VM_BENCH_VARIANTS
    )
    return (
        f"{_VM_REPO_GUARD_SH}"
        "mkvenv() {\n"
        "    PY=$1; VENV=$2\n"
        '    if [ ! -x "$VENV/bin/python" ]; then\n'
        '        "$PY" -m venv "$VENV"\n'
        '        "$VENV/bin/pip" -q install --upgrade pip\n'
        "    fi\n"
        "}\n"
        f"{mkvenv_lines}\n"
        "cd ~/asgi-webdav\n"
        f"{_venv_sync_command(targets)}\n"
        "echo VENV_OK\n"
    )


def _vm_venv_sync_script(targets: Sequence[tuple[str, str]]) -> str:
    return (
        f"{_VM_REPO_GUARD_SH}" "cd ~/asgi-webdav\n" f"{_venv_sync_command(targets)}\n"
    )


@contextmanager
def _prepared_guest_script(
    settings: Settings, script: str, *, name: str, remote: str
) -> Iterator[str]:
    script_path = (
        Path("/tmp") / f"perf-vm-{name}-{time.time_ns()}-{uuid.uuid4().hex[:8]}.sh"
    )
    script_path.write_text(script, encoding="utf-8")
    try:
        vm_cp_checked(script_path, remote, settings.vm_name)
        yield remote
    finally:
        script_path.unlink(missing_ok=True)


def _sync_vm_venvs(
    settings: Settings, targets: Sequence[tuple[str, str]] | None = None
) -> None:
    selected = (
        tuple(variant.sync_target for variant in VM_BENCH_VARIANTS)
        if targets is None
        else targets
    )
    script = _vm_venv_sync_script(selected)
    with _prepared_guest_script(
        settings, script, name="venv-sync", remote="/tmp/venv-sync.sh"
    ) as remote:
        result = run_argv(
            guest_argv(settings.vm_name, ["bash", remote]),
            timeout=VM_BUILD_TIMEOUT,
        )
    if result.returncode != 0 or "VENV_SYNC_OK" not in result.stdout:
        msg = f"VM venv sync failed: {result.stdout[-2000:]}"
        raise ToolError(msg)


@vm.command()
@keep_awake_command
def setup() -> None:
    """Build GIL/FT CPython 3.15 in the VM and create bench venvs."""
    settings = Settings.load()
    ensure_vm(
        settings.vm_name,
        template=settings.vm_template,
        disk_gib=settings.vm_disk,
        create_timeout=VM_TIMEOUT,
        start_timeout=VM_TIMEOUT,
        probe_timeout=PROBE_TIMEOUT,
    )
    stamp = int(time.time())
    script_path = Path("/tmp") / f"perf-vm-setup-{stamp}.sh"
    script_path.write_text(
        _VM_SETUP_SH.format(apt_mirror=settings.apt_mirror), encoding="utf-8"
    )
    run_argv(
        ["limactl", "cp", str(script_path), f"{settings.vm_name}:/tmp/setup.sh"],
        timeout=120.0,
    )
    click.echo("building interpreters in the VM (this can take ~30-60 min)...")
    result = run_argv(
        guest_argv(settings.vm_name, ["bash", "/tmp/setup.sh"]),
        timeout=VM_BUILD_TIMEOUT,
    )
    if result.returncode != 0 or "SETUP_OK" not in result.stdout:
        click.echo(f"setup failed:\n{result.stdout[-3000:]}")
        sys.exit(2)
    venv_path = Path("/tmp") / f"perf-vm-venv-{stamp}.sh"
    venv_path.write_text(_venv_setup_script(), encoding="utf-8")
    vm_cp_checked(venv_path, "/tmp/venv.sh", settings.vm_name)
    click.echo("creating venvs + installing project...")
    result = run_argv(
        guest_argv(settings.vm_name, ["bash", "/tmp/venv.sh"]),
        timeout=VM_BUILD_TIMEOUT,
    )
    if "VENV_OK" not in result.stdout:
        click.echo(f"venv setup failed:\n{result.stdout[-3000:]}")
        sys.exit(2)
    script_path.unlink(missing_ok=True)
    venv_path.unlink(missing_ok=True)
    click.echo("vm setup complete (GIL/FT)")


_TRACKED_ARCHIVE_EXCLUDED_ROOTS = frozenset({".claude"})
_TRACKED_ARCHIVE_EXCLUDED_NAMES = frozenset({"deploy.toml", ".env"})


def _is_private_archive_path(relative_path: str) -> bool:
    path = Path(relative_path)
    if not path.parts:
        return True
    if path.parts[0] in _TRACKED_ARCHIVE_EXCLUDED_ROOTS:
        return True
    return any(part in _TRACKED_ARCHIVE_EXCLUDED_NAMES for part in path.parts)


def _tracked_archive_files(repo_root: Path) -> list[str]:
    result = run_argv(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        cwd=repo_root,
    )
    if result.returncode != 0:
        raise ToolError(f"git ls-files failed: {result.stdout[-200:]}")
    return [item for item in result.stdout.split("\0") if item]


def _archive_tracked_repo(repo_root: Path, archive_path: Path) -> None:
    with tarfile.open(archive_path, "w:gz") as tar:
        for relative in _tracked_archive_files(repo_root):
            if _is_private_archive_path(relative):
                continue
            source = repo_root / relative
            if not source.exists():
                raise ToolError(f"tracked file missing from working tree: {relative}")
            tar.add(source, arcname=relative)


@vm.command("sync-repo")
@click.option("--tracked-only", is_flag=True, default=False)
def sync_repo(tracked_only: bool = False) -> None:
    """Copy the repo (excluding venvs/git) and fixtures into the VM."""
    import tarfile

    settings = Settings.load()
    ensure_vm(
        settings.vm_name,
        template=settings.vm_template,
        disk_gib=settings.vm_disk,
        create_timeout=VM_TIMEOUT,
        start_timeout=VM_TIMEOUT,
        probe_timeout=PROBE_TIMEOUT,
    )
    ensure_fixtures(settings.fixtures_dir)
    stamp = int(time.time())
    repo_tar = Path("/tmp") / f"asgi-webdav-repo-{stamp}.tar.gz"
    if tracked_only:
        _archive_tracked_repo(REPO_ROOT, repo_tar)
    else:
        skip_names = {
            ".git",
            "output",
            "htmlcov",
            ".mypy_cache",
            ".pytest_cache",
            ".env",
        }
        with tarfile.open(repo_tar, "w:gz") as tar:
            for item in REPO_ROOT.iterdir():
                if item.name.startswith(".venv") or item.name in skip_names:
                    continue
                tar.add(item, arcname=item.name)
    run_argv(
        ["limactl", "cp", str(repo_tar), f"{settings.vm_name}:~/repo.tar.gz"],
        timeout=300.0,
    )
    run_argv(
        guest_argv(
            settings.vm_name,
            [
                "sh",
                "-c",
                "rm -rf ~/asgi-webdav && mkdir ~/asgi-webdav && tar xzf ~/repo.tar.gz -C ~/asgi-webdav",
            ],
        ),
        timeout=300.0,
    )
    repo_tar.unlink(missing_ok=True)
    result = run_argv(
        guest_argv(settings.vm_name, ["sh", "-c", "mkdir -p ~/perf"]),
        timeout=60.0,
    )
    if result.returncode != 0:
        raise ToolError(f"mkdir ~/perf failed: {result.stdout[-200:]}")
    fixtures_tar = Path("/tmp") / f"perf-fixtures-{stamp}.tar.gz"
    with tarfile.open(fixtures_tar, "w:gz") as tar:
        tar.add(settings.fixtures_dir / "fs", arcname="fs")
    result = run_argv(
        [
            "limactl",
            "cp",
            str(fixtures_tar),
            f"{settings.vm_name}:~/perf/fixtures.tar.gz",
        ],
        timeout=300.0,
    )
    if result.returncode != 0:
        raise ToolError(f"fixtures cp failed: {result.stdout[-200:]}")
    result = run_argv(
        guest_argv(
            settings.vm_name,
            [
                "sh",
                "-c",
                "mkdir -p ~/perf/fixtures && tar xzf ~/perf/fixtures.tar.gz -C ~/perf/fixtures && ls ~/perf/fixtures/fs | head -3",
            ],
        ),
        timeout=300.0,
    )
    if result.returncode != 0:
        raise ToolError(f"fixtures extract failed: {result.stdout[-200:]}")
    fixtures_tar.unlink(missing_ok=True)
    click.echo(f"repo + fixtures synced into VM ({result.stdout.strip()})")


_VM_COMPAT_SH = """\
set -u
cd ~/asgi-webdav
export TOOLS_PERF_FIXTURES_DIR=$HOME/perf/fixtures
rm -rf vm-results/compat
mkdir -p vm-results/compat
FAILED=0
$HOME/venv-py315/bin/python -m tools.perf.tasks.compat_one venv-py315 py315-lima {quick_flag} || FAILED=1
$HOME/venv-py315t/bin/python -m tools.perf.tasks.compat_one venv-py315t py315t-lima {quick_flag} || FAILED=1
{pack_command} || exit 3
exit $FAILED
"""

_VM_BENCH_SH = """\
set -u
cd ~/asgi-webdav
export TOOLS_PERF_FIXTURES_DIR=$HOME/perf/fixtures
export TOOLS_PERF_DURATION={bench_duration}
export TOOLS_PERF_REPEATS={bench_repeats}
export TOOLS_PERF_WARMUP={bench_warmup}
export TOOLS_PERF_COOLDOWN={bench_cooldown}
export TOOLS_PERF_CONCURRENCIES={bench_concurrencies}
export TOOLS_PERF_WORKLOADS="{bench_workloads}"
export TOOLS_PERF_COMPRESSION_WORKER_COUNT="{compression_worker_count}"
export TOOLS_PERF_COMPRESSION_LEVEL="{compression_level}"
export TOOLS_PERF_COMPRESSION_MIN_LENGTH="{compression_min_length}"
FAILED=0
{bench_lines}
{pack_command} || exit 3
exit $FAILED
"""


@vm.command("compat")
@click.option("--quick", is_flag=True, default=False)
@click.option("--run-dir", default=None)
@keep_awake_command
def vm_compat(quick: bool, run_dir: str | None) -> None:
    """Run the compat suite inside the VM for GIL/FT."""
    settings = Settings.load()
    ensure_vm(
        settings.vm_name,
        template=settings.vm_template,
        disk_gib=settings.vm_disk,
        create_timeout=VM_TIMEOUT,
        start_timeout=VM_TIMEOUT,
        probe_timeout=PROBE_TIMEOUT,
    )
    _sync_vm_venvs(settings)
    the_run_dir = create_run_dir(settings, run_dir)
    the_run_dir.mkdir(parents=True, exist_ok=True)
    guest_run = _new_guest_run("compat")
    script = _VM_COMPAT_SH.format(
        quick_flag="--quick" if quick else "",
        pack_command=_guest_pack_command("compat", guest_run.root),
    )
    load_or_init_meta(the_run_dir, settings)
    _run_vm_script_and_fetch(
        settings,
        script,
        the_run_dir,
        "compat",
        timeout=VM_BENCH_TIMEOUT,
        guest_run=guest_run,
    )
    write_compat_summary(the_run_dir, collect_compat_entries(the_run_dir))
    click.echo(f"vm compat done; summary: {the_run_dir / 'compat' / 'summary.md'}")


@vm.command("bench")
@click.option("-w", "--workload", "workload_names", multiple=True)
@click.option(
    "--suite",
    type=click.Choice(WORKLOAD_SUITE_NAMES),
    default=None,
    help="Named workload suite (cannot be combined with -w or --quick).",
)
@click.option("-c", "--concurrency", "concs", multiple=True, type=int)
@click.option("--duration", type=float, default=None)
@click.option("--repeats", type=int, default=None)
@click.option("--warmup", type=int, default=None)
@click.option(
    "--compression-worker-count",
    type=click.IntRange(0, COMPRESSION_WORKER_COUNT_MAX),
    default=None,
)
@click.option(
    "--compression-level",
    type=click.Choice(["fast", "recommend", "best"]),
    default=None,
)
@click.option(
    "--compression-min-length",
    type=click.IntRange(min=0),
    default=None,
)
@click.option("--save-baseline", is_flag=True, default=False)
@click.option("--quick", is_flag=True, default=False)
@click.option("--run-dir", default=None)
@keep_awake_command
def vm_bench(
    quick: bool,
    run_dir: str | None,
    workload_names: tuple[str, ...],
    suite: str | None,
    concs: tuple[int, ...],
    duration: float | None,
    repeats: int | None,
    warmup: int | None,
    compression_worker_count: int | None,
    compression_level: str | None,
    compression_min_length: int | None,
    save_baseline: bool,
) -> None:
    """Run the HTTP bench matrix inside the VM (GIL/FT)."""
    if suite is not None and workload_names:
        raise click.UsageError("--suite cannot be combined with -w/--workload")
    if suite is not None and quick:
        raise click.UsageError("--suite cannot be combined with --quick")
    if quick and any(value is not None for value in (duration, repeats, warmup)):
        raise click.UsageError(
            "--duration, --repeats and --warmup cannot be used with --quick"
        )
    settings = Settings.load()
    validate_compression_worker_count(compression_worker_count)
    try:
        compression_options = resolve_compression_options(
            level=compression_level,
            content_minimum_length=compression_min_length,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    matrix = _resolve_vm_bench_matrix(
        settings,
        quick,
        workload_names,
        concs,
        suite=suite,
        duration=duration,
        repeats=repeats,
        warmup=warmup,
    )
    the_run_dir = create_run_dir(settings, run_dir)
    ensure_vm(
        settings.vm_name,
        template=settings.vm_template,
        disk_gib=settings.vm_disk,
        create_timeout=VM_TIMEOUT,
        start_timeout=VM_TIMEOUT,
        probe_timeout=PROBE_TIMEOUT,
    )
    if compression_worker_count is None:
        effective_worker_count = resolve_compression_worker_count(
            None, cpu_count=_guest_cpu_count(settings)
        )
    else:
        effective_worker_count = compression_worker_count
    expected_manifests: dict[str, dict[str, Any]] = {}
    for variant in VM_BENCH_VARIANTS:
        manifest = bench_manifest_for_matrix(
            matrix,
            label=variant.label,
            variants=("base",),
            compression_worker_count=effective_worker_count,
            compression_options=compression_options,
            quick=quick,
            loadgen="driver",
        )
        check_bench_manifest(the_run_dir, variant.label, manifest)
        expected_manifests[variant.label] = manifest
    _sync_vm_venvs(settings)
    the_run_dir.mkdir(parents=True, exist_ok=True)
    _clear_vm_bench_results(the_run_dir)
    guest_run = _new_guest_run("bench")
    quick_flag = "--quick" if quick else ""
    bench_lines = "\n".join(
        f"$HOME/{v.venv}/bin/python -m tools.perf.tasks.bench_one"
        f' {v.venv} {v.label} --run-root "{guest_run.root}" {quick_flag}'
        " || FAILED=1"
        for v in VM_BENCH_VARIANTS
    )
    script = _VM_BENCH_SH.format(
        bench_duration=matrix.duration,
        bench_repeats=matrix.repeats,
        bench_warmup=matrix.warmup,
        bench_cooldown=matrix.cooldown,
        bench_concurrencies=",".join(str(c) for c in matrix.concurrencies),
        bench_workloads=",".join(w.name for w in matrix.workloads),
        compression_worker_count=effective_worker_count,
        compression_level=compression_options.level.value,
        compression_min_length=compression_options.content_minimum_length,
        bench_lines=bench_lines,
        pack_command=_guest_pack_command("bench", guest_run.root),
    )
    load_or_init_meta(the_run_dir, settings)
    expected_keys = expected_vm_bench_keys(matrix)

    def merge_hook(extracted_root: Path) -> list[str]:
        return _merge_valid_bench_results(
            extracted_root,
            the_run_dir,
            expected_manifests,
            expected_keys,
            effective_worker_count,
            compression_options,
        )

    run_result = _run_vm_script_and_fetch(
        settings,
        script,
        the_run_dir,
        "bench",
        timeout=vm_bench_timeout(matrix),
        guest_run=guest_run,
        merge_hook=merge_hook,
    )
    samples = collect_bench_samples(the_run_dir)
    write_bench_summary(the_run_dir, samples)
    vm_labels = {variant.label for variant in VM_BENCH_VARIANTS}
    vm_samples = [sample for sample in samples if sample.interpreter in vm_labels]
    actual_list = [sample.key for sample in vm_samples]
    actual = frozenset(actual_list)
    missing = expected_keys - actual
    extra = actual - expected_keys
    failure_parts: list[str] = []
    if not run_result.ok:
        failure_parts.append(run_result.error or "vm bench run failed")
    failure_parts.extend(run_result.merge_errors)
    if missing:
        failure_parts.append(
            f"vm bench incomplete: {len(missing)} expected sample(s) missing: "
            f"{sorted(missing)[:3]}"
        )
    if extra:
        failure_parts.append(f"{len(extra)} unexpected sample(s): {sorted(extra)[:3]}")
    if len(actual_list) != len(actual):
        failure_parts.append("duplicate sample keys in results")
    bad = next(
        (sample for sample in vm_samples if sample.errors or sample.mismatches), None
    )
    if bad is not None:
        failure_parts.append(
            "vm bench produced sample(s) with errors/mismatches: "
            f"{bad.key} errors={bad.errors} mismatches={bad.mismatches}"
        )
    if failure_parts:
        failure = "; ".join(failure_parts)
        click.echo(f"vm bench failed: {failure}")
        raise ToolError(failure)
    click.echo(f"vm bench done; summary: {the_run_dir / 'summary.md'}")
    custom_matrix = bool(
        workload_names
        or suite is not None
        or concs
        or duration is not None
        or repeats is not None
        or warmup is not None
        or compression_worker_count is not None
        or compression_level is not None
        or compression_min_length is not None
    )
    if custom_matrix and not save_baseline:
        return
    from tools.perf.baseline import try_auto_save_baseline

    try_auto_save_baseline(the_run_dir)


def _run_vm_script_and_fetch(
    settings: Settings,
    script: str,
    run_dir: Path,
    kind: str,
    *,
    timeout: float,
    guest_run: GuestRun | None = None,
    merge_hook: Callable[[Path], list[str]] | None = None,
) -> VmRunResult:
    the_guest_run = guest_run or _new_guest_run(kind)
    timed_out = False
    error: str | None = None
    exit_code: int | None = None
    fetched = False
    merge_errors: tuple[str, ...] = ()
    try:
        mkdir_result = run_argv(
            guest_argv(settings.vm_name, ["mkdir", "-p", the_guest_run.root]),
            timeout=60.0,
        )
    except ToolError as exc:
        return VmRunResult(
            exit_code=None,
            timed_out=False,
            tarball_fetched=False,
            error=f"vm {kind}: launch failed ({exc})",
        )
    if mkdir_result.returncode != 0:
        return VmRunResult(
            exit_code=None,
            timed_out=False,
            tarball_fetched=False,
            error=(
                f"vm {kind}: guest run dir creation failed: "
                f"{mkdir_result.stdout[-200:]}"
            ),
        )
    can_fetch = False
    with _prepared_guest_script(
        settings, script, name=kind, remote=the_guest_run.script_path
    ) as remote:
        try:
            result = run_argv(
                _guest_runner_argv(
                    settings,
                    [
                        "run",
                        "--root",
                        the_guest_run.root,
                        "--run-id",
                        the_guest_run.run_id,
                        "--script",
                        remote,
                    ],
                ),
                timeout=timeout,
                passthrough=True,
            )
        except CommandTimeoutError as e:
            timed_out = True
            error = f"vm {kind}: guest run hit the {timeout}s timeout ({e})"
            click.echo(error)
            status, cancel_error = _cancel_guest_run(settings, the_guest_run, 30.0)
            diagnostics: list[str] = []
            if cancel_error is not None:
                diagnostics.append(cancel_error)
            elif status == "not_started":
                diagnostics.append("guest run had not started; no archive packed")
            elif status in {"terminated", "already_exited"}:
                pack_ok, pack_error = _pack_guest_run(settings, the_guest_run, kind)
                if pack_ok:
                    can_fetch = True
                else:
                    diagnostics.append(pack_error)
            else:
                diagnostics.append(f"timeout cleanup returned {status}")
            if diagnostics:
                error = f"{error}; {'; '.join(diagnostics)}"
                click.echo(error)
        except ToolError as e:
            error = f"vm {kind}: launch failed ({e})"
            click.echo(error)
        else:
            exit_code = result.returncode
            can_fetch = True
            if result.returncode != 0:
                error = f"vm {kind} reported failure (exit {result.returncode})"
                click.echo(error)
        if can_fetch:
            staging_dir = Path(
                tempfile.mkdtemp(
                    prefix=f".vm-fetch-{the_guest_run.run_id}-", dir=run_dir
                )
            )
            local_tgz = staging_dir / "result.tgz"
            extract_dir = staging_dir / "extract"
            try:
                try:
                    run_argv(
                        [
                            "limactl",
                            "cp",
                            f"{settings.vm_name}:{the_guest_run.archive_path}",
                            str(local_tgz),
                        ],
                        timeout=600.0,
                    )
                except ToolError as exc:
                    if timed_out:
                        click.echo(f"vm {kind}: results fetch failed: {exc}")
                    else:
                        raise
                else:
                    if local_tgz.exists() and local_tgz.stat().st_size > 0:
                        try:
                            with tarfile.open(local_tgz, "r:gz") as tar:
                                tar.extractall(path=extract_dir, filter="data")
                        except (tarfile.TarError, OSError) as exc:
                            fetch_error = f"vm {kind}: invalid results archive: {exc}"
                            click.echo(fetch_error)
                            if error is None:
                                error = fetch_error
                        else:
                            if merge_hook is not None:
                                merge_errors = tuple(merge_hook(extract_dir))
                            else:
                                _merge_vm_results(extract_dir / kind, run_dir, kind)
                            batch = archive_logs(
                                run_dir / kind, skip_recent_seconds=0.0
                            )
                            for failure in batch.failures:
                                warn_on_failure(failure)
                            fetched = True
                    else:
                        click.echo(f"vm {kind}: no results tarball fetched")
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)
    if fetched:
        _cleanup_guest_run(settings, the_guest_run)
    if not fetched and error is None:
        error = f"vm {kind}: no results tarball fetched"
    return VmRunResult(
        exit_code=exit_code,
        timed_out=timed_out,
        tarball_fetched=fetched,
        error=error,
        merge_errors=merge_errors,
    )


def _merge_vm_results(local_dir: Path, run_dir: Path, kind: str) -> None:
    """Copy fetched VM result files into the host run-dir layout."""
    if not local_dir.exists():
        return
    for item in sorted(local_dir.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(local_dir)
        target = run_dir / kind / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)


@vm.command()
@click.option("--duration", type=float, default=15.0)
@keep_awake_command
def perf(duration: float) -> None:
    """perf-record the py315 server during a PROPFIND load (needs linux-perf)."""
    settings = Settings.load()
    ensure_vm(
        settings.vm_name,
        template=settings.vm_template,
        disk_gib=settings.vm_disk,
        create_timeout=VM_TIMEOUT,
        start_timeout=VM_TIMEOUT,
        probe_timeout=PROBE_TIMEOUT,
    )
    _sync_vm_venvs(settings, (_VM_PERF_VARIANT.sync_target,))
    script = f"""\
set -eu
cd ~/asgi-webdav
sudo sysctl -w kernel.perf_event_paranoid=-1 >/dev/null 2>&1 || true
mkdir -p vm-results/perf
cat > /tmp/perf-config.toml <<EOF
[[account_mapping]]
username = "username"
password = "password"
permissions = ["+"]
admin = true

[[provider_mapping]]
prefix = "/fs"
uri = "file://$HOME/perf/fixtures/fs"
ignore_property_extra = false
EOF
PY=$HOME/{_VM_PERF_VARIANT.venv}/bin/python
PYTHONPERFSUPPORT=1 perf record -F 199 -g -o vm-results/perf/perf.data \\
    -- $PY -m profiling.sampling run -m -r 5khz -d {duration} -a --binary \\
    -o vm-results/perf/profile.bin asgi_webdav -c /tmp/perf-config.toml \\
    -H 127.0.0.1 -P 8765 &
sleep 10
$PY -m tools.perf.tasks.driver --host 127.0.0.1 --port 8765 \\
    --method PROPFIND --path /fs/dir-1000 -c 4 --duration {duration} \\
    --auth username:password --header 'Content-Type: application/xml' \\
    --body '<?xml version="1.0" encoding="utf-8"?><D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>' \\
    > vm-results/perf/load.json
wait
perf script -i vm-results/perf/perf.data > vm-results/perf/perf.script 2>/dev/null || true
echo VM_PERF_OK
"""
    stamp = int(time.time())
    script_path = Path("/tmp") / f"perf-vm-perf-{stamp}.sh"
    script_path.write_text(script, encoding="utf-8")
    vm_cp_checked(script_path, "/tmp/perf.sh", settings.vm_name)
    result = run_argv(
        guest_argv(settings.vm_name, ["bash", "/tmp/perf.sh"]),
        timeout=VM_BENCH_TIMEOUT,
    )
    click.echo(result.stdout[-2000:] if result.stdout else "(no output)")
    # fetch the artifacts (they only exist inside the guest)
    local_perf = (
        settings.log_dir / f"vm-perf-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    )
    local_perf.mkdir(parents=True, exist_ok=True)
    for name in ("perf.data", "perf.script", "load.json"):
        fetched = run_argv(
            [
                "limactl",
                "cp",
                f"{settings.vm_name}:~/asgi-webdav/vm-results/perf/{name}",
                str(local_perf / name),
            ],
            timeout=300.0,
        )
        if fetched.returncode == 0:
            click.echo(f"fetched: {local_perf / name}")
    script_path.unlink(missing_ok=True)
