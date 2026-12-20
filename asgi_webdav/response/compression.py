from __future__ import annotations

import asyncio
import re
import sys
import zlib
from collections import deque
from collections.abc import AsyncGenerator, Callable, Sequence
from concurrent.futures import Future as ConcurrentFuture
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from logging import getLogger
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd  # pragma: no cover

from asgiref.typing import (
    ASGI3Application,
    ASGIReceiveCallable,
    ASGISendCallable,
    LifespanScope,
    Scope,
)

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    COMPRESSION_OUTPUT_MAX_INPUT,
    COMPRESSION_OUTPUT_SEND_SIZE,
    COMPRESSION_WORKER_BATCH_SIZE,
    COMPRESSION_WORKER_FIRST_BATCH_SIZE,
    DEFAULT_COMPRESSION_CONTENT_TYPE_RULE,
    DAVCompressLevel,
    DAVMethod,
    DAVResponseBodyStream,
    DAVResponseContentEncoding,
    DAVSenderName,
)
from asgi_webdav.runtime import log_runtime_info

from .common import (
    get_header,
    get_response_body_generator,
    merge_vary_header,
    remove_header,
    set_header,
)

if TYPE_CHECKING:
    from asgi_webdav.request import DAVRequest

    from .response import DAVResponse

logger = getLogger(__name__)

_T = TypeVar("_T")

COMPRESSION_STATE_KEY = "asgi_webdav.compression_service"


class CompressionPoolClosed(RuntimeError):
    """The compression worker pool has entered shutdown."""


class CompressionPoolUnavailable(RuntimeError):
    """The compression worker pool could not accept a task."""


class CompressionService:
    """Per-event-loop compression pool with bounded admission.

    Slots are returned only after the underlying worker task has finished.
    A cancelled caller therefore cannot make the pool over-commit while a
    submitted batch is still executing.
    """

    def __init__(self, worker_count: int) -> None:
        if worker_count <= 0:
            raise ValueError("worker_count must be positive")

        self._worker_count = worker_count
        self._loop = asyncio.get_running_loop()
        self._executor = ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="asgi-webdav-compress"
        )
        self._active = 0
        self._waiters: deque[asyncio.Future[None]] = deque()
        self._submitted: set[ConcurrentFuture[Any]] = set()
        self._close_task: asyncio.Task[None] | None = None
        self._closed = False
        self._unavailable = False
        self._idle = asyncio.Event()
        self._idle.set()

    async def run(self, function: Callable[[], _T]) -> _T:
        await self._acquire()
        try:
            concurrent_future = self._executor.submit(function)
        except Exception as exc:
            self._mark_unavailable(exc)
            self._release()
            raise CompressionPoolUnavailable(
                "compression worker pool could not start a worker"
            ) from exc

        self._submitted.add(concurrent_future)
        concurrent_future.add_done_callback(self._on_worker_done)
        asyncio_future = asyncio.wrap_future(concurrent_future, loop=self._loop)
        asyncio_future.add_done_callback(self._consume_future_exception)
        try:
            return await asyncio.shield(asyncio_future)
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if (
                (current_task is None or current_task.cancelling() == 0)
                and self._closed
                and concurrent_future.cancelled()
            ):
                raise CompressionPoolClosed(
                    "compression worker pool is closed"
                ) from None
            # Only a queued task can be cancelled here. A running task keeps
            # its slot until its completion callback runs.
            concurrent_future.cancel()
            raise

    async def close(self) -> None:
        if self._close_task is None:
            self._close_task = self._loop.create_task(self._close_impl())
        await asyncio.shield(self._close_task)

    async def _close_impl(self) -> None:
        self._closed = True
        self._reject_waiters(CompressionPoolClosed)
        for concurrent_future in tuple(self._submitted):
            concurrent_future.cancel()
        try:
            await self._idle.wait()
        finally:
            self._executor.shutdown(wait=False, cancel_futures=True)

    async def _acquire(self) -> None:
        if self._closed:
            raise CompressionPoolClosed("compression worker pool is closed")
        if self._unavailable:
            raise CompressionPoolUnavailable("compression worker pool is unavailable")

        if self._active < self._worker_count and not self._waiters:
            self._active += 1
            self._idle.clear()
            return

        waiter = self._loop.create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                # The slot was granted just before cancellation landed.
                self._release()
            else:
                with suppress(ValueError):
                    self._waiters.remove(waiter)
            raise
        except BaseException:
            with suppress(ValueError):
                self._waiters.remove(waiter)
            raise

        if self._closed:
            self._release()
            raise CompressionPoolClosed("compression worker pool is closed")
        if self._unavailable:
            self._release()
            raise CompressionPoolUnavailable("compression worker pool is unavailable")

    def _on_worker_done(self, future: ConcurrentFuture[Any]) -> None:
        with suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._finish_worker, future)

    def _finish_worker(self, future: ConcurrentFuture[Any]) -> None:
        self._submitted.discard(future)
        self._release()

    def _release(self) -> None:
        while self._waiters and not (self._closed or self._unavailable):
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return

        self._active -= 1
        if self._active == 0:
            self._idle.set()

    def _consume_future_exception(self, future: asyncio.Future[Any]) -> None:
        with suppress(BaseException):
            future.exception()

    def _mark_unavailable(self, error: BaseException) -> None:
        if self._unavailable:
            return
        self._unavailable = True
        logger.warning(f"compression worker pool unavailable, using sync mode: {error}")
        self._reject_waiters(CompressionPoolUnavailable)

    def _reject_waiters(self, error_type: type[RuntimeError]) -> None:
        message = (
            "compression worker pool is closed"
            if error_type is CompressionPoolClosed
            else "compression worker pool is unavailable"
        )
        while self._waiters:
            waiter = self._waiters.popleft()
            if waiter.done():
                continue
            waiter.set_exception(error_type(message))
            waiter.add_done_callback(self._consume_future_exception)


class CompressionLifespanWrapper:
    """Handle ASGI lifespan for the default HTTP application stack."""

    def __init__(
        self,
        app: ASGI3Application,
        config: Config,
    ) -> None:
        self.app = app
        self._config = config
        self._runtime_logged = False

    def _log_runtime_once(self) -> None:
        if not self._runtime_logged:
            self._runtime_logged = True
            log_runtime_info()

    async def __call__(
        self,
        scope: Scope,
        receive: ASGIReceiveCallable,
        send: ASGISendCallable,
    ) -> None:
        if scope["type"] != "lifespan":
            self._log_runtime_once()
            await self.app(scope, receive, send)
            return

        await self._handle_lifespan(scope, receive, send)

    async def _handle_lifespan(
        self, scope: LifespanScope, receive: ASGIReceiveCallable, send: ASGISendCallable
    ) -> None:
        service: CompressionService | None = None
        compression = self._config.compression
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                self._log_runtime_once()
                state = scope.get("state")
                try:
                    if compression.enable and compression.worker_count > 0:
                        service = CompressionService(compression.worker_count)
                        if state is None:
                            state = {}
                            scope["state"] = state
                        state[COMPRESSION_STATE_KEY] = service
                    await send({"type": "lifespan.startup.complete"})
                except Exception as exc:
                    if service is not None:
                        await service.close()
                        service = None
                        if state is not None:
                            state.pop(COMPRESSION_STATE_KEY, None)
                    await send(
                        {
                            "type": "lifespan.startup.failed",
                            "message": str(exc),
                        }
                    )
            elif message["type"] == "lifespan.shutdown":
                try:
                    if service is not None:
                        state = scope.get("state")
                        if state is not None:
                            state.pop(COMPRESSION_STATE_KEY, None)
                        await service.close()
                        service = None
                    await send({"type": "lifespan.shutdown.complete"})
                except Exception as exc:
                    await send(
                        {
                            "type": "lifespan.shutdown.failed",
                            "message": str(exc),
                        }
                    )
                return


@dataclass(frozen=True, slots=True)
class EncodingDecision:
    encoding: DAVResponseContentEncoding | None
    identity_acceptable: bool


class CompressorLike(Protocol):
    def compress(self, data: bytes | memoryview) -> bytes: ...  # pragma: no cover

    def flush(self) -> bytes: ...  # pragma: no cover


def _enabled_compression_encodings(
    config: Config,
) -> list[tuple[DAVResponseContentEncoding, str, int]]:
    encodings: list[tuple[DAVResponseContentEncoding, str, int]] = list()
    if config.compression.enable_zstd:
        encodings.append((DAVResponseContentEncoding.ZSTD, "zstd", 0))
    if config.compression.enable_gzip:
        encodings.append((DAVResponseContentEncoding.GZIP, "gzip", 1))
    if config.compression.enable_deflate:
        encodings.append((DAVResponseContentEncoding.DEFLATE, "deflate", 2))
    return encodings


def _select_content_encoding(
    config: Config, qualities: dict[str, float] | None
) -> EncodingDecision:
    if qualities is None:
        return EncodingDecision(DAVResponseContentEncoding.IDENTITY, True)

    enabled = _enabled_compression_encodings(config)

    wildcard_quality = qualities.get("*")
    candidates: list[tuple[float, int, DAVResponseContentEncoding]] = list()
    for encoding, token, order in enabled:
        quality = qualities.get(token, wildcard_quality)
        if quality is not None and quality > 0:
            candidates.append((quality, -order, encoding))

    if "identity" in qualities:
        identity_quality: float | None = qualities["identity"]
    elif wildcard_quality is not None:
        identity_quality = wildcard_quality
    else:
        identity_quality = None
    identity_acceptable = identity_quality is None or identity_quality > 0

    if candidates:
        best_quality, _order, best_encoding = max(candidates)
        if identity_quality is not None and identity_quality > best_quality:
            return EncodingDecision(
                DAVResponseContentEncoding.IDENTITY, identity_acceptable
            )
        return EncodingDecision(best_encoding, identity_acceptable)

    if identity_acceptable:
        return EncodingDecision(DAVResponseContentEncoding.IDENTITY, True)
    return EncodingDecision(None, False)


def can_be_compressed(
    content_type_from_header: str, content_type_user_rule: str
) -> bool:
    media_type = content_type_from_header.split(";", 1)[0].strip().lower()
    if re.match(
        DEFAULT_COMPRESSION_CONTENT_TYPE_RULE,
        media_type,
        flags=re.IGNORECASE,
    ):
        return True
    if content_type_user_rule != "" and re.match(
        content_type_user_rule, content_type_from_header
    ):
        return True
    return False


def compression_level_for(
    level: DAVCompressLevel, encoding: DAVResponseContentEncoding
) -> int:
    if encoding is DAVResponseContentEncoding.GZIP:
        if level is DAVCompressLevel.FAST:
            return 1
        if level is DAVCompressLevel.BEST:
            return 9
        return 4
    if encoding is DAVResponseContentEncoding.DEFLATE:
        if level is DAVCompressLevel.FAST:
            return zlib.Z_BEST_SPEED
        if level is DAVCompressLevel.BEST:
            return zlib.Z_BEST_COMPRESSION
        return zlib.Z_DEFAULT_COMPRESSION
    if encoding is DAVResponseContentEncoding.ZSTD:
        if level is DAVCompressLevel.FAST:
            return 1
        if level is DAVCompressLevel.BEST:
            return 19
        return zstd.COMPRESSION_LEVEL_DEFAULT
    raise ValueError(f"unsupported compression encoding: {encoding!r}")


class _ZlibCompressorAdapter:
    def __init__(self, level: int, wbits: int) -> None:
        self._compressor = zlib.compressobj(level, zlib.DEFLATED, wbits)

    def compress(self, data: bytes | memoryview) -> bytes:
        return self._compressor.compress(data)

    def flush(self) -> bytes:
        return self._compressor.flush()


class _ZstdCompressorAdapter:
    def __init__(self, level: int) -> None:
        self._compressor = zstd.ZstdCompressor(level=level)

    def compress(self, data: bytes | memoryview) -> bytes:
        return self._compressor.compress(data)

    def flush(self) -> bytes:
        return self._compressor.flush()


class _CompressionSession:
    """Sequential compressor state handed between worker batches."""

    def __init__(self, factory: Callable[[], CompressorLike]) -> None:
        self._factory = factory
        self._compressor: CompressorLike | None = None

    def process(self, chunks: Sequence[bytes | memoryview], finish: bool) -> bytes:
        if self._compressor is None:
            self._compressor = self._factory()
        outputs: list[bytes] = list()
        for chunk in chunks:
            data = self._compressor.compress(chunk)
            if data:
                outputs.append(data)
        if finish:
            tail = self._compressor.flush()
            if tail:
                outputs.append(tail)
            self._compressor = None
        return b"".join(outputs)


async def _iter_compression_batches(
    source: DAVResponseBodyStream,
) -> AsyncGenerator[tuple[list[memoryview], bool]]:
    """Bound worker batch sizes while preserving the first data promptly."""
    first_batch = True
    batch: list[memoryview] = list()
    batch_size = 0
    limit = COMPRESSION_WORKER_FIRST_BATCH_SIZE

    async for raw_chunk, more_body in source:
        view = memoryview(raw_chunk)
        last_event = not more_body
        if not view:
            if last_event:
                yield batch, True
                return
            continue

        while view:
            room = limit - batch_size
            piece = view[:room]
            view = view[room:]
            batch.append(piece)
            batch_size += len(piece)
            if batch_size >= limit:
                is_final = last_event and not view
                yield batch, is_final
                if is_final:
                    return
                batch = list()
                batch_size = 0
                limit = COMPRESSION_WORKER_BATCH_SIZE
                first_batch = False

        if last_event:
            yield batch, True
            return
        if first_batch and batch:
            yield batch, False
            batch = list()
            batch_size = 0
            limit = COMPRESSION_WORKER_BATCH_SIZE
            first_batch = False

    yield batch, True


@dataclass(slots=True)
class _CompressionOutputBuffer:
    pending: bytearray = field(default_factory=bytearray)
    pending_input: int = 0
    sent_first: bool = False

    def append(self, output: bytes, input_size: int) -> None:
        self.pending.extend(output)
        self.pending_input += input_size

    def ready_to_flush(self) -> bool:
        return bool(self.pending) and (
            not self.sent_first
            or len(self.pending) >= COMPRESSION_OUTPUT_SEND_SIZE
            or self.pending_input >= COMPRESSION_OUTPUT_MAX_INPUT
        )

    def take(self) -> bytes:
        body = bytes(self.pending)
        self.pending.clear()
        self.pending_input = 0
        self.sent_first = True
        return body


def is_compressible_response(
    response: DAVResponse, config: Config, *, length: int | None
) -> bool:
    if not config.compression.enable or not _enabled_compression_encodings(config):
        return False
    if response.status < 200 or response.status in {204, 205, 206, 304, 416}:
        return False
    if response.content_range is not None:
        return False
    if get_header(response.headers, b"Content-Encoding") is not None:
        return False
    if length == 0:
        return False
    content_type = get_header(response.headers, b"Content-Type")
    if content_type is None:
        return False
    return can_be_compressed(
        content_type.decode("latin-1"),
        config.compression.content_type_user_rule,
    )


def choose_encoding(
    config: Config,
    qualities: dict[str, float] | None,
    *,
    length: int | None,
) -> EncodingDecision:
    decision = _select_content_encoding(config, qualities)
    if (
        length is not None
        and length < config.compression.content_minimum_length
        and decision.identity_acceptable
    ):
        return EncodingDecision(DAVResponseContentEncoding.IDENTITY, True)
    return decision


def apply_encoded_headers(
    response: DAVResponse, encoding: DAVResponseContentEncoding
) -> None:
    set_header(
        response.headers,
        b"Content-Encoding",
        encoding.value.encode("ascii"),
    )
    etag = get_header(response.headers, b"ETag")
    if etag is not None and not etag.startswith(b"W/"):
        set_header(response.headers, b"ETag", b"W/" + etag)


async def reject_not_acceptable(response: DAVResponse) -> None:
    await response.aclose()
    retained: dict[bytes, bytes] = dict()
    for key, value in response.headers.items():
        if key.lower() in {
            b"authentication-info",
            b"www-authenticate",
            b"vary",
        }:
            retained[key] = value
    response.headers = retained
    response.status = 406
    response.content = b""
    response.content_body_generator = get_response_body_generator(b"")
    response.content_length = 0
    response.content_range = None
    response.representation_length = None
    response.content_encoding = None
    response.matched_sender_name = DAVSenderName.RAW


def process_head_compression(
    response: DAVResponse, config: Config, request: DAVRequest, length: int
) -> EncodingDecision:
    if not is_compressible_response(response, config, length=length):
        response.matched_sender_name = DAVSenderName.RAW
        response.content_length = length if length > 0 else 0
        return EncodingDecision(DAVResponseContentEncoding.IDENTITY, True)

    decision = choose_encoding(config, request.accept_encoding_qualities, length=length)
    merge_vary_header(response.headers, b"Accept-Encoding")
    if decision.encoding is None:
        return decision

    response.content_encoding = decision.encoding
    response.matched_sender_name = DAVSenderName.RAW
    if decision.encoding is DAVResponseContentEncoding.IDENTITY:
        response.content_length = length
        return decision

    response.content_length = None
    remove_header(response.headers, b"Content-Length")
    apply_encoded_headers(response, decision.encoding)
    return decision


async def process_response_compression(
    response: DAVResponse, config: Config, request: DAVRequest
) -> None:
    response.content_encoding = None
    if request.method is DAVMethod.HEAD:
        if response.representation_length is None:
            response.matched_sender_name = DAVSenderName.RAW
            return
        decision = process_head_compression(
            response, config, request, response.representation_length
        )
        if decision.encoding is None:
            await reject_not_acceptable(response)
        return

    length = response.content_length
    if not is_compressible_response(response, config, length=length):
        response.matched_sender_name = DAVSenderName.RAW
        return

    decision = choose_encoding(config, request.accept_encoding_qualities, length=length)
    merge_vary_header(response.headers, b"Accept-Encoding")
    if decision.encoding is None:
        await reject_not_acceptable(response)
        return

    response.content_encoding = decision.encoding
    if decision.encoding is DAVResponseContentEncoding.IDENTITY:
        response.matched_sender_name = DAVSenderName.RAW
        return

    apply_encoded_headers(response, decision.encoding)
    match decision.encoding:
        case DAVResponseContentEncoding.ZSTD:
            response.matched_sender_name = DAVSenderName.ZSTD
        case DAVResponseContentEncoding.DEFLATE:
            response.matched_sender_name = DAVSenderName.DEFLATE
        case DAVResponseContentEncoding.GZIP:
            response.matched_sender_name = DAVSenderName.GZIP
