import hashlib
import importlib.util
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest

from asgi_webdav.config import Config, DAVLockConfig
from asgi_webdav.constants import (
    DAVCreationDatePrecision,
    DAVDepth,
    DAVPath,
    DAVRangeType,
    DAVRequestRange,
    DAVResponseContentRange,
    DAVTime,
    DAVUser,
)
from asgi_webdav.exceptions import (
    DAVExceptionPropfindFiniteDepth,
    DAVExceptionProviderInitFailed,
)
from asgi_webdav.property import (
    DAVProperty,
    DAVPropertyBasicData,
    PropfindMode,
    PropfindPolicy,
)
from asgi_webdav.provider.webhdfs import (
    FileStatus,
    WebHDFSProvider,
    _ClientDisconnect,
)
from asgi_webdav.request import DAVRequest, DAVRequestIfRange

from .kits.asgi import create_dav_request_object


@pytest.fixture
def mock_provider(mock_config: MagicMock) -> WebHDFSProvider:
    provider = WebHDFSProvider(
        uri="http://fake-hdfs:9870/webhdfs/v1",
        config=mock_config,
        home_dir="/user",
        prefix="",
        read_only=False,
        ignore_property_extra=False,
    )
    # AsyncMock stands in for the typed httpx2.AsyncClient; Any keeps the
    # mock attribute access (return_value etc.) statically reachable
    provider.client = cast(Any, AsyncMock())
    return provider


@pytest.fixture
def mock_config() -> MagicMock:
    mock = MagicMock()
    mock.guess_type_extension.enable = False
    mock.guess_type_extension.filename_mapping = {}
    mock.guess_type_extension.suffix_mapping = {}
    mock.text_file_charset_detect.enable = False
    mock.text_file_charset_detect.default = "utf-8"
    mock.compatibility.creationdate_precision = DAVCreationDatePrecision.MICROSECOND
    mock.dav_lock = DAVLockConfig()
    return mock


@pytest.fixture
def fake_request() -> DAVRequest:
    request = MagicMock(spec=DAVRequest)
    request.user = DAVUser("testuser", "password", [], False)
    request.src_path = DAVPath("/testfile.txt")
    request.dist_src_path = DAVPath("/testfile.txt")
    request.dist_dst_path = DAVPath()
    request.depth = DAVDepth.ZERO
    request.propfind_mode = PropfindMode.NAMED
    request.propfind_basic_keys = set()
    request.propfind_live_keys = set()
    request.propfind_extra_keys = []
    request.propfind_include_keys = []
    request.propfind_max_depth = None
    request.propfind_parse_error = None
    request.overwrite = True
    request.ranges = list()
    return request


@pytest.mark.asyncio
async def test_get_url_path_with_home(mock_provider: WebHDFSProvider) -> None:
    path = DAVPath("/testfile.txt")
    result = mock_provider._get_url_path(path, "john")
    assert str(result).startswith("/user/john")
    assert "testfile.txt" in str(result)


@pytest.mark.asyncio
async def test_do_filestatus_success(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_response = AsyncMock()
    mock_response.status_code = 200
    mock_response.raise_for_status = MagicMock()

    mock_response.json = MagicMock(
        return_value={
            "FileStatus": {
                "type": "FILE",
                "length": 123,
                "modificationTime": 1234567890,
            }
        }
    )

    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    url_path = DAVPath("/testfile.txt")
    status_code, file_status = await mock_provider._do_filestatus(
        fake_request, url_path
    )

    assert status_code == 200
    assert file_status["type"] == "FILE"


@pytest.mark.asyncio
async def test_lock_parent_and_target_hooks(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_response = AsyncMock()
    mock_response.status_code = 200
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(return_value={"FileStatus": {"type": "DIRECTORY"}})
    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    assert (
        await mock_provider._parent_collection_exists(fake_request, DAVPath("/dir"))
        is True
    )
    assert (
        await mock_provider._lock_target_exists(fake_request, DAVPath("/dir")) is True
    )

    mock_response.json = MagicMock(return_value={"FileStatus": {"type": "FILE"}})
    assert (
        await mock_provider._parent_collection_exists(fake_request, DAVPath("/file"))
        is False
    )

    mock_response.raise_for_status = MagicMock(
        side_effect=httpx2.HTTPStatusError(
            "404",
            request=httpx2.Request("GET", "http://example.com"),
            response=httpx2.Response(404),
        )
    )
    assert (
        await mock_provider._parent_collection_exists(fake_request, DAVPath("/missing"))
        is False
    )
    assert (
        await mock_provider._lock_target_exists(fake_request, DAVPath("/missing"))
        is False
    )

    mock_response.raise_for_status = MagicMock(
        side_effect=httpx2.HTTPStatusError(
            "500",
            request=httpx2.Request("GET", "http://example.com"),
            response=httpx2.Response(500),
        )
    )
    with pytest.raises(httpx2.HTTPStatusError):
        await mock_provider._parent_collection_exists(fake_request, DAVPath("/error"))


async def test_do_filestatus_missing_filestatus(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_response = AsyncMock()
    mock_response.status_code = 200
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(return_value={"FileStatus": {}})

    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    status, data = await mock_provider._do_filestatus(
        fake_request, DAVPath("/test.txt")
    )

    assert status == 200
    assert data == {}  # type: ignore[comparison-overlap]


@pytest.mark.asyncio
async def test_do_get_file(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_status: FileStatus = {
        "fileId": 1,
        "type": "FILE",
        "length": 100,
        "modificationTime": 1234567890,
    }

    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            200,
            await mock_provider._create_dav_property_obj(
                fake_request, DAVPath("/testfile.txt"), fake_status
            ),
        )
    )

    async def fake_generator() -> AsyncIterator[bytes]:
        yield b"data"

    generator_mock = MagicMock(return_value=fake_generator())
    mock_provider._dav_response_data_generator = generator_mock  # type: ignore[method-assign]

    fake_request.ranges = [DAVRequestRange(DAVRangeType.RANGE, 0, 99)]
    fake_request.if_range = None
    status, basic_data, generator, content_range = await mock_provider._do_get(
        fake_request
    )

    assert status == 206
    assert basic_data is not None
    assert basic_data.content_length == 100
    assert generator is not None
    assert content_range == DAVResponseContentRange(DAVRangeType.RANGE, 0, 99, 100)
    generator_mock.assert_called_once_with(
        fake_request, DAVPath("/user/testuser/testfile.txt"), 0, 99
    )


@pytest.mark.asyncio
async def test_do_get_range_not_satisfiable_416(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_status: FileStatus = {
        "fileId": 1,
        "type": "FILE",
        "length": 100,
        "modificationTime": 1234567890,
    }

    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            200,
            await mock_provider._create_dav_property_obj(
                fake_request, DAVPath("/testfile.txt"), fake_status
            ),
        )
    )

    fake_request.ranges = [DAVRequestRange(DAVRangeType.RANGE, 500, 600)]
    status, basic_data, generator, content_range = await mock_provider._do_get(
        fake_request
    )

    assert status == 416
    assert basic_data is not None
    assert basic_data.content_length == 100
    assert generator is None
    assert content_range is None


@pytest.mark.asyncio
async def test_do_get_if_range_mismatch_returns_full_file(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_status: FileStatus = {
        "fileId": 1,
        "type": "FILE",
        "length": 100,
        "modificationTime": 1234567890,
    }

    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            200,
            await mock_provider._create_dav_property_obj(
                fake_request, DAVPath("/testfile.txt"), fake_status
            ),
        )
    )

    async def fake_generator() -> AsyncIterator[bytes]:
        yield b"data"

    generator_mock = MagicMock(return_value=fake_generator())
    mock_provider._dav_response_data_generator = generator_mock  # type: ignore[method-assign]

    fake_request.ranges = [DAVRequestRange(DAVRangeType.RANGE, 0, 9)]
    fake_request.if_range = DAVRequestIfRange(b'W/"00000000000000000000000000000000"')
    status, basic_data, generator, content_range = await mock_provider._do_get(
        fake_request
    )

    # If-Range does not match: ignore Range, response the entire file
    assert status == 200
    assert basic_data is not None
    assert basic_data.content_length == 100
    assert generator is not None
    assert content_range is None
    generator_mock.assert_called_once_with(
        fake_request, DAVPath("/user/testuser/testfile.txt"), 0, 99
    )


@pytest.mark.asyncio
async def test_do_get_file_non_range(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_status: FileStatus = {
        "fileId": 1,
        "type": "FILE",
        "length": 100,
        "modificationTime": 1234567890,
    }

    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            200,
            await mock_provider._create_dav_property_obj(
                fake_request, DAVPath("/testfile.txt"), fake_status
            ),
        )
    )

    async def fake_generator() -> AsyncIterator[bytes]:
        yield b"data"

    mock_provider._dav_response_data_generator = MagicMock(  # type: ignore[method-assign]
        return_value=fake_generator()
    )

    fake_request.ranges = None  # type: ignore[assignment]
    status, basic_data, generator, content_range = await mock_provider._do_get(
        fake_request
    )

    assert status == 200
    assert basic_data is not None
    assert basic_data.content_length == 100
    assert generator is not None
    assert content_range is None


@pytest.mark.asyncio
async def test_do_delete_success(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, True, False))  # type: ignore[method-assign]
    mock_provider.client.delete.return_value = AsyncMock(  # type: ignore[attr-defined]
        status_code=204,
        raise_for_status=MagicMock(),
    )

    result = await mock_provider._do_delete(fake_request)
    assert result == 204


@pytest.mark.asyncio
async def test_do_delete_not_found(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]
    result = await mock_provider._do_delete(fake_request)
    assert result == 404


@pytest.mark.asyncio
async def test_do_delete_http_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, True, False))  # type: ignore[method-assign]

    mock_response = AsyncMock()
    mock_response.raise_for_status = MagicMock(
        side_effect=httpx2.HTTPStatusError(
            "error", request=MagicMock(), response=MagicMock(status_code=500)
        )
    )

    mock_provider.client.delete.return_value = mock_response  # type: ignore[attr-defined]

    response = await mock_provider._do_delete(fake_request)
    assert response == 424


def test_get_url() -> None:
    root = WebHDFSProvider(
        config=Config(),
        prefix=DAVPath(),
        uri="http://my_domain.com:9870/webhdfs/v1",
        home_dir=True,
        read_only=False,
        ignore_property_extra=False,
    )
    url = root._get_url_path(path=DAVPath("/new_folder/file.txt"), user_name=None)
    user_url = root._get_url_path(path=DAVPath("/new_folder/file.txt"), user_name="me")
    url_2 = root._get_url_path(path=DAVPath("/new_folder/file#1.txt"), user_name=None)
    user_url_2 = root._get_url_path(
        path=DAVPath("/new_folder/file#1.txt"), user_name="me"
    )
    assert url == DAVPath("/new_folder/file.txt")
    assert user_url == DAVPath("/user/me/new_folder/file.txt")
    assert url_2 == DAVPath("/new_folder/file%231.txt")
    assert user_url_2 == DAVPath("/user/me/new_folder/file%231.txt")
    root_2 = WebHDFSProvider(
        config=Config(),
        prefix=DAVPath(),
        uri="http://my_domain.com:9870/webhdfs/v1",
        home_dir=True,
        read_only=False,
        ignore_property_extra=False,
    )
    url_3 = root_2._get_url_path(path=DAVPath("/new_folder/file.txt"), user_name=None)
    user_url_3 = root_2._get_url_path(
        path=DAVPath("/new_folder/file.txt"), user_name="me"
    )
    url_4 = root_2._get_url_path(path=DAVPath("/new_folder/file#1.txt"), user_name=None)
    user_url_4 = root_2._get_url_path(
        path=DAVPath("/new_folder/file#1.txt"), user_name="me"
    )
    assert url_3 == DAVPath("/new_folder/file.txt")
    assert user_url_3 == DAVPath("/user/me/new_folder/file.txt")
    assert url_4 == DAVPath("/new_folder/file%231.txt")
    assert user_url_4 == DAVPath("/user/me/new_folder/file%231.txt")


@pytest.mark.asyncio
async def test_do_filestatus_failure(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_response = AsyncMock()
    mock_response.status_code = 404
    mock_response.raise_for_status = MagicMock(
        side_effect=httpx2.HTTPStatusError(
            message="Error",
            request=MagicMock(),
            response=MagicMock(status_code=404),
        )
    )
    mock_response.json = MagicMock(return_value={"FileStatus": {}})

    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    url_path = DAVPath("/notfound.txt")
    with pytest.raises(httpx2.HTTPStatusError):
        await mock_provider._do_filestatus(fake_request, url_path)


@pytest.mark.asyncio
async def test_do_get_collection(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_status: FileStatus = {
        "fileId": 2,
        "type": "DIRECTORY",
        "length": 0,
        "modificationTime": 1234567890,
    }

    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            200,
            await mock_provider._create_dav_property_obj(
                fake_request, DAVPath("/folder"), fake_status
            ),
        )
    )

    status, basic_data, generator, response_content_range = await mock_provider._do_get(
        fake_request
    )
    assert status == 200
    assert basic_data is not None
    assert basic_data.is_collection is True
    assert generator is None
    assert response_content_range is None


@pytest.mark.asyncio
async def test_do_get_invalid_range(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_status: FileStatus = {
        "fileId": 1,
        "type": "FILE",
        "length": 100,
        "modificationTime": 0,
    }

    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            200,
            await mock_provider._create_dav_property_obj(
                fake_request, DAVPath("/file.txt"), fake_status
            ),
        )
    )

    fake_request.ranges = [DAVRequestRange(DAVRangeType.RANGE, 200, 300, 100)]

    status, _, _, _ = await mock_provider._do_get(fake_request)

    assert status in (200, 416)


@pytest.mark.asyncio
async def test_dav_response_data_generator(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    async def fake_aiter_bytes() -> AsyncIterator[bytes]:
        yield b"chunk1"
        yield b"chunk2"

    fake_response = MagicMock()
    fake_response.aiter_bytes = fake_aiter_bytes
    fake_response.raise_for_status = MagicMock()

    mock_stream_ctx = MagicMock()
    mock_stream_ctx.__aenter__.return_value = fake_response
    mock_stream_ctx.__aexit__.return_value = None

    mock_provider.client.stream = MagicMock(return_value=mock_stream_ctx)  # type: ignore[method-assign]

    gen = mock_provider._dav_response_data_generator(
        fake_request,
        DAVPath("/testfile.txt"),
        content_range_start=None,
        content_range_end=None,
    )

    result = []
    async for chunk, more in gen:
        result.append((chunk, more))

    assert result == [(b"chunk1", True), (b"chunk2", False)]


@pytest.mark.asyncio
async def test_dav_response_generator_empty(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    async def fake_aiter() -> AsyncIterator[bytes]:
        if False:
            yield b""

    fake_response = MagicMock()
    fake_response.aiter_bytes = fake_aiter
    fake_response.raise_for_status = MagicMock()

    class AsyncContextManager:
        async def __aenter__(self) -> MagicMock:
            return fake_response

        async def __aexit__(
            self, exc_type: object, exc_val: object, exc_tb: object
        ) -> None:
            return None

    mock_provider.client.stream = MagicMock(return_value=AsyncContextManager())  # type: ignore[method-assign]

    gen = mock_provider._dav_response_data_generator(
        fake_request, DAVPath("/file.txt"), None, None
    )

    result = [(chunk, more) async for chunk, more in gen]
    assert result == [(b"", False)]


@pytest.mark.asyncio
async def test_do_put(mock_provider: WebHDFSProvider, fake_request: DAVRequest) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]

    first_put = AsyncMock()
    first_put.status_code = 307
    first_put.headers = {
        "location": "http://fake-hdfs:9870/webhdfs/v1/file_put_location"
    }
    first_put.raise_for_status = MagicMock()

    second_put = AsyncMock()
    second_put.status_code = 201
    second_put.raise_for_status = MagicMock()

    mock_provider.client.put = AsyncMock(side_effect=[first_put, second_put])  # type: ignore[method-assign]

    response = await mock_provider._do_put(fake_request)
    assert response == 201


@pytest.mark.asyncio
async def test_do_copy(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json = MagicMock(return_value={"FileStatus": {}})
    mock_response.raise_for_status = MagicMock()

    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    with pytest.raises(NotImplementedError):
        await mock_provider._do_copy(fake_request)


@pytest.mark.asyncio
async def test_do_mkcol(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json = MagicMock(return_value={"FileStatus": {}})
    mock_response.raise_for_status = MagicMock()

    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    response = await mock_provider._do_mkcol(fake_request)

    assert response == 405


@pytest.mark.asyncio
async def test_do_propfind(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json = MagicMock(return_value={"FileStatus": {}})
    mock_response.raise_for_status = MagicMock()

    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    response = await mock_provider._do_propfind(fake_request)

    expected = {
        DAVPath("/testfile.txt"): DAVProperty(
            href_path=DAVPath("/user/testuser/testfile.txt"),
            is_collection=False,
            basic_data=DAVPropertyBasicData(
                is_collection=False,
                display_name="testfile.txt",
                creation_date=DAVTime(0),
                last_modified=DAVTime(0),
                content_type="text/plain",
                content_charset=None,
                content_length=0,
                content_encoding=None,
            ),
            extra_data={},
            extra_not_found=[],
        )
    }

    assert set(response.keys()) == set(expected.keys())

    for key in expected:
        resp_val = response[key]
        exp_val = expected[key]

        assert resp_val.href_path == exp_val.href_path
        assert resp_val.is_collection == exp_val.is_collection

        assert resp_val.basic_data.is_collection == exp_val.basic_data.is_collection
        assert resp_val.basic_data.display_name == exp_val.basic_data.display_name
        assert resp_val.basic_data.content_type == exp_val.basic_data.content_type
        assert resp_val.basic_data.content_charset == exp_val.basic_data.content_charset
        assert resp_val.basic_data.content_length == exp_val.basic_data.content_length
        assert (
            resp_val.basic_data.content_encoding == exp_val.basic_data.content_encoding
        )

        assert resp_val.extra_data == exp_val.extra_data
        assert resp_val.extra_not_found == exp_val.extra_not_found


@pytest.mark.asyncio
async def test_do_propfind_with_extra_keys(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.propfind_extra_keys = [("custom", "key")]

    mock_response = AsyncMock()
    mock_response.status_code = 200
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(return_value={"FileStatus": {}})

    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    result = await mock_provider._do_propfind(fake_request)

    assert isinstance(result, dict)


@pytest.mark.asyncio
async def test_create_dav_property_obj_extra_selection_fetch_flag(
    mock_provider: WebHDFSProvider,
    fake_request: DAVRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_status: FileStatus = {
        "fileId": 1,
        "type": "FILE",
        "length": 3,
        "modificationTime": 1000,
    }
    include = (("urn:x", "author"), ("urn:x", "missing"))

    def unexpected_extra(status: FileStatus) -> dict[Any, str]:
        raise AssertionError("fetch_extra=False must not read server extra data")

    monkeypatch.setattr(
        "asgi_webdav.provider.webhdfs._get_extra_property",
        unexpected_extra,
    )
    skipped = PropfindPolicy(
        mode=PropfindMode.ALLPROP,
        include_extra_keys=include,
        fetch_extra=False,
    )
    prop = await mock_provider._create_dav_property_obj(
        fake_request,
        DAVPath("/file.txt"),
        file_status,
        policy=skipped,
    )
    assert prop.extra_data == {}
    assert prop.extra_not_found == list(include)

    monkeypatch.setattr(
        "asgi_webdav.provider.webhdfs._get_extra_property",
        lambda status: {("urn:x", "author"): "alice"},
    )
    fetched = PropfindPolicy(
        mode=PropfindMode.ALLPROP,
        include_extra_keys=include,
        fetch_extra=True,
    )
    prop = await mock_provider._create_dav_property_obj(
        fake_request,
        DAVPath("/file.txt"),
        file_status,
        policy=fetched,
    )
    assert prop.extra_data == {("urn:x", "author"): "alice"}
    assert prop.extra_not_found == [("urn:x", "missing")]


@pytest.mark.asyncio
async def test_do_head(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json = MagicMock(return_value={"FileStatus": {}})
    mock_response.raise_for_status = MagicMock()

    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    response = await mock_provider._do_head(fake_request)

    assert response[0] == 200


@pytest.mark.asyncio
async def test_do_precheck_destination(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json = MagicMock(return_value={"FileStatus": {}})
    mock_response.raise_for_status = MagicMock()

    mock_provider.client.get.return_value = mock_response  # type: ignore[attr-defined]

    response = await mock_provider._precheck_destination(fake_request)

    assert response == (True, False, True)


@pytest.mark.asyncio
async def test_do_move(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.overwrite = True

    mock_provider._precheck_destination = AsyncMock(return_value=(True, False, True))  # type: ignore[method-assign]

    mock_delete_response = MagicMock()
    mock_delete_response.status_code = 204
    mock_delete_response.raise_for_status = MagicMock()

    mock_provider.client.delete = AsyncMock(return_value=mock_delete_response)  # type: ignore[method-assign]

    mock_put_response = MagicMock()
    mock_put_response.status_code = 201
    mock_put_response.raise_for_status = MagicMock()

    mock_provider.client.put = AsyncMock(return_value=mock_put_response)  # type: ignore[method-assign]

    result = await mock_provider._do_move(fake_request)
    assert result == 204


@pytest.mark.asyncio
async def test_do_move_destination_exists_no_overwrite(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.overwrite = False

    mock_provider._precheck_destination = AsyncMock(return_value=(True, True, True))  # type: ignore[method-assign]

    result = await mock_provider._do_move(fake_request)

    assert result == 403


@pytest.mark.asyncio
async def test_get_dav_property_d1_infinity_http_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider.client.get = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.ConnectError("connection failed")
    )

    dav_properties: dict[DAVPath, DAVProperty] = {}
    await mock_provider._get_dav_property_d1_infinity(
        dav_properties=dav_properties,
        request=fake_request,
        url_path=DAVPath("/folder"),
        infinity=False,
    )

    assert dav_properties == {}


@pytest.mark.asyncio
async def test_do_propfind_http_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider.client.get = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.ConnectError("connection failed")
    )

    result = await mock_provider._do_propfind(fake_request)

    assert result == {}


@pytest.mark.asyncio
async def test_do_delete_transport_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, True, False))  # type: ignore[method-assign]
    mock_provider.client.delete = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.ConnectError("connection failed")
    )

    result = await mock_provider._do_delete(fake_request)

    assert result == 424


@pytest.mark.asyncio
async def test_do_mkcol_http_status_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.body_is_parsed_success = False
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]

    mock_response = AsyncMock()
    mock_response.raise_for_status = MagicMock(
        side_effect=httpx2.HTTPStatusError(
            "error", request=MagicMock(), response=MagicMock(status_code=403)
        )
    )
    mock_provider.client.put = AsyncMock(return_value=mock_response)  # type: ignore[method-assign]

    result = await mock_provider._do_mkcol(fake_request)

    assert result == 403


@pytest.mark.asyncio
async def test_do_mkcol_transport_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.body_is_parsed_success = False
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]
    mock_provider.client.put = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.ConnectError("connection failed")
    )

    result = await mock_provider._do_mkcol(fake_request)

    assert result == 500


@pytest.mark.asyncio
async def test_do_get_http_status_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.HTTPStatusError(
            "error", request=MagicMock(), response=MagicMock(status_code=404)
        )
    )

    status, basic_data, generator, content_range = await mock_provider._do_get(
        fake_request
    )

    assert status == 404
    assert basic_data is None
    assert generator is None
    assert content_range is None


@pytest.mark.asyncio
async def test_do_get_transport_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.ConnectError("connection failed")
    )

    status, basic_data, generator, content_range = await mock_provider._do_get(
        fake_request
    )

    assert status == 500
    assert basic_data is None
    assert generator is None
    assert content_range is None


@pytest.mark.asyncio
async def test_do_head_http_status_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.HTTPStatusError(
            "error", request=MagicMock(), response=MagicMock(status_code=404)
        )
    )

    status, basic_data = await mock_provider._do_head(fake_request)

    assert status == 404
    assert basic_data is None


@pytest.mark.asyncio
async def test_do_head_transport_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._get_dav_property_d0 = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.ConnectError("connection failed")
    )

    status, basic_data = await mock_provider._do_head(fake_request)

    assert status == 500
    assert basic_data is None


@pytest.mark.asyncio
async def test_do_put_http_status_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]
    mock_provider.client.put = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.HTTPStatusError(
            "error", request=MagicMock(), response=MagicMock(status_code=409)
        )
    )

    result = await mock_provider._do_put(fake_request)

    assert result == 409


@pytest.mark.asyncio
async def test_do_put_client_disconnect(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]
    mock_provider.client.put = AsyncMock(side_effect=_ClientDisconnect("gone"))  # type: ignore[method-assign]

    result = await mock_provider._do_put(fake_request)

    assert result == 400


@pytest.mark.asyncio
async def test_do_put_transport_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]
    mock_provider.client.put = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.ConnectError("connection failed")
    )

    result = await mock_provider._do_put(fake_request)

    assert result == 500


@pytest.mark.asyncio
async def test_do_move_http_status_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.overwrite = True
    mock_provider._precheck_destination = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]

    mock_provider.client.put = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.HTTPStatusError(
            "error", request=MagicMock(), response=MagicMock(status_code=409)
        )
    )

    result = await mock_provider._do_move(fake_request)

    assert result == 409


@pytest.mark.asyncio
async def test_do_move_transport_error(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.overwrite = True
    mock_provider._precheck_destination = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]

    mock_provider.client.put = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.ConnectError("connection failed")
    )

    result = await mock_provider._do_move(fake_request)

    assert result == 500


@pytest.mark.asyncio
async def test_do_move_overwrite_delete_fails(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.overwrite = True
    mock_provider._precheck_destination = AsyncMock(return_value=(True, False, True))  # type: ignore[method-assign]

    mock_provider.client.delete = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx2.ConnectError("connection failed")
    )

    result = await mock_provider._do_move(fake_request)

    assert result == 403


async def test_stream_body_yields_chunks() -> None:
    from asgiref.typing import ASGIReceiveEvent

    from asgi_webdav.provider.webhdfs import _stream_body

    events: list[ASGIReceiveEvent] = [
        {"type": "http.request", "body": b"abc", "more_body": True},
        {"type": "http.request", "body": b"def", "more_body": False},
    ]

    async def receive() -> ASGIReceiveEvent:
        event: ASGIReceiveEvent = events.pop(0)
        return event

    request = create_dav_request_object(method="PUT")
    request.receive = receive

    chunks = [chunk async for chunk in _stream_body(request)]
    assert chunks == [b"abc", b"def"]


async def test_stream_body_raises_on_client_disconnect() -> None:
    from asgiref.typing import ASGIReceiveEvent

    from asgi_webdav.provider.webhdfs import _ClientDisconnect, _stream_body

    async def receive() -> ASGIReceiveEvent:
        return {"type": "http.disconnect"}

    request = create_dav_request_object(method="PUT")
    request.receive = receive

    with pytest.raises(_ClientDisconnect):
        async for _ in _stream_body(request):
            pass


def _ok_response(payload: dict[str, Any] | None = None) -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.json = MagicMock(return_value=payload if payload is not None else {})
    response.raise_for_status = MagicMock()
    return response


def _status_error(status_code: int = 404) -> httpx2.HTTPStatusError:
    return httpx2.HTTPStatusError(
        "error", request=MagicMock(), response=MagicMock(status_code=status_code)
    )


def _url_endswith(url: str, suffix: str) -> bool:
    return url.split("?")[0].endswith(suffix)


def test_webhdfs_import_does_not_load_httpx2() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    code = (
        "import sys; import asgi_webdav.provider.webhdfs as webhdfs; "
        "print('httpx2' in sys.modules, 'httpx2_kerberos' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "False False"


@pytest.mark.parametrize("missing_module", ["httpx2", "httpx2_kerberos"])
def test_optional_dependency_missing_raises_init_failed(
    monkeypatch: pytest.MonkeyPatch, missing_module: str
) -> None:
    import asgi_webdav.provider.webhdfs as webhdfs_module

    # a None entry in sys.modules makes the lazy import raise ImportError;
    # load a private copy so the real module (and its classes) stay untouched
    monkeypatch.setitem(sys.modules, missing_module, None)
    spec = importlib.util.spec_from_file_location(
        "_webhdfs_without_httpx2", Path(webhdfs_module.__file__)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    with pytest.raises(DAVExceptionProviderInitFailed):
        module.WebHDFSProvider(
            config=Config(),
            prefix=DAVPath(),
            uri="http://fake-hdfs:9870/webhdfs/v1",
            home_dir=False,
            read_only=False,
            ignore_property_extra=False,
        )


def test_repr_is_uri(mock_provider: WebHDFSProvider) -> None:
    assert repr(mock_provider) == "http://fake-hdfs:9870/webhdfs/v1"


async def test_get_dav_property_d1_infinity_not_implemented(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    with pytest.raises(DAVExceptionPropfindFiniteDepth):
        await mock_provider._get_dav_property_d1_infinity(
            dav_properties={},
            request=fake_request,
            url_path=DAVPath("/folder"),
            infinity=True,
        )


async def test_get_dav_property_d1_infinity_lists_children(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider.client.get = AsyncMock(  # type: ignore[method-assign]
        return_value=_ok_response(
            {
                "FileStatuses": {
                    "FileStatus": [
                        {
                            "pathSuffix": "a.txt",
                            "type": "FILE",
                            "length": 5,
                            "modificationTime": 1000,
                        },
                        {
                            "pathSuffix": "sub",
                            "type": "DIRECTORY",
                            "modificationTime": 2000,
                        },
                    ]
                }
            }
        )
    )

    dav_properties: dict[DAVPath, DAVProperty] = {}
    await mock_provider._get_dav_property_d1_infinity(
        dav_properties=dav_properties,
        request=fake_request,
        url_path=DAVPath("/user/testuser/folder"),
        infinity=False,
    )

    file_path = DAVPath("/user/testuser/folder/a.txt")
    dir_path = DAVPath("/user/testuser/folder/sub")
    assert set(dav_properties) == {file_path, dir_path}
    assert not dav_properties[file_path].is_collection
    assert dav_properties[file_path].basic_data.content_length == 5
    assert dav_properties[dir_path].is_collection


async def test_do_propfind_depth_one_lists_children(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.depth = DAVDepth.ONE
    fake_request.src_path = DAVPath("/folder")
    fake_request.dist_src_path = DAVPath("/folder")

    async def fake_get(url: str) -> MagicMock:
        if "op=GETFILESTATUS" in url:
            return _ok_response(
                {"FileStatus": {"type": "DIRECTORY", "modificationTime": 1000}}
            )
        assert "op=LISTSTATUS" in url
        return _ok_response(
            {
                "FileStatuses": {
                    "FileStatus": [{"pathSuffix": "a.txt", "type": "FILE", "length": 3}]
                }
            }
        )

    mock_provider.client.get = AsyncMock(side_effect=fake_get)  # type: ignore[method-assign]

    result = await mock_provider._do_propfind(fake_request)

    assert set(result) == {
        DAVPath("/folder"),
        DAVPath("/user/testuser/folder/a.txt"),
    }
    assert result[DAVPath("/folder")].is_collection


async def test_do_propfind_depth_infinity_not_implemented(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.depth = DAVDepth.INFINITY
    mock_provider.client.get = AsyncMock(  # type: ignore[method-assign]
        return_value=_ok_response({"FileStatus": {"type": "DIRECTORY"}})
    )

    with pytest.raises(DAVExceptionPropfindFiniteDepth):
        await mock_provider._do_propfind(fake_request)

    mock_provider.client.get.assert_not_awaited()


async def test_do_proppatch_not_found(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]

    assert await mock_provider._do_proppatch(fake_request) == 404


async def test_do_proppatch_multi_status(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, True, False))  # type: ignore[method-assign]

    assert await mock_provider._do_proppatch(fake_request) == 207


async def test_do_mkcol_parent_missing(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(False, False, False))  # type: ignore[method-assign]

    assert await mock_provider._do_mkcol(fake_request) == 409


async def test_do_mkcol_created(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]
    put = AsyncMock(return_value=_ok_response())
    mock_provider.client.put = put  # type: ignore[method-assign]

    assert await mock_provider._do_mkcol(fake_request) == 201
    put.assert_awaited_once_with(
        "http://fake-hdfs:9870/webhdfs/v1/user/testuser/testfile.txt"
        "?op=MKDIRS&doAs=testuser"
    )


@pytest.mark.parametrize(
    ("start", "end", "expected_query"),
    [
        (None, None, "op=OPEN&doAs=testuser"),
        (0, 99, "op=OPEN&doAs=testuser&length=100"),
        (10, 19, "op=OPEN&doAs=testuser&offset=10&length=10"),
        (10, None, "op=OPEN&doAs=testuser&offset=10"),
    ],
)
async def test_dav_response_data_generator_url(
    mock_provider: WebHDFSProvider,
    fake_request: DAVRequest,
    start: int | None,
    end: int | None,
    expected_query: str,
) -> None:
    async def fake_aiter() -> AsyncIterator[bytes]:
        yield b"x"

    fake_response = MagicMock()
    fake_response.aiter_bytes = fake_aiter
    fake_response.raise_for_status = MagicMock()

    class AsyncContextManager:
        async def __aenter__(self) -> MagicMock:
            return fake_response

        async def __aexit__(
            self, exc_type: object, exc_val: object, exc_tb: object
        ) -> None:
            return None

    stream = MagicMock(return_value=AsyncContextManager())
    mock_provider.client.stream = stream  # type: ignore[method-assign]

    gen = mock_provider._dav_response_data_generator(
        fake_request, DAVPath("/file.txt"), start, end
    )
    assert [item async for item in gen] == [(b"x", False)]

    stream.assert_called_once_with(
        "GET",
        f"http://fake-hdfs:9870/webhdfs/v1/file.txt?{expected_query}",
        follow_redirects=True,
    )


async def test_get_res_etag(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider.client.get = AsyncMock(  # type: ignore[method-assign]
        return_value=_ok_response(
            {"FileStatus": {"fileId": 42, "modificationTime": 1234567890}}
        )
    )

    etag = await mock_provider._get_res_etag(fake_request)

    digest = hashlib.md5(b"421234567890").hexdigest()
    assert etag == f'W/"{digest}"'


async def test_do_put_parent_missing(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(False, False, False))  # type: ignore[method-assign]

    assert await mock_provider._do_put(fake_request) == 409


async def test_do_put_overwrite_existing_file(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, True, False))  # type: ignore[method-assign]

    first_put = _ok_response()
    first_put.status_code = 307
    first_put.headers = {"location": "http://fake-hdfs:9870/webhdfs/v1/loc"}
    mock_provider.client.put = AsyncMock(  # type: ignore[method-assign]
        side_effect=[first_put, _ok_response()]
    )

    assert await mock_provider._do_put(fake_request) == 204


async def test_do_put_non_redirect_first_response_is_checked(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_source = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]

    first_put = _ok_response()
    first_put.headers = {"location": "http://fake-hdfs:9870/webhdfs/v1/loc"}
    mock_provider.client.put = AsyncMock(  # type: ignore[method-assign]
        side_effect=[first_put, _ok_response()]
    )

    assert await mock_provider._do_put(fake_request) == 201
    first_put.raise_for_status.assert_called_once_with()


async def test_do_move_same_path_forbidden(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_destination = AsyncMock(return_value=(True, True, True))  # type: ignore[method-assign]

    assert await mock_provider._do_move(fake_request) == 403


async def test_do_move_parent_missing(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider._precheck_destination = AsyncMock(return_value=(False, False, False))  # type: ignore[method-assign]

    assert await mock_provider._do_move(fake_request) == 409


async def test_do_move_destination_exists_overwrite_false(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.overwrite = False
    mock_provider._precheck_destination = AsyncMock(return_value=(True, False, True))  # type: ignore[method-assign]

    assert await mock_provider._do_move(fake_request) == 412


async def test_do_move_new_destination(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.dist_dst_path = DAVPath("/moved.txt")
    mock_provider._precheck_destination = AsyncMock(return_value=(True, False, False))  # type: ignore[method-assign]
    put = AsyncMock(return_value=_ok_response())
    mock_provider.client.put = put  # type: ignore[method-assign]

    assert await mock_provider._do_move(fake_request) == 201
    put.assert_awaited_once_with(
        "http://fake-hdfs:9870/webhdfs/v1/user/testuser/testfile.txt"
        "?op=RENAME&doAs=testuser&destination=%2Fuser%2Ftestuser%2Fmoved.txt"
    )


async def test_precheck_source_all_exist(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    mock_provider.client.get = AsyncMock(  # type: ignore[method-assign]
        return_value=_ok_response({"FileStatus": {"type": "DIRECTORY"}})
    )

    assert await mock_provider._precheck_source(fake_request) == (True, True, True)


async def test_precheck_source_parent_missing(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    async def fake_get(url: str) -> MagicMock:
        if _url_endswith(url, "testfile.txt"):
            return _ok_response({"FileStatus": {"type": "FILE"}})
        raise _status_error(404)

    mock_provider.client.get = AsyncMock(side_effect=fake_get)  # type: ignore[method-assign]

    assert await mock_provider._precheck_source(fake_request) == (False, True, False)


async def test_precheck_source_file_missing(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    async def fake_get(url: str) -> MagicMock:
        if _url_endswith(url, "testfile.txt"):
            raise _status_error(404)
        return _ok_response({"FileStatus": {"type": "DIRECTORY"}})

    mock_provider.client.get = AsyncMock(side_effect=fake_get)  # type: ignore[method-assign]

    assert await mock_provider._precheck_source(fake_request) == (True, False, False)


async def test_precheck_destination_parent_missing(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.dist_dst_path = DAVPath("/dest/new.txt")
    mock_provider.client.get = AsyncMock(side_effect=_status_error(404))  # type: ignore[method-assign]

    assert await mock_provider._precheck_destination(fake_request) == (
        False,
        False,
        False,
    )


async def test_precheck_destination_file_missing(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.dist_dst_path = DAVPath("/dest/new.txt")

    async def fake_get(url: str) -> MagicMock:
        if _url_endswith(url, "new.txt"):
            raise _status_error(404)
        return _ok_response({"FileStatus": {"type": "DIRECTORY"}})

    mock_provider.client.get = AsyncMock(side_effect=fake_get)  # type: ignore[method-assign]

    assert await mock_provider._precheck_destination(fake_request) == (
        True,
        False,
        False,
    )


async def test_precheck_destination_equal_paths(
    mock_provider: WebHDFSProvider, fake_request: DAVRequest
) -> None:
    fake_request.dist_dst_path = DAVPath("/testfile.txt")
    mock_provider.client.get = AsyncMock(  # type: ignore[method-assign]
        return_value=_ok_response({"FileStatus": {"type": "FILE"}})
    )

    assert await mock_provider._precheck_destination(fake_request) == (
        True,
        True,
        True,
    )


@pytest.mark.asyncio
async def test_create_dav_property_obj_extra_policy(
    mock_provider: WebHDFSProvider,
    fake_request: DAVRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "asgi_webdav.provider.webhdfs._get_extra_property",
        lambda _status: {
            ("urn:x", "author"): "alice",
            ("urn:x", "v"): "1",
        },
    )
    status: FileStatus = {
        "fileId": 1,
        "length": 2,
        "modificationTime": 0,
        "type": "FILE",
    }
    path = DAVPath("/file.txt")

    fake_request.propfind_mode = PropfindMode.ALLPROP
    fake_request.propfind_include_keys = [("urn:x", "author"), ("urn:x", "missing")]
    prop = await mock_provider._create_dav_property_obj(fake_request, path, status)
    assert set(prop.extra_data) == {("urn:x", "author"), ("urn:x", "v")}
    assert prop.extra_not_found == [("urn:x", "missing")]

    fake_request.propfind_mode = PropfindMode.NAMED
    fake_request.propfind_extra_keys = [("urn:x", "author"), ("urn:x", "missing")]
    prop = await mock_provider._create_dav_property_obj(fake_request, path, status)
    assert prop.extra_data == {("urn:x", "author"): "alice"}
    assert prop.extra_not_found == [("urn:x", "missing")]

    fake_request.propfind_mode = PropfindMode.PROPNAME
    prop = await mock_provider._create_dav_property_obj(fake_request, path, status)
    assert set(prop.extra_data) == {("urn:x", "author"), ("urn:x", "v")}

    mock_provider.ignore_property_extra = True
    fake_request.propfind_mode = PropfindMode.NAMED
    fake_request.propfind_extra_keys = [("urn:x", "author")]
    prop = await mock_provider._create_dav_property_obj(fake_request, path, status)
    assert prop.extra_data == {}
    assert prop.extra_not_found == [("urn:x", "author")]
