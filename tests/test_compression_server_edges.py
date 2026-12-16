from __future__ import annotations

import base64
from typing import Any, cast

import pytest

from asgi_webdav.config import Compression, Config, generate_config_from_dict
from asgi_webdav.response import COMPRESSION_STATE_KEY, CompressionService, DAVResponse
from asgi_webdav.server import DAVApp, _get_compression_service

from .kits.asgi import ASGIFakeSend, create_asgiref_http_scope_object

CONFIG_OBJECT: dict[str, Any] = {
    "account_mapping": [
        {"username": "username", "password": "password", "permissions": ["+"]},
    ],
    "provider_mapping": [{"prefix": "/", "uri": "memory:///"}],
}
AUTHORIZATION = b"Basic " + base64.b64encode(b"username:password")
AUTHORIZED_HEADERS: dict[str, str] = {
    "authorization": AUTHORIZATION.decode("ascii"),
    "user-agent": "pytest",
}


async def test_get_compression_service_branches() -> None:
    assert (
        _get_compression_service(
            cast(Any, {"type": "http"}),
            Config(compression=Compression(enable=False)),
        )
        is None
    )
    assert (
        _get_compression_service(
            cast(Any, {"type": "http"}),
            Config(compression=Compression(worker_count=0)),
        )
        is None
    )

    service = CompressionService(1)
    scope: Any = {"type": "http", "state": {COMPRESSION_STATE_KEY: service}}
    assert _get_compression_service(scope, Config()) is service
    scope["state"] = {"other": object()}
    assert _get_compression_service(scope, Config()) is None
    await service.close()


async def test_dav_app_closes_response_when_preparation_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = DAVApp(generate_config_from_dict(CONFIG_OBJECT))
    closed: list[DAVResponse] = []

    async def failing_process(self: DAVResponse, config: Config, request: Any) -> None:
        raise RuntimeError("prepare failed")

    async def close_response(self: DAVResponse) -> None:
        closed.append(self)

    monkeypatch.setattr(DAVResponse, "process", failing_process)
    monkeypatch.setattr(DAVResponse, "aclose", close_response)

    async def receive() -> Any:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = create_asgiref_http_scope_object(
        method="GET", path="/", headers=AUTHORIZED_HEADERS
    )
    with pytest.raises(RuntimeError, match="prepare failed"):
        await app(scope, receive, ASGIFakeSend())
    assert len(closed) == 1
