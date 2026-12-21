from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from logging import getLogger
from typing import Annotated

import click
from dataclass_click import dataclass_click, option

from asgi_webdav.constants import AppEntryParameters, DevMode
from asgi_webdav.server import convert_aep_to_uvicorn_kwargs

logger = getLogger(__name__)


@dataclass
class CliArgs:
    """Group-level arguments."""

    version: Annotated[
        bool,
        option(
            "-V",
            "--version",
            is_flag=True,
            default=False,
            help="Print version info and exit.",
        ),
    ] = False


@dataclass
class ServeArgs:
    """serve command arguments."""

    host: Annotated[
        str,
        option(
            "-H",
            "--host",
            default="127.0.0.1",
            show_default=True,
            help="Bind socket to this host.",
        ),
    ] = "127.0.0.1"
    port: Annotated[
        int,
        option(
            "-P",
            "--port",
            default=8000,
            show_default=True,
            help="Bind socket to this port.",
        ),
    ] = 8000
    config_file: Annotated[
        str | None,
        option(
            "-c",
            "--config",
            help="Load configuration from file, support .toml/.json.",
        ),
    ] = None
    admin_user: Annotated[
        tuple[str, str] | None,
        option(
            "-u",
            "--user",
            type=(str, str),
            help="Administrator username/password.",
        ),
    ] = None
    root_path: Annotated[
        str | None,
        option(
            "-r",
            "--root-path",
            help="Mapping provider URI to path '/'.",
        ),
    ] = None
    logging_display_datetime: Annotated[
        bool,
        option(
            "--logging-display-datetime/--logging-no-display-datetime",
            is_flag=True,
            default=True,
            help="Turn on datetime in logging",
        ),
    ] = True
    logging_use_colors: Annotated[
        bool,
        option(
            "--logging-use-colors/--logging-no-use-colors",
            is_flag=True,
            default=True,
            help="Turn on color in logging",
        ),
    ] = True
    dev: Annotated[
        bool,
        option(
            "--dev",
            is_flag=True,
            default=False,
            help="Enter Development(for coding) mode, DON'T use it in production!",
        ),
    ] = False
    template_dir: Annotated[
        str | None,
        option(
            "--template-dir",
            help="Path to custom template directory. Falls back to built-in for missing files.",
        ),
    ] = None
    template_failure_policy: Annotated[
        str | None,
        option(
            "--template-failure-policy",
            type=click.Choice(("fallback", "stop"), case_sensitive=False),
            help="What to do when custom templates are invalid: use bundled templates, or stop.",
        ),
    ] = None


def convert_serve_args_to_aep(args: ServeArgs) -> AppEntryParameters:
    if args.dev:
        dev_mode = DevMode.DEV
    else:
        dev_mode = None

    return AppEntryParameters(
        bind_host=args.host,
        bind_port=args.port,
        config_file=args.config_file,
        admin_user=args.admin_user,
        root_path=args.root_path,
        dev_mode=dev_mode,
        template_dir=args.template_dir,
        template_failure_policy=args.template_failure_policy,
        logging_display_datetime=args.logging_display_datetime,
        logging_use_colors=args.logging_use_colors,
    )


@click.group(invoke_without_command=True)
@click.pass_context
@dataclass_click(CliArgs, kw_name="args")
def cli(ctx: click.Context, args: CliArgs) -> None:
    """ASGI WebDAV server."""
    if args.version:
        from asgi_webdav import __version__

        print(__version__)
        # bare exit() relies on the site builtin, missing in frozen
        # (PyInstaller) environments
        sys.exit(0)

    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@cli.command("serve")
@dataclass_click(ServeArgs, kw_name="args")
def serve(args: ServeArgs) -> None:
    """Run the WebDAV server."""
    try:
        import uvicorn
    except ImportError:
        print(
            "Please install ASGI web server implementation first.\n"
            "  eg: pip install -U ASGIWebDAV[standalone]",
            file=sys.stderr,
        )
        sys.exit(1)

    aep = convert_serve_args_to_aep(args)
    uvicorn_kwargs = convert_aep_to_uvicorn_kwargs(aep)
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(f"uvicorn's kwargs:{uvicorn_kwargs}")

    uvicorn.run(**uvicorn_kwargs)


@cli.command("version")
def version() -> None:
    """Print the version info."""
    from asgi_webdav import __version__

    print(__version__)


def main() -> None:
    try:
        cli()
    except (RuntimeError, OSError) as exc:
        print(f"[fail] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
