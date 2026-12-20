from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import pytest
from asgiref.typing import ASGIReceiveEvent, ASGISendEvent, HTTPScope
from pytest_mock import MockerFixture

from asgi_webdav.config import Provider, generate_config_from_dict
from asgi_webdav.constants import (
    DAVCreationDatePrecision,
    DAVPath,
    DAVRangeType,
    DAVResponseContentRange,
    DAVUser,
)
from asgi_webdav.exceptions import DAVException, DAVExceptionProviderInitFailed
from asgi_webdav.property import DAVProperty
from asgi_webdav.provider.file_system import FileSystemProvider
from asgi_webdav.provider.memory import MemoryProvider
from asgi_webdav.provider.webhdfs import WebHDFSProvider
from asgi_webdav.request import DAVRequest
from asgi_webdav.response import DAVResponse
from asgi_webdav.server import DAVApp
from asgi_webdav.web_dav import PrefixProviderInfo, WebDAV

from .kits.asgi import (
    create_asgiref_http_scope_object,
    create_dav_request_object,
)
from .kits.common import CLIENT_UA_FIREFOX

USERNAME = "username"
PASSWORD = "password"

BASIC_AUTHORIZATION = "Basic dXNlcm5hbWU6cGFzc3dvcmQ="
ADMIN_AUTHORIZATION = "Basic YWRtaW46YWRtaW4="  # admin:admin

LOCK_BODY = (
    b'<?xml version="1.0" encoding="utf-8" ?>'
    b'<D:lockinfo xmlns:D="DAV:">'
    b"<D:lockscope><D:exclusive/></D:lockscope>"
    b"<D:locktype><D:write/></D:locktype>"
    b"<D:owner>owner</D:owner>"
    b"</D:lockinfo>"
)


class BodyReceive:
    """ASGI receive callable: the body in one event, http.disconnect after."""

    def __init__(self, body: bytes) -> None:
        self._body: bytes | None = body

    async def __call__(self) -> ASGIReceiveEvent:
        if self._body is not None:
            body, self._body = self._body, None
            event: ASGIReceiveEvent = {
                "type": "http.request",
                "body": body,
                "more_body": False,
            }
            return event

        # keep the disconnect watcher from spinning on immediate events
        return {"type": "http.disconnect"}


async def fake_send(event: ASGISendEvent) -> None:
    return None


def get_scope(
    method: str, path: str, headers: dict[str, str] | None = None
) -> HTTPScope:
    data = {
        "authorization": BASIC_AUTHORIZATION,
        "user-agent": "pytest",
    }
    if headers is not None:
        data.update(headers)

    return create_asgiref_http_scope_object(method=method, path=path, headers=data)


def get_dav_app(
    provider_mapping: list[dict[str, Any]] | None = None,
    permissions: list[str] | None = None,
    account_mapping: list[dict[str, Any]] | None = None,
    compatibility: dict[str, str] | None = None,
    dav_lock: dict[str, Any] | None = None,
) -> DAVApp:
    if account_mapping is None:
        account_mapping = [
            {
                "username": USERNAME,
                "password": PASSWORD,
                "permissions": permissions if permissions is not None else ["+"],
            },
        ]

    config_object: dict[str, Any] = {
        "account_mapping": account_mapping,
        "provider_mapping": (
            provider_mapping
            if provider_mapping is not None
            else [{"prefix": "/", "uri": "memory:///"}]
        ),
    }
    if compatibility is not None:
        config_object["compatibility"] = compatibility
    if dav_lock is not None:
        config_object["dav_lock"] = dav_lock
    return DAVApp(generate_config_from_dict(config_object))


async def handle_request(
    dav_app: DAVApp,
    method: str,
    path: str,
    data: bytes = b"",
    headers: dict[str, str] | None = None,
) -> DAVResponse:
    scope = get_scope(method, path, headers)
    _, response = await dav_app.handle(scope, BodyReceive(data), fake_send)
    return response


async def get_response_content(response: DAVResponse) -> bytes:
    content = b""
    async for data, _more_data in response.content_body_generator:
        content += data

    return content


def find_propfind_property(root: ElementTree.Element, href: str, prop_name: str) -> str:
    for dav_response in root.findall("{DAV:}response"):
        if dav_response.findtext("{DAV:}href") == href:
            value = dav_response.findtext(
                f"{{DAV:}}propstat/{{DAV:}}prop/{{DAV:}}{prop_name}"
            )
            assert value is not None
            return value
    raise AssertionError(f"missing PROPFIND response href: {href}")


def test_match_provider_class() -> None:
    assert (
        WebDAV.match_provider_class(Provider("/fs", "file:///tmp"))
        == FileSystemProvider
    )
    assert (
        WebDAV.match_provider_class(Provider("/memory", "memory:///")) == MemoryProvider
    )

    with pytest.raises(DAVExceptionProviderInitFailed):
        WebDAV.match_provider_class(Provider("/wrong_provider", "wrong_provider:///"))

    assert (
        WebDAV.match_provider_class(
            Provider("/webhdfs", "http://localhost:9870/webhdfs/v1", type="webhdfs")
        )
        == WebHDFSProvider
    )

    with pytest.raises(DAVExceptionProviderInitFailed):
        WebDAV.match_provider_class(
            Provider(
                "/wrong_http_provider",
                "http://localhost:9870/webhdfs/v1",
                type="wrong_http_provider",
            )
        )


def test_prefix_provider_info_str() -> None:
    provider = MemoryProvider(
        config=generate_config_from_dict({}),
        prefix=DAVPath("/"),
        uri="memory:///",
        home_dir=False,
        read_only=True,
        ignore_property_extra=False,
    )

    ppi = PrefixProviderInfo(
        prefix=DAVPath("/"),
        prefix_weight=1,
        provider=provider,
        home_dir=False,
        read_only=True,
        ignore_property_extra=False,
    )
    assert "read_only" in str(ppi)
    assert "home_dir" not in str(ppi)
    assert "ignore_property_extra" not in str(ppi)

    ppi = PrefixProviderInfo(
        prefix=DAVPath("/"),
        prefix_weight=1,
        provider=provider,
        home_dir=True,
        read_only=True,
        ignore_property_extra=True,
    )
    for flag in ("home_dir", "read_only", "ignore_property_extra"):
        assert flag in str(ppi)


def test_webdav_init_skips_failed_providers(tmp_path: Path) -> None:
    config = generate_config_from_dict(
        {
            "provider_mapping": [
                # unknown scheme: match_provider_class raises => skipped
                {"prefix": "/bad", "uri": "bad:///"},
                # file root does not exist: provider ctor raises => skipped
                {"prefix": "/fs", "uri": f"file://{tmp_path / 'missing'}"},
                # ok
                {"prefix": "/", "uri": "memory:///"},
            ],
        }
    )
    webdav = WebDAV(config)

    assert len(webdav.prefix_provider_mapping) == 1
    assert webdav.prefix_provider_mapping[0].prefix == DAVPath("/")


def test_webdav_init_timezone_exception(mocker: MockerFixture) -> None:
    # get_timezone() never raises DAVException in reality (it falls back to
    # UTC itself); simulate the failure to reach the defensive branch.
    # Note: that branch builds a DAVException without raising it, so the
    # timezone attribute is left unset.
    mocker.patch(
        "asgi_webdav.web_dav.get_timezone",
        side_effect=DAVException("bad TZ"),
    )

    config = generate_config_from_dict(
        {"provider_mapping": [{"prefix": "/", "uri": "memory:///"}]}
    )
    webdav = WebDAV(config)

    with pytest.raises(AttributeError):
        webdav.timezone


async def test_match_provider_none_and_distribute_404() -> None:
    dav_app = get_dav_app(provider_mapping=[{"prefix": "/a", "uri": "memory:///"}])
    webdav = dav_app.web_dav

    request = create_dav_request_object(method="GET", path="/b")
    assert webdav.match_provider(request) is None

    response = await handle_request(dav_app, "GET", "/b")
    assert response.status == 404
    content = await get_response_content(response)
    assert b"[/b]" in content


async def test_distribute_proppatch() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "PUT", "/file", data=b"12345")
    assert response.status == 201

    # empty body => propertyupdate parse failed => 400
    response = await handle_request(dav_app, "PROPPATCH", "/file")
    assert response.status == 400


async def test_distribute_lock() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "PUT", "/file", data=b"12345")
    assert response.status == 201

    response = await handle_request(dav_app, "LOCK", "/file", data=LOCK_BODY)
    assert response.status == 200
    assert response.headers[b"Lock-Token"].startswith(b"opaquelocktoken:")
    assert b"lockdiscovery" in await get_response_content(response)


async def test_distribute_unlock_unknown_token() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "PUT", "/file", data=b"12345")
    assert response.status == 201

    headers = {"lock-token": f"<opaquelocktoken:{uuid4()}>"}
    response = await handle_request(dav_app, "UNLOCK", "/file", headers=headers)
    assert response.status == 409
    content = response.content
    assert isinstance(content, bytes)
    assert b"lock-token-matches-request-uri" in content


async def test_distribute_lock_unmapped_201() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "LOCK", "/new-file", data=LOCK_BODY)
    assert response.status == 201


async def test_distribute_invalid_if_header_400() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "PUT", "/file", headers={"if": "("})
    assert response.status == 400


async def test_distribute_strict_if_precondition_412() -> None:
    dav_app = get_dav_app(dav_lock={"request_ifs_strict": True})
    response = await handle_request(dav_app, "PUT", "/file", data=b"12345")
    assert response.status == 201

    response = await handle_request(
        dav_app,
        "PUT",
        "/file",
        data=b"new",
        headers={"if": '(["wrong-etag"])'},
    )
    assert response.status == 412


async def test_distribute_options() -> None:
    dav_app = get_dav_app()

    response = await handle_request(dav_app, "OPTIONS", "/")
    assert response.status == 200
    assert response.headers[b"DAV"] == b"1, 2"
    assert b"PUT" in response.headers[b"Allow"]


async def test_distribute_head_delete_move() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "PUT", "/file", data=b"12345")
    assert response.status == 201

    # HEAD
    response = await handle_request(dav_app, "HEAD", "/file")
    assert response.status == 200

    # MOVE (RFC 4918 9.9.4: 201 when the destination is new)
    response = await handle_request(
        dav_app, "MOVE", "/file", headers={"destination": "/file2"}
    )
    assert response.status == 201

    # DELETE
    response = await handle_request(dav_app, "DELETE", "/file2")
    assert response.status == 204
    response = await handle_request(dav_app, "DELETE", "/file2")
    assert response.status == 404


async def test_distribute_permission_denied_403() -> None:
    # a logged-in (non-anonymous) user gets 403 outside its permissions
    dav_app = get_dav_app(permissions=["+^/pub"])

    response = await handle_request(dav_app, "GET", "/priv")
    assert response.status == 403


async def test_distribute_unknown_method_405() -> None:
    dav_app = get_dav_app()

    # unknown verbs map to DAVMethod.UNKNOWN, which no provider implements
    response = await handle_request(dav_app, "TRACE", "/")
    assert response.status == 405
    assert b"method:UNKNOWN" in await get_response_content(response)


def test_get_depth_1_child_provider() -> None:
    config = generate_config_from_dict(
        {
            "provider_mapping": [
                {"prefix": "/", "uri": "memory:///"},
                {"prefix": "/a/b", "uri": "memory:///"},
                {"prefix": "/a/c/d", "uri": "memory:///"},
                {"prefix": "/a/e", "uri": "memory:///"},
            ],
        }
    )
    webdav = WebDAV(config)

    providers = webdav.get_depth_1_child_provider(DAVPath("/a"))
    assert {p.prefix for p in providers} == {DAVPath("/a/b"), DAVPath("/a/e")}

    assert webdav.get_depth_1_child_provider(DAVPath("/")) == []


async def test_do_propfind_bad_body_400() -> None:
    dav_app = get_dav_app()

    response = await handle_request(dav_app, "PROPFIND", "/", data=b"<not-xml")
    assert response.status == 400
    assert b"malformed XML" in await get_response_content(response)


async def test_do_propfind_not_found_404() -> None:
    dav_app = get_dav_app()

    response = await handle_request(
        dav_app, "PROPFIND", "/missing", headers={"depth": "0"}
    )
    assert response.status == 404


async def test_do_propfind_depth0_207() -> None:
    dav_app = get_dav_app()

    response = await handle_request(dav_app, "PROPFIND", "/", headers={"depth": "0"})
    assert response.status == 207
    assert response.headers[b"Content-Type"] == b"application/xml"
    assert b"<D:href>/</D:href>" in await get_response_content(response)


async def test_do_propfind_creationdate_precision_and_last_modified() -> None:
    default_app = get_dav_app()
    second_app = get_dav_app(
        compatibility={"creationdate_precision": DAVCreationDatePrecision.SECOND.value}
    )

    for dav_app in (default_app, second_app):
        response = await handle_request(dav_app, "PUT", "/file", data=b"12345")
        assert response.status == 201

    default_response = await handle_request(
        default_app, "PROPFIND", "/", headers={"depth": "1"}
    )
    second_response = await handle_request(
        second_app, "PROPFIND", "/", headers={"depth": "1"}
    )
    assert default_response.status == 207
    assert second_response.status == 207

    default_root = ElementTree.fromstring(await get_response_content(default_response))
    second_root = ElementTree.fromstring(await get_response_content(second_response))

    default_creationdate = find_propfind_property(default_root, "/file", "creationdate")
    second_creationdate = find_propfind_property(second_root, "/file", "creationdate")
    second_getlastmodified = find_propfind_property(
        second_root, "/file", "getlastmodified"
    )

    assert default_creationdate.endswith("+00:00")
    assert second_creationdate.endswith("Z")
    assert "." not in second_creationdate

    get_response = await handle_request(second_app, "GET", "/file")
    head_response = await handle_request(second_app, "HEAD", "/file")
    assert get_response.status == 200
    assert head_response.status == 200
    assert (
        get_response.headers[b"Last-Modified"].decode("utf-8") == second_getlastmodified
    )
    assert (
        head_response.headers[b"Last-Modified"]
        == get_response.headers[b"Last-Modified"]
    )


async def test_do_propfind_depth1_child_merge_and_hide() -> None:
    dav_app = get_dav_app(
        provider_mapping=[
            {"prefix": "/", "uri": "memory:///"},
            {"prefix": "/child", "uri": "memory:///"},
            {"prefix": "/child/deep", "uri": "memory:///"},
        ]
    )
    for method, path in [
        ("PUT", "/file.davext"),
        ("PUT", "/open.txt"),
        ("PUT", "/child/file.txt"),
        ("MKCOL", "/sub"),
    ]:
        # MKCOL with a request body would be answered with 415 (RFC 4918)
        data = b"" if method == "MKCOL" else b"12345"
        response = await handle_request(dav_app, method, path, data=data)
        assert response.status == 201

    # depth 1: base children + the depth-1 child provider /child itself;
    # /child/deep is two levels below and must not be merged
    response = await handle_request(dav_app, "PROPFIND", "/", headers={"depth": "1"})
    assert response.status == 207
    content = await get_response_content(response)
    assert b"/open.txt" in content
    assert b"/sub" in content
    assert b">/child<" in content
    assert b"deep" not in content
    # hidden by the default rule even for an unknown user agent
    assert b"file.davext" not in content

    # depth infinity: the child provider request is downgraded to depth 1,
    # so the content of the child provider is merged instead of its node
    response = await handle_request(
        dav_app, "PROPFIND", "/", headers={"depth": "infinity"}
    )
    assert response.status == 207
    content = await get_response_content(response)
    assert b"/open.txt" in content
    assert b"/child/file.txt" in content


async def test_do_propfind_permission_filter() -> None:
    dav_app = get_dav_app(
        provider_mapping=[
            {"prefix": "/", "uri": "memory:///"},
            {"prefix": "/pub2", "uri": "memory:///"},
            {"prefix": "/priv2", "uri": "memory:///"},
        ],
        account_mapping=[
            {"username": "admin", "password": "admin", "permissions": ["+"]},
            {
                "username": USERNAME,
                "password": PASSWORD,
                "permissions": ["+^/", "-^/priv", "-^/priv2"],
            },
        ],
    )

    # admin builds the tree: a denied path can not be created through the
    # restricted account itself
    admin_headers = {"authorization": ADMIN_AUTHORIZATION}
    for method, path in [("MKCOL", "/pub"), ("MKCOL", "/priv"), ("PUT", "/priv/file")]:
        data = b"" if method == "MKCOL" else b"12345"
        response = await handle_request(
            dav_app, method, path, data=data, headers=admin_headers
        )
        assert response.status == 201

    response = await handle_request(dav_app, "PROPFIND", "/", headers={"depth": "1"})
    assert response.status == 207
    content = await get_response_content(response)
    assert b"/pub" in content
    assert b"/pub2" in content
    # denied on the base provider and on the child provider
    assert b"/priv" not in content


async def test_do_propfind_home_dir_hide(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    home_root.mkdir()
    user_home = home_root / USERNAME
    user_home.mkdir()
    (user_home / "visible.txt").write_bytes(b"12345")
    (user_home / "secret.davext").write_bytes(b"12345")

    dav_app = get_dav_app(
        provider_mapping=[
            {"prefix": "/~", "uri": f"file://{home_root}", "home_dir": "true"},
        ]
    )

    # home_dir providers skip the permission filter and go straight to
    # the hide-file-in-dir filter
    response = await handle_request(dav_app, "PROPFIND", "/~", headers={"depth": "1"})
    assert response.status == 207
    content = await get_response_content(response)
    assert b"visible.txt" in content
    assert b"secret.davext" not in content


async def test_collect_propfind_home_dir_apply_hide_false(tmp_path: Path) -> None:
    home_root = tmp_path / "home"
    user_home = home_root / USERNAME
    user_home.mkdir(parents=True)
    (user_home / "visible.txt").write_bytes(b"12345")
    (user_home / "#recycle").write_bytes(b"12345")

    dav_app = get_dav_app(
        provider_mapping=[
            {"prefix": "/~", "uri": f"file://{home_root}", "home_dir": "true"},
        ]
    )
    provider = dav_app.web_dav.prefix_provider_mapping[0].provider
    request = create_dav_request_object(
        method="PROPFIND", path="/~", headers={"depth": "1"}
    )
    request.user = DAVUser(USERNAME, PASSWORD, ["+"], False)
    request.update_distribute_info(provider.prefix)

    properties, _ = await dav_app.web_dav._collect_propfind(
        request, provider, provider.max_depth, apply_hide=False
    )

    assert DAVPath("/~/#recycle") in properties
    assert DAVPath("/~/visible.txt") in properties


async def test_do_get_basic_data_none_raises(mocker: MockerFixture) -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "PUT", "/file", data=b"12345")
    assert response.status == 201

    provider = dav_app.web_dav.prefix_provider_mapping[0].provider
    mocker.patch.object(provider, "do_get", return_value=(200, None, None, None))

    with pytest.raises(DAVException):
        await handle_request(dav_app, "GET", "/file")


async def test_do_get_range_206() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "PUT", "/file", data=b"a" * 100)
    assert response.status == 201

    response = await handle_request(
        dav_app, "GET", "/file", headers={"range": "bytes=0-9"}
    )
    assert response.status == 206
    assert response.content_range == DAVResponseContentRange(
        DAVRangeType.RANGE, 0, 9, 100
    )
    assert response.headers[b"Accept-Ranges"] == b"bytes"
    assert await get_response_content(response) == b"a" * 10


async def test_do_get_file_full() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "PUT", "/file", data=b"a" * 100)
    assert response.status == 201

    # without a Range header the entire file is returned
    response = await handle_request(dav_app, "GET", "/file")
    assert response.status == 200
    assert response.content_length == 100
    assert await get_response_content(response) == b"a" * 100


async def test_do_get_file_not_found_404() -> None:
    dav_app = get_dav_app()

    response = await handle_request(dav_app, "GET", "/missing")
    assert response.status == 404


def _get_dav_app_for_provider_kind(provider_kind: str, tmp_path: Path) -> DAVApp:
    if provider_kind == "fs":
        fs_root = tmp_path / "root"
        fs_root.mkdir()
        return get_dav_app(
            provider_mapping=[{"prefix": "/", "uri": f"file://{fs_root}"}]
        )

    return get_dav_app(provider_mapping=[{"prefix": "/", "uri": "memory:///"}])


@pytest.mark.parametrize("provider_kind", ["memory", "fs"])
async def test_do_get_if_range_mismatch_returns_200_full_file(
    provider_kind: str, tmp_path: Path
) -> None:
    dav_app = _get_dav_app_for_provider_kind(provider_kind, tmp_path)
    response = await handle_request(dav_app, "PUT", "/file", data=b"a" * 100)
    assert response.status == 201

    # a syntactically valid If-Range which never matches the file's ETag:
    # ignore the Range header, response the entire file (RFC 7233 section 3.2)
    headers = {
        "range": "bytes=0-9",
        "if-range": 'W/"00000000000000000000000000000000"',
    }
    response = await handle_request(dav_app, "GET", "/file", headers=headers)

    assert response.status == 200
    assert response.content_length == 100
    assert b"Content-Range" not in response.headers
    assert await get_response_content(response) == b"a" * 100


@pytest.mark.parametrize("provider_kind", ["memory", "fs"])
async def test_do_get_range_not_satisfiable_returns_416(
    provider_kind: str, tmp_path: Path
) -> None:
    dav_app = _get_dav_app_for_provider_kind(provider_kind, tmp_path)
    response = await handle_request(dav_app, "PUT", "/file", data=b"a" * 100)
    assert response.status == 201

    response = await handle_request(
        dav_app, "GET", "/file", headers={"range": "bytes=500-600"}
    )

    assert response.status == 416
    assert response.headers[b"Content-Range"] == b"*/100"


@pytest.mark.parametrize("provider_kind", ["memory", "fs"])
async def test_do_get_if_range_match_returns_206(
    provider_kind: str, tmp_path: Path
) -> None:
    dav_app = _get_dav_app_for_provider_kind(provider_kind, tmp_path)
    response = await handle_request(dav_app, "PUT", "/file", data=b"a" * 100)
    assert response.status == 201

    # fetch the current ETag, then use it as a matching If-Range validator
    response = await handle_request(dav_app, "GET", "/file")
    assert response.status == 200
    etag = response.headers[b"ETag"].decode("utf-8")

    response = await handle_request(
        dav_app,
        "GET",
        "/file",
        headers={"range": "bytes=0-9", "if-range": etag},
    )

    assert response.status == 206
    assert response.content_range == DAVResponseContentRange(
        DAVRangeType.RANGE, 0, 9, 100
    )
    assert await get_response_content(response) == b"a" * 10


async def test_do_get_dir_browser_html_root() -> None:
    dav_app = get_dav_app()
    for method, path in [
        ("MKCOL", "/sub"),
        ("PUT", "/file.txt"),
        ("PUT", "/hidden.davext"),
    ]:
        data = b"" if method == "MKCOL" else b"12345"
        response = await handle_request(dav_app, method, path, data=data)
        assert response.status == 201

    response = await handle_request(
        dav_app, "GET", "/", headers={"user-agent": CLIENT_UA_FIREFOX}
    )
    assert response.status == 200
    assert response.headers[b"Content-Type"] == b"text/html"
    content = await get_response_content(response)

    assert b"Index of /" in content
    assert b"file.txt" in content
    assert b"application/index" in content
    assert b">5<" in content  # formatted content_length of file.txt
    assert b"sub" in content
    assert b"current time:" in content
    # hidden by the default rule even for an unknown user agent
    assert b"hidden.davext" not in content
    # the root page has no parent link row
    assert b">..<" not in content


async def test_do_get_dir_browser_html_subdir_parent_link() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "MKCOL", "/sub")
    assert response.status == 201

    response = await handle_request(
        dav_app, "GET", "/sub", headers={"user-agent": CLIENT_UA_FIREFOX}
    )
    assert response.status == 200
    content = await get_response_content(response)
    assert b"Index of /sub" in content
    # the parent link row
    assert b">..<" in content


async def test_do_get_dir_browser_html_fs_provider(tmp_path: Path) -> None:
    # the fs provider propfind includes the requested node itself, so this
    # also exercises skipping the root row while building the page
    fs_root = tmp_path / "root"
    fs_root.mkdir()
    (fs_root / "file.txt").write_bytes(b"12345")

    dav_app = get_dav_app(
        provider_mapping=[{"prefix": "/", "uri": f"file://{fs_root}"}]
    )

    response = await handle_request(
        dav_app, "GET", "/", headers={"user-agent": CLIENT_UA_FIREFOX}
    )
    assert response.status == 200
    assert response.headers[b"Content-Type"] == b"text/html"
    content = await get_response_content(response)
    assert b"Index of /" in content
    assert b"file.txt" in content
    assert b">..<" not in content


async def test_do_get_dir_browser_html_hidden_display_name(
    mocker: MockerFixture,
) -> None:
    dav_app = get_dav_app()
    for path in ("/ok.txt", "/secret.davext"):
        response = await handle_request(dav_app, "PUT", path, data=b"12345")
        assert response.status == 201

    # disable the shared propfind-level filter, so only the dir browser's
    # own hide check can drop the file from the generated page
    async def passthrough(
        request: DAVRequest, data: dict[DAVPath, DAVProperty]
    ) -> dict[DAVPath, DAVProperty]:
        return data

    mocker.patch.object(
        dav_app.web_dav, "_do_propfind_hide_file_in_dir", new=passthrough
    )

    response = await handle_request(
        dav_app, "GET", "/", headers={"user-agent": CLIENT_UA_FIREFOX}
    )
    assert response.status == 200
    content = await get_response_content(response)
    assert b"ok.txt" in content
    assert b"secret.davext" not in content


async def test_do_get_dir_non_browser_ua_empty() -> None:
    dav_app = get_dav_app()

    # unknown user agent + dir browser enabled: response an empty body
    response = await handle_request(dav_app, "GET", "/")
    assert response.status == 200
    assert response.content_length == 0


@pytest.mark.asyncio
async def test_create_dir_browser_content() -> None:

    config = MagicMock()
    config.enable_dir_browser = True
    config.template_dir = None
    config.template_failure_policy = "fallback"

    webdav = WebDAV(config)

    webdav.timezone = ZoneInfo("UTC")

    webdav._hide_file_in_dir = MagicMock()
    webdav._hide_file_in_dir.resolve_rule = AsyncMock(return_value=None)

    template = MagicMock()
    template.render.return_value = "<html>OK</html>"

    webdav._template_loader = MagicMock()
    webdav._template_loader.get_template.return_value = template

    root = DAVPath("/")

    prop_file = MagicMock(spec=DAVProperty)
    prop_file.basic_data.display_name = "b_file"
    prop_file.basic_data.content_type = "text/plain"
    prop_file.basic_data.content_length = 10
    prop_file.basic_data.is_collection = False
    prop_file.basic_data.last_modified.display.return_value = "2024"

    prop_dir = MagicMock(spec=DAVProperty)
    prop_dir.basic_data.display_name = "a_dir"
    prop_dir.basic_data.content_type = "inode/directory"
    prop_dir.basic_data.content_length = 0
    prop_dir.basic_data.is_collection = True
    prop_dir.basic_data.last_modified.display.return_value = "2024"

    dav_properties: dict[DAVPath, DAVProperty] = {
        DAVPath("/a"): cast(DAVProperty, prop_dir),
        DAVPath("/b"): cast(DAVProperty, prop_file),
        DAVPath("/"): cast(DAVProperty, prop_file),
    }

    result = await webdav._create_dir_browser_content(
        client_user_agent="Mozilla/5.0",
        root_path=root,
        dav_properties=dav_properties,
    )

    assert isinstance(result, bytes)

    webdav._template_loader.get_template.assert_called_once_with(
        "dir_browser", "index.html"
    )
    template.render.assert_called_once()

    args = template.render.call_args.kwargs

    assert args["path"] == "/"
    assert args["parent"] is None

    assert len(args["items"]) == 2

    assert args["items"][0]["is_collection"] is True
    assert args["items"][0]["name"] == "a_dir"

    assert args["items"][1]["is_collection"] is False
    assert args["items"][1]["name"] == "b_file"


async def test_do_propfind_depth_infinity_multiprovider_and_child_lock() -> None:
    dav_app = get_dav_app(
        provider_mapping=[
            {"prefix": "/", "uri": "memory:///"},
            {"prefix": "/child", "uri": "memory:///"},
            {"prefix": "/child/deep", "uri": "memory:///"},
        ]
    )
    for path in ("/root.txt", "/child/file.txt", "/child/deep/deep.txt"):
        response = await handle_request(dav_app, "PUT", path, data=b"12345")
        assert response.status == 201

    lock_response = await handle_request(
        dav_app,
        "LOCK",
        "/child/deep/deep.txt",
        data=LOCK_BODY,
        headers={
            "content-type": "application/xml",
            "timeout": "Second-3600",
            "depth": "0",
        },
    )
    assert lock_response.status == 200
    lock_token = lock_response.headers[b"Lock-Token"].decode("utf-8")

    response = await handle_request(
        dav_app, "PROPFIND", "/", headers={"depth": "infinity"}
    )
    assert response.status == 207
    content = await get_response_content(response)
    assert b"/child/deep/deep.txt" in content
    assert lock_token.encode("utf-8") in content

    root = ElementTree.fromstring(content)
    deep_response = None
    for dav_response in root.findall("{DAV:}response"):
        if dav_response.findtext("{DAV:}href") == "/child/deep/deep.txt":
            deep_response = dav_response
            break
    assert deep_response is not None
    hrefs = deep_response.findall(
        "{DAV:}propstat/{DAV:}prop/{DAV:}lockdiscovery/{DAV:}activelock/"
        "{DAV:}locktoken/{DAV:}href"
    )
    assert [href.text for href in hrefs] == [lock_token]


async def test_do_propfind_depth_limit_403_xml() -> None:
    dav_app = get_dav_app(
        provider_mapping=[
            {"prefix": "/", "uri": "memory:///", "max_depth": 1},
            {"prefix": "/child", "uri": "memory:///"},
        ]
    )
    response = await handle_request(dav_app, "PUT", "/child/file.txt", data=b"x")
    assert response.status == 201

    response = await handle_request(
        dav_app, "PROPFIND", "/", headers={"depth": "infinity"}
    )
    assert response.status == 403
    assert response.headers[b"Content-Type"] == b"application/xml"
    assert b"propfind-finite-depth" in await get_response_content(response)


async def test_do_propfind_missing_depth_defaults_to_infinity() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "MKCOL", "/dir")
    assert response.status == 201
    response = await handle_request(dav_app, "PUT", "/dir/file.txt", data=b"x")
    assert response.status == 201

    response = await handle_request(dav_app, "PROPFIND", "/dir")
    assert response.status == 207
    content = await get_response_content(response)
    assert b"/dir/file.txt" in content


async def test_do_propfind_named_lockdiscovery_and_propname() -> None:
    dav_app = get_dav_app()
    response = await handle_request(dav_app, "PUT", "/file.txt", data=b"x")
    assert response.status == 201

    named_body = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<D:propfind xmlns:D="DAV:"><D:prop>'
        b"<D:lockdiscovery/><D:displayname/></D:prop></D:propfind>"
    )
    response = await handle_request(
        dav_app,
        "PROPFIND",
        "/file.txt",
        data=named_body,
        headers={"content-type": "application/xml", "depth": "0"},
    )
    assert response.status == 207
    content = await get_response_content(response)
    assert b"<D:lockdiscovery/>" in content
    assert b"404 Not Found" not in content
    assert b"<D:getetag>" not in content

    propname_body = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<D:propfind xmlns:D="DAV:"><D:propname/></D:propfind>'
    )
    response = await handle_request(
        dav_app,
        "PROPFIND",
        "/file.txt",
        data=propname_body,
        headers={"content-type": "application/xml", "depth": "0"},
    )
    assert response.status == 207
    content = await get_response_content(response)
    assert b"<D:displayname/>" in content
    assert b"<D:getcontentlength/>" in content
    assert b"<D:lockdiscovery/>" in content
    assert b"file.txt" not in content.replace(b"/file.txt", b"")


async def test_do_propfind_child_budget_negative_with_grandchild() -> None:
    dav_app = get_dav_app(
        provider_mapping=[
            {"prefix": "/", "uri": "memory:///", "max_depth": 1},
            {"prefix": "/child", "uri": "memory:///"},
            {"prefix": "/child/deep", "uri": "memory:///"},
        ]
    )
    response = await handle_request(dav_app, "MKCOL", "/child/deep")
    assert response.status in {201, 405}
    response = await handle_request(dav_app, "PUT", "/child/deep/file", data=b"x")
    assert response.status == 201

    response = await handle_request(
        dav_app, "PROPFIND", "/", headers={"depth": "infinity"}
    )
    assert response.status == 403
    assert b"propfind-finite-depth" in await get_response_content(response)


async def test_do_propfind_hide_disabled_and_duplicate_path() -> None:
    dav_app = get_dav_app(
        provider_mapping=[
            {"prefix": "/", "uri": "memory:///"},
            {"prefix": "/child", "uri": "memory:///"},
        ]
    )
    dav_app.web_dav._hide_file_in_dir.enable = False
    response = await handle_request(dav_app, "PROPFIND", "/", headers={"depth": "0"})
    assert response.status == 207

    root_provider = next(
        item.provider
        for item in dav_app.web_dav.prefix_provider_mapping
        if item.prefix == DAVPath("/")
    )
    assert isinstance(root_provider, MemoryProvider)
    root_provider.fs.add_node(DAVPath("/child"))
    response = await handle_request(dav_app, "PROPFIND", "/", headers={"depth": "1"})
    assert response.status == 207
    content = await get_response_content(response)
    assert content.count(b"<D:href>/child</D:href>") == 1


async def test_webdav_do_propfind_wrapper_respects_request_budget() -> None:
    dav_app = get_dav_app()
    provider = dav_app.web_dav.prefix_provider_mapping[0].provider
    request = create_dav_request_object(method="PROPFIND", path="/")
    request.dist_src_path = DAVPath("/")
    request.user = DAVUser("testuser", "", ["+"], False)
    request.propfind_max_depth = 1
    result = await dav_app.web_dav._do_propfind(request, provider)
    assert set(result) == {DAVPath("/")}
    assert request.propfind_max_depth == 1

    request_default = create_dav_request_object(method="PROPFIND", path="/")
    request_default.dist_src_path = DAVPath("/")
    request_default.user = DAVUser("testuser", "", ["+"], False)
    assert request_default.propfind_max_depth is None
    await dav_app.web_dav._do_propfind(request_default, provider)
    assert request_default.propfind_max_depth is None
