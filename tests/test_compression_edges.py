import asyncio
import gzip
import threading
from typing import Any, cast

import pytest

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    COMPRESSION_WORKER_FIRST_BATCH_SIZE,
    DAVRangeType,
    DAVResponseBodyGenerator,
    DAVResponseContentEncoding,
    DAVResponseContentRange,
    DAVResponseContentType,
    DAVSenderName,
)
from asgi_webdav.response import (
    COMPRESSION_STATE_KEY,
    CompressionLifespanWrapper,
    CompressionPoolClosed,
    CompressionPoolUnavailable,
    CompressionService,
    DAVResponse,
    DAVSenderGzip,
)
from asgi_webdav.response.common import (
    merge_vary_header,
    remove_header,
    response_start_headers,
    set_header,
)
from asgi_webdav.response.compression import _iter_compression_batches

from .kits.asgi import ASGIFakeSend
from .kits.compression import make_request, response_with_body

BODY_SIZE = 2048
FIRST_BATCH = b"a" * COMPRESSION_WORKER_FIRST_BATCH_SIZE
SMALL_FINAL = b"tail"


async def test_unsupported_coding_falls_back_to_identity() -> None:
    response = response_with_body()
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"br")]),
    )
    assert response.matched_sender_name is DAVSenderName.RAW
    assert response.content_encoding is DAVResponseContentEncoding.IDENTITY


async def test_deflate_selection() -> None:
    response = response_with_body()
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"deflate")]),
    )
    assert response.matched_sender_name is DAVSenderName.DEFLATE
    assert response.content_encoding is DAVResponseContentEncoding.DEFLATE


async def test_hard_bypass_for_range_and_status() -> None:
    ranged = DAVResponse(
        206,
        content=b"x" * BODY_SIZE,
        content_range=DAVResponseContentRange(DAVRangeType.RANGE, 0, 100, 200),
    )
    await ranged.process(
        Config(), make_request(headers=[(b"accept-encoding", b"gzip")])
    )
    assert ranged.matched_sender_name is DAVSenderName.RAW
    assert b"Vary" not in ranged.headers

    reset = DAVResponse(205, content=b"x" * BODY_SIZE)
    await reset.process(Config(), make_request(headers=[(b"accept-encoding", b"gzip")]))
    assert reset.matched_sender_name is DAVSenderName.RAW

    no_type = DAVResponse(
        200, content=b"x" * BODY_SIZE, response_type=DAVResponseContentType.ANY
    )
    await no_type.process(
        Config(), make_request(headers=[(b"accept-encoding", b"gzip")])
    )
    assert no_type.matched_sender_name is DAVSenderName.RAW


async def test_content_range_header_hard_bypasses_non_206() -> None:
    response = DAVResponse(
        200,
        content=b"x" * BODY_SIZE,
        content_range=DAVResponseContentRange(DAVRangeType.RANGE, 0, 100, 200),
    )
    await response.process(
        Config(), make_request(headers=[(b"accept-encoding", b"gzip")])
    )
    assert response.matched_sender_name is DAVSenderName.RAW
    assert b"Vary" not in response.headers


async def test_head_rejects_and_uncompressible_metadata() -> None:
    rejected = DAVResponse(
        200,
        headers={b"Content-Type": b"text/plain"},
        representation_length=BODY_SIZE,
        response_type=DAVResponseContentType.ANY,
    )
    await rejected.process(
        Config(),
        make_request("HEAD", [(b"accept-encoding", b"*;q=0")]),
    )
    assert rejected.status == 406
    assert rejected.content_encoding is None
    assert rejected.matched_sender_name is DAVSenderName.RAW

    binary = DAVResponse(
        200,
        headers={b"Content-Type": b"application/octet-stream"},
        representation_length=BODY_SIZE,
        response_type=DAVResponseContentType.ANY,
    )
    await binary.process(
        Config(),
        make_request("HEAD", [(b"accept-encoding", b"gzip")]),
    )
    assert binary.matched_sender_name is DAVSenderName.RAW
    assert binary.content_length == BODY_SIZE
    assert b"Vary" not in binary.headers

    directory = DAVResponse(
        200,
        headers={b"Content-Type": b"text/html"},
        response_type=DAVResponseContentType.ANY,
    )
    await directory.process(
        Config(),
        make_request("HEAD", [(b"accept-encoding", b"gzip")]),
    )
    assert directory.matched_sender_name is DAVSenderName.RAW
    assert b"Vary" not in directory.headers


async def test_rejection_keeps_authentication_headers() -> None:
    response = DAVResponse(
        200,
        headers={b"WWW-Authenticate": b'Basic realm="x"'},
        content=b"x" * BODY_SIZE,
    )
    await response.process(
        Config(),
        make_request(headers=[(b"accept-encoding", b"*;q=0")]),
    )
    assert response.status == 406
    assert response.headers[b"WWW-Authenticate"] == b'Basic realm="x"'
    assert response.headers[b"Vary"] == b"Accept-Encoding"


def test_header_helpers_are_case_insensitive_and_dedupe() -> None:
    headers: dict[bytes, bytes] = {b"content-length": b"1", b"Vary": b"Origin"}
    set_header(headers, b"Content-Length", b"2")
    assert headers == {b"Content-Length": b"2", b"Vary": b"Origin"}
    merge_vary_header(headers, b"Accept-Encoding")
    assert headers[b"Vary"] == b"Origin, Accept-Encoding"
    remove_header(headers, b"CONTENT-LENGTH")
    assert b"Content-Length" not in headers

    start_headers = response_start_headers(
        {
            b"Vary": b"Origin",
            b"vary": b"Accept-Encoding",
            b"X-Test": b"one",
            b"x-test": b"two",
        }
    )
    assert dict(start_headers) == {
        b"vary": b"Origin, Accept-Encoding",
        b"x-test": b"two",
    }


async def source_tuples(
    values: list[tuple[bytes, bool]],
) -> DAVResponseBodyGenerator:
    for value in values:
        yield value


async def test_compression_batch_iterator_edge_shapes() -> None:
    batches = [
        ([len(part) for part in batch], final)
        async for batch, final in _iter_compression_batches(
            source_tuples(
                [
                    (b"", True),
                    (b"abc", True),
                    (b"xy", False),
                ]
            )
        )
    ]
    assert batches[0] == ([3], False)
    assert batches[-1] == ([2], True)

    inside_limit = [
        ([len(part) for part in batch], final)
        async for batch, final in _iter_compression_batches(
            source_tuples(
                [(b"x" * COMPRESSION_WORKER_FIRST_BATCH_SIZE, True), (b"", False)]
            )
        )
    ]
    assert inside_limit[1] == ([], True)

    started = [
        ([len(part) for part in batch], final)
        async for batch, final in _iter_compression_batches(
            source_tuples([(b"abc", True)])
        )
    ]
    assert started == [([3], False), ([], True)]

    exact_final = [
        ([len(part) for part in batch], final)
        async for batch, final in _iter_compression_batches(
            source_tuples([(b"x" * COMPRESSION_WORKER_FIRST_BATCH_SIZE, False)])
        )
    ]
    assert exact_final == [([COMPRESSION_WORKER_FIRST_BATCH_SIZE], True)]


async def test_worker_stream_batches_final_short_chunk() -> None:
    class Pieces:
        def __init__(self) -> None:
            self.values = [(FIRST_BATCH, True), (SMALL_FINAL, False)]
            self.index = 0
            self.closed = False

        def __aiter__(self) -> "Pieces":
            return self

        async def __anext__(self) -> tuple[bytes, bool]:
            if self.index >= len(self.values):
                raise StopAsyncIteration
            value = self.values[self.index]
            self.index += 1
            return value

        async def aclose(self) -> None:
            self.closed = True

    service = CompressionService(1)
    pieces = Pieces()
    response = DAVResponse(
        200,
        content=pieces,
        content_length=len(FIRST_BATCH) + len(SMALL_FINAL),
    )
    sender = DAVSenderGzip(Config(), response, service=service)
    fake_send = ASGIFakeSend()
    await sender.send_it(fake_send)
    assert gzip.decompress(b"".join(fake_send.bodys)) == FIRST_BATCH + SMALL_FINAL
    await service.close()


class EndsWithoutFinalFlag:
    def __init__(self) -> None:
        self._sent = False

    def __aiter__(self) -> "EndsWithoutFinalFlag":
        return self

    async def __anext__(self) -> tuple[bytes, bool]:
        if not self._sent:
            self._sent = True
            return b"data", True
        raise StopAsyncIteration

    async def aclose(self) -> None:
        pass


async def test_sync_sender_finishes_source_that_stops_without_flag() -> None:
    response = DAVResponse(200, content=EndsWithoutFinalFlag())
    sender = DAVSenderGzip(Config(), response)
    fake_send = ASGIFakeSend()
    await sender.send_it(fake_send)
    assert gzip.decompress(b"".join(fake_send.bodys)) == b"data"


class FiveChunks:
    def __init__(self) -> None:
        self.index = 0
        self.closed = False

    def __aiter__(self) -> "FiveChunks":
        return self

    async def __anext__(self) -> tuple[bytes, bool]:
        if self.index >= 5:
            raise StopAsyncIteration
        index = self.index
        self.index += 1
        return b"z" * COMPRESSION_WORKER_FIRST_BATCH_SIZE, index < 4

    async def aclose(self) -> None:
        self.closed = True


async def test_worker_stream_unavailable_falls_back_for_all_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = CompressionService(1)

    def broken_submit(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("broken")

    monkeypatch.setattr(service._executor, "submit", broken_submit)
    chunks = FiveChunks()
    response = DAVResponse(
        200, content=chunks, content_length=5 * COMPRESSION_WORKER_FIRST_BATCH_SIZE
    )
    sender = DAVSenderGzip(Config(), response, service=service)
    fake_send = ASGIFakeSend()
    await sender.send_it(fake_send)
    assert gzip.decompress(b"".join(fake_send.bodys)) == b"z" * (
        5 * COMPRESSION_WORKER_FIRST_BATCH_SIZE
    )
    await service.close()


async def test_worker_stream_failure_after_start_aborts() -> None:
    class FailingSecondBatch(DAVSenderGzip):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.calls = 0

        async def _run_batch(
            self,
            session: Any,
            chunks: Any,
            finish: bool,
        ) -> bytes:
            self.calls += 1
            if self.calls == 2:
                raise CompressionPoolUnavailable("late")
            return await super()._run_batch(session, chunks, finish)

    service = CompressionService(1)
    chunks = FiveChunks()
    response = DAVResponse(
        200, content=chunks, content_length=5 * COMPRESSION_WORKER_FIRST_BATCH_SIZE
    )
    sender = FailingSecondBatch(Config(), response, service=service)
    fake_send = ASGIFakeSend()
    with pytest.raises(CompressionPoolUnavailable):
        await sender.send_it(fake_send)
    assert chunks.closed is False
    assert fake_send.bodys
    await service.close()


async def test_compression_watcher_decisions() -> None:
    service = CompressionService(1)
    sender_small = DAVSenderGzip(
        Config(), DAVResponse(200, content=b"x" * 10), service=service
    )
    assert sender_small._needs_disconnect_watcher() is False
    sender_big = DAVSenderGzip(
        Config(),
        DAVResponse(200, content=b"x" * (COMPRESSION_WORKER_FIRST_BATCH_SIZE + 1)),
        service=service,
    )
    assert sender_big._needs_disconnect_watcher() is True
    await service.close()

    stream_sender = DAVSenderGzip(Config(), DAVResponse(200, content=ENDLESS_STREAM()))
    assert stream_sender._needs_disconnect_watcher() is True


async def ENDLESS_STREAM() -> DAVResponseBodyGenerator:
    yield b"x", False


async def test_service_invalid_count_and_close_twice() -> None:
    with pytest.raises(ValueError):
        CompressionService(0)
    service = CompressionService(2)
    await service.close()
    await service.close()


async def test_cancel_waiting_acquire_and_close_rejects_canceled_waiter() -> None:
    service = CompressionService(1)
    started = threading.Event()
    gate = threading.Event()

    def first() -> str:
        started.set()
        assert gate.wait(2)
        return "first"

    first_task = asyncio.create_task(service.run(first))
    await asyncio.to_thread(started.wait, 2)
    second_task = asyncio.create_task(service.run(lambda: "second"))
    await asyncio.sleep(0)
    second_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second_task
    close_task = asyncio.create_task(service.close())
    await asyncio.sleep(0)
    gate.set()
    assert await first_task == "first"
    await close_task


async def test_acquire_granted_before_cancel_returns_slot() -> None:
    service = CompressionService(1)
    service._active = 1
    service._idle.clear()

    async def acquire() -> None:
        await service._acquire()

    task = asyncio.create_task(acquire())
    await asyncio.sleep(0)
    waiter = service._waiters.popleft()
    waiter.set_result(None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service._active == 0
    await service.close()


async def test_mark_unavailable_is_idempotent() -> None:
    service = CompressionService(1)
    service._mark_unavailable(RuntimeError("one"))
    service._mark_unavailable(RuntimeError("two"))
    await service.close()


async def test_reject_waiters_skips_already_done_future() -> None:
    service = CompressionService(1)
    waiter = asyncio.get_running_loop().create_future()
    waiter.cancel()
    service._waiters.append(waiter)
    service._reject_waiters(CompressionPoolClosed)
    assert not service._waiters
    await service.close()


class _FakeLifespanService:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.closed = False
        self.fail_close = False

    async def close(self) -> None:
        self.closed = True
        if self.fail_close:
            raise RuntimeError("close failed")


async def _run_wrapper(
    wrapper: CompressionLifespanWrapper,
    events: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    sent: list[dict[str, Any]] = []
    iterator = iter(events)

    async def receive() -> Any:
        return next(iterator)

    async def send(event: Any) -> None:
        sent.append(event)

    scope: dict[str, Any] = {"type": "lifespan"}
    if state is not None:
        scope["state"] = state
    await wrapper(cast(Any, scope), receive, send)
    return sent, scope.get("state")


async def inner_noop(scope: Any, receive: Any, send: Any) -> None:
    return None


async def test_lifespan_creates_state_when_scope_has_none() -> None:
    wrapper = CompressionLifespanWrapper(inner_noop, Config())
    sent, state = await _run_wrapper(
        wrapper,
        [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}],
    )
    assert [event["type"] for event in sent] == [
        "lifespan.startup.complete",
        "lifespan.shutdown.complete",
    ]
    assert state is not None
    assert COMPRESSION_STATE_KEY not in state


async def test_lifespan_startup_send_failure_closes_service() -> None:
    wrapper = CompressionLifespanWrapper(inner_noop, Config())
    sent: list[dict[str, Any]] = []
    lifecycle = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

    async def receive() -> Any:
        return next(lifecycle)

    async def send(event: Any) -> None:
        sent.append(event)
        if event["type"] == "lifespan.startup.complete":
            raise RuntimeError("send failed")

    scope: dict[str, Any] = {"type": "lifespan", "state": {}}
    await wrapper(cast(Any, scope), receive, send)
    assert [event["type"] for event in sent] == [
        "lifespan.startup.complete",
        "lifespan.startup.failed",
        "lifespan.shutdown.complete",
    ]
    assert COMPRESSION_STATE_KEY not in scope["state"]


async def test_lifespan_service_startup_and_shutdown_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_service(*args: object, **kwargs: object) -> _FakeLifespanService:
        raise RuntimeError("start failed")

    monkeypatch.setattr(
        "asgi_webdav.response.compression.CompressionService", broken_service
    )
    wrapper = CompressionLifespanWrapper(inner_noop, Config())
    sent, _ = await _run_wrapper(
        wrapper,
        [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}],
    )
    assert [event["type"] for event in sent] == [
        "lifespan.startup.failed",
        "lifespan.shutdown.complete",
    ]

    fake = _FakeLifespanService()
    fake.fail_close = True
    monkeypatch.setattr(
        "asgi_webdav.response.compression.CompressionService",
        lambda *args, **kwargs: fake,
    )
    wrapper2 = CompressionLifespanWrapper(inner_noop, Config())
    sent2, _ = await _run_wrapper(
        wrapper2,
        [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}],
    )
    assert [event["type"] for event in sent2] == [
        "lifespan.startup.complete",
        "lifespan.shutdown.failed",
    ]


async def test_worker_stream_closed_pool_falls_back_sync() -> None:
    service = CompressionService(1)
    await service.close()
    chunks = FiveChunks()
    content_length = 5 * COMPRESSION_WORKER_FIRST_BATCH_SIZE
    response = DAVResponse(200, content=chunks, content_length=content_length)
    sender = DAVSenderGzip(Config(), response, service=service)
    fake_send = ASGIFakeSend()
    await sender.send_it(fake_send)
    assert gzip.decompress(b"".join(fake_send.bodys)) == b"z" * content_length
    assert chunks.closed is False


async def test_worker_stream_closed_after_start_aborts_and_send_closes_source() -> None:
    class ClosedAfterFirstBatch(DAVSenderGzip):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.calls = 0

        async def _run_batch(
            self,
            session: Any,
            chunks: Any,
            finish: bool,
        ) -> bytes:
            self.calls += 1
            if self.calls == 2:
                raise CompressionPoolClosed("closed")
            return await super()._run_batch(session, chunks, finish)

    service = CompressionService(1)
    chunks = FiveChunks()
    content_length = 5 * COMPRESSION_WORKER_FIRST_BATCH_SIZE
    response = DAVResponse(200, content=chunks, content_length=content_length)
    sender = ClosedAfterFirstBatch(Config(), response, service=service)
    request = make_request()
    with pytest.raises(CompressionPoolClosed):
        await sender.send(request)
    assert chunks.closed is True
    await service.close()
