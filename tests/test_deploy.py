"""Tests for the deploy.py configuration loader and CLI surface."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from deploy import cli, load_config

_CONFIG = """
[registry]
host = "registry.example.com"
namespace = "example"
image = "asgi-webdav"

[env.local]
workpath = "/tmp"
uid = 501
gid = 20

[env.dev]
ssh_host = "dev.example.com"
ssh_port = 22
ssh_user = "user"
workpath = "~/apps/asgi-webdav"

[env.prd]
ssh_host = "prd.example.com"
ssh_port = 22
ssh_user = "user"
workpath = "~/apps/asgi-webdav"
"""

_COMMANDS = (
    "build",
    "push",
    "send",
    "deploy",
    "pypi-build",
    "pypi-publish",
    "mkdocs",
)


def _write_config(tmp_path: Path, content: str) -> Path:
    config_path = tmp_path / "deploy.toml"
    config_path.write_text(content)
    return config_path


def test_cli_help_lists_all_commands() -> None:
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    for name in _COMMANDS:
        assert name in result.output


def test_cli_without_command_prints_help() -> None:
    result = CliRunner().invoke(cli, [])
    assert result.exit_code == 0
    for name in _COMMANDS:
        assert name in result.output


def test_load_config_missing_file(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="cp deploy.toml.example deploy.toml"):
        load_config("dev", path=tmp_path / "deploy.toml")


def test_load_config_missing_stage(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, _CONFIG.replace("[env.dev]", "[env.devx]"))
    with pytest.raises(RuntimeError, match="no \\[env.dev\\] section"):
        load_config("dev", path=config_path)


def test_load_config_missing_registry(tmp_path: Path) -> None:
    content = "\n".join(
        line for line in _CONFIG.splitlines() if not line.startswith("host")
    )
    config_path = _write_config(tmp_path, content)
    with pytest.raises(RuntimeError, match="\\[registry\\]"):
        load_config("dev", path=config_path)


def test_load_config_dev(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, _CONFIG)
    cfg = load_config("dev", path=config_path)
    assert cfg.stage == "dev"
    assert cfg.ssh_host == "dev.example.com"
    assert cfg.ssh_port == 22
    assert cfg.ssh_user == "user"
    assert cfg.workpath == "~/apps/asgi-webdav"
    assert cfg.uid == 1000  # default
    assert cfg.gid == 1000  # default
    assert cfg.image_full_name == "registry.example.com/example/asgi-webdav:dev"
    assert cfg.container_name == "asgi-webdav-dev"


def test_load_config_local(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, _CONFIG)
    cfg = load_config("local", path=config_path)
    assert cfg.ssh_host is None
    assert cfg.uid == 501
    assert cfg.gid == 20
    assert cfg.image_full_name == "registry.example.com/example/asgi-webdav:local"


def test_load_config_prd_image_has_no_tag(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, _CONFIG)
    cfg = load_config("prd", path=config_path)
    assert cfg.image_full_name == "registry.example.com/example/asgi-webdav"


def test_load_config_dev_requires_ssh(tmp_path: Path) -> None:
    content = _CONFIG.replace('ssh_host = "dev.example.com"\n', "")
    config_path = _write_config(tmp_path, content)
    with pytest.raises(RuntimeError, match="requires ssh_host"):
        load_config("dev", path=config_path)
