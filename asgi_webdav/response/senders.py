from __future__ import annotations

import asyncio
import sys
import zlib
from collections.abc import Sequence
from contextlib import suppress
from logging import getLogger
from typing import Any, cast, final

from asgiref.typing import (
    ASGIReceiveCallable,
    ASGIReceiveEvent,
    ASGISendCallable,
    ASGISendEvent,
)

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd  # pragma: no cover

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    COMPRESSION_ONE_SHOT_MAX_SIZE,
    COMPRESSION_SYNC_MAX_SIZE,
    DAVCompressLevel,
    DAVSenderName,
)
from asgi_webdav.request import DAVRequest

from .codecs import (
    _CompressionOutputBuffer,
    _CompressionSession,
    _iter_compression_batches,
    _ZlibCompressorAdapter,
    _ZstdCompressorAdapter,
)
from .common import (
    CompressorLike,
    remove_header,
    response_start_headers,
    set_header,
)
from .compression import (
    CompressionPoolClosed,
    CompressionPoolUnavailable,
    CompressionService,
)
from .model import DAVResponse

logger = getLogger(__name__)


class DAVSenderAbc:
    name: bytes = b"DAVSenderAbc"
    response: DAVResponse

    def __init__(self, config: Config, response: DAVResponse):
        self.response = response

    def _needs_disconnect_watcher(self) -> bool:
        return not isinstance(self.response.content, bytes)

    async def _send_start(self, send: ASGISendCallable) -> None:
        event: dict[str, Any] = {
            "type": "http.response.start",
            "status": self.response.status,
            "headers": response_start_headers(self.response.headers),
        }
        await send(cast(ASGISendEvent, event))

    @staticmethod
    async def _send_body(send: ASGISendCallable, body: bytes, more_body: bool) -> None:
        await send(
            {
                "type": "http.response.body",
                "body": body,
                "more_body": more_body,
            }
        )

    @final
    async def send(self, request: DAVRequest) -> None:
        """Generic response-sending interface with client-disconnect watching."""
        if not self._needs_disconnect_watcher():
            try:
                await self.send_it(request.send)
            finally:
                await self.response.aclose()
            return

        send_task: asyncio.Task[None] = asyncio.create_task(self.send_it(request.send))
        watcher_task: asyncio.Task[None] = asyncio.create_task(
            _watch_client_disconnect(request.receive)
        )
        try:
            done, _pending = await asyncio.wait(
                (send_task, watcher_task), return_when=asyncio.FIRST_COMPLETED
            )
            if send_task in done:
                watcher_task.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher_task
                send_task.result()
            else:
                logger.info(
                    f"client disconnected, abort sending response: {request.path}"
                )
                send_task.cancel()
                try:
                    await send_task
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    logger.warning(f"abort sending response failed: {e}")
        finally:
            for task in (send_task, watcher_task):
                task.cancel()
            await asyncio.gather(send_task, watcher_task, return_exceptions=True)
            await self.response.aclose()

    async def send_it(self, send: ASGISendCallable) -> None:
        raise NotImplementedError  # pragma: no cover


class DAVSenderRaw(DAVSenderAbc):
    name: bytes = b"DAVSenderRaw"

    def __init__(self, config: Config, response: DAVResponse):
        super().__init__(config=config, response=response)

        if response.content_range:
            set_header(
                response.headers,
                b"Content-Range",
                (
                    f"bytes {response.content_range.content_start}-"
                    f"{response.content_range.content_end}/"
                    f"{response.content_range.file_size}"
                ).encode(),
            )
            set_header(
                response.headers,
                b"Content-Length",
                str(response.content_range.content_length).encode(),
            )
        elif isinstance(response.content_length, int):
            set_header(
                response.headers,
                b"Content-Length",
                str(response.content_length).encode(),
            )

    async def send_it(self, send: ASGISendCallable) -> None:
        await self._send_start(send)
        async for body, more_body in self.response.content_body_generator:
            await self._send_body(send, body, more_body)


class DAVSenderCompressionAbc(DAVSenderAbc):
    name: bytes = b"SenderCompressionAbc"
    compress_level: int

    def __init__(
        self,
        config: Config,
        response: DAVResponse,
        service: CompressionService | None = None,
    ):
        super().__init__(config=config, response=response)
        self._service = service

    def _make_compressor(self) -> CompressorLike:
        raise NotImplementedError  # pragma: no cover

    def _new_session(self) -> _CompressionSession:
        return _CompressionSession(self._make_compressor)

    def _prepare_headers(self) -> None:
        set_header(self.response.headers, b"Content-Encoding", self.name)
        remove_header(self.response.headers, b"Content-Length")
        if self.response.content_length:
            set_header(
                self.response.headers,
                b"X-Uncompressed-Content-Length",
                str(self.response.content_length).encode(),
            )

    def _known_small_response(self) -> bool:
        if isinstance(self.response.content, bytes):
            return len(self.response.content) <= COMPRESSION_SYNC_MAX_SIZE
        length = self.response.content_length
        return isinstance(length, int) and length <= COMPRESSION_SYNC_MAX_SIZE

    def _should_use_worker(self) -> bool:
        return self._service is not None and not self._known_small_response()

    def _needs_disconnect_watcher(self) -> bool:
        if super()._needs_disconnect_watcher():
            return True
        return self._should_use_worker()

    async def _run_batch(
        self,
        session: _CompressionSession,
        chunks: Sequence[bytes | memoryview],
        finish: bool,
    ) -> bytes:
        assert self._service is not None
        return await self._service.run(lambda: session.process(chunks, finish))

    async def _send_one_shot(self, send: ASGISendCallable, content: bytes) -> None:
        session = self._new_session()
        use_worker = self._should_use_worker()
        if use_worker:
            try:
                compressed = await self._run_batch(
                    session, (memoryview(content),), True
                )
            except (CompressionPoolUnavailable, CompressionPoolClosed):
                compressed = session.process((memoryview(content),), True)
        else:
            compressed = session.process((memoryview(content),), True)

        self._prepare_headers()
        set_header(
            self.response.headers,
            b"Content-Length",
            str(len(compressed)).encode(),
        )
        await self._send_start(send)
        await self._send_body(send, compressed, False)

    async def _send_stream_sync(self, send: ASGISendCallable) -> None:
        session = self._new_session()
        buffer = _CompressionOutputBuffer()
        async for raw_body, more_body in self.response.content_body_generator:
            out = session.process((memoryview(raw_body),), not more_body)
            buffer.append(out, len(raw_body))
            if not more_body:
                await self._send_body(send, buffer.take(), False)
                return
            if buffer.ready_to_flush():
                await self._send_body(send, buffer.take(), True)
        buffer.append(session.process((), True), 0)
        await self._send_body(send, buffer.take(), False)

    async def _send_stream_worker(self, send: ASGISendCallable) -> None:
        session = self._new_session()
        buffer = _CompressionOutputBuffer()
        use_worker = True
        worker_started = False
        batches = _iter_compression_batches(self.response.content_body_generator)
        try:
            async for batch, final_batch in batches:
                if use_worker:
                    try:
                        out = await self._run_batch(session, batch, final_batch)
                        worker_started = True
                    except (CompressionPoolUnavailable, CompressionPoolClosed):
                        if worker_started:
                            raise
                        use_worker = False
                        out = session.process(batch, final_batch)
                else:
                    out = session.process(batch, final_batch)
                batch_input_size = sum(len(chunk) for chunk in batch)
                batch.clear()
                buffer.append(out, batch_input_size)
                if final_batch:
                    await self._send_body(send, buffer.take(), False)
                    return
                if buffer.ready_to_flush():
                    await self._send_body(send, buffer.take(), True)
        finally:
            await batches.aclose()

    async def send_it(self, send: ASGISendCallable) -> None:
        if (
            isinstance(self.response.content, bytes)
            and len(self.response.content) <= COMPRESSION_ONE_SHOT_MAX_SIZE
        ):
            await self._send_one_shot(send, self.response.content)
            return

        self._prepare_headers()
        await self._send_start(send)
        if self._should_use_worker():
            await self._send_stream_worker(send)
        else:
            await self._send_stream_sync(send)


class DAVSenderZstd(DAVSenderCompressionAbc):
    name: bytes = b"zstd"

    def __init__(
        self,
        config: Config,
        response: DAVResponse,
        service: CompressionService | None = None,
    ):
        super().__init__(config=config, response=response, service=service)
        if config.compression.level == DAVCompressLevel.FAST:
            level = 1
        elif config.compression.level == DAVCompressLevel.BEST:
            level = 19
        else:
            level = zstd.COMPRESSION_LEVEL_DEFAULT
        self.compress_level = level

    def _make_compressor(self) -> CompressorLike:
        return _ZstdCompressorAdapter(self.compress_level)


class DAVSenderDeflate(DAVSenderCompressionAbc):
    name: bytes = b"deflate"

    def __init__(
        self,
        config: Config,
        response: DAVResponse,
        service: CompressionService | None = None,
    ):
        super().__init__(config=config, response=response, service=service)
        if config.compression.level == DAVCompressLevel.FAST:
            level = zlib.Z_BEST_SPEED
        elif config.compression.level == DAVCompressLevel.BEST:
            level = zlib.Z_BEST_COMPRESSION
        else:
            level = zlib.Z_DEFAULT_COMPRESSION
        self.compress_level = level

    def _make_compressor(self) -> CompressorLike:
        return _ZlibCompressorAdapter(self.compress_level, zlib.MAX_WBITS)


class DAVSenderGzip(DAVSenderCompressionAbc):
    name: bytes = b"gzip"

    def __init__(
        self,
        config: Config,
        response: DAVResponse,
        service: CompressionService | None = None,
    ):
        super().__init__(config=config, response=response, service=service)
        if config.compression.level == DAVCompressLevel.FAST:
            level = 1
        elif config.compression.level == DAVCompressLevel.BEST:
            level = 9
        else:
            level = 4
        self.compress_level = level

    def _make_compressor(self) -> CompressorLike:
        return _ZlibCompressorAdapter(self.compress_level, 16 + zlib.MAX_WBITS)


def get_dav_sender(
    config: Config,
    response: DAVResponse,
    compression_service: CompressionService | None = None,
) -> DAVSenderAbc:
    match response.matched_sender_name:
        case DAVSenderName.ZSTD:
            return DAVSenderZstd(
                config=config, response=response, service=compression_service
            )
        case DAVSenderName.DEFLATE:
            return DAVSenderDeflate(
                config=config, response=response, service=compression_service
            )
        case DAVSenderName.GZIP:
            return DAVSenderGzip(
                config=config, response=response, service=compression_service
            )
    return DAVSenderRaw(config=config, response=response)


async def _watch_client_disconnect(receive: ASGIReceiveCallable) -> None:
    """The sole consumer of receive() while the response body is streaming."""
    while True:
        event: ASGIReceiveEvent = await receive()
        if event["type"] == "http.disconnect":
            return
