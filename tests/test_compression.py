import asyncio
import gzip
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

from asgi_webdav.config import Compression, Config
from asgi_webdav.constants import (
    COMPRESSION_SYNC_MAX_SIZE,
    COMPRESSION_WORKER_COUNT_MAX,
    COMPRESSION_WORKER_FIRST_BATCH_SIZE,
    DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH,
    DEFAULT_COMPRESSION_WORKER_COUNT,
    DAVCompressLevel,
    DAVResponseContentEncoding,
    DAVResponseContentType,
    DAVSenderName,
)
from asgi_webdav.provider import file_system as file_system_module
from asgi_webdav.request import parse_accept_encoding
from asgi_webdav.response import (
    COMPRESSION_STATE_KEY,
    CompressionLifespanWrapper,
    CompressionPoolClosed,
    CompressionPoolUnavailable,
    CompressionService,
    DAVResponse,
    DAVSenderGzip,
)

from .kits.asgi import ASGIFakeSend
from .kits.compression import make_request, response_with_body

BODY_SIZE = 2048
ONE_SHOT_SIZE = COMPRESSION_SYNC_MAX_SIZE + 1
FIRST_STREAM_CHUNK = b"a" * COMPRESSION_WORKER_FIRST_BATCH_SIZE
SECOND_STREAM_CHUNK = b"b" * COMPRESSION_SYNC_MAX_SIZE
SMALL_SIZE = 100
DISABLED_WORKER_COUNT = 0
EXPECTED_DEFAULT_WORKER_COUNT = 2
EXPECTED_DEFAULT_MINIMUM_LENGTH = DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH
PARALLEL_WORKER_COUNT = 2
INVALID_WORKER_COUNT = COMPRESSION_WORKER_COUNT_MAX + 1


def headers_lower(fake_send: ASGIFakeSend) -> dict[bytes, bytes]:
    return {key.lower(): value for key, value in fake_send.headers}


def test_parse_accept_encoding_edge_cases() -> None:
    assert parse_accept_encoding([]) is None
    assert parse_accept_encoding([(b"Accept-Encoding", b"")]) is None
    assert parse_accept_encoding(
        [
            (b"Accept-Encoding", b"GZip;q=0.5"),
            (b"accept-encoding", b"gzip;q=0.8, br;q=1"),
        ]
    ) == {"gzip": 0.5, "br": 1.0}
    parsed = parse_accept_encoding(
        [(b"accept-encoding", b"gzip;q=2, bad;q=bad, ok;q=1.0, \xff")]
    )
    assert parsed == {"ok": 1.0}


async def test_negotiation_prefers_quality_and_ties() -> None:
    response = response_with_body()
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"gzip;q=0.9, zstd;q=0.5")]),
    )
    assert response.matched_sender_name is DAVSenderName.GZIP
    assert response.content_encoding is DAVResponseContentEncoding.GZIP
    assert response.headers[b"Vary"] == b"Accept-Encoding"
    assert response.headers[b"Content-Encoding"] == b"gzip"

    response = response_with_body()
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"gzip;q=0.9, zstd;q=0.9")]),
    )
    assert response.matched_sender_name is DAVSenderName.ZSTD

    response = response_with_body()
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"gzip;q=0.9, deflate;q=0.9")]),
    )
    assert response.matched_sender_name is DAVSenderName.GZIP

    response = response_with_body()
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"identity;q=0.9, gzip;q=0.5")]),
    )
    assert response.matched_sender_name is DAVSenderName.RAW
    assert response.content_encoding is DAVResponseContentEncoding.IDENTITY


async def test_negotiation_small_body_threshold_and_identity_rejection() -> None:
    response = response_with_body(SMALL_SIZE)
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"gzip")]),
    )
    assert response.matched_sender_name is DAVSenderName.RAW
    assert response.headers[b"Vary"] == b"Accept-Encoding"

    response = response_with_body(SMALL_SIZE)
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"gzip, identity;q=0")]),
    )
    assert response.matched_sender_name is DAVSenderName.GZIP


async def test_negotiation_content_minimum_length_boundaries() -> None:
    cases = (
        (SMALL_SIZE, EXPECTED_DEFAULT_MINIMUM_LENGTH, DAVSenderName.RAW),
        (
            EXPECTED_DEFAULT_MINIMUM_LENGTH,
            EXPECTED_DEFAULT_MINIMUM_LENGTH,
            DAVSenderName.GZIP,
        ),
        (
            EXPECTED_DEFAULT_MINIMUM_LENGTH,
            EXPECTED_DEFAULT_MINIMUM_LENGTH + 1,
            DAVSenderName.RAW,
        ),
        (
            EXPECTED_DEFAULT_MINIMUM_LENGTH + 1,
            EXPECTED_DEFAULT_MINIMUM_LENGTH + 1,
            DAVSenderName.GZIP,
        ),
        (SMALL_SIZE, 0, DAVSenderName.GZIP),
    )
    for size, minimum_length, expected in cases:
        config = Config(compression=Compression(content_minimum_length=minimum_length))
        response = response_with_body(size)
        await response.process(
            config,
            make_request(headers=[(b"accept-encoding", b"gzip")]),
        )
        assert response.matched_sender_name is expected

    response = response_with_body(SMALL_SIZE)
    await response.process(
        Config(compression=Compression(content_minimum_length=4096)),
        make_request(headers=[(b"accept-encoding", b"gzip, identity;q=0")]),
    )
    assert response.matched_sender_name is DAVSenderName.GZIP

    response = response_with_body(SMALL_SIZE)
    response.content_length = None
    await response.process(
        Config(compression=Compression(content_minimum_length=4096)),
        make_request(headers=[(b"accept-encoding", b"gzip")]),
    )
    assert response.matched_sender_name is DAVSenderName.GZIP


async def test_head_negotiation_uses_configured_minimum_length() -> None:
    identity = DAVResponse(
        200,
        headers={b"Content-Type": b"text/plain"},
        representation_length=SMALL_SIZE,
        response_type=DAVResponseContentType.ANY,
    )
    await identity.process(
        Config(compression=Compression(content_minimum_length=4096)),
        make_request("HEAD", [(b"accept-encoding", b"gzip")]),
    )
    assert identity.matched_sender_name is DAVSenderName.RAW
    assert identity.content_length == SMALL_SIZE

    encoded = DAVResponse(
        200,
        headers={b"Content-Type": b"text/plain"},
        representation_length=4096,
        response_type=DAVResponseContentType.ANY,
    )
    await encoded.process(
        Config(compression=Compression(content_minimum_length=4096)),
        make_request("HEAD", [(b"accept-encoding", b"gzip")]),
    )
    assert encoded.content_encoding is DAVResponseContentEncoding.GZIP
    assert encoded.content_length is None


async def test_negotiation_rejects_and_clears_entity_headers() -> None:
    response = DAVResponse(
        200,
        headers={b"ETag": b'"abc"', b"Content-Language": b"en"},
        content=b"x" * BODY_SIZE,
    )
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"*;q=0")]),
    )
    assert response.status == 406
    assert response.content == b""
    assert response.matched_sender_name is DAVSenderName.RAW
    assert response.content_encoding is None
    lower = {key.lower(): value for key, value in response.headers.items()}
    assert b"etag" not in lower
    assert b"content-length" not in lower
    assert lower[b"vary"] == b"Accept-Encoding"


async def test_empty_response_skips_negotiation() -> None:
    response = DAVResponse(200)
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"*;q=0")]),
    )
    assert response.status == 200
    assert response.matched_sender_name is DAVSenderName.RAW
    assert b"Vary" not in response.headers


async def test_negotiation_hard_bypasses() -> None:
    response = DAVResponse(
        200,
        headers={b"Content-Encoding": b"br"},
        content=b"x" * BODY_SIZE,
    )
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"gzip")]),
    )
    assert response.matched_sender_name is DAVSenderName.RAW
    assert b"Vary" not in response.headers

    config = Config()
    config.compression.enable = False
    response = response_with_body()
    await response.process(
        config, make_request(headers=[(b"accept-encoding", b"gzip")])
    )
    assert response.matched_sender_name is DAVSenderName.RAW


async def test_rich_mime_type_matches_default_rule() -> None:
    response = DAVResponse(
        200,
        headers={b"Content-Type": b"application/xml; charset=utf-8"},
        content=b"<x/>" * 1024,
        response_type=DAVResponseContentType.ANY,
    )
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"gzip")]),
    )
    assert response.matched_sender_name is DAVSenderName.GZIP


async def test_head_negotiates_metadata_without_body_or_compression() -> None:
    headers = {
        b"Content-Type": b"text/plain",
        b"ETag": b'W/"base"',
        b"Content-Language": b"en",
    }
    identity = DAVResponse(
        200,
        headers=dict(headers),
        representation_length=BODY_SIZE,
        response_type=DAVResponseContentType.ANY,
    )
    await identity.process(Config(), make_request("HEAD"))
    assert identity.matched_sender_name is DAVSenderName.RAW
    assert identity.content_length == BODY_SIZE
    assert identity.headers[b"Vary"] == b"Accept-Encoding"

    encoded = DAVResponse(
        200,
        headers={b"Content-Type": b"text/plain", b"ETag": b'"strong"'},
        representation_length=BODY_SIZE,
        response_type=DAVResponseContentType.ANY,
    )
    await encoded.process(
        Config(),
        make_request("HEAD", [(b"accept-encoding", b"gzip")]),
    )
    assert encoded.matched_sender_name is DAVSenderName.RAW
    assert encoded.content_encoding is DAVResponseContentEncoding.GZIP
    assert encoded.content_length is None
    assert encoded.headers[b"Content-Encoding"] == b"gzip"
    assert encoded.headers[b"ETag"] == b'W/"strong"'
    assert b"Content-Length" not in encoded.headers


async def test_very_small_file_accepts_only_compression_when_identity_forbidden() -> (
    None
):
    response = response_with_body(SMALL_SIZE)
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"identity;q=0, gzip")]),
    )
    assert response.matched_sender_name is DAVSenderName.GZIP


async def test_compression_sender_one_shot_headers_and_length() -> None:
    content = b"hello " * 2000
    response = DAVResponse(200, content=content)
    sender = DAVSenderGzip(Config(), response)
    fake_send = ASGIFakeSend()
    await sender.send_it(fake_send)
    headers = headers_lower(fake_send)
    assert headers[b"content-encoding"] == b"gzip"
    assert headers[b"content-length"] == str(fake_send.body_content_length).encode()
    assert await_completed_body(fake_send.bodys) == content
    assert b"transfer-encoding" not in headers
    assert fake_send.start_event is not None
    assert "trailers" not in fake_send.start_event
    assert len(fake_send.bodys) == 1


def await_completed_body(bodys: list[bytes]) -> bytes:
    return gzip.decompress(b"".join(bodys))


async def test_streaming_gzip_emits_before_eof() -> None:
    class ObservingStream:
        def __init__(self) -> None:
            self.index = 0
            self.closed = False

        def __aiter__(self) -> "ObservingStream":
            return self

        async def __anext__(self) -> tuple[bytes, bool]:
            if self.index == 0:
                self.index += 1
                return FIRST_STREAM_CHUNK, True
            if self.index == 1:
                assert fake_send.body_calls > 0
                self.index += 1
                return SECOND_STREAM_CHUNK, False
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.closed = True

    stream = ObservingStream()
    response = DAVResponse(
        200,
        content=stream,
        content_length=len(FIRST_STREAM_CHUNK) + len(SECOND_STREAM_CHUNK),
    )
    fake_send = ASGIFakeSend()
    sender = DAVSenderGzip(Config(), response)
    await sender.send_it(fake_send)
    assert (
        gzip.decompress(b"".join(fake_send.bodys))
        == FIRST_STREAM_CHUNK + SECOND_STREAM_CHUNK
    )
    headers = headers_lower(fake_send)
    assert b"transfer-encoding" not in headers
    assert headers[b"content-encoding"] == b"gzip"


async def test_compression_sender_worker_runs_in_thread() -> None:
    class ThreadRecordingGzip(DAVSenderGzip):
        def __init__(
            self,
            config: Config,
            response: DAVResponse,
            service: CompressionService,
            thread_ids: list[int],
        ) -> None:
            super().__init__(config, response, service=service)
            self._thread_ids = thread_ids

        def _make_compressor(self) -> Any:
            self._thread_ids.append(threading.get_ident())
            return super()._make_compressor()

    service = CompressionService(1)
    thread_ids: list[int] = []
    content = b"hello world " * 10000
    sender = ThreadRecordingGzip(
        Config(), DAVResponse(200, content=content), service, thread_ids
    )
    fake_send = ASGIFakeSend()
    await sender.send_it(fake_send)
    assert gzip.decompress(b"".join(fake_send.bodys)) == content
    assert thread_ids and thread_ids[0] != threading.get_ident()
    await service.close()


async def test_compression_sender_falls_back_when_pool_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = CompressionService(1)

    def broken_submit(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("broken")

    monkeypatch.setattr(service._executor, "submit", broken_submit)
    sender = DAVSenderGzip(
        Config(), DAVResponse(200, content=b"x" * ONE_SHOT_SIZE), service=service
    )
    fake_send = ASGIFakeSend()
    await sender.send_it(fake_send)
    assert gzip.decompress(b"".join(fake_send.bodys)) == b"x" * ONE_SHOT_SIZE
    with pytest.raises(CompressionPoolUnavailable):
        await service.run(lambda: b"never")
    await service.close()


async def test_compression_sender_uses_worker_for_stream() -> None:
    content_chunks = [b"z" * COMPRESSION_WORKER_FIRST_BATCH_SIZE for _ in range(5)]

    class Chunks:
        def __init__(self) -> None:
            self.index = 0

        def __aiter__(self) -> "Chunks":
            return self

        async def __anext__(self) -> tuple[bytes, bool]:
            if self.index >= len(content_chunks):
                raise StopAsyncIteration
            index = self.index
            self.index += 1
            return content_chunks[index], index < len(content_chunks) - 1

        async def aclose(self) -> None:
            pass

    service = CompressionService(1)
    response = DAVResponse(
        200,
        content=Chunks(),
        content_length=sum(len(chunk) for chunk in content_chunks),
    )
    sender = DAVSenderGzip(Config(), response, service=service)
    fake_send = ASGIFakeSend()
    await sender.send_it(fake_send)
    assert gzip.decompress(b"".join(fake_send.bodys)) == b"".join(content_chunks)
    await service.close()


async def test_worker_service_limit_and_cancel_keeps_slot() -> None:
    service = CompressionService(1)
    started = threading.Event()
    second_started = threading.Event()
    gate = threading.Event()

    def first() -> str:
        started.set()
        assert gate.wait(2)
        return "first"

    task = asyncio.create_task(service.run(first))
    await asyncio.to_thread(started.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    def second() -> str:
        second_started.set()
        return "second"

    second_task = asyncio.create_task(service.run(second))
    assert not await asyncio.to_thread(second_started.wait, 0.05)
    gate.set()
    assert await second_task == "second"
    assert second_started.is_set()
    await service.close()


async def test_worker_service_allows_parallel_tasks_for_worker_count_two() -> None:
    service = CompressionService(PARALLEL_WORKER_COUNT)
    started = [threading.Event() for _ in range(PARALLEL_WORKER_COUNT)]
    gate = threading.Event()

    def task(index: int) -> int:
        started[index].set()
        assert gate.wait(2)
        return index

    first = asyncio.create_task(service.run(lambda: task(0)))
    second = asyncio.create_task(service.run(lambda: task(1)))
    assert await asyncio.to_thread(started[0].wait, 2)
    assert await asyncio.to_thread(started[1].wait, 2)
    gate.set()
    assert await first == 0
    assert await second == 1
    await service.close()


async def test_worker_service_close_rejects_waiters() -> None:
    service = CompressionService(1)
    started = threading.Event()
    gate = threading.Event()

    def first() -> str:
        started.set()
        assert gate.wait(2)
        return "first"

    task = asyncio.create_task(service.run(first))
    await asyncio.to_thread(started.wait, 2)
    waiter = asyncio.create_task(service.run(lambda: "waiter"))
    await asyncio.sleep(0)
    close_task = asyncio.create_task(service.close())
    with pytest.raises(CompressionPoolClosed):
        await asyncio.wait_for(waiter, 1)
    gate.set()
    assert await task == "first"
    await close_task
    with pytest.raises(CompressionPoolClosed):
        await service.run(lambda: "closed")
    assert service._active == 0


async def test_lifespan_wrapper_manages_service_and_forwards_http() -> None:
    events: list[dict[str, Any]] = []
    http_calls: list[object] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        http_calls.append(scope)

    async def receive_factory() -> Any:
        return {"type": "http.request"}

    captured_service: list[Any] = []

    async def send(event: Any) -> None:
        events.append(event)
        if event["type"] == "lifespan.startup.complete":
            captured_service.append(state[COMPRESSION_STATE_KEY])

    wrapper = CompressionLifespanWrapper(inner, Config())
    lifespan_events = iter(
        [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
    )

    async def lifespan_receive() -> Any:
        return next(lifespan_events)

    state: dict[str, Any] = {}
    lifespan_scope: Any = {"type": "lifespan", "state": state}
    await wrapper(lifespan_scope, lifespan_receive, send)
    assert [event["type"] for event in events] == [
        "lifespan.startup.complete",
        "lifespan.shutdown.complete",
    ]
    assert len(captured_service) == 1
    service = captured_service[0]
    assert isinstance(service, CompressionService)
    assert service._closed is True
    assert COMPRESSION_STATE_KEY not in state
    assert http_calls == []

    http_scope: Any = {"type": "http"}
    await wrapper(http_scope, receive_factory, send)
    assert http_calls == [http_scope]


async def test_lifespan_wrapper_skips_pool_when_disabled_or_zero() -> None:
    async def inner(scope: Any, receive: Any, send: Any) -> None:
        return None

    for config in (
        Config(compression=Compression(worker_count=DISABLED_WORKER_COUNT)),
        Config(compression=Compression(enable=False)),
    ):
        wrapper = CompressionLifespanWrapper(inner, config)
        lifecycle = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

        async def receive() -> Any:
            return next(lifecycle)

        sent: list[dict[str, Any]] = []

        async def send(event: Any) -> None:
            sent.append(event)

        state: dict[str, Any] = {}
        await wrapper(cast(Any, {"type": "lifespan", "state": state}), receive, send)
        assert COMPRESSION_STATE_KEY not in state
        assert [event["type"] for event in sent] == [
            "lifespan.startup.complete",
            "lifespan.shutdown.complete",
        ]


def test_compression_default_worker_count() -> None:
    assert DEFAULT_COMPRESSION_WORKER_COUNT == EXPECTED_DEFAULT_WORKER_COUNT
    assert Compression().worker_count == EXPECTED_DEFAULT_WORKER_COUNT


def test_compression_default_content_minimum_length() -> None:
    assert Compression().content_minimum_length == EXPECTED_DEFAULT_MINIMUM_LENGTH


def test_compression_legacy_positional_worker_count() -> None:
    compression = Compression(
        True,
        True,
        True,
        True,
        DAVCompressLevel.RECOMMEND,
        "",
        DISABLED_WORKER_COUNT,
    )
    assert compression.worker_count == DISABLED_WORKER_COUNT
    assert compression.content_minimum_length == EXPECTED_DEFAULT_MINIMUM_LENGTH


def test_compression_config_validation() -> None:
    for value in (True, -1, INVALID_WORKER_COUNT, 1.5, "1"):
        with pytest.raises(ValueError):
            Compression(worker_count=value)  # type: ignore[arg-type]
    for value in (True, -1, 1.5, "1"):
        with pytest.raises(ValueError):
            Compression(content_minimum_length=value)  # type: ignore[arg-type]


async def test_file_stream_aclose_before_iteration_closes_probe_file(
    tmp_path: Path,
) -> None:
    target = tmp_path / "file.txt"
    target.write_bytes(b"data")
    fp = target.open("rb")
    probe = file_system_module._FileProbe(None, fp, b"")
    stream = file_system_module._dav_response_body_stream(probe, len(b"data"))
    assert not fp.closed
    await stream.aclose()
    assert fp.closed
    await stream.aclose()
    assert fp.closed


async def test_file_stream_cancel_drains_read_before_closing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "file.txt"
    target.write_bytes(b"data")
    fp = target.open("rb")
    probe = file_system_module._FileProbe(None, fp, b"")
    stream = file_system_module._dav_response_body_stream(probe, len(b"data"))
    assert await stream.__anext__() == (b"", True)

    started = asyncio.Event()
    release = asyncio.Event()
    real_read = file_system_module._read_block

    async def delayed_read(
        actual_fp: Any, size: int, is_last: bool, seek_to: int | None = None
    ) -> bytes:
        started.set()
        await release.wait()
        return real_read(actual_fp, size, is_last, seek_to)

    monkeypatch.setattr(file_system_module, "_read_block_async", delayed_read)

    async def call_anext() -> tuple[bytes, bool]:
        return await stream.__anext__()

    async def call_aclose() -> None:
        await stream.aclose()

    next_task = asyncio.create_task(call_anext())
    await started.wait()
    next_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await next_task
    close_task = asyncio.create_task(call_aclose())
    await asyncio.sleep(0)
    assert not close_task.done()
    assert not fp.closed
    release.set()
    await close_task
    assert fp.closed


@pytest.mark.parametrize("status", [103, 204, 205, 206, 304, 416])
async def test_hard_bypass_statuses_never_negotiate(status: int) -> None:
    body = b"x" * BODY_SIZE
    response = DAVResponse(status, content=body)
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"identity;q=0, gzip")]),
    )
    assert response.status == status
    assert response.matched_sender_name is DAVSenderName.RAW
    assert response.content_encoding is None
    assert response.content == body
    assert b"Vary" not in response.headers


async def test_service_close_cancels_queued_submitted_future() -> None:
    service = CompressionService(2)
    service._executor.shutdown(wait=True)
    service._executor = ThreadPoolExecutor(max_workers=1)
    started = threading.Event()
    gate = threading.Event()

    def first() -> str:
        started.set()
        assert gate.wait(2)
        return "first"

    first_task = asyncio.create_task(service.run(first))
    await asyncio.to_thread(started.wait, 2)

    def second() -> str:
        return "second"

    second_task = asyncio.create_task(service.run(second))
    await asyncio.sleep(0)
    close_task = asyncio.create_task(service.close())
    with pytest.raises(CompressionPoolClosed):
        await asyncio.wait_for(second_task, 2)
    assert not close_task.done()
    gate.set()
    assert await first_task == "first"
    await asyncio.wait_for(close_task, 2)
    assert service._active == 0


async def test_service_close_shares_completion_and_survives_cancellation() -> None:
    service = CompressionService(1)
    started = threading.Event()
    gate = threading.Event()

    def first() -> str:
        started.set()
        assert gate.wait(2)
        return "first"

    run_task = asyncio.create_task(service.run(first))
    await asyncio.to_thread(started.wait, 2)
    close_task = asyncio.create_task(service.close())
    await asyncio.sleep(0)
    shared_close = service._close_task
    assert shared_close is not None
    second_close_task = asyncio.create_task(service.close())
    await asyncio.sleep(0)
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task
    assert service._close_task is shared_close
    assert not shared_close.done()
    gate.set()
    assert await run_task == "first"
    await asyncio.wait_for(second_close_task, 2)
    assert shared_close.done()
    assert service._active == 0


async def test_granted_waiter_rechecks_closed_before_submit() -> None:
    service = CompressionService(1)
    service._active = 1
    service._idle.clear()
    task = asyncio.create_task(service.run(lambda: "never"))
    await asyncio.sleep(0)
    waiter = service._waiters.popleft()
    close_task = asyncio.create_task(service.close())
    await asyncio.sleep(0)
    waiter.set_result(None)
    with pytest.raises(CompressionPoolClosed):
        await asyncio.wait_for(task, 2)
    await asyncio.wait_for(close_task, 2)
    assert service._active == 0


async def test_granted_waiter_rechecks_unavailable_before_submit() -> None:
    service = CompressionService(1)
    service._active = 1
    service._idle.clear()
    task = asyncio.create_task(service.run(lambda: "never"))
    await asyncio.sleep(0)
    waiter = service._waiters.popleft()
    waiter.set_result(None)
    service._mark_unavailable(RuntimeError("boom"))
    with pytest.raises(CompressionPoolUnavailable):
        await asyncio.wait_for(task, 2)
    assert service._active == 0
    await service.close()


async def test_one_shot_closed_pool_falls_back_sync() -> None:
    service = CompressionService(1)
    await service.close()
    content = b"x" * ONE_SHOT_SIZE
    sender = DAVSenderGzip(Config(), DAVResponse(200, content=content), service=service)
    fake_send = ASGIFakeSend()
    await sender.send_it(fake_send)
    assert gzip.decompress(b"".join(fake_send.bodys)) == content
