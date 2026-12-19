from __future__ import annotations

import asyncio
import gzip
from typing import Any

import pytest

from tools.perf.tasks import driver as driver_module
from tools.perf.workloads import WORKLOAD_TABLE, Workload

PROPFIND_1_1000_GZIP = "propfind-1-1000-gzip"
GET_64M_TEXT_GZIP_STREAM = "get-64m-text-gzip-stream"
PROPFIND_MULTI_STATUS = 207
HTTP_OK = 200


class _Writer:
    def is_closing(self) -> bool:
        return False

    def write(self, data: bytes) -> None:
        return None

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None


def _response(
    status: int,
    body: bytes,
    encoding: bytes = b"identity",
    first_byte_ms: float = 12.0,
    first_body_ms: float = 20.0,
    decodable_ms: float | None = None,
    uncompressed_bytes: int | None = None,
) -> driver_module._ResponseRead:
    if uncompressed_bytes is None and encoding in (b"", b"identity") and body:
        uncompressed_bytes = len(body)
    return driver_module._ResponseRead(
        status,
        len(body),
        encoding,
        first_byte_ms,
        first_body_ms,
        decodable_ms,
        uncompressed_bytes,
    )


async def _run_fake(
    monkeypatch: pytest.MonkeyPatch,
    response: driver_module._ResponseRead,
    target: driver_module.DriverTarget,
) -> driver_module.DriverResult:
    async def fake_open(*args: Any, **kwargs: Any) -> tuple[Any, _Writer]:
        return asyncio.StreamReader(), _Writer()

    async def fake_read(*args: Any, **kwargs: Any) -> driver_module._ResponseRead:
        return response

    monkeypatch.setattr(asyncio, "open_connection", fake_open)
    monkeypatch.setattr(driver_module, "_read_response", fake_read)
    return await driver_module._run_load(target, 1, None, 1)


def _target(**kwargs: Any) -> driver_module.DriverTarget:
    return driver_module.DriverTarget(
        host="127.0.0.1", port=1, method="GET", path="/", **kwargs
    )


def _target_for_workload(workload: Workload) -> driver_module.DriverTarget:
    argv = [
        "--port",
        "1",
        "--method",
        workload.method,
        "--path",
        workload.path,
        "--duration",
        "1",
    ]
    if workload.accept_encoding is not None:
        argv += ["--accept-encoding", workload.accept_encoding]
    if workload.expected_status is not None:
        argv += ["--expect-status", str(workload.expected_status)]
    if workload.expected_content_encoding is not None:
        argv += ["--expect-content-encoding", workload.expected_content_encoding]
    if workload.decode_probe_every:
        argv += ["--decode-probe-every", str(workload.decode_probe_every)]
    if workload.body is not None:
        argv += ["--body", workload.body]
    for key, value in workload.headers:
        argv += ["--header", f"{key}: {value}"]
    args = driver_module._build_parser().parse_args(argv)
    return driver_module._build_target(args)


async def test_read_response_first_byte_before_body_and_keepalive() -> None:
    reader = asyncio.StreamReader()
    first_clock = asyncio.Event()
    times = iter([0.1, 0.4])

    def clock() -> float:
        first_clock.set()
        return next(times)

    task = asyncio.create_task(
        driver_module._read_response(
            reader,
            no_body=False,
            request_started=0.0,
            decode_probe=False,
            clock=clock,
        )
    )
    reader.feed_data(b"H")
    await asyncio.wait_for(first_clock.wait(), 1.0)
    reader.feed_data(
        b"TTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello"
        b"HTTP/1.1 204 No Content\r\n\r\n"
    )
    response = await asyncio.wait_for(task, 1.0)
    assert response.status == 200
    assert response.body_bytes == 5
    assert response.first_byte_ms == 100.0
    assert response.first_body_ms == 400.0
    assert response.decodable_ms is None

    second = await asyncio.wait_for(
        driver_module._read_response(
            reader,
            no_body=False,
            request_started=0.0,
            decode_probe=False,
            clock=lambda: 0.5,
        ),
        1.0,
    )
    assert second.status == 204
    assert second.body_bytes == 0


async def test_read_response_uncompressed_bytes_header_and_identity() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(
        b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\n"
        b"X-Uncompressed-Content-Length: 1234\r\nContent-Length: 10\r\n\r\n"
        b"0123456789"
    )
    compressed = await driver_module._read_response(
        reader,
        no_body=False,
        request_started=0.0,
        decode_probe=False,
        clock=lambda: 0.0,
    )
    assert compressed.uncompressed_bytes == 1234

    reader = asyncio.StreamReader()
    reader.feed_data(
        b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\n"
        b"X-Uncompressed-Content-Length: invalid\r\nContent-Length: 3\r\n\r\nabc"
    )
    invalid_header = await driver_module._read_response(
        reader,
        no_body=False,
        request_started=0.0,
        decode_probe=False,
        clock=lambda: 0.0,
    )
    assert invalid_header.uncompressed_bytes is None

    reader = asyncio.StreamReader()
    reader.feed_data(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
    identity = await driver_module._read_response(
        reader,
        no_body=False,
        request_started=0.0,
        decode_probe=False,
        clock=lambda: 0.0,
    )
    assert identity.uncompressed_bytes == 5

    reader = asyncio.StreamReader()
    reader.feed_data(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
    empty = await driver_module._read_response(
        reader,
        no_body=False,
        request_started=0.0,
        decode_probe=False,
        clock=lambda: 0.0,
    )
    assert empty.uncompressed_bytes == 0

    reader = asyncio.StreamReader()
    reader.feed_data(b"HTTP/1.1 200 OK\r\n\r\n")
    head = await driver_module._read_response(
        reader,
        no_body=True,
        request_started=0.0,
        decode_probe=False,
        clock=lambda: 0.0,
    )
    assert head.uncompressed_bytes == 0


async def test_percentile_and_decode_probe_null_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert driver_module._percentile([], 50) is None
    assert driver_module._percentile([1.0, 2.0], 50) == 1.0
    assert not driver_module._DecodeProbe(b"identity").enabled
    assert driver_module._DecodeProbe(b"gzip").feed(gzip.compress(b"x"))
    monkeypatch.setattr(driver_module, "_make_zstd_decompressor", lambda: None)
    assert not driver_module._DecodeProbe(b"zstd").enabled

    reader = asyncio.StreamReader()
    reader.feed_data(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")
    response = await driver_module._read_response(
        reader,
        no_body=False,
        request_started=0.0,
        decode_probe=True,
        clock=lambda: 0.0,
    )
    assert response.decodable_ms is None


async def test_worker_excludes_mismatches_and_keeps_expected_error_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mismatch = await _run_fake(
        monkeypatch,
        _response(200, b"bad", b"identity"),
        _target(expected_status=200, expected_content_encoding=b"gzip"),
    )
    assert mismatch.requests == 1
    assert mismatch.errors == 1
    assert mismatch.mismatches == 1
    assert mismatch.lat_ms_p50 is None
    assert mismatch.first_byte_ms_p50 is None
    assert mismatch.bytes_read == 0

    expected_error = await _run_fake(
        monkeypatch,
        _response(404, b"gone"),
        _target(expected_status=404),
    )
    assert expected_error.requests == 1
    assert expected_error.errors == 0
    assert expected_error.mismatches == 0
    assert expected_error.lat_ms_p50 is not None
    assert expected_error.bytes_read == 4
    assert expected_error.uncompressed_bytes == 4

    unexpected_error = await _run_fake(
        monkeypatch,
        _response(404, b"gone"),
        _target(),
    )
    assert unexpected_error.errors == 1
    assert unexpected_error.lat_ms_p50 is None


async def test_driver_uncompressed_bytes_aggregation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    known = await _run_fake(
        monkeypatch,
        _response(
            HTTP_OK,
            b"compressed",
            b"gzip",
            uncompressed_bytes=4096,
        ),
        _target(expected_status=HTTP_OK, expected_content_encoding=b"gzip"),
    )
    assert known.bytes_read == len(b"compressed")
    assert known.uncompressed_bytes == 4096

    unknown = await _run_fake(
        monkeypatch,
        _response(HTTP_OK, b"compressed", b"gzip"),
        _target(expected_status=HTTP_OK, expected_content_encoding=b"gzip"),
    )
    assert unknown.uncompressed_bytes is None

    responses = iter(
        (
            _response(HTTP_OK, b"", uncompressed_bytes=0),
            _response(
                HTTP_OK,
                b"compressed",
                b"gzip",
                uncompressed_bytes=4096,
            ),
        )
    )

    async def fake_open(*args: Any, **kwargs: Any) -> tuple[Any, _Writer]:
        return asyncio.StreamReader(), _Writer()

    async def fake_read(*args: Any, **kwargs: Any) -> driver_module._ResponseRead:
        return next(responses)

    monkeypatch.setattr(asyncio, "open_connection", fake_open)
    monkeypatch.setattr(driver_module, "_read_response", fake_read)
    mixed = await driver_module._run_load(_target(expected_status=HTTP_OK), 1, None, 2)
    assert mixed.bytes_read == len(b"compressed")
    assert mixed.uncompressed_bytes == 4096


async def test_driver_result_to_dict_keeps_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _run_fake(
        monkeypatch,
        _response(200, b""),
        _target(),
    )
    payload = result.to_dict()
    assert payload["first_byte_ms_p50"] is None or isinstance(
        payload["first_byte_ms_p50"], float
    )
    null_result = driver_module.DriverResult(
        method="GET",
        path="/",
        concurrency=1,
        mode="count",
        requested_duration=None,
        requested_count=1,
        duration=1.0,
        requests=0,
        errors=0,
        status_counts={},
        rps=0.0,
        lat_ms_p50=None,
        lat_ms_p90=None,
        lat_ms_p99=None,
        lat_ms_mean=None,
        bytes_read=0,
        first_byte_ms_p50=None,
        first_byte_ms_p99=None,
        first_body_ms_p50=None,
        first_body_ms_p99=None,
        decodable_ms_p50=None,
        decodable_ms_p99=None,
        mismatches=0,
    )
    data = null_result.to_dict()
    assert data["lat_ms_p50"] is None
    assert data["first_byte_ms_p50"] is None
    assert data["uncompressed_bytes"] is None


async def test_driver_propfind_gzip_accepts_207_and_rejects_mismatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _target_for_workload(WORKLOAD_TABLE[PROPFIND_1_1000_GZIP])
    assert target.expected_status == PROPFIND_MULTI_STATUS
    assert target.expected_content_encoding == b"gzip"

    success = await _run_fake(
        monkeypatch,
        _response(PROPFIND_MULTI_STATUS, b"compressed", b"gzip"),
        target,
    )
    assert success.requests == 1
    assert success.errors == 0
    assert success.mismatches == 0
    assert success.lat_ms_p50 is not None
    assert success.bytes_read == len(b"compressed")

    wrong_status = await _run_fake(
        monkeypatch,
        _response(HTTP_OK, b"compressed", b"gzip"),
        target,
    )
    assert wrong_status.errors == 1
    assert wrong_status.mismatches == 1
    assert wrong_status.lat_ms_p50 is None

    wrong_encoding = await _run_fake(
        monkeypatch,
        _response(PROPFIND_MULTI_STATUS, b"raw", b"identity"),
        target,
    )
    assert wrong_encoding.errors == 1
    assert wrong_encoding.mismatches == 1
    assert wrong_encoding.lat_ms_p50 is None


async def test_driver_stream_gzip_accepts_200_gzip_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _target_for_workload(WORKLOAD_TABLE[GET_64M_TEXT_GZIP_STREAM])
    assert target.expected_status == HTTP_OK
    assert target.expected_content_encoding == b"gzip"

    success = await _run_fake(
        monkeypatch,
        _response(HTTP_OK, b"compressed-stream", b"gzip"),
        target,
    )
    assert success.requests == 1
    assert success.errors == 0
    assert success.mismatches == 0
    assert success.lat_ms_p50 is not None

    mismatch = await _run_fake(
        monkeypatch,
        _response(HTTP_OK, b"raw", b"identity"),
        target,
    )
    assert mismatch.errors == 1
    assert mismatch.mismatches == 1
    assert mismatch.lat_ms_p50 is None
