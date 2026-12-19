"""Pure-stdlib asynchronous HTTP load driver for ASGI-WebDAV benchmarks.

This module has NO third-party dependencies on purpose: it runs both on the
macOS host (as the fallback load generator when ``oha`` is unavailable) and
inside the lima VM (where Debian ships no ``oha`` package), driven by any
Python >= 3.11.

Run directly::

    python tools/perf/tasks/driver.py --host 127.0.0.1 --port 8000 \\
        --method GET --path /fs/4k.bin --duration 10 -c 4 \\
        --auth username:password --json

or as a module::

    python -m tools.perf.tasks.driver ... --json

Output is a single JSON object on stdout (unless ``--output`` is given).
Metrics: request count, error count, per-status-class counters, RPS and
latency percentiles (p50/p90/p99, milliseconds).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time
import zlib
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

USER_AGENT = "asgi-webdav-perf-driver/1.0"

DEFAULT_TIMEOUT = 30.0


@dataclass
class DriverTarget:
    host: str
    port: int
    method: str
    path: str
    auth_header: bytes | None = None
    extra_headers: list[tuple[bytes, bytes]] = field(default_factory=list)
    body: bytes | None = None
    timeout: float = DEFAULT_TIMEOUT
    expected_status: int | None = None
    expected_content_encoding: bytes | None = None
    decode_probe_every: int = 0


@dataclass
class DriverResult:
    method: str
    path: str
    concurrency: int
    mode: str
    requested_duration: float | None
    requested_count: int | None
    duration: float
    requests: int
    errors: int
    status_counts: dict[str, int]
    rps: float
    lat_ms_p50: float | None
    lat_ms_p90: float | None
    lat_ms_p99: float | None
    lat_ms_mean: float | None
    bytes_read: int
    first_byte_ms_p50: float | None
    first_byte_ms_p99: float | None
    first_body_ms_p50: float | None
    first_body_ms_p99: float | None
    decodable_ms_p50: float | None
    decodable_ms_p99: float | None
    mismatches: int
    uncompressed_bytes: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "loadgen": "driver",
            "method": self.method,
            "path": self.path,
            "concurrency": self.concurrency,
            "mode": self.mode,
            "requested_duration": self.requested_duration,
            "requested_count": self.requested_count,
            "duration": round(self.duration, 3),
            "requests": self.requests,
            "errors": self.errors,
            "status_counts": self.status_counts,
            "rps": round(self.rps, 2),
            "lat_ms_p50": _round_optional(self.lat_ms_p50, 3),
            "lat_ms_p90": _round_optional(self.lat_ms_p90, 3),
            "lat_ms_p99": _round_optional(self.lat_ms_p99, 3),
            "lat_ms_mean": _round_optional(self.lat_ms_mean, 3),
            "bytes_read": self.bytes_read,
            "uncompressed_bytes": self.uncompressed_bytes,
            "first_byte_ms_p50": _round_optional(self.first_byte_ms_p50, 3),
            "first_byte_ms_p99": _round_optional(self.first_byte_ms_p99, 3),
            "first_body_ms_p50": _round_optional(self.first_body_ms_p50, 3),
            "first_body_ms_p99": _round_optional(self.first_body_ms_p99, 3),
            "decodable_ms_p50": _round_optional(self.decodable_ms_p50, 3),
            "decodable_ms_p99": _round_optional(self.decodable_ms_p99, 3),
            "mismatches": self.mismatches,
        }


def _round_optional(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None else None


class _ConnectionClosed(Exception):
    """The peer closed the connection mid-exchange."""


def _build_target(args: argparse.Namespace) -> DriverTarget:
    headers: list[tuple[bytes, bytes]] = [
        (b"user-agent", USER_AGENT.encode("ascii")),
        (b"accept-encoding", args.accept_encoding.encode("ascii")),
    ]
    for raw in args.header or ():
        key, sep, value = raw.partition(":")
        if not sep:
            msg = f"invalid header (expected 'Key: Value'): {raw!r}"
            raise SystemExit(msg)
        headers.append(
            (key.strip().lower().encode("ascii"), value.strip().encode("utf-8"))
        )

    auth_header: bytes | None = None
    if args.auth:
        username, _, password = args.auth.partition(":")
        raw = f"{username}:{password}".encode()
        auth_header = b"Basic " + base64.b64encode(raw)

    body: bytes | None = None
    if args.body_file is not None:
        body = Path(args.body_file).read_bytes()
    elif args.body is not None:
        body = args.body.encode("utf-8")

    return DriverTarget(
        host=args.host,
        port=args.port,
        method=args.method.upper(),
        path=args.path,
        auth_header=auth_header,
        extra_headers=headers,
        body=body,
        timeout=args.timeout,
        expected_status=args.expect_status,
        expected_content_encoding=(
            args.expect_content_encoding.encode("ascii").lower()
            if args.expect_content_encoding is not None
            else None
        ),
        decode_probe_every=args.decode_probe_every,
    )


def _build_request(target: DriverTarget) -> bytes:
    lines = [
        f"{target.method} {target.path} HTTP/1.1",
        f"Host: {target.host}:{target.port}",
        "Connection: keep-alive",
    ]
    for key, value in target.extra_headers:
        lines.append(f"{key.decode('latin-1')}: {value.decode('latin-1')}")
    if target.auth_header is not None:
        lines.append(f"Authorization: {target.auth_header.decode('latin-1')}")
    if target.body is not None:
        lines.append(f"Content-Length: {len(target.body)}")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    if target.body is not None:
        return head + target.body
    return head


@dataclass(slots=True)
class _ResponseRead:
    status: int
    body_bytes: int
    content_encoding: bytes
    first_byte_ms: float
    first_body_ms: float | None
    decodable_ms: float | None
    uncompressed_bytes: int | None


def _make_zstd_decompressor() -> Any | None:
    if sys.version_info < (3, 14):
        return None
    try:
        from compression import zstd
    except ImportError:
        return None
    return zstd.ZstdDecompressor()


class _DecodeProbe:
    def __init__(self, encoding: bytes) -> None:
        self._decoder: Any = None
        if encoding == b"gzip":
            self._decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif encoding == b"deflate":
            self._decoder = zlib.decompressobj()
        elif encoding == b"zstd":
            self._decoder = _make_zstd_decompressor()
        self._saw_output = False

    @property
    def enabled(self) -> bool:
        return self._decoder is not None

    def feed(self, data: bytes) -> bool:
        if self._decoder is None or self._saw_output:
            return self._saw_output
        try:
            output = self._decoder.decompress(data)
        except Exception:
            self._decoder = None
            return False
        if output:
            self._saw_output = True
        return self._saw_output


async def _read_response(
    reader: asyncio.StreamReader,
    *,
    no_body: bool,
    request_started: float,
    decode_probe: bool,
    clock: Callable[[], float] = time.perf_counter,
) -> _ResponseRead:
    """Read one HTTP response and record wire/first-decodable timings."""
    first_byte = await reader.read(1)
    if not first_byte:
        raise _ConnectionClosed
    first_byte_ms = (clock() - request_started) * 1000.0
    status_tail = await reader.readline()
    if not status_tail:
        raise _ConnectionClosed
    status_line = first_byte + status_tail
    parts = status_line.split(None, 2)
    if len(parts) < 2 or not parts[1].isdigit():
        msg = f"malformed status line: {status_line!r}"
        raise _ConnectionClosed(msg)
    status = int(parts[1])

    content_length: int | None = None
    uncompressed_length: int | None = None
    content_encoding = b"identity"
    chunked = False
    while True:
        line = await reader.readline()
        if line in (b"\r\n", b"\n", b""):
            break
        key, _, value = line.decode("latin-1").partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key == "content-length":
            content_length = int(value)
        elif key == "transfer-encoding" and "chunked" in value.lower():
            chunked = True
        elif key == "content-encoding":
            content_encoding = value.encode("latin-1").lower()
        elif key == "x-uncompressed-content-length":
            try:
                parsed_length = int(value)
            except ValueError:
                uncompressed_length = None
            else:
                uncompressed_length = parsed_length if parsed_length > 0 else None
    probe = _DecodeProbe(content_encoding) if decode_probe else None

    body_bytes = 0
    first_body_ms: float | None = None
    decodable_ms: float | None = None

    def observe(chunk: bytes) -> None:
        nonlocal first_body_ms, decodable_ms
        if not chunk:
            return
        now = clock()
        if first_body_ms is None:
            first_body_ms = (now - request_started) * 1000.0
        if probe is not None and decodable_ms is None and probe.feed(chunk):
            decodable_ms = (now - request_started) * 1000.0

    if no_body or status in (204, 304):
        return _ResponseRead(status, 0, content_encoding, first_byte_ms, None, None, 0)
    if chunked:
        while True:
            size_line = await reader.readline()
            size = int(size_line.split(b";")[0].strip() or b"0", 16)
            if size == 0:
                await reader.readline()  # trailing CRLF after last chunk
                break
            data = await reader.readexactly(size)
            await reader.readexactly(2)
            body_bytes += size
            observe(data)
    elif content_length is not None and content_length > 0:
        remaining = content_length
        while remaining > 0:
            block = await reader.read(min(65536, remaining))
            if not block:
                raise _ConnectionClosed
            body_bytes += len(block)
            observe(block)
            remaining -= len(block)
    elif content_length is None and status >= 200:
        while True:
            block = await reader.read(65536)
            if not block:
                break
            body_bytes += len(block)
            observe(block)

    uncompressed_bytes: int | None
    if body_bytes == 0:
        uncompressed_bytes = 0
    elif content_encoding in (b"", b"identity"):
        uncompressed_bytes = body_bytes
    else:
        uncompressed_bytes = uncompressed_length
    return _ResponseRead(
        status,
        body_bytes,
        content_encoding,
        first_byte_ms,
        first_body_ms,
        decodable_ms,
        uncompressed_bytes,
    )


async def _worker(
    target: DriverTarget,
    deadline: float | None,
    remaining: list[int],
    counter: Counter[str],
    latencies: list[float],
    total_bytes: list[int],
    total_uncompressed_bytes: list[int],
    unknown_uncompressed_bytes: list[bool],
    first_byte_latencies: list[float],
    first_body_latencies: list[float],
    decodable_latencies: list[float],
) -> None:
    """One worker loop: keep-alive connection, sequential request cycles.

    ``remaining`` is a shared one-element cell decremented before any await,
    which makes check-and-decrement atomic under asyncio's cooperative model.
    """
    no_body = target.method == "HEAD"
    conn: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
    request_index = 0
    try:
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                break
            if deadline is None:
                if remaining[0] <= 0:
                    break
                remaining[0] -= 1
            try:
                if conn is None or conn[1].is_closing():
                    conn = await asyncio.wait_for(
                        asyncio.open_connection(target.host, target.port),
                        timeout=target.timeout,
                    )
                reader, writer = conn
                start = time.perf_counter()
                decode_probe = (
                    target.decode_probe_every > 0
                    and request_index % target.decode_probe_every == 0
                )
                request_index += 1
                writer.write(_build_request(target))
                await writer.drain()
                response = await asyncio.wait_for(
                    _read_response(
                        reader,
                        no_body=no_body,
                        request_started=start,
                        decode_probe=decode_probe,
                    ),
                    timeout=target.timeout,
                )
                elapsed_ms = (time.perf_counter() - start) * 1000.0
            except (OSError, TimeoutError, _ConnectionClosed):
                counter["errors"] += 1
                # force a fresh connection on the next cycle
                if conn is not None:
                    try:
                        conn[1].close()
                    except OSError:
                        pass
                conn = None
                continue
            status = response.status
            status_class = f"{status // 100}xx"
            counter[status_class] += 1
            status_mismatch = (
                target.expected_status is not None and status != target.expected_status
            )
            encoding_mismatch = (
                target.expected_content_encoding is not None
                and response.content_encoding != target.expected_content_encoding
            )
            mismatch = status_mismatch or encoding_mismatch
            if mismatch:
                counter["mismatch"] += 1
            if target.expected_status is None:
                status_ok = status < 400
            else:
                status_ok = status == target.expected_status
            if status_ok and not encoding_mismatch:
                counter["ok"] += 1
                latencies.append(elapsed_ms)
                first_byte_latencies.append(response.first_byte_ms)
                if response.first_body_ms is not None:
                    first_body_latencies.append(response.first_body_ms)
                if response.decodable_ms is not None:
                    decodable_latencies.append(response.decodable_ms)
                total_bytes[0] += response.body_bytes
                if response.uncompressed_bytes is None:
                    unknown_uncompressed_bytes[0] = True
                else:
                    total_uncompressed_bytes[0] += response.uncompressed_bytes
            else:
                counter["errors"] += 1
    finally:
        if conn is not None:
            try:
                conn[1].close()
            except OSError:
                pass


def _percentile(sorted_values: list[float], pct: float) -> float | None:
    if not sorted_values:
        return None
    index = min(
        len(sorted_values) - 1, max(0, round(pct / 100.0 * (len(sorted_values) - 1)))
    )
    return sorted_values[index]


async def _run_load(
    target: DriverTarget, concurrency: int, duration: float | None, count: int | None
) -> DriverResult:
    counter: Counter[str] = Counter()
    latencies: list[float] = []
    first_byte_latencies: list[float] = []
    first_body_latencies: list[float] = []
    decodable_latencies: list[float] = []
    total_bytes = [0]
    total_uncompressed_bytes = [0]
    unknown_uncompressed_bytes = [False]
    remaining = [count if count is not None else 0]
    deadline = time.monotonic() + duration if duration is not None else None
    start = time.perf_counter()
    await asyncio.gather(
        *(
            _worker(
                target,
                deadline,
                remaining,
                counter,
                latencies,
                total_bytes,
                total_uncompressed_bytes,
                unknown_uncompressed_bytes,
                first_byte_latencies,
                first_body_latencies,
                decodable_latencies,
            )
            for _ in range(concurrency)
        )
    )
    elapsed = time.perf_counter() - start
    latencies.sort()
    first_byte_latencies.sort()
    first_body_latencies.sort()
    decodable_latencies.sort()
    requests = counter["ok"] + counter["errors"]
    return DriverResult(
        method=target.method,
        path=target.path,
        concurrency=concurrency,
        mode="count" if count is not None else "duration",
        requested_duration=duration,
        requested_count=count,
        duration=elapsed,
        requests=requests,
        errors=counter["errors"],
        status_counts={k: v for k, v in counter.items() if k.endswith("xx")},
        rps=requests / elapsed if elapsed > 0 else 0.0,
        lat_ms_p50=_percentile(latencies, 50),
        lat_ms_p90=_percentile(latencies, 90),
        lat_ms_p99=_percentile(latencies, 99),
        lat_ms_mean=sum(latencies) / len(latencies) if latencies else None,
        bytes_read=total_bytes[0],
        first_byte_ms_p50=_percentile(first_byte_latencies, 50),
        first_byte_ms_p99=_percentile(first_byte_latencies, 99),
        first_body_ms_p50=_percentile(first_body_latencies, 50),
        first_body_ms_p99=_percentile(first_body_latencies, 99),
        decodable_ms_p50=_percentile(decodable_latencies, 50),
        decodable_ms_p99=_percentile(decodable_latencies, 99),
        mismatches=counter["mismatch"],
        uncompressed_bytes=(
            None if unknown_uncompressed_bytes[0] else total_uncompressed_bytes[0]
        ),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Pure-stdlib async HTTP load driver")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--method", default="GET")
    parser.add_argument("--path", default="/")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--duration", type=float, help="run for this many seconds")
    mode.add_argument("--requests", type=int, help="run this many requests (total)")
    parser.add_argument("-c", "--concurrency", type=int, default=1)
    parser.add_argument("--auth", metavar="USER:PASS", help="HTTP Basic auth")
    parser.add_argument("--header", action="append", metavar="KEY: VALUE")
    parser.add_argument(
        "--accept-encoding",
        default="gzip, deflate",
        help="Accept-Encoding header value (default: gzip, deflate)",
    )
    parser.add_argument("--expect-status", type=int, help="expected HTTP status")
    parser.add_argument(
        "--expect-content-encoding",
        help="expected Content-Encoding; identity also accepts an absent header",
    )
    parser.add_argument(
        "--decode-probe-every",
        type=int,
        default=0,
        metavar="N",
        help="decode every Nth request to measure first decodable bytes (0 disables)",
    )
    parser.add_argument("--body", help="request body as text")
    parser.add_argument("--body-file", help="request body read from file")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--output", help="write JSON here instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    target = _build_target(args)
    result = asyncio.run(
        _run_load(target, args.concurrency, args.duration, args.requests)
    )
    payload = json.dumps(result.to_dict(), indent=2)
    if args.output:
        Path(args.output).write_text(payload + "\n", encoding="utf-8")
    else:
        sys.stdout.write(payload + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
