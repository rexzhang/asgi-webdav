from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from click.testing import CliRunner

from tools.common.error import ToolError
from tools.perf import awake as awake_module
from tools.perf import cli as cli_module
from tools.perf import envsync
from tools.perf.envsync import (
    MARKER_NAME,
    dependency_fingerprint,
    sync_host_venv,
    sync_vm_venv,
    venv_root_for,
    vm_requirement_specs,
)
from tools.perf.interpreters import Interpreter, discover_interpreters
from tools.perf.settings import Settings
from tools.perf.tasks import venv_sync as venv_sync_task

PYTHON_VERSION = "3.15.3"
BASIC_PACKAGE = "click"
DATACLASS_CLICK_PACKAGE = "dataclass-click"
PYTEST_COV_PACKAGE = "pytest-cov"
UVLOOP_PACKAGE = "uvloop"
HTTPTOOLS_PACKAGE = "httptools"


def _make_repo(root: Path) -> Path:
    req = root / "requirements.d"
    req.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (root / "requirements.txt").write_text(
        "-r requirements.d/full.txt\n", encoding="utf-8"
    )
    (req / "basic.txt").write_text(
        f"{BASIC_PACKAGE}\n# comment\n\n{DATACLASS_CLICK_PACKAGE}\n",
        encoding="utf-8",
    )
    (req / "standalone.txt").write_text(
        f"{UVLOOP_PACKAGE}>=0.23 ; sys_platform != 'win32'\n"
        f"{HTTPTOOLS_PACKAGE}>=0.9\n"
        "backports.zstd ; python_version<'3.14'\n",
        encoding="utf-8",
    )
    (req / "deploy.txt").write_text(
        f"asyncssh\n{DATACLASS_CLICK_PACKAGE}\n", encoding="utf-8"
    )
    (req / "test.txt").write_text(
        f"-r deploy.txt\n\npytest\n{PYTEST_COV_PACKAGE}\npytest-mock\nrequests\nicecream\n",
        encoding="utf-8",
    )
    (req / "full.txt").write_text(
        "-r basic.txt\n-r standalone.txt\n-r deploy.txt\n", encoding="utf-8"
    )
    return root


def _make_venv(root: Path, *, python_exists: bool = True) -> tuple[Path, Path]:
    (root / "bin").mkdir(parents=True)
    (root / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    python = root / "bin" / "python"
    if python_exists:
        python.write_text("#!/bin/sh\n", encoding="utf-8")
    return python, root


def _mock_runner(
    monkeypatch: pytest.MonkeyPatch,
    *,
    probe_results: list[tuple[int, str]],
    install_codes: list[int] | None = None,
) -> tuple[list[list[str]], list[list[str]]]:
    probes: list[list[str]] = []
    installs: list[list[str]] = []
    codes = list(install_codes or [])

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        if "-m" in argv and "pip" in argv:
            installs.append(argv)
            code = codes.pop(0) if codes else 0
            return SimpleNamespace(returncode=code, stdout="pip output")
        probes.append(argv)
        code, stdout = probe_results.pop(0)
        return SimpleNamespace(returncode=code, stdout=stdout)

    monkeypatch.setattr(envsync, "run_argv", fake_run_argv)
    return probes, installs


def test_dependency_fingerprint_tracks_changes(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    first = dependency_fingerprint(repo)
    assert first == dependency_fingerprint(repo)
    (repo / "requirements.d" / "basic.txt").write_text(
        "click\ndataclass-click\nchardet\n", encoding="utf-8"
    )
    assert dependency_fingerprint(repo) != first

    empty = tmp_path / "empty"
    empty.mkdir()
    assert dependency_fingerprint(empty) == dependency_fingerprint(empty)


def test_marker_roundtrip_and_invalid(tmp_path: Path) -> None:
    marker = tmp_path / MARKER_NAME
    envsync._write_marker(marker, "digest", PYTHON_VERSION)
    assert envsync._marker_matches(marker, "digest", PYTHON_VERSION)
    assert not envsync._marker_matches(marker, "other", PYTHON_VERSION)
    assert not envsync._marker_matches(
        tmp_path / "missing.json", "digest", PYTHON_VERSION
    )
    marker.write_text("not-json", encoding="utf-8")
    assert not envsync._marker_matches(marker, "digest", PYTHON_VERSION)


def test_venv_root_for_does_not_resolve_symlink(tmp_path: Path) -> None:
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    external = tmp_path / "external-python"
    external.write_text("#!/bin/sh\n", encoding="utf-8")
    link = venv / "bin" / "python"
    link.symlink_to(external)

    assert venv_root_for(link) == venv
    assert venv_root_for(tmp_path / "no-venv" / "bin" / "python") is None


def test_sync_host_venv_skips_when_marker_and_probe_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path / "repo")
    venv = tmp_path / "venv"
    python, _ = _make_venv(venv)
    digest = dependency_fingerprint(repo)
    envsync._write_marker(venv / MARKER_NAME, digest, PYTHON_VERSION)
    probes, installs = _mock_runner(monkeypatch, probe_results=[(0, "3.15.3\n")])

    sync_host_venv(python, repo_root=repo)

    assert len(probes) == 1
    assert installs == []


def test_sync_host_venv_installs_when_marker_stale_or_probe_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path / "repo")
    venv = tmp_path / "venv"
    python, _ = _make_venv(venv)
    probes, installs = _mock_runner(
        monkeypatch,
        probe_results=[(1, "ModuleNotFoundError\n"), (0, "3.15.3\n")],
    )

    sync_host_venv(python, repo_root=repo)

    assert len(probes) == 2
    assert len(installs) == 1
    argv = installs[0]
    assert argv[:5] == [str(python), "-m", "pip", "install", "-q"]
    assert argv[5:9] == ["-e", str(repo), "-r", str(repo / "requirements.d/full.txt")]
    assert argv[9:] == ["-r", str(repo / "requirements.d/test.txt")]
    marker = json.loads((venv / MARKER_NAME).read_text(encoding="utf-8"))
    assert marker["dependency_digest"] == dependency_fingerprint(repo)
    assert marker["python_version"] == PYTHON_VERSION

    envsync._write_marker(
        venv / MARKER_NAME, dependency_fingerprint(repo), PYTHON_VERSION
    )
    probes, installs = _mock_runner(
        monkeypatch,
        probe_results=[(1, "import failed"), (0, "3.15.3\n")],
    )
    sync_host_venv(python, repo_root=repo)
    assert len(probes) == 2
    assert len(installs) == 1


def test_sync_host_venv_failure_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path / "repo")
    venv = tmp_path / "venv"
    python, _ = _make_venv(venv)
    _mock_runner(
        monkeypatch,
        probe_results=[(1, "missing"), (0, "3.15.3\n")],
        install_codes=[1],
    )
    with pytest.raises(ToolError, match="host venv sync"):
        sync_host_venv(python, repo_root=repo)
    assert not (venv / MARKER_NAME).exists()

    _mock_runner(
        monkeypatch,
        probe_results=[(1, "missing"), (1, "still missing")],
        install_codes=[0],
    )
    with pytest.raises(ToolError, match="venv dependency check failed"):
        sync_host_venv(python, repo_root=repo)


def test_sync_host_venv_bare_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path / "repo")
    bare = tmp_path / "python"
    bare.write_text("#!/bin/sh\n", encoding="utf-8")
    _mock_runner(monkeypatch, probe_results=[(0, "3.15.3\n")])
    sync_host_venv(bare, repo_root=repo)

    _mock_runner(monkeypatch, probe_results=[(1, "missing module")])
    with pytest.raises(
        ToolError, match="install the missing project dependencies manually"
    ) as exc_info:
        sync_host_venv(bare, repo_root=repo)
    assert "does not modify non-venv environments" in str(exc_info.value)


def test_vm_requirement_specs_filters_optional_and_duplicates(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    specs = vm_requirement_specs(repo)
    names = {envsync._requirement_name(spec) for spec in specs}
    assert DATACLASS_CLICK_PACKAGE in names
    assert "backports.zstd" in names
    assert "asyncssh" in names
    assert PYTEST_COV_PACKAGE not in names
    assert UVLOOP_PACKAGE not in names
    assert HTTPTOOLS_PACKAGE not in names
    assert len(specs) == len(set(specs))


def test_sync_vm_venv_missing_and_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path / "repo")
    missing = tmp_path / "missing-venv"
    with pytest.raises(ToolError, match="venv missing"):
        sync_vm_venv(missing / "bin" / "python", missing, repo_root=repo)

    venv = tmp_path / "venv"
    python, _ = _make_venv(venv)
    envsync._write_marker(
        venv / MARKER_NAME, dependency_fingerprint(repo), PYTHON_VERSION
    )
    probes, installs = _mock_runner(monkeypatch, probe_results=[(0, "3.15.3\n")])
    sync_vm_venv(python, venv, repo_root=repo)
    assert len(probes) == 1
    assert installs == []


def test_sync_vm_venv_installs_filtered_dependencies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _make_repo(tmp_path / "repo")
    venv = tmp_path / "venv"
    python, _ = _make_venv(venv)
    probes, installs = _mock_runner(
        monkeypatch,
        probe_results=[(1, "missing"), (0, "3.15.3\n")],
        install_codes=[0, 1, 1],
    )
    sync_vm_venv(python, venv, repo_root=repo)
    assert len(probes) == 2
    main_install = installs[0]
    assert main_install[:5] == [str(python), "-m", "pip", "install", "-q"]
    assert main_install[5:7] == ["-e", str(repo)]
    names = {envsync._requirement_name(spec) for spec in main_install[7:]}
    assert DATACLASS_CLICK_PACKAGE in names
    assert PYTEST_COV_PACKAGE not in names
    assert UVLOOP_PACKAGE not in names
    assert HTTPTOOLS_PACKAGE not in names
    assert installs[1][-2:] == [UVLOOP_PACKAGE, HTTPTOOLS_PACKAGE]
    assert "--no-binary" in installs[2]
    assert "uvloop/httptools unavailable" in capsys.readouterr().err
    assert envsync._marker_matches(
        venv / MARKER_NAME, dependency_fingerprint(repo), PYTHON_VERSION
    )


def test_install_vm_optional_success_first_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    venv = tmp_path / "venv"
    python, _ = _make_venv(venv)
    calls: list[list[str]] = []

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(envsync, "run_argv", fake_run_argv)
    envsync._install_vm_optional(python, venv, None)
    assert len(calls) == 1


def test_cli_sync_host_interpreters_syncs_only_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = tmp_path / "python-available"
    available.write_text("#!/bin/sh\n", encoding="utf-8")
    missing = tmp_path / "python-missing"
    interpreters = [
        Interpreter(label="py314", path=available, available=True),
        Interpreter(label="py315", path=missing, available=False),
    ]
    synced: list[Path] = []

    def fake_sync(
        python: Path, *, repo_root: Path, env: dict[str, str] | None = None
    ) -> None:
        synced.append(python)

    monkeypatch.setattr(cli_module, "sync_host_venv", fake_sync)
    cli_module._sync_host_interpreters(interpreters)
    assert synced == [available]


def test_discover_interpreters_rejects_unknown_label() -> None:
    settings = cast(
        Settings,
        SimpleNamespace(python_314="", python_315="", python_315t=""),
    )
    with pytest.raises(ToolError, match="unknown interpreter label"):
        discover_interpreters(settings, ("unknown",))


def test_preflight_syncs_after_discovery_and_prints_sleep_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = cast(Settings, SimpleNamespace(vm_name="vm"))
    interpreter = Interpreter(label="py315", path=tmp_path / "python", available=True)
    calls: list[str] = []

    def fake_discover(*args: Any, **kwargs: Any) -> list[Interpreter]:
        calls.append("discover")
        return [interpreter]

    def fake_sync(items: Any) -> None:
        calls.append("sync")
        assert list(items) == [interpreter]

    monkeypatch.setattr(Settings, "load", lambda: settings)
    monkeypatch.setattr(cli_module, "_sync_host_interpreters", fake_sync)
    monkeypatch.setattr(cli_module, "discover_interpreters", fake_discover)
    monkeypatch.setattr(cli_module, "resolve_loadgen", lambda *a, **k: "driver")
    monkeypatch.setattr(cli_module, "vm_instance", lambda *a, **k: None)
    monkeypatch.setattr(sys, "platform", "darwin")
    result = CliRunner().invoke(cli_module.cli, ["preflight"])
    assert result.exit_code == 0
    assert calls == ["discover", "sync"]
    assert "sleep guard: caffeinate -dims" in result.output
    assert "connected to an external display" in result.output
    meta = interpreter.to_meta()
    assert meta["label"] == interpreter.label
    assert meta["path"] == str(interpreter.path)
    assert meta["available"] is interpreter.available


def test_measurement_commands_sync_after_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = cast(
        Settings,
        SimpleNamespace(
            fixtures_dir=tmp_path / "fixtures",
            loadgen="driver",
            duration=1.0,
            repeats=1,
            warmup=0,
            concurrencies=(1,),
            cooldown=0.0,
        ),
    )
    interpreter = Interpreter(label="py315", path=tmp_path / "python", available=True)
    calls: list[str] = []

    def fake_discover(*args: Any, **kwargs: Any) -> list[Interpreter]:
        calls.append("discover")
        return [interpreter]

    def fake_sync(interpreters: Any) -> None:
        calls.append("sync")
        assert list(interpreters) == [interpreter]
        raise ToolError("stop after sync")

    monkeypatch.setattr(Settings, "load", lambda: settings)
    monkeypatch.setattr(cli_module, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "create_run_dir", lambda *a, **k: tmp_path / "run")
    monkeypatch.setattr(
        cli_module, "validate_driver_only_loadgen", lambda *a, **k: None
    )
    monkeypatch.setattr(cli_module, "discover_interpreters", fake_discover)
    monkeypatch.setattr(cli_module, "_sync_host_interpreters", fake_sync)
    monkeypatch.setattr(awake_module, "keep_awake", lambda: nullcontext())

    commands = (
        ["bench", "--quick"],
        ["compat"],
        ["profile", "-p", "py315"],
        ["micro", "-p", "py315"],
        ["inproc", "-p", "py315"],
    )
    for args in commands:
        calls.clear()
        result = CliRunner().invoke(cli_module.cli, args)
        assert result.exit_code != 0, args
        assert isinstance(result.exception, ToolError), args
        assert calls == ["discover", "sync"], args


def test_venv_sync_task_main(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert venv_sync_task.main([]) == 2
    assert "usage:" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", ["venv_sync"])
    assert venv_sync_task.main() == 2
    capsys.readouterr()

    calls: list[tuple[Path, Path, Path]] = []

    def fake_sync(python: Path, venv: Path, *, repo_root: Path) -> None:
        calls.append((python, venv, repo_root))

    monkeypatch.setattr(venv_sync_task, "sync_vm_venv", fake_sync)
    assert venv_sync_task.main(["py1", "venv1", "py2", "venv2"]) == 0
    assert "VENV_SYNC_OK" in capsys.readouterr().out
    assert calls == [
        (Path("py1"), Path("venv1"), Path.cwd()),
        (Path("py2"), Path("venv2"), Path.cwd()),
    ]

    def failing_sync(python: Path, venv: Path, *, repo_root: Path) -> None:
        raise ToolError("sync broke")

    monkeypatch.setattr(venv_sync_task, "sync_vm_venv", failing_sync)
    assert venv_sync_task.main(["py1", "venv1"]) == 1
    assert "sync broke" in capsys.readouterr().err
