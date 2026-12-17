from __future__ import annotations

import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from tools.common.error import ToolError
from tools.perf import bench as bench_module
from tools.perf import cli as cli_module
from tools.perf import loadgen
from tools.perf.bench import BenchContext, BenchSample, bench_one_combo
from tools.perf.loadgen import (
    normalize_loadgen_output,
    run_driver_load,
    validate_driver_only_loadgen,
)
from tools.perf.settings import Settings
from tools.perf.summary import load_summary, write_bench_summary
from tools.perf.tasks import bench_one as bench_one_task
from tools.perf.workloads import WORKLOAD_TABLE, Workload


def _settings(loadgen: str = "auto") -> Settings:
    return Settings(
        python_314="",
        python_315="",
        python_315t="",
        loadgen=loadgen,
        duration=1.0,
        repeats=1,
        warmup=0,
        concurrencies=(1,),
        cooldown=0.0,
        fixtures_dir=Path("output/perf/fixtures"),
        log_dir=Path("output/perf"),
        sampling_rate="10khz",
        profile_duration=1.0,
        vm_name="vm",
        vm_template="template",
        vm_disk=1,
        apt_mirror="",
    )


class _Interp:
    label = "py315"


class _Server:
    port = 8765

    def __init__(self, cpu_values: list[float]) -> None:
        self._cpu_values = iter(cpu_values)

    def cpu_seconds(self) -> float:
        return next(self._cpu_values)


def _raw(
    rps: float,
    lat_p50: float,
    lat_p99: float,
    *,
    first_byte: float = 1.5,
    mismatches: int = 0,
) -> dict[str, Any]:
    return {
        "rps": rps,
        "lat_ms_p50": lat_p50,
        "lat_ms_p99": lat_p99,
        "requests": 10,
        "errors": 0,
        "duration": 1.0,
        "first_byte_ms_p50": first_byte,
        "first_byte_ms_p99": first_byte + 1.0,
        "first_body_ms_p50": first_byte + 2.0,
        "first_body_ms_p99": first_byte + 3.0,
        "decodable_ms_p50": None,
        "decodable_ms_p99": None,
        "mismatches": mismatches,
    }


def test_warmup_repeats_and_field_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def loader(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(1)
        index = len(calls)
        if index == 1:
            return _raw(100.0, 999.0, 999.0, mismatches=9)
        if index == 2:
            return _raw(10.0, 11.0, 12.0)
        return _raw(30.0, 33.0, 34.0)

    monkeypatch.setattr(bench_module, "run_driver_load", loader)
    ctx = BenchContext(_settings(), tmp_path, "driver", [])
    workload = Workload("unit", "GET", "/")
    sample = bench_one_combo(
        ctx,
        _Interp(),  # type: ignore[arg-type]
        _Server([10.0, 12.0]),  # type: ignore[arg-type]
        workload,
        1,
        "base",
        duration=1.0,
        repeats=2,
        warmup=1,
    )
    assert len(calls) == 3
    assert sample.rps == 20.0
    assert sample.lat_ms_p50 == 11.0
    assert sample.first_byte_ms_p50 == 1.5
    assert sample.decodable_ms_p50 is None
    assert sample.mismatches == 0
    combo_dir = tmp_path / "bench" / "py315" / "base" / "unit" / "c1"
    assert (combo_dir / "raw-warm-0.json").exists()
    assert (combo_dir / "raw-0.json").exists()
    assert (combo_dir / "raw-1.json").exists()
    assert not (combo_dir / "raw-warm-1.json").exists()


def test_driver_only_forces_driver_and_records_actual_loadgen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def driver_loader(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("driver")
        return _raw(1.0, 1.0, 1.0)

    def oha_loader(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("oha")
        return _raw(1.0, 1.0, 1.0)

    monkeypatch.setattr(bench_module, "run_driver_load", driver_loader)
    monkeypatch.setattr(bench_module, "run_oha_load", oha_loader)
    ctx = BenchContext(_settings(), tmp_path, "oha", [])
    sample = bench_one_combo(
        ctx,
        _Interp(),  # type: ignore[arg-type]
        _Server([0.0, 0.0]),  # type: ignore[arg-type]
        WORKLOAD_TABLE["get-64m-text-gzip"],
        1,
        "base",
        duration=1.0,
        repeats=1,
        warmup=0,
    )
    assert calls == ["driver"]
    assert sample.loadgen == "driver"


def test_bench_sample_null_round_trip_and_legacy_defaults() -> None:
    sample = BenchSample(
        "py315",
        "base",
        "unit",
        1,
        1.0,
        None,
        None,
        1,
        0,
        1.0,
        2.0,
        "driver",
    )
    assert sample.first_byte_ms_p50 is None
    assert sample.mismatches == 0
    data = sample.to_dict()
    assert data["lat_ms_p50"] is None
    assert data["first_byte_ms_p50"] is None
    restored = BenchSample.from_dict(data)
    assert restored.lat_ms_p50 is None
    assert restored.first_byte_ms_p50 is None

    legacy = dict(data)
    for key in (
        "first_byte_ms_p50",
        "first_byte_ms_p99",
        "first_body_ms_p50",
        "first_body_ms_p99",
        "decodable_ms_p50",
        "decodable_ms_p99",
        "mismatches",
    ):
        legacy.pop(key)
    legacy_sample = BenchSample.from_dict(legacy)
    assert legacy_sample.first_body_ms_p50 is None
    assert legacy_sample.mismatches == 0


def test_write_bench_summary_keeps_null_metrics_blank(tmp_path: Path) -> None:
    sample = BenchSample(
        "py315",
        "base",
        "unit",
        1,
        1.0,
        None,
        None,
        1,
        0,
        1.0,
        2.0,
        "driver",
    )
    write_bench_summary(tmp_path, [sample])
    text = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "n/a" in text
    loaded = load_summary(tmp_path)
    assert loaded[0].lat_ms_p99 is None
    assert loaded[0].first_byte_ms_p50 is None


def test_driver_only_preflight_precedence() -> None:
    workload = WORKLOAD_TABLE["get-64m-text-gzip"]
    with pytest.raises(ToolError):
        validate_driver_only_loadgen(_settings("oha"), "auto", [workload])
    with pytest.raises(ToolError):
        validate_driver_only_loadgen(_settings("driver"), "oha", [workload])
    validate_driver_only_loadgen(_settings("oha"), "driver", [workload])


def test_oha_missing_percentiles_become_null() -> None:
    normalized = normalize_loadgen_output(
        {
            "summary": {"requestsPerSec": 1.0, "total": 1.0},
            "statusCodeDistribution": {"200": 1},
        },
        "oha",
    )
    assert normalized["lat_ms_p50"] is None
    assert normalized["lat_ms_p99"] is None


def test_run_driver_load_forwards_compression_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[list[str]] = []

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        captured.append(argv)
        return SimpleNamespace(returncode=0, stdout='{"rps": 1.0}')

    monkeypatch.setattr(loadgen, "run_argv", fake_run_argv)
    workload = Workload(
        "compression",
        "GET",
        "/fs/4k.txt",
        accept_encoding="gzip",
        expected_status=200,
        expected_content_encoding="gzip",
        decode_probe_every=5,
        driver_only=True,
    )
    run_driver_load(workload, 1, 1, duration=1.0, count=None)
    argv = captured[0]
    assert "--accept-encoding" in argv
    assert "gzip" in argv
    assert "--expect-status" in argv
    assert "--expect-content-encoding" in argv
    assert "--decode-probe-every" in argv


def test_bench_cli_rejects_oha_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    side_effects: list[str] = []
    monkeypatch.setattr(Settings, "load", lambda: _settings("auto"))
    monkeypatch.setattr(
        cli_module,
        "ensure_fixtures",
        lambda *args, **kwargs: side_effects.append("fixtures"),
    )

    def create_run_dir_stub(*args: Any, **kwargs: Any) -> Path:
        side_effects.append("run")
        return tmp_path

    monkeypatch.setattr(cli_module, "create_run_dir", create_run_dir_stub)
    result = CliRunner().invoke(
        cli_module.cli,
        ["bench", "-w", "get-64m-text-gzip", "--loadgen", "oha"],
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    assert side_effects == []


def test_stall_detection_reads_compressed_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "server-py315-stall.log.gz"
    archive.write_bytes(gzip.compress(b"took 0.250 seconds\ntook 0.010 seconds\n"))

    class FakeServer:
        def __init__(
            self,
            interp: Any,
            config_path: Path,
            log_path: Path,
            *,
            env_extra: dict[str, str] | None = None,
        ) -> None:
            self.port = 1234

        def wait_ready(self) -> bool:
            return True

        def stop(self) -> None:
            pass

    monkeypatch.setattr(bench_module, "ServerHandle", FakeServer)
    monkeypatch.setattr(bench_module, "run_driver_load", lambda *a, **k: {})
    ctx = BenchContext(_settings(), tmp_path, "driver", [])
    bench_module.run_stall_detection(
        ctx,
        SimpleNamespace(label="py315"),  # type: ignore[arg-type]
        duration=1.0,
    )
    data = json.loads((tmp_path / "stall-py315.json").read_text(encoding="utf-8"))
    assert data["slow_callbacks"] == 2
    assert data["worst_callback_s"] == 0.25
    assert data["verdict"] == "blocking calls suspected"


def _sample(label: str) -> BenchSample:
    return BenchSample(
        label,
        "base",
        "unit",
        1,
        1.0,
        None,
        None,
        1,
        0,
        1.0,
        0.0,
        "driver",
    )


def _patch_bench_one(
    monkeypatch: pytest.MonkeyPatch,
    *,
    free_threaded: bool = False,
    jit_build: bool = False,
    nojit_available: bool = True,
    produce_samples: bool = True,
) -> list[tuple[str, dict[str, str] | None]]:
    probe_calls: list[tuple[str, dict[str, str] | None]] = []

    def fake_probe(
        label: str, path: str, *, env_extra: dict[str, str] | None = None
    ) -> Any:
        probe_calls.append((label, env_extra))
        if label.endswith("-nojit"):
            return SimpleNamespace(
                available=nojit_available,
                label=label,
                free_threaded=True,
                jit_build=False,
                reason="nojit missing",
            )
        return SimpleNamespace(
            available=True,
            label=label,
            free_threaded=free_threaded,
            jit_build=jit_build,
            reason="",
        )

    def fake_run(ctx: BenchContext, interp: Any, *args: Any, **kwargs: Any) -> None:
        if not produce_samples:
            return
        workloads = kwargs["workloads"]
        concurrencies = kwargs["concurrencies"]
        total = len(workloads) * len(concurrencies)
        ctx.samples.extend(_sample(str(interp.label)) for _ in range(total))

    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(bench_one_task, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(bench_one_task, "probe_interpreter", fake_probe)
    monkeypatch.setattr(bench_one_task, "run_bench_for_interpreter", fake_run)
    return probe_calls


def test_bench_one_quick_requires_complete_samples(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert bench_one_task.main(["bench_one"]) == 2
    capsys.readouterr()

    _patch_bench_one(monkeypatch)
    assert (
        bench_one_task.main(["bench_one", "venv-py315", "py315-lima", "--quick"]) == 0
    )
    assert "samples written" in capsys.readouterr().out

    _patch_bench_one(monkeypatch, produce_samples=False)
    assert (
        bench_one_task.main(["bench_one", "venv-py315", "py315-lima", "--quick"]) == 1
    )
    assert "incomplete matrix" in capsys.readouterr().out


def test_bench_one_jit_requires_nojit_control_samples(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    probe_calls = _patch_bench_one(monkeypatch, free_threaded=True, jit_build=True)
    assert bench_one_task.main(["bench_one", "venv-py315tjit", "py315tjit-lima"]) == 0
    assert len(probe_calls) == 2
    assert probe_calls[1] == ("py315tjit-lima-nojit", {"PYTHON_JIT": "0"})
    capsys.readouterr()

    _patch_bench_one(
        monkeypatch,
        free_threaded=True,
        jit_build=True,
        nojit_available=False,
    )
    assert bench_one_task.main(["bench_one", "venv-py315tjit", "py315tjit-lima"]) == 1
    output = capsys.readouterr().out
    assert "nojit probe failed" in output
    assert "incomplete matrix" in output


def test_bench_one_unavailable_interpreter(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_probe(
        label: str, path: str, *, env_extra: dict[str, str] | None = None
    ) -> Any:
        return SimpleNamespace(available=False, reason="missing interpreter")

    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(bench_one_task, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(bench_one_task, "probe_interpreter", fake_probe)
    assert bench_one_task.main(["bench_one", "venv-py315", "py315-lima"]) == 1
    assert "interpreter probe failed" in capsys.readouterr().out
