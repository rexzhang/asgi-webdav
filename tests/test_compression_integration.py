from __future__ import annotations

import asyncio
import base64
import gzip
import socket
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import pytest
from asgiref.typing import (
    ASGI3Application,
    ASGIReceiveCallable,
    ASGIReceiveEvent,
    ASGISendCallable,
    ASGISendEvent,
    Scope,
)

from asgi_webdav.config import Config, generate_config_from_dict
from asgi_webdav.response import COMPRESSION_STATE_KEY, CompressionLifespanWrapper
from asgi_webdav.server import DAVApp

from .kits.asgi import create_asgiref_http_scope_object

USERNAME = "username"
PASSWORD = "password"
AUTHORIZATION = "Basic " + base64.b64encode(f"{USERNAME}:{PASSWORD}".encode()).decode(
    "ascii"
)
AUTHORIZED_HEADERS = {b"authorization": AUTHORIZATION.encode("ascii")}
BIG_CONTENT = b"big payload line for keep-alive compression\n" * 30000
ABORT_CONTENT = b"abort payload line for disconnect\n" * 80000
PROPFIND_GETETAG_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propfind xmlns:D="DAV:"><D:prop><D:getetag/></D:prop></D:propfind>'
)


def _make_config(root: Path, *, worker_count: int) -> Config:
    return generate_config_from_dict(
        {
            "account_mapping": [
                {
                    "username": USERNAME,
                    "password": PASSWORD,
                    "permissions": ["+"],
                }
            ],
            "provider_mapping": [{"prefix": "/", "uri": f"file://{root}"}],
            "compression": {"enable": True, "worker_count": worker_count},
        }
    )


async def _call_dav_app(
    app: DAVApp,
    method: str,
    path: str,
    headers: dict[bytes, bytes] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[bytes, bytes], bytes]:
    request_headers = dict(AUTHORIZED_HEADERS)
    if headers:
        request_headers.update(headers)
    scope = create_asgiref_http_scope_object(
        method=method, path=path, headers=request_headers
    )
    events: list[dict[str, Any]] = []
    first_request = True

    async def receive() -> ASGIReceiveEvent:
        nonlocal first_request
        if first_request:
            first_request = False
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(event: ASGISendEvent) -> None:
        events.append(cast(dict[str, Any], event))

    await app(scope, receive, send)
    start = next(event for event in events if event["type"] == "http.response.start")
    response_headers = {
        cast(bytes, key).lower(): cast(bytes, value) for key, value in start["headers"]
    }
    response_body = b"".join(
        cast(bytes, event["body"])
        for event in events
        if event["type"] == "http.response.body"
    )
    return int(start["status"]), response_headers, response_body


async def test_compression_etag_range_and_if_range_negotiation(tmp_path: Path) -> None:
    content = b"etag compression payload line\n" * 300
    (tmp_path / "sample.txt").write_bytes(content)
    app = DAVApp(_make_config(tmp_path, worker_count=0))

    status, identity_headers, identity_body = await _call_dav_app(
        app, "GET", "/sample.txt", {b"accept-encoding": b"identity"}
    )
    assert status == 200
    assert identity_body == content
    etag = identity_headers[b"etag"]

    status, gzip_headers, gzip_body = await _call_dav_app(
        app, "GET", "/sample.txt", {b"accept-encoding": b"gzip"}
    )
    assert status == 200
    assert gzip_headers[b"content-encoding"] == b"gzip"
    assert gzip_headers[b"etag"] == etag
    assert gzip.decompress(gzip_body) == content

    status, _, propfind_body = await _call_dav_app(
        app,
        "PROPFIND",
        "/sample.txt",
        {
            b"depth": b"0",
            b"content-type": b"application/xml",
        },
        body=PROPFIND_GETETAG_BODY,
    )
    assert status == 207
    assert etag in propfind_body

    status, range_headers, range_body = await _call_dav_app(
        app,
        "GET",
        "/sample.txt",
        {
            b"range": b"bytes=0-9",
            b"accept-encoding": b"identity;q=0, gzip",
        },
    )
    assert status == 206
    assert range_body == content[:10]
    assert range_headers[b"content-range"] == f"bytes 0-9/{len(content)}".encode()
    assert b"content-encoding" not in range_headers
    assert b"vary" not in range_headers

    status, if_range_headers, if_range_body = await _call_dav_app(
        app,
        "GET",
        "/sample.txt",
        {
            b"range": b"bytes=0-9",
            b"if-range": b'"nope"',
            b"accept-encoding": b"gzip",
        },
    )
    assert status == 200
    assert if_range_headers[b"content-encoding"] == b"gzip"
    assert b"content-range" not in if_range_headers
    assert gzip.decompress(if_range_body) == content


class _ObservedApp:
    def __init__(self, app: ASGI3Application) -> None:
        self.app = app
        self.first_body_events: dict[str, asyncio.Event] = {}
        self.end_events: dict[str, asyncio.Event] = {}
        self.compression_state_seen = False

    async def __call__(
        self,
        scope: Scope,
        receive: ASGIReceiveCallable,
        send: ASGISendCallable,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if COMPRESSION_STATE_KEY in (scope.get("state") or {}):
            self.compression_state_seen = True
        path = str(scope.get("path") or "")
        first_body = asyncio.Event()
        request_end = asyncio.Event()
        self.first_body_events[path] = first_body
        self.end_events[path] = request_end

        async def wrapped_send(event: ASGISendEvent) -> None:
            if (
                event["type"] == "http.response.body"
                and event.get("body")
                and not first_body.is_set()
            ):
                first_body.set()
            await send(event)

        try:
            await self.app(scope, receive, wrapped_send)
        finally:
            request_end.set()


async def _read_head(
    reader: asyncio.StreamReader,
) -> tuple[int, dict[bytes, bytes]]:
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head[: -len(b"\r\n\r\n")].split(b"\r\n")
    parts = lines[0].split()
    status = int(parts[1])
    headers: dict[bytes, bytes] = {}
    for line in lines[1:]:
        key, _, value = line.partition(b":")
        headers[key.strip().lower()] = value.strip()
    return status, headers


async def _read_body(
    reader: asyncio.StreamReader,
    headers: dict[bytes, bytes],
) -> bytes:
    if headers.get(b"transfer-encoding", b"").lower() == b"chunked":
        chunks: list[bytes] = []
        while True:
            size_line = await reader.readuntil(b"\r\n")
            size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
            if size == 0:
                await reader.readuntil(b"\r\n")
                break
            chunks.append(await reader.readexactly(size))
            await reader.readexactly(2)
        return b"".join(chunks)
    if b"content-length" in headers:
        return await reader.readexactly(int(headers[b"content-length"]))
    return b""


async def _request(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    port: int,
    method: str,
    path: str,
    extra_headers: tuple[tuple[str, str], ...] = (),
    *,
    read_body: bool = True,
) -> tuple[int, dict[bytes, bytes], bytes]:
    lines = [
        f"{method} {path} HTTP/1.1",
        f"Host: 127.0.0.1:{port}",
        "Connection: keep-alive",
        f"Authorization: {AUTHORIZATION}",
    ]
    lines.extend(f"{key}: {value}" for key, value in extra_headers)
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
    await writer.drain()
    status, headers = await _read_head(reader)
    body = await _read_body(reader, headers) if read_body else b""
    return status, headers, body


async def _wait_started(server: Any) -> None:
    for _ in range(500):
        if server.started:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("uvicorn did not start")


async def test_live_uvicorn_keepalive_compression_and_disconnect(
    tmp_path: Path,
) -> None:
    uvicorn = pytest.importorskip("uvicorn")
    (tmp_path / "big.txt").write_bytes(BIG_CONTENT)
    (tmp_path / "abort.txt").write_bytes(ABORT_CONTENT)
    config = _make_config(tmp_path, worker_count=1)
    dav_app = DAVApp(config)
    lifespan_app = CompressionLifespanWrapper(
        app=cast(ASGI3Application, dav_app), config=config
    )
    observed = _ObservedApp(cast(ASGI3Application, lifespan_app))

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.listen(2048)
    sock.setblocking(False)
    server = uvicorn.Server(
        uvicorn.Config(
            observed,
            host="127.0.0.1",
            port=port,
            lifespan="on",
            log_level="error",
            access_log=False,
        )
    )
    server_task = asyncio.create_task(server.serve(sockets=[sock]))
    writer: asyncio.StreamWriter | None = None
    try:
        await _wait_started(server)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)

        status, headers, body = await _request(
            reader,
            writer,
            port,
            "GET",
            "/big.txt",
            (("Accept-Encoding", "gzip"),),
        )
        assert status == 200
        assert headers[b"content-encoding"] == b"gzip"
        assert gzip.decompress(body) == BIG_CONTENT
        assert observed.compression_state_seen

        status, headers, _ = await _request(
            reader,
            writer,
            port,
            "HEAD",
            "/big.txt",
            (("Accept-Encoding", "gzip"),),
            read_body=False,
        )
        assert status == 200
        assert headers[b"content-encoding"] == b"gzip"

        status, headers, body = await _request(
            reader,
            writer,
            port,
            "GET",
            "/big.txt",
            (("Accept-Encoding", "gzip"), ("Range", "bytes=0-9")),
        )
        assert status == 206
        assert body == BIG_CONTENT[:10]
        assert b"content-encoding" not in headers

        writer.write(
            (
                f"GET /abort.txt HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                "Connection: keep-alive\r\n"
                f"Authorization: {AUTHORIZATION}\r\n"
                "Accept-Encoding: gzip\r\n\r\n"
            ).encode("ascii")
        )
        await writer.drain()
        status, headers = await _read_head(reader)
        assert status == 200
        assert headers[b"content-encoding"] == b"gzip"
        assert headers.get(b"transfer-encoding", b"").lower() == b"chunked"
        size_line = await reader.readuntil(b"\r\n")
        size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
        assert size > 0
        assert len(await reader.readexactly(size)) == size
        writer.transport.abort()
        await asyncio.wait_for(
            observed.end_events["/abort.txt"].wait(),
            timeout=5.0,
        )
        assert observed.first_body_events["/abort.txt"].is_set()

        reader2, writer2 = await asyncio.open_connection("127.0.0.1", port)
        try:
            status, _, body = await _request(
                reader2,
                writer2,
                port,
                "GET",
                "/big.txt",
                (("Accept-Encoding", "identity"),),
            )
            assert status == 200
            assert body == BIG_CONTENT
        finally:
            writer2.close()
            with suppress(OSError):
                await writer2.wait_closed()
    finally:
        if writer is not None:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
        server.should_exit = True
        try:
            await asyncio.wait_for(server_task, timeout=5.0)
        except TimeoutError:
            server_task.cancel()
            with suppress(asyncio.CancelledError):
                await server_task
        sock.close()
