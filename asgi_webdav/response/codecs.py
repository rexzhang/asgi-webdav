from __future__ import annotations

import sys
import zlib
from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import dataclass, field

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd  # pragma: no cover

from asgi_webdav.constants import (
    COMPRESSION_OUTPUT_MAX_INPUT,
    COMPRESSION_OUTPUT_SEND_SIZE,
    COMPRESSION_WORKER_BATCH_SIZE,
    COMPRESSION_WORKER_FIRST_BATCH_SIZE,
    DAVCompressLevel,
    DAVResponseBodyStream,
    DAVResponseContentEncoding,
)

from .common import CompressorLike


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
