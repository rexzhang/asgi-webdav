from __future__ import annotations

from typing import Any

from asgi_webdav.provider import file_system as file_system_module
from asgi_webdav.request import DAVRequest
from asgi_webdav.response import DAVResponse

from .asgi import (
    ASGIFakeReceive,
    ASGIFakeSend,
    create_asgiref_http_scope_object,
)

DEFAULT_BODY_SIZE = 2048


def make_request(
    method: str = "GET", headers: list[tuple[bytes, bytes]] | None = None
) -> DAVRequest:
    return DAVRequest(
        scope=create_asgiref_http_scope_object(
            method=method, path="/file.txt", headers=headers
        ),
        receive=ASGIFakeReceive(),
        send=ASGIFakeSend(),
    )


def response_with_body(size: int = DEFAULT_BODY_SIZE) -> DAVResponse:
    return DAVResponse(200, content=b"x" * size)


def make_delayed_read(
    started: Any,
    release: Any,
    *,
    fail: bool = False,
) -> Any:
    real_read = file_system_module._read_block

    async def delayed_read(
        actual_fp: Any,
        size: int,
        is_last: bool,
        seek_to: int | None = None,
    ) -> bytes:
        started.set()
        await release.wait()
        if fail:
            raise RuntimeError("read failed")
        return real_read(actual_fp, size, is_last, seek_to)

    return delayed_read
