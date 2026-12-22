from __future__ import annotations

import gzip
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from asgi_webdav.constants import (
    COMPRESSION_WORKER_COUNT_MAX,
    DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH,
    DEFAULT_COMPRESSION_WORKER_COUNT,
    DAVCompressLevel,
)
from tools.common.error import ToolError
from tools.perf import baseline as baseline_module
from tools.perf import bench as bench_module
from tools.perf import cli as cli_module
from tools.perf import loadgen
from tools.perf import server as server_module
from tools.perf.bench import (
    BenchContext,
    BenchSample,
    bench_one_combo,
    run_bench_for_interpreter,
)
from tools.perf.config_gen import (
    PERF_COMPRESSION_WORKER_COUNT_CAP,
    CompressionOptions,
    build_config_dict,
    config_to_toml,
    perf_compression_worker_count,
    resolve_compression_options,
    resolve_compression_worker_count,
    validate_compression_worker_count,
)
from tools.perf.loadgen import (
    DRIVER_REQUEST_TIMEOUT_S,
    LOADGEN_PROCESS_TIMEOUT_MIN_S,
    estimate_load_timeout,
    normalize_loadgen_output,
    run_driver_load,
    validate_driver_only_loadgen,
)
from tools.perf.matrix import (
    BenchMatrix,
    bench_manifest_data,
    bench_manifest_path,
    check_bench_manifest,
    validate_bench_matrix,
    validate_manifest_generated_at,
    write_bench_manifest,
)
from tools.perf.settings import Settings
from tools.perf.summary import load_summary, write_bench_summary
from tools.perf.tasks import bench_one as bench_one_task
from tools.perf.workloads import (
    COMPRESSION_BOUNDARY_WORKLOADS,
    COMPRESSION_THRESHOLD_WORKLOADS,
    COMPRESSION_WORKLOADS,
    DEFAULT_WORKLOADS,
    QUICK_WORKLOADS,
    WORKLOAD_SUITE_NAMES,
    WORKLOAD_SUITES,
    WORKLOAD_TABLE,
    Workload,
    resolve_concurrencies,
    resolve_workloads,
)

DEFAULT_WORKER_COUNT = DEFAULT_COMPRESSION_WORKER_COUNT
PARALLEL_WORKER_COUNT = DEFAULT_COMPRESSION_WORKER_COUNT + 1
OTHER_WORKER_COUNT = DEFAULT_COMPRESSION_WORKER_COUNT + 2
MAX_WORKER_COUNT = COMPRESSION_WORKER_COUNT_MAX
INVALID_WORKER_COUNT = COMPRESSION_WORKER_COUNT_MAX + 1
CPU_DEFAULT_WORKER_COUNT = PERF_COMPRESSION_WORKER_COUNT_CAP
GET_4K_GZIP_WORKLOAD = "get-4k-text-gzip"
GET_64M_TEXT_GZIP_WORKLOAD = "get-64m-text-gzip"
PROPFIND_1_1000_GZIP_WORKLOAD = "propfind-1-1000-gzip"
STREAM_GZIP_WORKLOAD = "get-64m-text-gzip-stream"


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
    errors: int = 0,
    mismatches: int = 0,
    bytes_read: int | None = None,
    uncompressed_bytes: int | None = None,
) -> dict[str, Any]:
    return {
        "rps": rps,
        "lat_ms_p50": lat_p50,
        "lat_ms_p99": lat_p99,
        "requests": 10,
        "errors": errors,
        "duration": 1.0,
        "first_byte_ms_p50": first_byte,
        "first_byte_ms_p99": first_byte + 1.0,
        "first_body_ms_p50": first_byte + 2.0,
        "first_body_ms_p99": first_byte + 3.0,
        "decodable_ms_p50": None,
        "decodable_ms_p99": None,
        "mismatches": mismatches,
        "bytes_read": bytes_read,
        "uncompressed_bytes": uncompressed_bytes,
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


def test_compression_workload_contracts() -> None:
    propfind = WORKLOAD_TABLE[PROPFIND_1_1000_GZIP_WORKLOAD]
    assert propfind.expected_status == 207
    assert propfind.accept_encoding == "gzip"
    assert propfind.driver_only is True

    stream = WORKLOAD_TABLE[STREAM_GZIP_WORKLOAD]
    assert stream.count_mode is None
    assert stream.path == "/fs/64m.txt"
    assert stream.expected_status == 200
    assert stream.expected_content_encoding == "gzip"
    assert stream.driver_only is True
    for encoding in ("gzip", "deflate", "zstd"):
        assert (
            WORKLOAD_TABLE[f"get-4k-text-{encoding}"].expected_content_encoding
            == encoding
        )
        assert WORKLOAD_TABLE[f"get-512b-text-{encoding}"].path == "/fs/512b.txt"
        assert WORKLOAD_TABLE[f"get-4k-json-{encoding}"].path == "/fs/4k.json"
        forced = WORKLOAD_TABLE[f"get-512b-text-forced-{encoding}"]
        assert forced.accept_encoding == f"{encoding}, identity;q=0"
        assert forced.expected_content_encoding == encoding
        assert WORKLOAD_TABLE[
            f"get-1m-incompressible-{encoding}-stream"
        ].count_mode is (None)
        threshold = WORKLOAD_TABLE[f"get-2k-text-{encoding}-threshold"]
        assert threshold.expected_content_encoding is None
        assert threshold.driver_only is True
    boundary_identity = WORKLOAD_TABLE["get-512b-text-identity"]
    assert boundary_identity.expected_content_encoding == "identity"
    assert boundary_identity.accept_encoding == "gzip"
    incompressible_identity = WORKLOAD_TABLE["get-1m-incompressible-identity"]
    assert incompressible_identity.count_mode is None
    assert incompressible_identity.expected_content_encoding == "identity"
    assert WORKLOAD_TABLE["propfind-1-1000-deflate"].expected_status == 207
    assert WORKLOAD_TABLE["propfind-1-1000-zstd"].expected_content_encoding == "zstd"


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
        WORKLOAD_TABLE[GET_64M_TEXT_GZIP_WORKLOAD],
        1,
        "base",
        duration=1.0,
        repeats=1,
        warmup=0,
    )
    assert calls == ["driver"]
    assert sample.loadgen == "driver"


def test_perf_cpu_worker_count_rule() -> None:
    assert perf_compression_worker_count(1) == 0
    assert perf_compression_worker_count(2) == 1
    assert perf_compression_worker_count(4) == 3
    assert perf_compression_worker_count(5) == CPU_DEFAULT_WORKER_COUNT
    assert perf_compression_worker_count(16) == CPU_DEFAULT_WORKER_COUNT
    assert (
        resolve_compression_worker_count(PARALLEL_WORKER_COUNT, cpu_count=16)
        == PARALLEL_WORKER_COUNT
    )
    assert resolve_compression_worker_count(
        None, cpu_count=4
    ) == perf_compression_worker_count(4)


def test_config_gen_logging_variants() -> None:
    base = build_config_dict("base", cpu_count=5)
    noaccess = build_config_dict("noaccess", cpu_count=5)
    quiet = build_config_dict("quiet", cpu_count=5)

    assert base["logging"]["access_log"] is True
    assert noaccess["logging"]["access_log"] is False
    assert quiet["logging"]["level"] == "CRITICAL"
    assert "access_log = true" in config_to_toml(base)
    assert "access_log = false" in config_to_toml(noaccess)


def test_config_gen_worker_count_default_and_toml_roundtrip() -> None:
    default = build_config_dict("base", cpu_count=5)
    assert default["compression"]["worker_count"] == CPU_DEFAULT_WORKER_COUNT
    assert f"worker_count = {CPU_DEFAULT_WORKER_COUNT}" in config_to_toml(default)

    small = build_config_dict("base", cpu_count=4)
    assert small["compression"]["worker_count"] == 3
    explicit = build_config_dict(
        "base", compression_worker_count=PARALLEL_WORKER_COUNT, cpu_count=1
    )
    assert explicit["compression"]["worker_count"] == PARALLEL_WORKER_COUNT
    assert f"worker_count = {PARALLEL_WORKER_COUNT}" in config_to_toml(explicit)

    for value in (True, -1, INVALID_WORKER_COUNT, 1.5, "2"):
        with pytest.raises(ValueError):
            build_config_dict("base", compression_worker_count=value)  # type: ignore[arg-type]


def test_validate_compression_worker_count_accepts_boundaries() -> None:
    for value in (None, 0, DEFAULT_WORKER_COUNT, MAX_WORKER_COUNT):
        validate_compression_worker_count(value)


def test_compression_options_config_and_validation() -> None:
    default = build_config_dict("base", cpu_count=5)
    assert default["compression"]["level"] == DAVCompressLevel.RECOMMEND.value
    assert (
        default["compression"]["content_minimum_length"]
        == DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH
    )
    default_toml = config_to_toml(default)
    assert f'level = "{DAVCompressLevel.RECOMMEND.value}"' in default_toml
    assert (
        f"content_minimum_length = {DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH}"
        in default_toml
    )

    options = resolve_compression_options(level="best", content_minimum_length=4096)
    assert options == CompressionOptions(
        level=DAVCompressLevel.BEST, content_minimum_length=4096
    )
    custom = build_config_dict("base", compression_options=options, cpu_count=5)
    assert custom["compression"]["level"] == DAVCompressLevel.BEST.value
    assert custom["compression"]["content_minimum_length"] == 4096
    custom_toml = config_to_toml(custom)
    assert 'level = "best"' in custom_toml
    assert "content_minimum_length = 4096" in custom_toml

    for invalid in (-1, 1.5, "1024", True):
        with pytest.raises(ValueError):
            CompressionOptions(content_minimum_length=invalid)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CompressionOptions(level="unknown")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        resolve_compression_options(level="unknown")


def test_resolve_workloads_and_concurrencies_rules() -> None:
    quick = resolve_workloads((), quick=True)
    assert [workload.name for workload in quick] == ["get-4k", "propfind-1-100"]
    explicit = resolve_workloads((GET_4K_GZIP_WORKLOAD,), quick=True)
    assert [workload.name for workload in explicit] == [GET_4K_GZIP_WORKLOAD]
    with pytest.raises(ToolError):
        resolve_workloads(("missing",), quick=False)

    assert resolve_concurrencies((), default=(1, 4), quick=True) == (1,)
    assert resolve_concurrencies((2,), default=(1, 4), quick=True) == (2,)
    assert resolve_concurrencies((), default=(1, 4), quick=False) == (1, 4)
    with pytest.raises(ToolError):
        resolve_concurrencies((0,), default=(1, 4), quick=False)

    for suite, expected in WORKLOAD_SUITES.items():
        assert [
            workload.name
            for workload in resolve_workloads((), quick=False, suite=suite)
        ] == list(expected)
    with pytest.raises(ToolError, match="cannot be combined"):
        resolve_workloads((GET_4K_GZIP_WORKLOAD,), quick=False, suite="compression")
    with pytest.raises(ToolError, match="--quick"):
        resolve_workloads((), quick=True, suite="compression")
    with pytest.raises(ToolError, match="unknown workload suite"):
        resolve_workloads((), quick=False, suite="missing")


def test_estimate_load_timeout_regular_and_compression_modes() -> None:
    assert estimate_load_timeout(WORKLOAD_TABLE["get-4k"], 1, 5.0) == 10.0
    assert estimate_load_timeout(WORKLOAD_TABLE["get-64m"], 1, 5.0) == 60.0
    assert estimate_load_timeout(WORKLOAD_TABLE["get-64m"], 4, 5.0) == 55.0
    assert (
        estimate_load_timeout(WORKLOAD_TABLE[GET_64M_TEXT_GZIP_WORKLOAD], 1, 5.0)
        == 65.0
    )
    assert (
        estimate_load_timeout(WORKLOAD_TABLE[GET_64M_TEXT_GZIP_WORKLOAD], 4, 5.0)
        == 65.0
    )


def test_bench_one_combo_aggregates_errors_and_mismatches_across_repeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = iter(
        [
            _raw(10.0, 1.0, 2.0, errors=1, mismatches=1),
            _raw(10.0, 1.0, 2.0),
            _raw(10.0, 1.0, 2.0),
        ]
    )
    monkeypatch.setattr(
        bench_module, "run_driver_load", lambda *args, **kwargs: next(responses)
    )
    ctx = BenchContext(_settings(), tmp_path, "driver", [])
    sample = bench_one_combo(
        ctx,
        _Interp(),  # type: ignore[arg-type]
        _Server([0.0, 0.0]),  # type: ignore[arg-type]
        Workload("unit", "GET", "/"),
        1,
        "base",
        duration=1.0,
        repeats=3,
        warmup=0,
    )
    assert sample.errors == 1
    assert sample.mismatches == 1


def test_bench_one_combo_maps_compression_ratio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = iter(
        [
            _raw(10.0, 1.0, 2.0, bytes_read=100, uncompressed_bytes=1000),
            _raw(12.0, 1.0, 2.0, bytes_read=100, uncompressed_bytes=1000),
        ]
    )
    monkeypatch.setattr(
        bench_module, "run_driver_load", lambda *args, **kwargs: next(responses)
    )
    ctx = BenchContext(_settings(), tmp_path, "driver", [])
    sample = bench_one_combo(
        ctx,
        _Interp(),  # type: ignore[arg-type]
        _Server([0.0, 0.0]),  # type: ignore[arg-type]
        Workload("unit", "GET", "/"),
        1,
        "base",
        duration=1.0,
        repeats=2,
        warmup=0,
    )
    assert sample.bytes_read == 100
    assert sample.uncompressed_bytes == 1000
    assert sample.compression_ratio == 10.0

    missing = _raw(10.0, 1.0, 2.0)
    monkeypatch.setattr(
        bench_module, "run_driver_load", lambda *args, **kwargs: missing
    )
    missing_sample = bench_one_combo(
        ctx,
        _Interp(),  # type: ignore[arg-type]
        _Server([0.0, 0.0]),  # type: ignore[arg-type]
        Workload("unit", "GET", "/"),
        1,
        "base",
        duration=1.0,
        repeats=1,
        warmup=0,
    )
    assert missing_sample.bytes_read is None
    assert missing_sample.uncompressed_bytes is None
    assert missing_sample.compression_ratio is None

    zero_uncompressed = _raw(10.0, 1.0, 2.0, bytes_read=100, uncompressed_bytes=0)
    monkeypatch.setattr(
        bench_module, "run_driver_load", lambda *args, **kwargs: zero_uncompressed
    )
    zero_sample = bench_one_combo(
        ctx,
        _Interp(),  # type: ignore[arg-type]
        _Server([0.0, 0.0]),  # type: ignore[arg-type]
        Workload("unit", "GET", "/"),
        1,
        "base",
        duration=1.0,
        repeats=1,
        warmup=0,
    )
    assert zero_sample.bytes_read == 100
    assert zero_sample.uncompressed_bytes == 0
    assert zero_sample.compression_ratio is None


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
    assert restored.bytes_read is None
    assert restored.uncompressed_bytes is None
    assert restored.compression_ratio is None

    legacy = dict(data)
    for key in (
        "first_byte_ms_p50",
        "first_byte_ms_p99",
        "first_body_ms_p50",
        "first_body_ms_p99",
        "decodable_ms_p50",
        "decodable_ms_p99",
        "mismatches",
        "bytes_read",
        "uncompressed_bytes",
        "compression_ratio",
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
    assert "compression ratio" in text
    assert "n/a" in text
    loaded = load_summary(tmp_path)
    assert loaded[0].lat_ms_p99 is None
    assert loaded[0].first_byte_ms_p50 is None
    assert loaded[0].compression_ratio is None

    measured = BenchSample(
        "py315",
        "base",
        "unit",
        1,
        1.0,
        5.0,
        6.0,
        10,
        0,
        1.0,
        2.0,
        "driver",
        bytes_read=100,
        uncompressed_bytes=1000,
        compression_ratio=10.0,
    )
    write_bench_summary(tmp_path, [measured])
    measured_text = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "10.000" in measured_text


def test_driver_only_preflight_precedence() -> None:
    workload = WORKLOAD_TABLE[GET_64M_TEXT_GZIP_WORKLOAD]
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
    captured_kwargs: list[dict[str, Any]] = []

    def fake_run_argv(argv: list[str], **kwargs: Any) -> Any:
        captured.append(argv)
        captured_kwargs.append(kwargs)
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
    assert "--timeout" in argv
    assert argv[argv.index("--timeout") + 1] == str(int(DRIVER_REQUEST_TIMEOUT_S))
    assert captured_kwargs[0]["timeout"] == LOADGEN_PROCESS_TIMEOUT_MIN_S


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
        ["bench", "-w", GET_64M_TEXT_GZIP_WORKLOAD, "--loadgen", "oha"],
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
    produce_samples: bool = True,
) -> None:

    def fake_probe(
        label: str, path: str, *, env_extra: dict[str, str] | None = None
    ) -> Any:
        return SimpleNamespace(available=True, label=label, reason="")

    def fake_run(ctx: BenchContext, interp: Any, *args: Any, **kwargs: Any) -> None:
        if not produce_samples:
            return
        matrix = kwargs["matrix"]
        total = len(matrix.workloads) * len(matrix.concurrencies)
        ctx.samples.extend(_sample(str(interp.label)) for _ in range(total))

    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(bench_one_task, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(bench_one_task, "probe_interpreter", fake_probe)
    monkeypatch.setattr(bench_one_task, "run_bench_for_interpreter", fake_run)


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


def test_bench_manifest_write_check_and_conflict(tmp_path: Path) -> None:
    params = bench_manifest_data(
        label="py315",
        variants=("base",),
        workloads=("get-4k",),
        concurrencies=(1,),
        compression_worker_count=None,
        quick=False,
        loadgen="driver",
        duration=1.0,
        repeats=1,
        warmup=0,
        cooldown=0.0,
    )
    check_bench_manifest(tmp_path, "py315", params)
    write_bench_manifest(tmp_path, "py315", params)
    path = bench_manifest_path(tmp_path, "py315")
    default_worker_count = resolve_compression_worker_count(None)
    assert (
        json.loads(path.read_text(encoding="utf-8"))["worker_count"]
        == default_worker_count
    )
    check_bench_manifest(tmp_path, "py315", params)

    changed = dict(params)
    changed["worker_count"] = default_worker_count + 1
    with pytest.raises(ToolError, match="different bench matrix"):
        check_bench_manifest(tmp_path, "py315", changed)

    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ToolError, match="invalid bench manifest"):
        check_bench_manifest(tmp_path, "py315", params)


def test_run_bench_for_interpreter_writes_config_manifest_and_rejects_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeServer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.port = 1

        def wait_ready(self) -> bool:
            return True

        def cpu_seconds(self) -> float:
            return 0.0

        def stop(self) -> None:
            pass

    monkeypatch.setattr(bench_module, "ServerHandle", FakeServer)
    monkeypatch.setattr(
        bench_module,
        "run_driver_load",
        lambda *args, **kwargs: _raw(10.0, 1.0, 2.0),
    )
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    ctx = BenchContext(_settings(), tmp_path, "driver", [])
    interp = SimpleNamespace(label="py315")
    workload = WORKLOAD_TABLE[GET_64M_TEXT_GZIP_WORKLOAD]
    matrix = BenchMatrix(
        workloads=(workload,),
        concurrencies=(1,),
        duration=1.0,
        repeats=1,
        warmup=0,
        cooldown=0.0,
    )
    run_bench_for_interpreter(
        ctx,
        interp,  # type: ignore[arg-type]
        ("base",),
        matrix,
        compression_worker_count=PARALLEL_WORKER_COUNT,
        quick=False,
    )
    manifest = bench_manifest_path(tmp_path, "py315")
    assert manifest.exists()
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["worker_count"] == PARALLEL_WORKER_COUNT
    assert data["compression_level"] == DAVCompressLevel.RECOMMEND.value
    assert data["compression_min_length"] == DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH
    assert data["loadgen"] == "driver"
    validate_manifest_generated_at(data)
    config_text = (tmp_path / "bench" / "py315" / "config-base.toml").read_text(
        encoding="utf-8"
    )
    assert f"worker_count = {PARALLEL_WORKER_COUNT}" in config_text
    assert f'level = "{DAVCompressLevel.RECOMMEND.value}"' in config_text
    assert (
        f"content_minimum_length = {DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH}"
        in config_text
    )
    assert not (tmp_path / "config-py315-base.toml").exists()
    assert not list(tmp_path.rglob("*.tmp"))
    with pytest.raises(ToolError, match="different bench matrix"):
        run_bench_for_interpreter(
            ctx,
            interp,  # type: ignore[arg-type]
            ("base",),
            matrix,
            compression_worker_count=OTHER_WORKER_COUNT,
            quick=False,
        )


def test_bench_one_reads_explicit_matrix_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, Any] = {}

    def fake_probe(
        label: str, path: str, *, env_extra: dict[str, str] | None = None
    ) -> Any:
        return SimpleNamespace(available=True, label=label, reason="")

    def fake_run(ctx: BenchContext, interp: Any, *args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)
        captured["ctx_loadgen"] = ctx.loadgen
        captured["run_dir"] = ctx.run_dir
        matrix = kwargs["matrix"]
        ctx.samples.extend(
            _sample(interp.label)
            for _ in range(len(matrix.workloads) * len(matrix.concurrencies))
        )

    monkeypatch.setenv("TOOLS_PERF_WORKLOADS", GET_4K_GZIP_WORKLOAD)
    monkeypatch.setenv(
        "TOOLS_PERF_COMPRESSION_WORKER_COUNT", str(PARALLEL_WORKER_COUNT)
    )
    monkeypatch.setenv("TOOLS_PERF_COMPRESSION_LEVEL", "best")
    monkeypatch.setenv("TOOLS_PERF_COMPRESSION_MIN_LENGTH", "4096")
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(bench_one_task, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(bench_one_task, "probe_interpreter", fake_probe)
    monkeypatch.setattr(bench_one_task, "run_bench_for_interpreter", fake_run)
    assert bench_one_task.main(["bench_one", "venv-py315", "py315-lima"]) == 0
    assert "samples written" in capsys.readouterr().out
    matrix = captured["matrix"]
    assert [workload.name for workload in matrix.workloads] == [GET_4K_GZIP_WORKLOAD]
    assert captured["compression_worker_count"] == PARALLEL_WORKER_COUNT
    assert captured["compression_options"] == CompressionOptions(
        level=DAVCompressLevel.BEST, content_minimum_length=4096
    )
    assert captured["ctx_loadgen"] == "driver"
    assert captured["run_dir"] == Path("vm-results")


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


def _matrix(
    *,
    workloads: tuple[Workload, ...] | None = None,
    concurrencies: tuple[int, ...] = (1,),
    duration: float = 1.0,
    repeats: int = 1,
    warmup: int = 0,
    cooldown: float = 0.0,
) -> BenchMatrix:
    return BenchMatrix(
        workloads=(
            workloads
            if workloads is not None
            else (WORKLOAD_TABLE[GET_4K_GZIP_WORKLOAD],)
        ),
        concurrencies=concurrencies,
        duration=duration,
        repeats=repeats,
        warmup=warmup,
        cooldown=cooldown,
    )


def test_bench_matrix_validation_rejects_invalid_effective_values() -> None:
    invalid = (
        _matrix(workloads=()),
        _matrix(concurrencies=()),
        _matrix(concurrencies=(0,)),
        _matrix(duration=0.0),
        _matrix(duration=-1.0),
        _matrix(duration=float("inf")),
        _matrix(duration=float("nan")),
        _matrix(repeats=0),
        _matrix(warmup=-1),
        _matrix(cooldown=-0.1),
        _matrix(cooldown=float("inf")),
    )
    for matrix in invalid:
        with pytest.raises(ToolError):
            validate_bench_matrix(matrix)


def test_bench_manifest_records_and_conflicts_compression_options(
    tmp_path: Path,
) -> None:
    options = resolve_compression_options(level="fast", content_minimum_length=4096)
    params = bench_manifest_data(
        label="py315",
        variants=("base",),
        workloads=(GET_4K_GZIP_WORKLOAD,),
        concurrencies=(1,),
        compression_worker_count=None,
        compression_options=options,
        quick=False,
        loadgen="driver",
        duration=1.0,
        repeats=1,
        warmup=0,
        cooldown=0.0,
    )
    write_bench_manifest(tmp_path, "py315", params)
    written = json.loads(
        bench_manifest_path(tmp_path, "py315").read_text(encoding="utf-8")
    )
    assert written["compression_level"] == "fast"
    assert written["compression_min_length"] == 4096
    check_bench_manifest(tmp_path, "py315", params)

    for changed_key, changed_value in (
        ("compression_level", "best"),
        ("compression_min_length", 8192),
    ):
        changed = dict(params)
        changed[changed_key] = changed_value
        with pytest.raises(ToolError, match="different bench matrix"):
            check_bench_manifest(tmp_path, "py315", changed)


def test_bench_manifest_timestamp_compatibility_and_non_object(tmp_path: Path) -> None:
    params = bench_manifest_data(
        label="py315",
        variants=("base",),
        workloads=(GET_4K_GZIP_WORKLOAD,),
        concurrencies=(1,),
        compression_worker_count=None,
        quick=False,
        loadgen="driver",
        duration=1.0,
        repeats=1,
        warmup=0,
        cooldown=0.0,
        generated_at="2026-12-18T00:00:00+00:00",
    )
    write_bench_manifest(tmp_path, "py315", params)
    path = bench_manifest_path(tmp_path, "py315")
    written = json.loads(path.read_text(encoding="utf-8"))
    validate_manifest_generated_at(written)
    check_bench_manifest(
        tmp_path,
        "py315",
        {**params, "generated_at": "2026-12-18T01:00:00+00:00"},
    )
    without_timestamp = dict(written)
    without_timestamp.pop("generated_at")
    path.write_text(json.dumps(without_timestamp), encoding="utf-8")
    check_bench_manifest(tmp_path, "py315", params)

    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ToolError, match="not an object"):
        check_bench_manifest(tmp_path, "py315", params)


def test_bench_manifest_requires_manifest_for_existing_samples(tmp_path: Path) -> None:
    sample_path = tmp_path / "bench" / "py315" / "base" / "unit" / "c1" / "sample.json"
    sample_path.parent.mkdir(parents=True)
    sample_path.write_text(json.dumps(_sample("py315").to_dict()), encoding="utf-8")
    params = bench_manifest_data(
        label="py315",
        variants=("base",),
        workloads=(GET_4K_GZIP_WORKLOAD,),
        concurrencies=(1,),
        compression_worker_count=None,
        quick=False,
        loadgen="driver",
        duration=1.0,
        repeats=1,
        warmup=0,
        cooldown=0.0,
    )
    with pytest.raises(ToolError, match="without a matrix manifest"):
        check_bench_manifest(tmp_path, "py315", params)

    other = bench_manifest_data(
        label="py314",
        variants=("base",),
        workloads=(GET_4K_GZIP_WORKLOAD,),
        concurrencies=(1,),
        compression_worker_count=None,
        quick=False,
        loadgen="driver",
        duration=1.0,
        repeats=1,
        warmup=0,
        cooldown=0.0,
    )
    check_bench_manifest(tmp_path, "py314", other)


def test_bench_one_guest_env_precedence_zero_timing_and_run_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, Any] = {}
    base_settings = _settings()
    based = Settings(
        **{
            **base_settings.__dict__,
            "duration": 99.0,
            "repeats": 9,
            "warmup": 7,
            "cooldown": 5.0,
            "concurrencies": (9,),
        }
    )

    def fake_probe(
        label: str, path: str, *, env_extra: dict[str, str] | None = None
    ) -> Any:
        return SimpleNamespace(available=True, label=label, reason="")

    def fake_run(ctx: BenchContext, interp: Any, *args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)
        captured["ctx"] = ctx
        matrix = kwargs["matrix"]
        ctx.samples.extend(
            _sample(interp.label)
            for _ in range(len(matrix.workloads) * len(matrix.concurrencies))
        )

    for key, value in {
        "TOOLS_PERF_WORKLOADS": GET_4K_GZIP_WORKLOAD,
        "TOOLS_PERF_DURATION": "7.5",
        "TOOLS_PERF_REPEATS": "2",
        "TOOLS_PERF_WARMUP": "0",
        "TOOLS_PERF_COOLDOWN": "0.0",
        "TOOLS_PERF_CONCURRENCIES": "2",
        "TOOLS_PERF_COMPRESSION_WORKER_COUNT": str(PARALLEL_WORKER_COUNT),
        "TOOLS_PERF_LOADGEN": "oha",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(Settings, "load", lambda: based)
    monkeypatch.setattr(bench_one_task, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(bench_one_task, "probe_interpreter", fake_probe)
    monkeypatch.setattr(bench_one_task, "run_bench_for_interpreter", fake_run)
    run_root = tmp_path / "guest-run"
    assert (
        bench_one_task.main(
            [
                "bench_one",
                "venv-py315",
                "py315-lima",
                "--run-root",
                str(run_root),
                "--quick",
            ]
        )
        == 0
    )
    assert "samples written" in capsys.readouterr().out
    matrix = captured["matrix"]
    assert matrix.duration == 7.5
    assert matrix.repeats == 2
    assert matrix.warmup == 0
    assert matrix.cooldown == 0.0
    assert matrix.concurrencies == (2,)
    assert [workload.name for workload in matrix.workloads] == [GET_4K_GZIP_WORKLOAD]
    assert captured["ctx"].run_dir == run_root
    assert captured["ctx"].loadgen == "driver"
    assert captured["compression_worker_count"] == PARALLEL_WORKER_COUNT
    assert captured["quick"] is True


def test_bench_one_quick_without_env_uses_legacy_defaults(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, Any] = {}

    def fake_probe(
        label: str, path: str, *, env_extra: dict[str, str] | None = None
    ) -> Any:
        return SimpleNamespace(available=True, label=label, reason="")

    def fake_run(ctx: BenchContext, interp: Any, *args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)
        matrix = kwargs["matrix"]
        ctx.samples.extend(
            _sample(interp.label)
            for _ in range(len(matrix.workloads) * len(matrix.concurrencies))
        )

    for key in (
        "TOOLS_PERF_WORKLOADS",
        "TOOLS_PERF_DURATION",
        "TOOLS_PERF_REPEATS",
        "TOOLS_PERF_WARMUP",
        "TOOLS_PERF_COOLDOWN",
        "TOOLS_PERF_CONCURRENCIES",
        "TOOLS_PERF_COMPRESSION_WORKER_COUNT",
        "TOOLS_PERF_COMPRESSION_LEVEL",
        "TOOLS_PERF_COMPRESSION_MIN_LENGTH",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(bench_one_task, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(bench_one_task, "probe_interpreter", fake_probe)
    monkeypatch.setattr(bench_one_task, "run_bench_for_interpreter", fake_run)
    assert (
        bench_one_task.main(["bench_one", "venv-py315", "py315-lima", "--quick"]) == 0
    )
    capsys.readouterr()
    matrix = captured["matrix"]
    assert matrix.duration == 2.0
    assert matrix.repeats == 1
    assert matrix.warmup == 0
    assert matrix.concurrencies == (1,)
    assert captured["compression_options"] == CompressionOptions()


def test_bench_one_rejects_invalid_compression_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TOOLS_PERF_COMPRESSION_LEVEL", "unknown")
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(bench_one_task, "ensure_fixtures", lambda *a, **k: None)
    assert bench_one_task.main(["bench_one", "venv-py315", "py315-lima"]) == 2
    assert "TOOLS_PERF_COMPRESSION_LEVEL" in capsys.readouterr().out

    monkeypatch.setenv("TOOLS_PERF_COMPRESSION_LEVEL", "recommend")
    monkeypatch.setenv("TOOLS_PERF_COMPRESSION_MIN_LENGTH", "-1")
    assert bench_one_task.main(["bench_one", "venv-py315", "py315-lima"]) == 2
    assert "TOOLS_PERF_COMPRESSION_MIN_LENGTH" in capsys.readouterr().out


def test_bench_cli_rejects_invalid_compression_options_before_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    side_effects: list[str] = []
    monkeypatch.setattr(
        cli_module,
        "Settings",
        SimpleNamespace(load=lambda: side_effects.append("settings")),
    )
    monkeypatch.setattr(
        cli_module,
        "ensure_fixtures",
        lambda *a, **k: side_effects.append("fixtures"),
    )
    for args in (
        ["bench", "--compression-level", "unknown"],
        ["bench", "--compression-min-length", "-1"],
    ):
        result = CliRunner().invoke(cli_module.cli, args)
        assert result.exit_code == 2
        assert "Traceback" not in result.output
    assert side_effects == []


def test_bench_cli_rejects_invalid_worker_count_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    side_effects: list[str] = []
    monkeypatch.setattr(
        cli_module,
        "Settings",
        SimpleNamespace(load=lambda: side_effects.append("settings")),
    )
    monkeypatch.setattr(
        cli_module,
        "ensure_fixtures",
        lambda *a, **k: side_effects.append("fixtures"),
    )

    def create_run_dir_stub(*args: Any, **kwargs: Any) -> Path:
        side_effects.append("run")
        return tmp_path

    monkeypatch.setattr(cli_module, "create_run_dir", create_run_dir_stub)
    result = CliRunner().invoke(
        cli_module.cli,
        ["bench", "--compression-worker-count", str(INVALID_WORKER_COUNT)],
    )
    assert result.exit_code == 2
    assert "compression-worker-count" in result.output
    assert "Traceback" not in result.output
    assert side_effects == []


def test_bench_cli_rejects_invalid_effective_matrix_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    side_effects: list[str] = []
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(
        cli_module,
        "ensure_fixtures",
        lambda *a, **k: side_effects.append("fixtures"),
    )

    def create_run_dir_stub(*args: Any, **kwargs: Any) -> Path:
        side_effects.append("run")
        return tmp_path

    def discover_stub(*args: Any, **kwargs: Any) -> list[Any]:
        side_effects.append("discover")
        return []

    monkeypatch.setattr(cli_module, "create_run_dir", create_run_dir_stub)
    monkeypatch.setattr(cli_module, "discover_interpreters", discover_stub)
    result = CliRunner().invoke(cli_module.cli, ["bench", "--duration", "-1"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    assert side_effects == []


def test_bench_cli_quick_uses_cpu_based_worker_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    interpreter = SimpleNamespace(label="py315", available=True, version="3.15")
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(cli_module, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "create_run_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(
        cli_module, "discover_interpreters", lambda *a, **k: [interpreter]
    )
    monkeypatch.setattr(cli_module, "resolve_loadgen", lambda *a, **k: "driver")
    monkeypatch.setattr(cli_module, "_sync_host_interpreters", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "write_meta", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "collect_bench_samples", lambda *a, **k: [])
    monkeypatch.setattr(cli_module, "write_bench_summary", lambda *a, **k: None)

    def fake_run(
        ctx: BenchContext, interp: Any, variants: Any, matrix: Any, **kwargs: Any
    ) -> None:
        captured["matrix"] = matrix
        captured["kwargs"] = kwargs

    monkeypatch.setattr(
        cli_module,
        "resolve_compression_worker_count",
        lambda value: CPU_DEFAULT_WORKER_COUNT if value is None else value,
    )
    monkeypatch.setattr(cli_module, "run_bench_for_interpreter", fake_run)
    result = CliRunner().invoke(cli_module.cli, ["bench", "--quick"])
    assert result.exit_code == 0, result.output
    assert captured["kwargs"]["compression_worker_count"] == CPU_DEFAULT_WORKER_COUNT
    assert captured["kwargs"]["compression_options"] == CompressionOptions()
    assert captured["kwargs"]["quick"] is True


def test_bench_cli_quick_passes_compression_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    interpreter = SimpleNamespace(label="py315", available=True, version="3.15")
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(cli_module, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "create_run_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(
        cli_module, "discover_interpreters", lambda *a, **k: [interpreter]
    )
    monkeypatch.setattr(cli_module, "resolve_loadgen", lambda *a, **k: "driver")
    monkeypatch.setattr(cli_module, "_sync_host_interpreters", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "write_meta", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "collect_bench_samples", lambda *a, **k: [])
    monkeypatch.setattr(cli_module, "write_bench_summary", lambda *a, **k: None)

    def fake_run(
        ctx: BenchContext, interp: Any, variants: Any, matrix: Any, **kwargs: Any
    ) -> None:
        captured["kwargs"] = kwargs

    monkeypatch.setattr(cli_module, "run_bench_for_interpreter", fake_run)
    result = CliRunner().invoke(
        cli_module.cli,
        [
            "bench",
            "--quick",
            "--compression-level",
            "best",
            "--compression-min-length",
            "4096",
        ],
    )
    assert result.exit_code == 0, result.output
    options = captured["kwargs"]["compression_options"]
    assert options == CompressionOptions(
        level=DAVCompressLevel.BEST, content_minimum_length=4096
    )


def test_bench_cli_preflights_all_labels_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    interpreters = [
        SimpleNamespace(label="py314", available=True, version="3.14"),
        SimpleNamespace(label="py315", available=True, version="3.15"),
    ]
    existing = bench_manifest_data(
        label="py315",
        variants=("base",),
        workloads=(GET_4K_GZIP_WORKLOAD,),
        concurrencies=(1,),
        compression_worker_count=None,
        quick=False,
        loadgen="driver",
        duration=99.0,
        repeats=1,
        warmup=0,
        cooldown=0.0,
    )
    write_bench_manifest(tmp_path, "py315", existing)
    side_effects: list[str] = []
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(
        cli_module, "discover_interpreters", lambda *a, **k: interpreters
    )
    monkeypatch.setattr(cli_module, "create_run_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(cli_module, "resolve_loadgen", lambda *a, **k: "driver")
    monkeypatch.setattr(
        cli_module,
        "ensure_fixtures",
        lambda *a, **k: side_effects.append("fixtures"),
    )
    monkeypatch.setattr(
        cli_module,
        "_sync_host_interpreters",
        lambda *a, **k: side_effects.append("sync"),
    )
    monkeypatch.setattr(
        cli_module, "write_meta", lambda *a, **k: side_effects.append("meta")
    )
    monkeypatch.setattr(
        cli_module,
        "run_bench_for_interpreter",
        lambda *a, **k: side_effects.append("run"),
    )
    result = CliRunner().invoke(cli_module.cli, ["bench", "--quick"])
    assert result.exit_code != 0
    assert isinstance(result.exception, ToolError)
    assert "different bench matrix" in str(result.exception)
    assert side_effects == []
    assert not (tmp_path / "bench" / "py314").exists()


def test_run_quick_uses_cpu_based_worker_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    interpreter = SimpleNamespace(label="py315", available=True, version="3.15")
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(cli_module, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "create_run_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(
        cli_module, "discover_interpreters", lambda *a, **k: [interpreter]
    )
    monkeypatch.setattr(cli_module, "resolve_loadgen", lambda *a, **k: "driver")
    monkeypatch.setattr(cli_module, "_sync_host_interpreters", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "write_meta", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "collect_bench_samples", lambda *a, **k: [])
    monkeypatch.setattr(cli_module, "write_bench_summary", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "compat", lambda **kwargs: 0)
    monkeypatch.setattr(cli_module, "micro", lambda **kwargs: None)
    monkeypatch.setattr(cli_module, "inproc", lambda **kwargs: None)
    monkeypatch.setattr(baseline_module, "try_auto_save_baseline", lambda path: None)

    def fake_run(
        ctx: BenchContext, interp: Any, variants: Any, matrix: Any, **kwargs: Any
    ) -> None:
        captured["matrix"] = matrix
        captured["kwargs"] = kwargs

    monkeypatch.setattr(
        cli_module,
        "resolve_compression_worker_count",
        lambda value: CPU_DEFAULT_WORKER_COUNT if value is None else value,
    )
    monkeypatch.setattr(cli_module, "run_bench_for_interpreter", fake_run)
    result = CliRunner().invoke(cli_module.cli, ["run", "--quick"])
    assert result.exit_code == 0, result.output
    assert captured["kwargs"]["compression_worker_count"] == CPU_DEFAULT_WORKER_COUNT
    assert captured["kwargs"]["quick"] is True


def test_compression_suites_and_new_workload_contracts() -> None:
    assert DEFAULT_WORKLOADS == (
        "options",
        "head-4k",
        "get-4k",
        "get-64m",
        "put-4k",
        "propfind-0",
        "propfind-1-10",
        "propfind-1-100",
        "propfind-1-1000",
    )
    assert QUICK_WORKLOADS == ("get-4k", "propfind-1-100")
    assert WORKLOAD_SUITE_NAMES == (
        "compression",
        "compression-boundary",
        "compression-threshold",
    )
    assert COMPRESSION_WORKLOADS == (
        "get-4k-text-gzip",
        "get-64m-text-gzip-stream",
        "get-1m-incompressible-gzip-stream",
        "propfind-1-1000-gzip",
        "get-4k-text-deflate",
        "get-64m-text-deflate-stream",
        "get-1m-incompressible-deflate-stream",
        "propfind-1-1000-deflate",
        "get-4k-text-zstd",
        "get-64m-text-zstd-stream",
        "get-1m-incompressible-zstd-stream",
        "propfind-1-1000-zstd",
        "get-4k-text-identity",
        "get-64m-text-identity-stream",
        "get-1m-incompressible-identity",
        "propfind-1-1000-identity",
        "get-64m-bypass-identity-stream",
    )
    assert COMPRESSION_BOUNDARY_WORKLOADS == (
        "get-512b-text-identity",
        "get-1k-text-gzip",
        "get-1k-text-deflate",
        "get-1k-text-zstd",
        "get-512b-text-forced-gzip",
        "get-512b-text-forced-deflate",
        "get-512b-text-forced-zstd",
        "head-4k-text-gzip",
        "head-4k-text-deflate",
        "head-4k-text-zstd",
        "get-4k-text-refused",
    )
    assert (
        len(COMPRESSION_THRESHOLD_WORKLOADS)
        == len(set(COMPRESSION_THRESHOLD_WORKLOADS))
        == 27
    )
    assert all(
        name in WORKLOAD_TABLE for name in WORKLOAD_SUITES["compression-threshold"]
    )
    assert "get-4k-json-gzip-threshold" in COMPRESSION_THRESHOLD_WORKLOADS
    assert "get-4k-html-zstd-threshold" in COMPRESSION_THRESHOLD_WORKLOADS

    for encoding in ("gzip", "deflate", "zstd"):
        head = WORKLOAD_TABLE[f"head-4k-text-{encoding}"]
        assert head.method == "HEAD"
        assert head.path == "/fs/4k.txt"
        assert head.accept_encoding == encoding
        assert head.expected_status == 200
        assert head.expected_content_encoding == encoding
        assert head.driver_only is True
        assert head.count_mode is None
        identity_1k = WORKLOAD_TABLE["get-4k-text-identity"]
        assert identity_1k.accept_encoding == "identity"
        assert identity_1k.expected_content_encoding == "identity"
        assert identity_1k.driver_only is True

    identity_64m = WORKLOAD_TABLE["get-64m-text-identity-stream"]
    assert identity_64m.path == "/fs/64m.txt"
    assert identity_64m.accept_encoding == "identity"
    assert identity_64m.expected_status == 200
    assert identity_64m.expected_content_encoding == "identity"
    assert identity_64m.count_mode is None
    assert identity_64m.driver_only is True
    identity_propfind = WORKLOAD_TABLE["propfind-1-1000-identity"]
    assert identity_propfind.expected_status == 207
    assert identity_propfind.accept_encoding == "identity"
    assert identity_propfind.expected_content_encoding == "identity"
    assert identity_propfind.driver_only is True
    bypass = WORKLOAD_TABLE["get-64m-bypass-identity-stream"]
    assert bypass.path == "/fs/64m.bin"
    assert bypass.accept_encoding == "gzip"
    assert bypass.expected_content_encoding == "identity"
    assert bypass.count_mode is None
    assert bypass.driver_only is True
    refused = WORKLOAD_TABLE["get-4k-text-refused"]
    assert refused.accept_encoding == "identity;q=0"
    assert refused.expected_status == 406
    assert refused.expected_content_encoding == "identity"
    assert refused.driver_only is True
    assert refused.count_mode is None


def test_bench_cli_rejects_suite_conflicts_before_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    side_effects: list[str] = []
    monkeypatch.setattr(
        cli_module,
        "Settings",
        SimpleNamespace(load=lambda: side_effects.append("settings")),
    )
    for args in (
        ["bench", "--suite", "compression", "--quick"],
        ["bench", "--suite", "compression", "-w", GET_4K_GZIP_WORKLOAD],
    ):
        result = CliRunner().invoke(cli_module.cli, args)
        assert result.exit_code == 2
        assert "cannot be combined" in result.output
        assert "Traceback" not in result.output
    assert side_effects == []


def test_bench_cli_suite_expands_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    interpreter = SimpleNamespace(label="py315", available=True, version="3.15")
    monkeypatch.setattr(Settings, "load", lambda: _settings())
    monkeypatch.setattr(cli_module, "ensure_fixtures", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "create_run_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(
        cli_module, "discover_interpreters", lambda *a, **k: [interpreter]
    )
    monkeypatch.setattr(cli_module, "resolve_loadgen", lambda *a, **k: "driver")
    monkeypatch.setattr(cli_module, "_sync_host_interpreters", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "write_meta", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "collect_bench_samples", lambda *a, **k: [])
    monkeypatch.setattr(cli_module, "write_bench_summary", lambda *a, **k: None)

    def fake_run(
        ctx: BenchContext, interp: Any, variants: Any, matrix: Any, **kwargs: Any
    ) -> None:
        captured["matrix"] = matrix

    monkeypatch.setattr(cli_module, "run_bench_for_interpreter", fake_run)
    result = CliRunner().invoke(
        cli_module.cli,
        ["bench", "--suite", "compression-boundary", "--loadgen", "driver"],
    )
    assert result.exit_code == 0, result.output
    assert [w.name for w in captured["matrix"].workloads] == list(
        COMPRESSION_BOUNDARY_WORKLOADS
    )


def test_parse_proc_resources_branches() -> None:
    peak = server_module._parse_proc_resources(
        "Name:\tpython\nVmRSS:\t100 kB\nVmHWM:\t250 kB\nThreads:\t4\n"
    )
    assert peak == (250, "peak", 4)
    current = server_module._parse_proc_resources("VmRSS:\t128 kB\nThreads:\t2\n")
    assert current == (128, "current", 2)
    invalid = server_module._parse_proc_resources(
        "malformed\nVmHWM:\tbad kB\nThreads:\tbad\n"
    )
    assert invalid == (None, None, None)
    missing_threads = server_module._parse_proc_resources("Threads:\n")
    assert missing_threads == (None, None, None)
    empty_values = server_module._parse_proc_resources("VmHWM:\nVmRSS:\nThreads:\t1\n")
    assert empty_values == (None, None, 1)


def test_read_proc_resources_reads_status_and_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakePath:
        def __init__(self, value: str) -> None:
            self.value = value

        def read_text(self, **kwargs: Any) -> str:
            return "VmHWM:\t10 kB\nThreads:\t2\n"

    monkeypatch.setattr(server_module, "Path", FakePath)
    assert server_module._read_proc_resources(42) == (10, "peak", 2)

    class MissingPath(FakePath):
        def read_text(self, **kwargs: Any) -> str:
            raise OSError("missing proc status")

    monkeypatch.setattr(server_module, "Path", MissingPath)
    assert server_module._read_proc_resources(42) == (None, None, None)


def test_read_ps_resources_and_failure_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_output(args: list[str]) -> str:
        if "rss=" in args:
            return " 2048\n"
        return "USER PID\n\nrex 42 one\n    42 two\n"

    monkeypatch.setattr(server_module, "_ps_output", fake_output)
    assert server_module._read_ps_resources(42) == (2048, 2)
    monkeypatch.setattr(
        server_module,
        "_ps_output",
        lambda args: "USER PID\nrex 42 one\n42 0.0 S\n" if "MAX" not in args else "",
    )
    assert server_module._read_ps_resources(42) == (None, 2)
    monkeypatch.setattr(server_module, "_ps_output", lambda args: "oops\n")
    assert server_module._read_ps_resources(42) == (None, None)
    monkeypatch.setattr(server_module, "_ps_output", lambda args: "")
    assert server_module._read_ps_resources(42) == (None, None)


def test_ps_output_failure_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_run(*args: Any, **kwargs: Any) -> Any:
        raise OSError("ps unavailable")

    monkeypatch.setattr(subprocess, "run", failing_run)
    assert server_module._ps_output(["-M"]) == ""

    def nonzero_run(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(subprocess, "run", nonzero_run)
    assert server_module._ps_output(["-M"]) == ""

    def ok_run(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=0, stdout="ok\n")

    monkeypatch.setattr(subprocess, "run", ok_run)
    assert server_module._ps_output(["-M"]) == "ok\n"


def test_server_resource_snapshot_uses_proc_then_ps_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle = object.__new__(server_module.ServerHandle)
    handle.process = SimpleNamespace(pid=42)  # type: ignore[assignment]
    monkeypatch.setattr(
        server_module, "_read_proc_resources", lambda pid: (100, "peak", 3)
    )
    monkeypatch.setattr(server_module, "_read_ps_resources", lambda pid: (200, 5))
    assert handle.resource_snapshot() == {
        "platform": sys.platform,
        "rss_kib": 100,
        "rss_kind": "peak",
        "threads": 3,
    }
    monkeypatch.setattr(
        server_module, "_read_proc_resources", lambda pid: (None, None, None)
    )
    assert handle.resource_snapshot() == {
        "platform": sys.platform,
        "rss_kib": 200,
        "rss_kind": "current",
        "threads": 5,
    }
    monkeypatch.setattr(
        server_module, "_read_proc_resources", lambda pid: (None, None, 2)
    )
    assert handle.resource_snapshot() == {
        "platform": sys.platform,
        "rss_kib": None,
        "rss_kind": None,
        "threads": 2,
    }


class _ResourceServer(_Server):
    def __init__(
        self,
        cpu_values: list[float],
        snapshot: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        super().__init__(cpu_values)
        self._snapshot = snapshot
        self._error = error

    def resource_snapshot(self) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        assert self._snapshot is not None
        return self._snapshot


def test_bench_one_combo_writes_resources_and_tolerates_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        bench_module, "run_driver_load", lambda *args, **kwargs: _raw(10.0, 1.0, 2.0)
    )
    ctx = BenchContext(_settings(), tmp_path, "driver", [])
    snapshot = {
        "platform": "test",
        "rss_kib": 512,
        "rss_kind": "peak",
        "threads": 2,
    }
    workload = Workload("unit-resource", "GET", "/")
    bench_one_combo(
        ctx,
        _Interp(),  # type: ignore[arg-type]
        _ResourceServer([0.0, 0.0], snapshot),  # type: ignore[arg-type]
        workload,
        1,
        "base",
        duration=1.0,
        repeats=1,
        warmup=0,
    )
    resource_path = (
        tmp_path
        / "bench"
        / "py315"
        / "base"
        / "unit-resource"
        / "c1"
        / "resources.json"
    )
    assert json.loads(resource_path.read_text(encoding="utf-8")) == snapshot

    failed_workload = Workload("unit-resource-fail", "GET", "/")
    sample = bench_one_combo(
        ctx,
        _Interp(),  # type: ignore[arg-type]
        _ResourceServer([0.0, 0.0], error=RuntimeError("boom")),  # type: ignore[arg-type]
        failed_workload,
        1,
        "base",
        duration=1.0,
        repeats=1,
        warmup=0,
    )
    assert sample.workload == failed_workload.name
    failed_path = (
        tmp_path
        / "bench"
        / "py315"
        / "base"
        / "unit-resource-fail"
        / "c1"
        / "resources.json"
    )
    assert not failed_path.exists()
