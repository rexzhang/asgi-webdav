from click.testing import CliRunner

from asgi_webdav import __version__
from asgi_webdav.cli import ServeArgs, cli, convert_serve_args_to_aep
from asgi_webdav.constants import DevMode


def test_cli_group_help_lists_commands() -> None:
    result = CliRunner().invoke(cli, ["--help"])

    assert result.exit_code == 0
    assert "serve" in result.output
    assert "version" in result.output


def test_cli_serve_help_exposes_template_options() -> None:
    result = CliRunner().invoke(cli, ["serve", "--help"])

    assert result.exit_code == 0
    assert "--template-dir" in result.output
    assert "--template-failure-policy" in result.output
    assert "--litmus" not in result.output


def test_cli_version_flag_prints_bare_version() -> None:
    result = CliRunner().invoke(cli, ["-V"])

    assert result.exit_code == 0
    assert result.output.strip() == __version__


def test_cli_version_command_prints_bare_version() -> None:
    result = CliRunner().invoke(cli, ["version"])

    assert result.exit_code == 0
    assert result.output.strip() == __version__


def test_serve_args_convert_to_aep_with_template_options() -> None:
    args = ServeArgs(template_dir="/custom/templates", template_failure_policy="stop")
    aep = convert_serve_args_to_aep(args)

    assert aep.template_dir == "/custom/templates"
    assert aep.template_failure_policy == "stop"


def test_serve_args_convert_to_aep_defaults() -> None:
    aep = convert_serve_args_to_aep(ServeArgs())

    assert aep.template_dir is None
    assert aep.template_failure_policy is None
    assert aep.dev_mode is None
    assert aep.logging_display_datetime is True
    assert aep.logging_use_colors is True
    assert aep.bind_host == "127.0.0.1"
    assert aep.bind_port == 8000


def test_serve_args_dev_maps_to_dev_mode() -> None:
    aep = convert_serve_args_to_aep(ServeArgs(dev=True))

    assert aep.dev_mode is DevMode.DEV
