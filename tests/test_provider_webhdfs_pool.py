"""WebHDFS provider: cancelling requests must not wedge the http connection pool.

`WebHDFSProvider` shares one `httpx2.AsyncClient` between all requests. When a
client disconnects in the middle of a download, `DAVSenderAbc.send` cancels the
task that is streaming the response with `asyncio.Task.cancel()`.

If that happens while the stream is waiting for a connection of the pool,
`httpcore` (the transport layer of `httpx2`) can leave a connection in the pool
that nobody is going to use: neither idle, closed nor expired. It occupies a
slot forever. Once the pool has no free slots left every request fails with
`PoolTimeout`, until the process is restarted
(https://github.com/encode/httpcore/issues/1093).

These tests use real sockets: an origin that accepts the TCP connection but
never answers the TLS handshake (the request stays "connecting") and a healthy
origin.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any, cast
from unittest.mock import MagicMock

import httpx2
import pytest
import pytest_asyncio

from asgi_webdav.constants import DAVPath, DAVUser
from asgi_webdav.provider.webhdfs import WebHDFSProvider
from asgi_webdav.request import DAVRequest


async def _stalled_tls_origin(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Accept the connection and never answer the TLS handshake."""
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.sleep(60)
    writer.close()


async def _healthy_origin(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Answer every request with a small 200 response."""
    with contextlib.suppress(Exception):
        while True:
            request_head = b""
            while b"\r\n\r\n" not in request_head:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                request_head += chunk
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
    writer.close()


def _origin_port(server: asyncio.Server) -> int:
    return cast(int, server.sockets[0].getsockname()[1])


@pytest_asyncio.fixture
async def stalled_origin() -> AsyncIterator[str]:
    server = await asyncio.start_server(_stalled_tls_origin, "127.0.0.1", 0)
    yield f"https://127.0.0.1:{_origin_port(server)}/webhdfs/v1"
    server.close()


@pytest_asyncio.fixture
async def healthy_origin() -> AsyncIterator[str]:
    server = await asyncio.start_server(_healthy_origin, "127.0.0.1", 0)
    yield f"http://127.0.0.1:{_origin_port(server)}/webhdfs/v1"
    server.close()


def _make_provider(uri: str, client: Any = None) -> WebHDFSProvider:
    config = MagicMock()
    config.guess_type_extension.enable = False
    provider = WebHDFSProvider(  # type: ignore[no-untyped-call]
        uri=uri,
        config=config,
        home_dir="/user",
        prefix="",
        read_only=False,
        ignore_property_extra=False,
    )
    # A pool with a single slot, so that a second request has to queue. Only
    # the kerberos authentication of the production client is left out, the
    # origins of these tests do not negotiate it.
    provider.client = client or httpx2.AsyncClient(
        limits=httpx2.Limits(max_connections=1),
        timeout=httpx2.Timeout(5.0, pool=1.0),
    )
    return provider


@pytest.fixture
def dav_request() -> DAVRequest:
    request = MagicMock(spec=DAVRequest)
    request.user = DAVUser("testuser", "password", [], False)
    return cast(DAVRequest, request)


async def _download(provider: WebHDFSProvider, request: DAVRequest) -> bytes:
    """What the response sender does: stream the file body of a GET."""
    body = b""
    async for chunk, _more_body in provider._dav_response_data_generator(
        request, DAVPath("/file.txt"), 0, 9
    ):
        body += chunk
    return body


async def _cancel_two_downloads(provider: WebHDFSProvider, request: DAVRequest) -> None:
    """Two downloads share the only slot of the pool, then both are cancelled.

    The first one is connecting, the second one is queued waiting for the slot,
    like when clients disconnect while the server is busy."""
    downloads = [asyncio.create_task(_download(provider, request)) for _ in range(2)]
    await asyncio.sleep(0.05)
    for download in downloads:
        download.cancel()
    await asyncio.gather(*downloads, return_exceptions=True)


def _pool_connections(provider: WebHDFSProvider) -> list[Any]:
    # private attributes of httpx2, there is no public way to look at the pool;
    # the transport is typed as the abstract base class, which has no `_pool`
    transport = cast(Any, provider.client._transport)
    return list(transport._pool.connections)


async def test_cancelled_downloads_leave_no_connection_in_pool(
    stalled_origin: str, dav_request: DAVRequest
) -> None:
    provider = _make_provider(stalled_origin)

    await _cancel_two_downloads(provider, dav_request)

    # no request is running any more, so the pool has to be empty
    assert _pool_connections(provider) == []
    await provider.client.aclose()


async def test_downloads_work_after_cancelled_downloads(
    stalled_origin: str, healthy_origin: str, dav_request: DAVRequest
) -> None:
    stalled_provider = _make_provider(stalled_origin)
    healthy_provider = _make_provider(healthy_origin, stalled_provider.client)

    await _cancel_two_downloads(stalled_provider, dav_request)

    # the same client must still be able to serve a healthy origin, instead of
    # failing with `httpx2.PoolTimeout` because the only slot is taken
    assert await _download(healthy_provider, dav_request) == b"ok"
    await stalled_provider.client.aclose()
