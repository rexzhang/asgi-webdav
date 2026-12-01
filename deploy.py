#!/usr/bin/env python3
"""Deployment script for ASGIWebDAV: docker image build/publish and staged deploy.

Usage: ./deploy.py [--env {local,dev,prd}] COMMAND [COMMAND ...]

Configuration lives in deploy.toml (not committed; template: deploy.toml.example).
The [registry] section holds the image identity (host/namespace/image); the
[env.<name>] sections hold per-stage values: ssh_host/ssh_port/ssh_user (dev/prd
only), workpath, optional uid/gid (default 1000), and optional known_hosts
("ignore" disables host key validation, a path selects that file).
"""

import asyncio
import subprocess
import sys
import tomllib
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Annotated, Any, TypeVar

import asyncssh
import click
from dataclass_click import dataclass_click, option

from asgi_webdav import __version__

REPO_ROOT = Path(__file__).resolve().parent

APP_NAME = "asgi-webdav"

# public structural constants; privacy-sensitive values come from deploy.toml
BASE_IMAGE = "python:3.15-alpine"
CONTAINER_PORT = 8000
DEFAULT_UID = 1000
DEFAULT_GID = 1000

STAGES = ("local", "dev", "prd")

_DOCKER_PULL = "docker pull --platform=linux/amd64"
_DOCKER_BUILD = "docker buildx build --platform=linux/amd64 --build-arg BUILD_ENV=rex"
_DOCKER_RUN = "docker run --platform=linux/amd64"

_T = TypeVar("_T")


# ---------------------------------------------------------------------------
# L1 SSH blocking facade
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunResult:
    return_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.return_code == 0


@dataclass(frozen=True)
class SshTarget:
    host: str
    port: int
    user: str
    known_hosts: str | None = None


class SshError(Exception):
    """SSH connect or remote command failure."""


class SshConnection:
    """Blocking facade over an asyncssh connection on a dedicated event loop.

    Sequential remote commands reuse one connection; run()/close() are plain
    blocking calls.
    """

    def __init__(self, target: SshTarget) -> None:
        self._loop = asyncio.new_event_loop()
        try:
            self._conn = self._run_coro(self._connect(target))
        except BaseException:
            self._loop.close()
            raise

    @staticmethod
    async def _connect(target: SshTarget) -> asyncssh.SSHClientConnection:
        # asyncssh: omitting known_hosts validates against the default
        # ~/.ssh/known_hosts; passing None disables host key validation
        kwargs: dict[str, Any] = {}
        if target.known_hosts == "ignore":
            kwargs["known_hosts"] = None
        elif target.known_hosts is not None:
            kwargs["known_hosts"] = target.known_hosts

        try:
            return await asyncssh.connect(
                target.host, port=target.port, username=target.user, **kwargs
            )
        except (OSError, asyncssh.Error) as exc:
            raise SshError(
                f"ssh connect failed: {target.user}@{target.host}:{target.port} ({exc})"
            ) from exc

    def _run_coro(self, coro: Coroutine[Any, Any, _T]) -> _T:
        return self._loop.run_until_complete(coro)

    async def _run_cmd(self, cmd: str, timeout: float) -> RunResult:
        try:
            result = await asyncio.wait_for(self._conn.run(cmd), timeout=timeout)
        except TimeoutError as exc:
            raise SshError(
                f"remote command timed out (>{timeout:.0f}s): {cmd}"
            ) from exc

        exit_status = result.exit_status
        stdout = result.stdout
        stderr = result.stderr
        return RunResult(
            return_code=exit_status if exit_status is not None else -1,
            stdout=stdout.decode() if isinstance(stdout, bytes) else stdout or "",
            stderr=stderr.decode() if isinstance(stderr, bytes) else stderr or "",
        )

    def run(self, cmd: str, timeout: float = 30.0) -> RunResult:
        return self._run_coro(self._run_cmd(cmd, timeout))

    def close(self) -> None:
        self._conn.close()
        self._run_coro(self._conn.wait_closed())
        self._loop.close()

    def __enter__(self) -> "SshConnection":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


# ---------------------------------------------------------------------------
# L2 execution helpers
# ---------------------------------------------------------------------------


def run_local(cmd: str) -> None:
    """Run a local shell command; non-zero exit aborts (CalledProcessError)."""
    print(f"[local] {cmd}")
    subprocess.run(cmd, shell=True, check=True, cwd=REPO_ROOT)


def run_local_warn(cmd: str) -> None:
    """Run a local command whose failure is tolerated (non-zero exit ignored)."""
    print(f"[local] {cmd}")
    subprocess.run(cmd, shell=True, check=False, cwd=REPO_ROOT)


def run_warn(conn: SshConnection, cmd: str, *, timeout: float = 30.0) -> RunResult:
    """Run a remote command whose failure is tolerated, output echoed."""
    print(f"[remote] {cmd}")
    result = conn.run(cmd, timeout=timeout)
    if result.stdout:
        print(result.stdout.rstrip())
    if result.stderr:
        print(result.stderr.rstrip())
    return result


def run_checked(conn: SshConnection, cmd: str, *, timeout: float = 30.0) -> RunResult:
    """Run a remote command; non-zero exit aborts (RuntimeError), output echoed."""
    result = run_warn(conn, cmd, timeout=timeout)
    if not result.ok:
        raise RuntimeError(f"remote command failed (rc={result.return_code}): {cmd}")
    return result


def say_it(message: str) -> None:
    """Announce a milestone: print + macOS `say`."""
    print(message)
    subprocess.run(f"say {message}", shell=True, check=False)


# ---------------------------------------------------------------------------
# L3 configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeployValue:
    """Deploy configuration: deploy.toml values plus public structural constants."""

    stage: str
    ssh_host: str | None  # None on the local stage (no SSH target)
    ssh_port: int
    ssh_user: str | None
    workpath: str
    uid: int
    gid: int
    registry_host: str
    registry_namespace: str
    image: str
    known_hosts: str | None = None

    @property
    def image_full_name(self) -> str:
        name = f"{self.registry_host}/{self.registry_namespace}/{self.image}"
        if self.stage != "prd":
            name += f":{self.stage}"
        return name

    @property
    def container_name(self) -> str:
        return f"{APP_NAME}-{self.stage}"

    @property
    def ssh_target(self) -> SshTarget:
        return SshTarget(
            host=self.ssh_host or "",
            port=self.ssh_port,
            user=self.ssh_user or "",
            known_hosts=self.known_hosts,
        )


def load_config(stage: str, *, path: Path | None = None) -> DeployValue:
    """Load the [env.<stage>] section of deploy.toml as the deploy configuration."""
    config_path = path if path is not None else REPO_ROOT / "deploy.toml"
    if not config_path.is_file():
        raise RuntimeError(
            f"config file {config_path} not found, run: cp deploy.toml.example deploy.toml"
        )

    with config_path.open("rb") as f:
        data: dict[str, object] = tomllib.load(f)

    registry_table = data.get("registry")
    if not isinstance(registry_table, dict):
        raise RuntimeError("deploy.toml must contain a [registry] section")

    env_table = data.get("env")
    if not isinstance(env_table, dict):
        raise RuntimeError("deploy.toml must contain [env.<stage>] sections")

    section = env_table.get(stage)
    if not isinstance(section, dict):
        available = ", ".join(sorted(str(k) for k in env_table))
        raise RuntimeError(
            f"no [env.{stage}] section in deploy.toml; available: {available}"
        )

    try:
        registry_host = str(registry_table["host"])
        registry_namespace = str(registry_table["namespace"])
        image = str(registry_table["image"])
    except KeyError as exc:
        raise RuntimeError(f"[registry] missing required key: {exc}") from exc

    try:
        ssh_host = str(section["ssh_host"]) if "ssh_host" in section else None
        ssh_user = str(section["ssh_user"]) if "ssh_user" in section else None
        ssh_port = int(str(section.get("ssh_port", 22)))
        uid = int(str(section.get("uid", DEFAULT_UID)))
        gid = int(str(section.get("gid", DEFAULT_GID)))
        known_hosts = str(section["known_hosts"]) if "known_hosts" in section else None

        if stage in ("dev", "prd") and (ssh_host is None or ssh_user is None):
            raise RuntimeError(f"[env.{stage}] requires ssh_host and ssh_user")

        return DeployValue(
            stage=stage,
            ssh_host=ssh_host,
            ssh_port=ssh_port,
            ssh_user=ssh_user,
            workpath=str(section["workpath"]),
            uid=uid,
            gid=gid,
            registry_host=registry_host,
            registry_namespace=registry_namespace,
            image=image,
            known_hosts=known_hosts,
        )
    except KeyError as exc:
        raise RuntimeError(f"[env.{stage}] missing required key: {exc}") from exc
    except ValueError as exc:
        raise RuntimeError(
            f"[env.{stage}] numeric keys (ssh_port/uid/gid) must be integers"
        ) from exc


# ---------------------------------------------------------------------------
# L4 command implementations
# ---------------------------------------------------------------------------


def _docker_run_cmd(cfg: DeployValue) -> str:
    return (
        f"{_DOCKER_RUN} -dit --restart unless-stopped"
        f" -p 0.0.0.0:{CONTAINER_PORT}:{CONTAINER_PORT}"
        f" -v {cfg.workpath}:/data"
        f" -e GID={cfg.gid} -e UID={cfg.uid}"
        f" --name {cfg.container_name} {cfg.image_full_name}"
    )


def _recreate_container(cfg: DeployValue, conn: SshConnection | None) -> None:
    """stop (tolerated) -> rm (tolerated) -> run (checked); conn=None runs locally."""
    container = cfg.container_name
    if conn is None:
        run_local_warn(f"docker container stop {container}")
        run_local_warn(f"docker container rm {container}")
        run_local(f"cd {cfg.workpath} && {_docker_run_cmd(cfg)}")
        say_it(f"deploy {container} finished")
        return

    run_warn(conn, f"docker container stop {container}")
    run_warn(conn, f"docker container rm {container}")
    run_checked(conn, f"cd {cfg.workpath} && {_docker_run_cmd(cfg)}")
    say_it(f"deploy {container} finished")


def cmd_build(cfg: DeployValue) -> None:
    """Pull the base image when reachable, then buildx-build the stage image."""
    # the pull is a refresh, not a precondition: a cached local base image is fine
    run_local_warn(f"{_DOCKER_PULL} {BASE_IMAGE}")
    run_local(f"docker image inspect {BASE_IMAGE} >/dev/null")
    run_local(
        f"{_DOCKER_BUILD} --build-arg IMAGE_VERSION={__version__}"
        f" -t {cfg.image_full_name} ."
    )
    say_it("docker image build finished")


def cmd_push(cfg: DeployValue) -> None:
    """Push the stage image to the registry."""
    print("push docker image to registry...")
    run_local(f"docker push {cfg.image_full_name}")
    say_it("push finished.")


def _require_ssh(cfg: DeployValue) -> None:
    if cfg.ssh_host is None or cfg.ssh_user is None:
        raise RuntimeError(f"[env.{cfg.stage}] requires ssh_host and ssh_user")


def cmd_send(cfg: DeployValue) -> None:
    """Stream the image to the deploy host without a registry."""
    _require_ssh(cfg)
    print("send docker image to deploy server...")
    run_local(
        f"docker save {cfg.image_full_name} | gzip | ssh {cfg.ssh_user}@{cfg.ssh_host}"
        f' -p {cfg.ssh_port} "gunzip | docker load"'
    )
    say_it("send image finished")


def cmd_deploy(cfg: DeployValue) -> None:
    """Deploy the container for the configured stage."""
    print("deploy container...")

    if cfg.stage == "local":
        _recreate_container(cfg, None)
        return

    _require_ssh(cfg)
    cmd_push(cfg)
    with SshConnection(cfg.ssh_target) as conn:
        run_checked(conn, f"{_DOCKER_PULL} {cfg.image_full_name}")
        if cfg.stage == "dev":
            _recreate_container(cfg, conn)
        else:
            run_checked(conn, f"cd {cfg.workpath} && ./UpdateContainer.sh")


def cmd_pypi_build() -> None:
    """Build the sdist/wheel for publishing."""
    run_local("python -m pip install -U -r requirements.d/pypi.txt")
    run_local("rm -rf build/*")
    run_local("rm -rf dist/*")
    run_local("python -m build")


def cmd_pypi_publish() -> None:
    """Upload dist/* to PyPI."""
    run_local("python -m twine upload dist/*")


def cmd_mkdocs() -> None:
    """Serve the docs locally with live reload."""
    run_local("mkdocs serve --livereload")


# ---------------------------------------------------------------------------
# L5 CLI (click + dataclass-click)
# ---------------------------------------------------------------------------


@dataclass
class BuildArgs:
    pass


@dataclass
class PushArgs:
    pass


@dataclass
class SendArgs:
    pass


@dataclass
class DeployArgs:
    pass


@dataclass
class PypiBuildArgs:
    pass


@dataclass
class PypiPublishArgs:
    pass


@dataclass
class MkdocsArgs:
    pass


@dataclass
class CliArgs:
    """Top-level group arguments."""

    env: Annotated[
        str,
        option(
            type=click.Choice(STAGES),
            default="dev",
            help="Deploy stage, maps to the [env.<name>] section in deploy.toml.",
        ),
    ] = "dev"


@click.group(chain=True, invoke_without_command=True)
@dataclass_click(CliArgs, kw_name="args")
@click.pass_context
def cli(ctx: click.Context, args: CliArgs) -> None:
    """ASGIWebDAV deployment tool."""
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
        return
    ctx.obj = load_config(args.env)


@cli.command("build")
@click.pass_obj
@dataclass_click(BuildArgs, kw_name="args")
def build(cfg: DeployValue, args: BuildArgs) -> None:
    """Pull the base image and buildx-build the stage image."""
    cmd_build(cfg)


@cli.command("push")
@click.pass_obj
@dataclass_click(PushArgs, kw_name="args")
def push(cfg: DeployValue, args: PushArgs) -> None:
    """Push the stage image to the registry."""
    cmd_push(cfg)


@cli.command("send")
@click.pass_obj
@dataclass_click(SendArgs, kw_name="args")
def send(cfg: DeployValue, args: SendArgs) -> None:
    """Stream the image to the deploy host without a registry."""
    cmd_send(cfg)


@cli.command("deploy")
@click.pass_obj
@dataclass_click(DeployArgs, kw_name="args")
def deploy(cfg: DeployValue, args: DeployArgs) -> None:
    """Deploy the container: local rebuild / dev or prd remote update."""
    cmd_deploy(cfg)


@cli.command("pypi-build")
@click.pass_obj
@dataclass_click(PypiBuildArgs, kw_name="args")
def pypi_build(cfg: DeployValue, args: PypiBuildArgs) -> None:
    """Build the sdist/wheel for publishing."""
    cmd_pypi_build()


@cli.command("pypi-publish")
@click.pass_obj
@dataclass_click(PypiPublishArgs, kw_name="args")
def pypi_publish(cfg: DeployValue, args: PypiPublishArgs) -> None:
    """Upload dist/* to PyPI."""
    cmd_pypi_publish()


@cli.command("mkdocs")
@click.pass_obj
@dataclass_click(MkdocsArgs, kw_name="args")
def mkdocs(cfg: DeployValue, args: MkdocsArgs) -> None:
    """Serve the docs locally with live reload."""
    cmd_mkdocs()


def main() -> None:
    try:
        cli()
    except (SshError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"[fail] deploy aborted: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
