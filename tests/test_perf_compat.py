from __future__ import annotations

import http.client
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from asgi_webdav.runtime import RuntimeInfo, is_gil_reopened, parse_runtime_log
from tools.perf import cli as cli_module
from tools.perf import compat as compat_module
from tools.perf import interpreters as interpreters_module
from tools.perf.bench import BenchContext
from tools.perf.compat import (
    ACCEPT_ENCODING_HEADER,
    CONTENT_LENGTH_HEADER,
    IDENTITY_ENCODING,
    PUT_4K_BODY,
    PUT_STRESS_BODY,
    ResourceContentResult,
    verify_resource_content,
    write_compat_summary,
)
from tools.perf.interpreters import (
    _PROBE_SCRIPT,
    GIL_REOPENED_MARKER,
    PROBE_IMPORTS,
    Interpreter,
    probe_interpreter,
)
from tools.perf.logs import compress_log
from tools.perf.server import (
    ALLOW_HEADER,
    DAV_CLASS_READ_ONLY,
    DAV_HEADER,
    OPTIONS_METHOD,
    _probe_ready,
)
from tools.perf.settings import Settings

LABEL = "py315"
PYTHON_VERSION = "3.15.3"
RESOURCE_PATH = "/fs/x"
EXPECTED_PAYLOAD = b"payload"
EXPECTED_BODY = b"good"
MISMATCH_HEADER_LENGTH = "4"
MISMATCH_BODY = b"xxxx"
BAD_CONTENT_LENGTH = 1
FAKE_PORT = 12345
HTTP_OK = 200
HTTP_ERROR = 500
SMOKE_REQUESTS = 10
WORKLOAD_PUT_4K = "put-4k"
WORKLOAD_PUT_STRESS = "put-stress"
PROBE_OUTPUT = {
    "version": PYTHON_VERSION,
    "free_threaded": True,
    "gil_enabled_before_imports": False,
    "gil_enabled": True,
    "aiofiles": True,
    "uvloop": True,
    "httptools": True,
    "uvicorn": True,
    "profiling_sampling": True,
    "bonsai": True,
}
SERVER_RUNTIME = RuntimeInfo(
    python=PYTHON_VERSION,
    free_threaded=False,
    gil_enabled=True,
)
SERVER_RUNTIME_LINE = f"INFO asgi_webdav.runtime {SERVER_RUNTIME.to_log_line()}"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        python_314="",
        python_315="",
        python_315t="",
        loadgen="auto",
        duration=1.0,
        repeats=1,
        warmup=0,
        concurrencies=(1,),
        cooldown=0.0,
        fixtures_dir=tmp_path / "fixtures",
        log_dir=tmp_path / "logs",
        sampling_rate="10khz",
        profile_duration=1.0,
        vm_name="vm",
        vm_template="template",
        vm_disk=1,
        apt_mirror="",
    )


def _interp(
    *, free_threaded: bool = False, gil_enabled: bool | None = True
) -> Interpreter:
    return Interpreter(
        label=LABEL,
        path=Path(sys.executable),
        available=True,
        version=PYTHON_VERSION,
        free_threaded=free_threaded,
        gil_enabled=gil_enabled,
    )


def _fake_probe_result(data: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(returncode=0, stdout=json.dumps(data) + "\n")


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = HTTP_OK,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.body = body

    def getheader(self, name: str) -> str | None:
        return self.headers.get(name)

    def read(self) -> bytes:
        return self.body


class _FakeConnection:
    def __init__(
        self,
        response: _FakeResponse | None = None,
        error: Exception | None = None,
    ) -> None:
        self.response = response or _FakeResponse()
        self.error = error
        self.requested: tuple[str, str, dict[str, str] | None] | None = None
        self.closed = False

    def request(
        self, method: str, path: str, headers: dict[str, str] | None = None
    ) -> None:
        self.requested = (method, path, headers)

    def getresponse(self) -> _FakeResponse:
        if self.error is not None:
            raise self.error
        return self.response

    def close(self) -> None:
        self.closed = True


def test_probe_script_imports_optional_stack_before_gil_read() -> None:
    before_read = _PROBE_SCRIPT.index('data["gil_enabled_before_imports"]')
    import_loop = _PROBE_SCRIPT.index("for name in")
    final_read = _PROBE_SCRIPT.index('data["gil_enabled"] = sys._is_gil_enabled()')
    assert before_read < import_loop < final_read
    for name in PROBE_IMPORTS:
        assert repr(name) in _PROBE_SCRIPT


def test_probe_script_checks_bonsai_without_import() -> None:
    assert "bonsai" not in PROBE_IMPORTS
    assert 'find_spec("bonsai")' in _PROBE_SCRIPT


def test_probe_interpreter_parses_gil_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        interpreters_module,
        "run_argv",
        lambda *args, **kwargs: _fake_probe_result(PROBE_OUTPUT),
    )
    interp = probe_interpreter(LABEL, sys.executable)
    assert interp.available is True
    assert interp.version == PYTHON_VERSION
    assert interp.free_threaded is True
    assert interp.gil_enabled is True
    assert interp.gil_enabled_before_imports is False
    assert interp.gil_reopened is True
    assert interp.bonsai is True
    meta = interp.to_meta()
    assert meta["gil_reopened"] is True
    assert meta["gil_enabled_before_imports"] is False
    assert meta["bonsai"] is True


def test_probe_interpreter_accepts_old_probe_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_output = {
        "version": PYTHON_VERSION,
        "free_threaded": False,
        "gil_enabled": True,
        "uvloop": True,
        "httptools": True,
        "profiling_sampling": True,
    }
    monkeypatch.setattr(
        interpreters_module,
        "run_argv",
        lambda *args, **kwargs: _fake_probe_result(old_output),
    )
    interp = probe_interpreter(LABEL, sys.executable)
    assert interp.gil_enabled is True
    assert interp.gil_enabled_before_imports is None
    assert interp.gil_reopened is False
    assert interp.bonsai is False


def test_probe_interpreter_real_interpreter() -> None:
    interp = probe_interpreter("current", sys.executable)
    assert interp.available is True
    assert interp.version != ""
    assert interp.gil_enabled is None or isinstance(interp.gil_enabled, bool)
    assert interp.gil_enabled_before_imports is None or isinstance(
        interp.gil_enabled_before_imports, bool
    )
    assert isinstance(interp.gil_reopened, bool)
    assert interp.gil_reopened is is_gil_reopened(
        interp.free_threaded, interp.gil_enabled
    )
    assert isinstance(interp.bonsai, bool)
    assert isinstance(interp.uvloop, bool)
    assert isinstance(interp.httptools, bool)
    assert isinstance(interp.profiling_pkg, bool)


def test_parse_runtime_log() -> None:
    assert parse_runtime_log(f"prefix {SERVER_RUNTIME_LINE}\n") == SERVER_RUNTIME
    assert parse_runtime_log("no runtime line\n") is None
    none_info = RuntimeInfo(PYTHON_VERSION, False, None)
    assert parse_runtime_log(none_info.to_log_line()) == none_info


def test_verify_resource_content_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = EXPECTED_PAYLOAD
    connection = _FakeConnection(
        _FakeResponse(
            headers={CONTENT_LENGTH_HEADER: str(len(expected))},
            body=expected,
        )
    )
    monkeypatch.setattr(
        http.client,
        "HTTPConnection",
        lambda *args, **kwargs: connection,
    )
    result = verify_resource_content(FAKE_PORT, RESOURCE_PATH, expected)
    assert result == ResourceContentResult(
        content_verified=True,
        content_length=len(expected),
    )
    assert result.to_meta() == {
        "content_verified": True,
        "content_length": len(expected),
    }
    assert connection.requested is not None
    method, path, headers = connection.requested
    assert method == "GET"
    assert path == RESOURCE_PATH
    assert headers is not None
    assert headers[ACCEPT_ENCODING_HEADER] == IDENTITY_ENCODING
    assert connection.closed is True


@pytest.mark.parametrize(
    "response,expected_content_length,expected_fragment",
    [
        (_FakeResponse(status=HTTP_ERROR, headers={}), None, "status="),
        (
            _FakeResponse(
                headers={CONTENT_LENGTH_HEADER: str(BAD_CONTENT_LENGTH)},
                body=b"x",
            ),
            BAD_CONTENT_LENGTH,
            "content-length mismatch",
        ),
        (
            _FakeResponse(
                headers={CONTENT_LENGTH_HEADER: MISMATCH_HEADER_LENGTH},
                body=MISMATCH_BODY,
            ),
            len(MISMATCH_BODY),
            "content mismatch",
        ),
    ],
)
def test_verify_resource_content_failures(
    monkeypatch: pytest.MonkeyPatch,
    response: _FakeResponse,
    expected_content_length: int | None,
    expected_fragment: str,
) -> None:
    connection = _FakeConnection(response)
    monkeypatch.setattr(
        http.client,
        "HTTPConnection",
        lambda *args, **kwargs: connection,
    )
    result = verify_resource_content(FAKE_PORT, RESOURCE_PATH, EXPECTED_BODY)
    assert result.content_verified is False
    assert result.content_length == expected_content_length
    assert result.content_error is not None
    assert expected_fragment in result.content_error


def test_verify_resource_content_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(error=OSError("refused"))
    monkeypatch.setattr(
        http.client,
        "HTTPConnection",
        lambda *args, **kwargs: connection,
    )
    result = verify_resource_content(FAKE_PORT, RESOURCE_PATH, EXPECTED_BODY)
    assert result.content_verified is False
    assert result.content_error is not None
    assert "request failed" in result.content_error
    assert connection.closed is True


def test_verify_resource_content_constructor_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_connection(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("bad port")

    monkeypatch.setattr(
        http.client,
        "HTTPConnection",
        failing_connection,
    )
    result = verify_resource_content(FAKE_PORT, RESOURCE_PATH, EXPECTED_BODY)
    assert result.content_verified is False
    assert result.content_error is not None
    assert "request failed" in result.content_error


@pytest.mark.parametrize(
    "response,expected",
    [
        (
            _FakeResponse(
                headers={
                    DAV_HEADER: f"{DAV_CLASS_READ_ONLY}, 2",
                    ALLOW_HEADER: f"{OPTIONS_METHOD}, GET",
                }
            ),
            True,
        ),
        (
            _FakeResponse(
                status=HTTP_ERROR,
                headers={
                    DAV_HEADER: DAV_CLASS_READ_ONLY,
                    ALLOW_HEADER: OPTIONS_METHOD,
                },
            ),
            False,
        ),
        (_FakeResponse(headers={ALLOW_HEADER: OPTIONS_METHOD}), False),
        (
            _FakeResponse(headers={DAV_HEADER: "2", ALLOW_HEADER: OPTIONS_METHOD}),
            False,
        ),
        (_FakeResponse(headers={DAV_HEADER: DAV_CLASS_READ_ONLY}), False),
        (
            _FakeResponse(
                headers={DAV_HEADER: DAV_CLASS_READ_ONLY, ALLOW_HEADER: "GET"}
            ),
            False,
        ),
        (
            _FakeResponse(
                headers={
                    DAV_HEADER: DAV_CLASS_READ_ONLY,
                    ALLOW_HEADER: OPTIONS_METHOD,
                },
                body=b"x",
            ),
            False,
        ),
    ],
)
def test_probe_ready_validation(
    monkeypatch: pytest.MonkeyPatch, response: _FakeResponse, expected: bool
) -> None:
    connection = _FakeConnection(response)
    monkeypatch.setattr(
        http.client,
        "HTTPConnection",
        lambda *args, **kwargs: connection,
    )
    assert _probe_ready(FAKE_PORT) is expected
    assert connection.closed is True


def test_probe_ready_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _FakeConnection(error=OSError("refused"))
    monkeypatch.setattr(
        http.client,
        "HTTPConnection",
        lambda *args, **kwargs: connection,
    )
    assert _probe_ready(FAKE_PORT) is False


def test_probe_ready_constructor_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_connection(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("bad port")

    monkeypatch.setattr(
        http.client,
        "HTTPConnection",
        failing_connection,
    )
    assert _probe_ready(FAKE_PORT) is False


class _FakeServer:
    port = FAKE_PORT

    def __init__(
        self,
        interp: Any,
        config_path: Path,
        log_path: Path,
        *,
        runtime_line: str | None = SERVER_RUNTIME_LINE,
        compress_on_stop: bool = True,
    ) -> None:
        self.log_path = log_path
        self._compress_on_stop = compress_on_stop
        if runtime_line is not None:
            log_path.write_text(runtime_line + "\n", encoding="utf-8")
        else:
            log_path.write_text("", encoding="utf-8")

    def wait_ready(self) -> bool:
        return True

    def stop(self) -> None:
        if self._compress_on_stop:
            compress_log(self.log_path)


def _fake_server_factory(
    *,
    runtime_line: str | None = SERVER_RUNTIME_LINE,
    compress_on_stop: bool = True,
) -> Any:
    def factory(interp: Any, config_path: Path, log_path: Path) -> _FakeServer:
        return _FakeServer(
            interp,
            config_path,
            log_path,
            runtime_line=runtime_line,
            compress_on_stop=compress_on_stop,
        )

    return factory


def _raw_smoke(status_counts: dict[str, int] | None = None) -> dict[str, Any]:
    return {
        "requests": SMOKE_REQUESTS,
        "errors": 0,
        "status_counts": status_counts or {"2xx": SMOKE_REQUESTS},
    }


def _content_ok(port: int, path: str, expected: bytes) -> ResourceContentResult:
    return ResourceContentResult(
        content_verified=True,
        content_length=len(expected),
    )


def _content_failed(port: int, path: str, expected: bytes) -> ResourceContentResult:
    return ResourceContentResult(
        content_verified=False,
        content_length=0,
        content_error="content mismatch",
    )


def test_compat_smoke_verifies_put_content_and_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compat_module, "ServerHandle", _fake_server_factory())
    monkeypatch.setattr(
        compat_module,
        "run_driver_load",
        lambda *args, **kwargs: _raw_smoke(),
    )
    monkeypatch.setattr(
        compat_module,
        "verify_resource_content",
        _content_ok,
    )
    ctx = BenchContext(_settings(tmp_path), tmp_path, "driver", [])
    results = compat_module.compat_smoke(
        ctx, _interp(free_threaded=False, gil_enabled=True), per_workload=0.01
    )
    assert results[WORKLOAD_PUT_4K]["content_verified"] is True
    assert results[WORKLOAD_PUT_4K]["content_length"] == len(PUT_4K_BODY)
    assert results[WORKLOAD_PUT_STRESS]["content_verified"] is True
    assert results[WORKLOAD_PUT_STRESS]["content_length"] == len(PUT_STRESS_BODY)
    assert results["server_runtime"] == SERVER_RUNTIME.to_meta()
    assert results[WORKLOAD_PUT_4K]["errors"] == 0
    log_path = ctx.run_dir / f"compat-server-{LABEL}.log"
    assert not log_path.exists()
    assert log_path.with_name(f"{log_path.name}.gz").exists()


def test_compat_smoke_handles_missing_runtime_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        compat_module,
        "ServerHandle",
        _fake_server_factory(runtime_line=None),
    )
    monkeypatch.setattr(
        compat_module,
        "run_driver_load",
        lambda *args, **kwargs: _raw_smoke(),
    )
    monkeypatch.setattr(
        compat_module,
        "verify_resource_content",
        _content_ok,
    )
    ctx = BenchContext(_settings(tmp_path), tmp_path, "driver", [])
    results = compat_module.compat_smoke(
        ctx, _interp(free_threaded=False, gil_enabled=True), per_workload=0.01
    )
    assert results["server_runtime"] is None
    assert results[WORKLOAD_PUT_4K]["errors"] == 0


def test_compat_smoke_records_content_and_runtime_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mismatch_runtime = RuntimeInfo(
        python=PYTHON_VERSION,
        free_threaded=False,
        gil_enabled=False,
    )
    monkeypatch.setattr(
        compat_module,
        "ServerHandle",
        _fake_server_factory(runtime_line=mismatch_runtime.to_log_line()),
    )
    monkeypatch.setattr(
        compat_module,
        "run_driver_load",
        lambda *args, **kwargs: _raw_smoke(
            status_counts={"2xx": SMOKE_REQUESTS, "3xx": 1}
        ),
    )
    monkeypatch.setattr(
        compat_module,
        "verify_resource_content",
        _content_failed,
    )
    ctx = BenchContext(_settings(tmp_path), tmp_path, "driver", [])
    results = compat_module.compat_smoke(
        ctx, _interp(free_threaded=False, gil_enabled=True), per_workload=0.01
    )
    assert results[WORKLOAD_PUT_4K]["content_verified"] is False
    assert results[WORKLOAD_PUT_4K]["errors"] == 1
    assert "status_error" in results[WORKLOAD_PUT_4K]
    assert results["server_runtime"]["errors"] == 1
    error = results["server_runtime"]["error"]
    assert "server" in error
    assert "probe" in error
    assert "gil_enabled=False" in error
    assert "gil_enabled=True" in error


def test_compat_smoke_ignores_free_threaded_only_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = RuntimeInfo(
        python=PYTHON_VERSION,
        free_threaded=True,
        gil_enabled=True,
    )
    monkeypatch.setattr(
        compat_module,
        "ServerHandle",
        _fake_server_factory(runtime_line=runtime.to_log_line()),
    )
    monkeypatch.setattr(
        compat_module,
        "run_driver_load",
        lambda *args, **kwargs: _raw_smoke(),
    )
    monkeypatch.setattr(
        compat_module,
        "verify_resource_content",
        _content_ok,
    )
    ctx = BenchContext(_settings(tmp_path), tmp_path, "driver", [])
    results = compat_module.compat_smoke(
        ctx, _interp(free_threaded=False, gil_enabled=True), per_workload=0.01
    )
    assert results["server_runtime"]["free_threaded"] is True
    assert "errors" not in results["server_runtime"]
    assert "error" not in results["server_runtime"]


def test_compat_smoke_content_failure_without_status_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compat_module, "ServerHandle", _fake_server_factory())
    monkeypatch.setattr(
        compat_module,
        "run_driver_load",
        lambda *args, **kwargs: _raw_smoke(),
    )
    monkeypatch.setattr(
        compat_module,
        "verify_resource_content",
        _content_failed,
    )
    ctx = BenchContext(_settings(tmp_path), tmp_path, "driver", [])
    results = compat_module.compat_smoke(
        ctx, _interp(free_threaded=False, gil_enabled=True), per_workload=0.01
    )
    assert results[WORKLOAD_PUT_4K]["content_verified"] is False
    assert results[WORKLOAD_PUT_4K]["errors"] == 1
    assert "status_error" not in results[WORKLOAD_PUT_4K]


def test_write_compat_summary_marks_gil_reopened(tmp_path: Path) -> None:
    entries = {
        "py315t": {
            "probe": {
                "free_threaded": True,
                "gil_enabled": True,
                "gil_reopened": True,
            },
            "smoke": {"event_loop": "uvloop"},
        },
        "legacy": {
            "probe": {"free_threaded": True, "gil_enabled": True},
            "smoke": {"event_loop": "asyncio"},
        },
        "py315": {
            "probe": {"free_threaded": False, "gil_enabled": True},
            "smoke": {"event_loop": "uvloop"},
        },
    }
    write_compat_summary(tmp_path, entries)
    summary = (tmp_path / "compat" / "summary.md").read_text(encoding="utf-8")
    rows = {line.split("|")[1].strip(): line for line in summary.splitlines()[2:]}
    assert GIL_REOPENED_MARKER in rows["py315t"]
    assert GIL_REOPENED_MARKER in rows["legacy"]
    assert GIL_REOPENED_MARKER not in rows["py315"]


def test_preflight_marks_gil_reopened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interp = _interp(free_threaded=True, gil_enabled=True)
    monkeypatch.setattr(Settings, "load", lambda: _settings(tmp_path))
    monkeypatch.setattr(
        cli_module,
        "discover_interpreters",
        lambda settings, labels: [interp],
    )
    monkeypatch.setattr(
        cli_module, "_sync_host_interpreters", lambda interpreters: None
    )
    monkeypatch.setattr(cli_module, "vm_instance", lambda *args, **kwargs: None)
    result = CliRunner().invoke(cli_module.cli, ["preflight", "-p", LABEL])
    assert result.exit_code == 0
    assert GIL_REOPENED_MARKER in result.output
