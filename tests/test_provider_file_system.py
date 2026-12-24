import asyncio
import builtins
import errno
import logging
import os
import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, BinaryIO

import pytest
from pytest_mock import MockerFixture

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    DEFAULT_PROVIDER_MAX_DEPTH,
    RESPONSE_DATA_BLOCK_SIZE,
    DAVPath,
    DAVUser,
)
from asgi_webdav.exceptions import DAVExceptionPropfindFiniteDepth
from asgi_webdav.helpers import PROPFIND_FANOUT_THRESHOLD
from asgi_webdav.property import DAVProperty, PropfindMode
from asgi_webdav.provider.file_system import (
    FileSystemProvider,
    _dav_response_body_stream,
    _FileProbe,
    _load_extra_property,
    _open_tmp_exclusive,
    _parser_property_from_json,
    _put_discard_tmp,
    _put_error_status,
    _put_precheck,
    _put_start_write,
    _put_stream_chunk,
    _PutOpGate,
    _PutOpOutcome,
    _PutPrecheckResult,
    _PutStream,
    _PutUpload,
    _read_block,
    _run_probe,
    _run_put_op,
    _run_put_start,
    _stat_open_read_block,
    _stat_open_read_block_async,
    _stat_open_tmp,
    _stat_open_tmp_async,
    _update_extra_property,
    _wait_put_future_complete,
    _wake_put_waiters,
    _write_all,
)
from asgi_webdav.request import DAVRequest
from tests.kits.asgi import create_dav_request_object

DAV_FILENAME = "/tmp/test.DAV"
WAIT_TIMEOUT = 5.0
WAIT_POLL_INTERVAL = 0.001


class _RecordingFuture(asyncio.Future[Any]):
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(loop=loop)
        self.exception_reads = 0
        self.cancelled_checks = 0

    def exception(self) -> BaseException | None:
        self.exception_reads += 1
        return super().exception()

    def cancelled(self) -> bool:
        self.cancelled_checks += 1
        return super().cancelled()


async def _wait_until(
    predicate: Callable[[], bool], timeout: float = WAIT_TIMEOUT
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline
        await asyncio.sleep(WAIT_POLL_INTERVAL)


async def _finish_task_quietly(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    try:
        await asyncio.wait_for(task, WAIT_TIMEOUT)
    except BaseException:
        pass


@pytest.fixture
def closed(mocker: MockerFixture, tmp_path: Path) -> list[int]:
    tracked: list[int] = []
    opened: set[int] = set()
    real_open = os.open
    real_close = os.close

    def tracking_open(file: Any, *args: Any, **kwargs: Any) -> int:
        fd = real_open(file, *args, **kwargs)
        if Path(file).is_relative_to(tmp_path):
            opened.add(fd)
        return fd

    def tracking_close(fd: int) -> None:
        if fd in opened:
            tracked.append(fd)
        real_close(fd)

    mocker.patch("os.open", side_effect=tracking_open)
    mocker.patch("os.close", side_effect=tracking_close)
    return tracked


@pytest.mark.asyncio
async def test_property_file() -> None:
    dav_file = Path(DAV_FILENAME)
    patches_data_1 = [(("ns1", "key1"), "v1", True)]
    patches_data_2 = [(("ns2", "key2"), "v2", True)]
    patches_data_3 = [(("ns2", "key2"), "v2", False)]

    if dav_file.exists():
        dav_file.unlink()

    assert await _update_extra_property(Path(DAV_FILENAME), patches_data_1)
    assert len(await _load_extra_property(dav_file)) == 1

    assert await _update_extra_property(Path(DAV_FILENAME), patches_data_2)
    assert len(await _load_extra_property(dav_file)) == 2

    assert await _update_extra_property(Path(DAV_FILENAME), patches_data_3)
    assert len(await _load_extra_property(dav_file)) == 1


# ---- unit: json sidecar error branches ----


async def test_parser_property_from_json_invalid_shapes() -> None:
    # non-dict root / missing or non-list "property" -> empty dict
    assert _parser_property_from_json("not a dict") == {}  # type: ignore[arg-type]
    assert _parser_property_from_json({"no_property": 1}) == {}
    assert _parser_property_from_json({"property": "not a list"}) == {}


async def test_load_extra_property_corrupt_json(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")

    assert await _load_extra_property(corrupt) == {}
    assert await _load_extra_property(tmp_path / "missing.json") == {}


async def test_update_extra_property_corrupt_json(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")

    assert (
        await _update_extra_property(corrupt, [(("ns1", "key1"), "v1", True)]) is False
    )


# ---- unit: body generator, etag, charset ----


def make_fs_provider(
    tmp_root: Path, charset_detect: bool = False
) -> FileSystemProvider:
    config = Config()
    config.text_file_charset_detect.enable = charset_detect
    return FileSystemProvider(
        config=config,
        prefix=DAVPath("/"),
        uri=f"file://{tmp_root}",
        home_dir=False,
        read_only=False,
        ignore_property_extra=False,
    )


@pytest.mark.asyncio
async def test_dav_response_body_stream_multi_block(tmp_path: Path) -> None:
    # a file larger than one block exercises the full-block loop branch
    big_file = tmp_path / "big.bin"
    block = bytes(range(256)) * 256  # 64KB
    big_file.write_bytes(block * 3)

    probe = await _stat_open_read_block_async(big_file, RESPONSE_DATA_BLOCK_SIZE)
    chunks = [
        (data, more)
        async for data, more in _dav_response_body_stream(
            probe, big_file.stat().st_size
        )
    ]

    # three blocks, the last one carrying more_body=False (no trailing
    # empty chunk — aligned with the memory provider generator)
    assert chunks == [(block, True), (block, True), (block, False)]


@pytest.mark.asyncio
async def test_get_res_etag(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "etag_file"
    target.write_bytes(b"etag content")

    request = create_dav_request_object(method="GET", path="/etag_file")
    request.dist_src_path = DAVPath("/etag_file")
    request.user = DAVUser("testuser", "password", [], False)

    etag = await provider._get_res_etag(request)
    assert isinstance(etag, str)
    assert etag == await provider._get_res_etag_from_res_dist_path(
        DAVPath("/etag_file")
    )


@pytest.mark.asyncio
async def test_dav_response_body_stream_content_range_multi_block(
    tmp_path: Path,
) -> None:
    # a content range spanning more than one block exercises the range
    # loop's full-block branch
    from asgi_webdav.constants import (
        DAVRangeType,
        DAVResponseContentRange,
    )

    big_file = tmp_path / "ranged.bin"
    block = bytes(range(256)) * 256
    big_file.write_bytes(block * 3)

    content_range = DAVResponseContentRange(
        DAVRangeType.RANGE, 0, len(block) * 3 - 1, len(block) * 3
    )
    probe = await _stat_open_tmp_async(big_file, RESPONSE_DATA_BLOCK_SIZE)
    chunks = [
        (data, more)
        async for data, more in _dav_response_body_stream(
            probe,
            len(block) * 3,
            content_range,
        )
    ]

    # the range span is fully ledgered; the last read closes the fp
    assert [data for data, _ in chunks] == [block] * 3
    assert [more for _, more in chunks] == [True, True, False]
    assert sum(len(data) for data, _ in chunks) == len(block) * 3


def test_copy_dir_depth0(tmp_path: Path) -> None:
    src = tmp_path / "d0_src"
    src.mkdir()
    (src / "keep_me").write_bytes(b"x")

    # fresh destination -> copies the (empty) collection
    dst = tmp_path / "d0_dst"
    assert FileSystemProvider._copy_dir_depth0(src, dst) is True
    assert dst.is_dir()
    assert list(dst.iterdir()) == []

    # existing destination without overwrite -> False
    assert FileSystemProvider._copy_dir_depth0(src, dst, overwrite=False) is False


def test_copy_dir_depth1(tmp_path: Path) -> None:
    src = tmp_path / "d1_src"
    src.mkdir()
    (src / "root.txt").write_bytes(b"root")
    (src / "child-props.davext").write_bytes(b"props")
    (src / "upload.davtmp").write_bytes(b"tmp")
    child = src / "child"
    child.mkdir()
    (child / "nested.txt").write_bytes(b"nested")
    (child / "nested-props.davext").write_bytes(b"nested-props")
    deep = child / "deep"
    deep.mkdir()
    (deep / "leaf.txt").write_bytes(b"leaf")

    dst = tmp_path / "d1_dst"
    assert FileSystemProvider._copy_dir_depth1(src, dst) is True
    assert (dst / "root.txt").read_bytes() == b"root"
    assert (dst / "child-props.davext").read_bytes() == b"props"
    assert not (dst / "upload.davtmp").exists()
    assert (dst / "child").is_dir()
    assert list((dst / "child").iterdir()) == []
    assert (child / "nested.txt").read_bytes() == b"nested"

    # existing destination without overwrite -> False
    assert FileSystemProvider._copy_dir_depth1(src, dst, overwrite=False) is False

    (dst / "existing.txt").write_bytes(b"existing")
    assert FileSystemProvider._copy_dir_depth1(src, dst, overwrite=True) is True
    assert (dst / "root.txt").read_bytes() == b"root"


@pytest.mark.asyncio
async def test_get_dav_property_d1_infinity_depth_exhausted(
    tmp_path: Path,
) -> None:
    provider = make_fs_provider(tmp_path)
    (tmp_path / "parent").mkdir()
    (tmp_path / "parent" / "sub").mkdir()
    (tmp_path / "parent" / "sub" / "file.txt").write_text("x", encoding="utf-8")

    request = create_dav_request_object(
        method="PROPFIND", path="/parent", headers={"depth": "infinity"}
    )
    dav_properties: dict[DAVPath, DAVProperty] = {}
    with pytest.raises(DAVExceptionPropfindFiniteDepth):
        await provider._get_dav_property_d1_infinity(
            dav_properties,
            request,
            DAVPath("/parent"),
            tmp_path / "parent",
            infinity=True,
            depth_limit=1,
        )

    assert dav_properties == {}


async def test_create_dav_property_obj_charset_detect(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path, charset_detect=True)
    target = tmp_path / "charset.txt"
    target.write_text("charset probe", encoding="utf-8")

    request = create_dav_request_object(method="PROPFIND", path="/charset.txt")
    request.propfind_mode = PropfindMode.NAMED
    request.propfind_basic_keys = {"getcontenttype"}
    request.propfind_extra_keys = []

    dav_property = await provider._create_dav_property_obj(
        request, DAVPath("/charset.txt"), target, target.stat()
    )

    assert dav_property.basic_data.content_type == "text/plain"
    assert dav_property.basic_data.content_charset is not None


# ---- unit: GET/HEAD fused stat probe (no exists precheck, no sidecar) ----


def make_get_request(
    path: str, headers: Sequence[tuple[bytes, bytes]] | None = None
) -> DAVRequest:
    request = create_dav_request_object(method="GET", path=path, headers=headers)
    request.dist_src_path = DAVPath(path)
    request.user = DAVUser("testuser", "password", [], False)
    return request


@pytest.mark.asyncio
async def test_do_get_missing_resource_404(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)

    status, basic_data, body, content_range = await provider._do_get(
        make_get_request("/no_such_file")
    )

    assert status == 404
    assert basic_data is None
    assert body is None
    assert content_range is None


@pytest.mark.asyncio
async def test_lock_parent_and_target_hooks(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    (tmp_path / "file").write_bytes(b"x")
    (tmp_path / "dir").mkdir()
    request = create_dav_request_object(method="LOCK", path="/file")

    assert await provider._parent_collection_exists(request, DAVPath("/")) is True
    assert await provider._parent_collection_exists(request, DAVPath("/file")) is False
    assert (
        await provider._parent_collection_exists(request, DAVPath("/missing")) is False
    )
    assert await provider._lock_target_exists(request, DAVPath("/file")) is True
    assert await provider._lock_target_exists(request, DAVPath("/dir")) is True
    assert await provider._lock_target_exists(request, DAVPath("/missing")) is False


async def test_do_get_stat_oserror_maps_404(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # parity with the old exists() precheck: any OSError maps to 404,
    # never a 500
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "locked.bin"
    target.write_bytes(b"data")
    mocker.patch("os.stat", side_effect=OSError(errno.EACCES, "permission denied"))

    status, _, _, _ = await provider._do_get(make_get_request("/locked.bin"))

    assert status == 404


@pytest.mark.asyncio
async def test_do_get_dir_returns_no_body(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    (tmp_path / "a_dir").mkdir()

    status, basic_data, body, _ = await provider._do_get(make_get_request("/a_dir"))

    assert status == 200
    assert basic_data is not None
    assert basic_data.is_collection is True
    assert body is None


@pytest.mark.asyncio
async def test_do_get_file_skips_sidecar(tmp_path: Path, mocker: MockerFixture) -> None:
    # extras are enabled, but GET responses carry basic data only — the
    # sidecar must not even be probed
    provider = make_fs_provider(tmp_path)
    assert provider.ignore_property_extra is False
    target = tmp_path / "data.bin"
    target.write_bytes(b"file body")
    provider._get_fs_properties_path(target).write_text(
        '{"property": [[["ns1", "key1"], "v1"]]}', encoding="utf-8"
    )
    mocker.patch(
        "asgi_webdav.provider.file_system._load_extra_property_sync",
        side_effect=AssertionError("GET must not load the sidecar"),
    )

    status, basic_data, body, _ = await provider._do_get(make_get_request("/data.bin"))

    assert status == 200
    assert basic_data is not None
    assert basic_data.content_length == len(b"file body")
    assert body is not None
    chunks = [data async for data, _ in body]
    assert b"".join(chunks) == b"file body"


@pytest.mark.asyncio
async def test_do_head_missing_resource_404(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)

    status, basic_data = await provider._do_head(make_get_request("/no_such_file"))

    assert status == 404
    assert basic_data is None


@pytest.mark.asyncio
async def test_do_head_skips_sidecar(tmp_path: Path, mocker: MockerFixture) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "head.bin"
    target.write_bytes(b"head body")
    provider._get_fs_properties_path(target).write_text(
        '{"property": [[["ns1", "key1"], "v1"]]}', encoding="utf-8"
    )
    mocker.patch(
        "asgi_webdav.provider.file_system._load_extra_property_sync",
        side_effect=AssertionError("HEAD must not load the sidecar"),
    )

    status, basic_data = await provider._do_head(make_get_request("/head.bin"))

    assert status == 200
    assert basic_data is not None
    assert basic_data.content_length == len(b"head body")


@pytest.mark.asyncio
async def test_create_dav_property_obj_fetch_extra_default_loads_sidecar(
    tmp_path: Path,
) -> None:
    # regression: the default fetch_extra=True keeps PROPFIND sidecar loading
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "prop.bin"
    target.write_bytes(b"x")
    provider._get_fs_properties_path(target).write_text(
        '{"property": [[["ns1", "key1"], "v1"]]}', encoding="utf-8"
    )

    request = create_dav_request_object(method="PROPFIND", path="/prop.bin")
    request.propfind_mode = PropfindMode.NAMED
    request.propfind_extra_keys = [("ns1", "key1")]

    dav_property = await provider._create_dav_property_obj(
        request, DAVPath("/prop.bin"), target, target.stat()
    )

    assert dav_property.extra_data == {("ns1", "key1"): "v1"}


@pytest.mark.asyncio
async def test_create_dav_property_obj_fetch_extra_false_offload_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiofiles.os as aiofiles_os

    original_wrap = aiofiles_os.wrap
    calls: list[Any] = []

    def counting_wrap(function: Any) -> Any:
        calls.append(function)
        return original_wrap(function)

    def unexpected_sidecar(*args: Any) -> Any:
        raise AssertionError("basic property must not load sidecar")

    monkeypatch.setattr(aiofiles_os, "wrap", counting_wrap)
    monkeypatch.setattr(
        "asgi_webdav.provider.file_system._load_extra_property_sync",
        unexpected_sidecar,
    )

    target = tmp_path / "text.txt"
    target.write_text("text", encoding="utf-8")
    request = make_get_request("/text.txt")

    provider = make_fs_provider(tmp_path)
    prop = await provider._create_dav_property_obj(
        request, DAVPath("/text.txt"), target, target.stat(), fetch_extra=False
    )
    assert prop.basic_data.content_type == "text/plain"
    assert calls == []

    charset_provider = make_fs_provider(tmp_path, charset_detect=True)
    prop = await charset_provider._create_dav_property_obj(
        request, DAVPath("/text.txt"), target, target.stat(), fetch_extra=False
    )
    assert prop.basic_data.content_charset is not None
    assert len(calls) == 1


# ---- unit: GET single-hop probe workers ----


def test_stat_open_read_block_missing(tmp_path: Path) -> None:
    probe = _stat_open_read_block(tmp_path / "nope", RESPONSE_DATA_BLOCK_SIZE)
    assert probe.stat_result is None
    assert probe.fp is None


def test_stat_open_read_block_dir_never_opens(tmp_path: Path) -> None:
    a_dir = tmp_path / "d"
    a_dir.mkdir()
    probe = _stat_open_read_block(a_dir, RESPONSE_DATA_BLOCK_SIZE)
    assert probe.stat_result is not None
    assert probe.fp is None


def test_stat_open_read_block_short_read_closes_fp(tmp_path: Path) -> None:
    # a short read proves EOF: the worker closes the fp, the caller
    # never owns it
    target = tmp_path / "small.bin"
    target.write_bytes(b"hello")

    probe = _stat_open_read_block(target, RESPONSE_DATA_BLOCK_SIZE)

    assert probe.fp is None
    assert probe.first_data == b"hello"


def test_stat_open_read_block_full_read_keeps_fp(tmp_path: Path) -> None:
    target = tmp_path / "full.bin"
    target.write_bytes(b"x" * RESPONSE_DATA_BLOCK_SIZE)

    probe = _stat_open_read_block(target, RESPONSE_DATA_BLOCK_SIZE)

    assert probe.fp is not None
    assert probe.first_data == b"x" * RESPONSE_DATA_BLOCK_SIZE
    assert probe.fp is not None and probe.fp.closed is False
    probe.fp.close()


def test_stat_open_read_block_open_race_maps_missing(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # the file vanishes between stat and open — mapped to the missing
    # sentinel (404), matching the former exists() semantics
    target = tmp_path / "race.bin"
    target.write_bytes(b"data")

    real_open = builtins.open

    def open_but_vanished(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if Path(file) == target:
            raise FileNotFoundError(errno.ENOENT, "gone")
        return real_open(file, mode, *args, **kwargs)

    mocker.patch("builtins.open", side_effect=open_but_vanished)

    probe = _stat_open_read_block(target, RESPONSE_DATA_BLOCK_SIZE)

    assert probe.stat_result is None
    assert probe.fp is None


def test_stat_open_read_block_read_failure_self_heals(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "io.bin"
    target.write_bytes(b"data")
    mock_fp = mocker.MagicMock()
    mock_fp.read.side_effect = OSError(errno.EIO, "io")
    mocker.patch("builtins.open", return_value=mock_fp)

    with pytest.raises(OSError):
        _stat_open_read_block(target, RESPONSE_DATA_BLOCK_SIZE)

    mock_fp.close.assert_called_once()


def test_stat_open_tmp_returns_open_fp(tmp_path: Path) -> None:
    target = tmp_path / "t.bin"
    target.write_bytes(b"range body")

    probe = _stat_open_tmp(target, RESPONSE_DATA_BLOCK_SIZE)

    assert probe.fp is not None
    assert probe.first_data == b""
    probe.fp.close()


def test_read_block_closes_only_on_last(tmp_path: Path) -> None:
    target = tmp_path / "rb.bin"
    target.write_bytes(b"0123456789")
    probe = _stat_open_tmp(target, RESPONSE_DATA_BLOCK_SIZE)
    assert probe.fp is not None
    fp = probe.fp

    data = _read_block(fp, 4, False)
    assert data == b"0123"
    assert not fp.closed

    data = _read_block(fp, 4, False)
    assert data == b"4567"
    assert not fp.closed

    data = _read_block(fp, 2, True)
    assert data == b"89"
    assert fp.closed


def test_read_block_seek_positions_read(tmp_path: Path) -> None:
    target = tmp_path / "rs.bin"
    target.write_bytes(b"0123456789")
    probe = _stat_open_tmp(target, RESPONSE_DATA_BLOCK_SIZE)
    assert probe.fp is not None
    fp = probe.fp

    data = _read_block(fp, 3, True, seek_to=5)

    assert data == b"567"
    assert fp.closed


# ---- unit: GET body generator (probe-seeded, ledgered) ----


def make_plain_probe(target: Path) -> _FileProbe:
    return _stat_open_read_block(target, RESPONSE_DATA_BLOCK_SIZE)


@pytest.mark.asyncio
async def test_body_generator_chunk_parity(tmp_path: Path) -> None:
    # ledgered chunking: no trailing empty chunk for block-multiple
    # files (aligned with the memory provider generator)
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    probe = make_plain_probe(empty)
    chunks = [(d, m) async for d, m in _dav_response_body_stream(probe, 0)]
    assert chunks == [(b"", False)]

    small = tmp_path / "small.bin"
    small.write_bytes(b"tiny")
    probe = make_plain_probe(small)
    chunks = [(d, m) async for d, m in _dav_response_body_stream(probe, 4)]
    assert chunks == [(b"tiny", False)]

    exact = tmp_path / "exact.bin"
    exact.write_bytes(b"x" * RESPONSE_DATA_BLOCK_SIZE)
    probe = make_plain_probe(exact)
    chunks = [
        (d, m)
        async for d, m in _dav_response_body_stream(probe, RESPONSE_DATA_BLOCK_SIZE)
    ]
    assert chunks == [(b"x" * RESPONSE_DATA_BLOCK_SIZE, False)]


@pytest.mark.asyncio
async def test_body_generator_range_within_block(tmp_path: Path) -> None:
    from asgi_webdav.constants import DAVRangeType, DAVResponseContentRange

    target = tmp_path / "r.bin"
    target.write_bytes(b"0123456789")
    content_range = DAVResponseContentRange(DAVRangeType.RANGE, 2, 5, 10)

    probe = await _stat_open_tmp_async(target, RESPONSE_DATA_BLOCK_SIZE)
    chunks = [
        (d, m) async for d, m in _dav_response_body_stream(probe, 10, content_range)
    ]

    assert chunks == [(b"2345", False)]


@pytest.mark.asyncio
async def test_probe_cancel_drains_and_closes_fp(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "c.bin"
    target.write_bytes(b"x" * (RESPONSE_DATA_BLOCK_SIZE * 2))
    opened: list[BinaryIO] = []
    real = _stat_open_read_block

    async def slow_probe(*args: Any) -> _FileProbe:
        await asyncio.sleep(0.05)
        probe = real(*args)
        if probe.fp is not None:
            opened.append(probe.fp)
        return probe

    mocker.patch(
        "asgi_webdav.provider.file_system._stat_open_read_block_async",
        side_effect=slow_probe,
    )
    task = asyncio.ensure_future(_run_probe(target, False, RESPONSE_DATA_BLOCK_SIZE))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert opened
    assert opened[0].closed


@pytest.mark.asyncio
async def test_probe_second_cancellation_still_closes(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "c2.bin"
    target.write_bytes(b"x" * (RESPONSE_DATA_BLOCK_SIZE * 2))
    opened: list[BinaryIO] = []
    real = _stat_open_read_block

    async def slow_probe(*args: Any) -> _FileProbe:
        await asyncio.sleep(0.05)
        probe = real(*args)
        if probe.fp is not None:
            opened.append(probe.fp)
        return probe

    mocker.patch(
        "asgi_webdav.provider.file_system._stat_open_read_block_async",
        side_effect=slow_probe,
    )
    task = asyncio.ensure_future(_run_probe(target, False, RESPONSE_DATA_BLOCK_SIZE))
    await asyncio.sleep(0.01)
    task.cancel()  # first delivery — the drain begins
    await asyncio.sleep(0.005)
    task.cancel()  # second delivery lands inside the drain
    with pytest.raises(asyncio.CancelledError):
        await task

    # the task ends cancelled before the executor hop completes; the
    # reaper closes the fp when the hop finishes
    await asyncio.sleep(0.08)
    assert opened
    assert opened[0].closed


@pytest.mark.asyncio
async def test_probe_cancel_with_failing_worker(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # cancel during a probe whose worker fails: the reaper sees the
    # exception and takes no closing action
    async def slow_fail(*args: Any) -> _FileProbe:
        await asyncio.sleep(0.05)
        raise OSError(errno.ENOENT, "gone")

    mocker.patch(
        "asgi_webdav.provider.file_system._stat_open_read_block_async",
        side_effect=slow_fail,
    )
    task = asyncio.ensure_future(
        _run_probe(tmp_path / "x.bin", False, RESPONSE_DATA_BLOCK_SIZE)
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.sleep(0.08)  # let the hop finish under the reaper


@pytest.mark.asyncio
async def test_body_generator_aclose_closes_fp(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "m.bin"
    target.write_bytes(b"x" * (RESPONSE_DATA_BLOCK_SIZE * 2))
    opened: list[BinaryIO] = []
    real = _stat_open_read_block

    async def capture_probe(*args: Any) -> _FileProbe:
        probe = real(*args)
        if probe.fp is not None:
            opened.append(probe.fp)
        return probe

    mocker.patch(
        "asgi_webdav.provider.file_system._stat_open_read_block_async",
        side_effect=capture_probe,
    )
    provider = make_fs_provider(tmp_path)
    status, _, body, _ = await provider._do_get(make_get_request("/m.bin"))
    assert status == 200
    assert body is not None
    _, more_body = await body.__anext__()
    assert more_body is True

    await body.aclose()

    assert opened
    assert opened[0].closed


@pytest.mark.asyncio
async def test_do_get_range_unsatisfiable_closes_probe_fp(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # the ranged probe opens the fp before the range is judged: the
    # 416 branch must close it explicitly
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "r416.bin"
    target.write_bytes(b"0123456789")
    mock_fp = mocker.MagicMock()
    mock_fp.closed = False

    async def fake_probe_ranged(*args: Any) -> _FileProbe:
        return _FileProbe(target.stat(), mock_fp, b"")

    mocker.patch(
        "asgi_webdav.provider.file_system._stat_open_tmp_async",
        side_effect=fake_probe_ranged,
    )
    request = make_get_request("/r416.bin", headers=[(b"range", b"bytes=999999-")])
    status, _, body, _ = await provider._do_get(request)

    assert status == 416
    assert body is None
    mock_fp.close.assert_called_once()


@pytest.mark.asyncio
async def test_do_get_if_range_mismatch_closes_probe_fp_and_reprobes(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "irm.bin"
    target.write_bytes(b"0123456789")
    mock_fp = mocker.MagicMock()
    mock_fp.closed = False

    async def fake_probe_ranged(*args: Any) -> _FileProbe:
        return _FileProbe(target.stat(), mock_fp, b"")

    mocker.patch(
        "asgi_webdav.provider.file_system._stat_open_tmp_async",
        side_effect=fake_probe_ranged,
    )
    request = make_get_request(
        "/irm.bin", headers=[(b"range", b"bytes=2-5"), (b"if-range", b'"nope"')]
    )
    status, _, body, content_range = await provider._do_get(request)

    # validator mismatch: ignore Range, respond the entire file — the
    # ranged probe's fp is closed and a plain probe re-reads the file
    assert status == 200
    assert content_range is None
    assert mock_fp.close.called is True
    assert body is not None
    chunks = [d async for d, _ in body]
    assert b"".join(chunks) == b"0123456789"


@pytest.mark.asyncio
async def test_body_generator_close_oserror_suppressed(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # a failing close (in the ledgered last read, then in the
    # finalization) must not turn into an unexpected error
    target = tmp_path / "oe.bin"
    block = b"x" * RESPONSE_DATA_BLOCK_SIZE
    target.write_bytes(block * 2)
    mock_fp = mocker.MagicMock()
    mock_fp.closed = False
    mock_fp.read.side_effect = [block, b""]
    mock_fp.close.side_effect = [None, OSError(errno.EIO, "close io")]

    probe = _FileProbe(target.stat(), mock_fp, block)
    chunks = [(d, m) async for d, m in _dav_response_body_stream(probe, 2 * len(block))]

    assert chunks == [(block, True), (block, False)]
    assert mock_fp.close.call_count == 2


def test_stat_open_tmp_missing(tmp_path: Path) -> None:
    probe = _stat_open_tmp(tmp_path / "nope", RESPONSE_DATA_BLOCK_SIZE)
    assert probe.stat_result is None
    assert probe.fp is None


def test_stat_open_tmp_dir_never_opens(tmp_path: Path) -> None:
    a_dir = tmp_path / "d"
    a_dir.mkdir()
    probe = _stat_open_tmp(a_dir, RESPONSE_DATA_BLOCK_SIZE)
    assert probe.stat_result is not None
    assert probe.fp is None


def test_stat_open_tmp_open_race_maps_missing(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "race.bin"
    target.write_bytes(b"data")

    real_open = builtins.open

    def open_but_vanished(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if Path(file) == target:
            raise FileNotFoundError(errno.ENOENT, "gone")
        return real_open(file, mode, *args, **kwargs)

    mocker.patch("builtins.open", side_effect=open_but_vanished)

    probe = _stat_open_tmp(target, RESPONSE_DATA_BLOCK_SIZE)

    assert probe.stat_result is None
    assert probe.fp is None


def test_read_block_read_failure_self_heals(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "io.bin"
    target.write_bytes(b"data")
    mock_fp = mocker.MagicMock()
    mock_fp.read.side_effect = OSError(errno.EIO, "io")
    mocker.patch("builtins.open", return_value=mock_fp)

    with pytest.raises(OSError):
        _read_block(mock_fp, RESPONSE_DATA_BLOCK_SIZE, False)

    mock_fp.close.assert_called_once()


@pytest.mark.asyncio
async def test_body_generator_do_get_ranged_missing_404(tmp_path: Path) -> None:
    # ranged GET on a missing file goes through the ranged probe's
    # missing sentinel
    provider = make_fs_provider(tmp_path)
    request = make_get_request("/no_such_file", headers=[(b"range", b"bytes=0-3")])
    status, _, body, _ = await provider._do_get(request)

    assert status == 404
    assert body is None


@pytest.mark.asyncio
async def test_body_generator_do_get_ranged_dir_200(tmp_path: Path) -> None:
    # ranged GET on a directory: the probe never opens, the dir branch
    # answers without a body
    provider = make_fs_provider(tmp_path)
    (tmp_path / "d").mkdir()
    request = make_get_request("/d", headers=[(b"range", b"bytes=0-3")])
    status, basic_data, body, _ = await provider._do_get(request)

    assert status == 200
    assert basic_data is not None
    assert basic_data.is_collection is True
    assert body is None


@pytest.mark.asyncio
async def test_body_generator_plain_truncation_race_breaks(
    tmp_path: Path,
) -> None:
    # file_size larger than the real content: the ledger reads past EOF,
    # the short read ends the stream cleanly and closes the fp
    target = tmp_path / "shrink.bin"
    block = b"x" * RESPONSE_DATA_BLOCK_SIZE
    target.write_bytes(block * 2)

    probe = _stat_open_read_block(target, RESPONSE_DATA_BLOCK_SIZE)
    assert probe.fp is not None
    fp = probe.fp

    chunks = [(d, m) async for d, m in _dav_response_body_stream(probe, 3 * len(block))]

    assert chunks[-1][1] is False
    assert fp.closed


@pytest.mark.asyncio
async def test_body_generator_range_truncation_race_breaks(
    tmp_path: Path,
) -> None:
    # a range spanning past the real content ends on the short read
    from asgi_webdav.constants import DAVRangeType, DAVResponseContentRange

    target = tmp_path / "shrink-r.bin"
    target.write_bytes(b"0123456789")
    content_range = DAVResponseContentRange(DAVRangeType.RANGE, 0, 99, 100)

    probe = await _stat_open_tmp_async(target, RESPONSE_DATA_BLOCK_SIZE)
    chunks = [
        (d, m) async for d, m in _dav_response_body_stream(probe, 100, content_range)
    ]

    assert b"".join(d for d, _ in chunks) == b"0123456789"
    assert chunks[-1][1] is False


@pytest.mark.asyncio
async def test_body_generator_range_none_fp_returns(tmp_path: Path) -> None:
    # defensive guard: a dir/missing probe with a range yields nothing
    from asgi_webdav.constants import DAVRangeType, DAVResponseContentRange

    content_range = DAVResponseContentRange(DAVRangeType.RANGE, 0, 9, 10)
    probe = _FileProbe(None, None, b"")

    chunks = [
        (d, m) async for d, m in _dav_response_body_stream(probe, 10, content_range)
    ]

    assert chunks == []


# ---- unit: _do_proppatch branches (fs implementation) ----


@pytest.mark.asyncio
async def test_do_proppatch_ignore_property_extra(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    provider.ignore_property_extra = True
    target = tmp_path / "ignore_file"
    target.write_bytes(b"data")

    request = create_dav_request_object(method="PROPPATCH", path="/ignore_file")
    request.dist_src_path = DAVPath("/ignore_file")
    request.body_is_parsed_success = True
    request.proppatch_entries = [(("ns1", "key1"), "v1", True)]
    request.lock_ifs = []

    response = await provider.do_proppatch(request)

    # no-op success: nothing is written
    assert response.status == 207
    assert not list(tmp_path.rglob("*.DAV"))


@pytest.mark.asyncio
async def test_do_proppatch_missing_resource_404(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)

    request = create_dav_request_object(method="PROPPATCH", path="/no_such_file")
    request.dist_src_path = DAVPath("/no_such_file")
    request.user = DAVUser("testuser", "password", [], False)
    request.body_is_parsed_success = True
    request.proppatch_entries = [(("ns1", "key1"), "v1", True)]
    request.lock_ifs = []

    response = await provider.do_proppatch(request)

    assert response.status == 404


@pytest.mark.asyncio
async def test_do_proppatch_corrupt_sidecar_409(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "broken_file"
    target.write_bytes(b"data")
    sidecar = provider._get_fs_properties_path(tmp_path / "broken_file")
    sidecar.write_text("{corrupt", encoding="utf-8")

    request = create_dav_request_object(method="PROPPATCH", path="/broken_file")
    request.dist_src_path = DAVPath("/broken_file")
    request.user = DAVUser("testuser", "password", [], False)
    request.body_is_parsed_success = True
    request.proppatch_entries = [(("ns1", "key1"), "v1", True)]
    request.lock_ifs = []

    response = await provider.do_proppatch(request)

    assert response.status == 409


@pytest.mark.asyncio
async def test_move_property_file_replaces_existing_dst_sidecar(
    tmp_path: Path,
) -> None:
    # moving onto a resource that already has a sidecar replaces it
    provider = make_fs_provider(tmp_path)
    src = tmp_path / "mv_src_file"
    dst = tmp_path / "mv_dst_file"
    src.write_bytes(b"src")
    dst.write_bytes(b"dst")

    src_sidecar = provider._get_fs_properties_path(src)
    dst_sidecar = provider._get_fs_properties_path(dst)
    src_sidecar.write_text(
        '{"property": [[["ns1", "src-key"], "src-value"]]}', encoding="utf-8"
    )
    dst_sidecar.write_text(
        '{"property": [[["ns1", "dst-key"], "dst-value"]]}', encoding="utf-8"
    )

    await provider._move_property_file(src, dst)

    assert not src_sidecar.exists()
    assert await _load_extra_property(dst_sidecar) == {("ns1", "src-key"): "src-value"}


# ---- unit: PUT buffered write helpers ----


def test_put_precheck_statuses(tmp_path: Path) -> None:
    # target is a dir -> 405
    target_dir = tmp_path / "a_dir"
    target_dir.mkdir()
    assert _put_precheck(target_dir) == _PutPrecheckResult(405, True)

    # missing target, parent exists -> ok, create
    assert _put_precheck(tmp_path / "new_file") == _PutPrecheckResult(None, False)

    # dangling symlink target -> stat fails, treated as create
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "never_existed")
    assert _put_precheck(dangling) == _PutPrecheckResult(None, False)

    # missing parent -> 409
    assert _put_precheck(tmp_path / "no_such_dir" / "f") == _PutPrecheckResult(
        409, False
    )

    # parent exists but is a file -> 409
    parent_file = tmp_path / "a_file"
    parent_file.write_bytes(b"data")
    assert _put_precheck(parent_file / "child") == _PutPrecheckResult(409, False)


def test_put_error_status_mapping(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fs_path = tmp_path / "t.bin"
    assert _put_error_status(PermissionError(), fs_path) == 403
    assert _put_error_status(OSError(errno.ENOSPC, "no space"), fs_path) == 507
    assert _put_error_status(OSError(errno.EIO, "i/o"), fs_path) == 500
    assert _put_error_status(OSError("no errno"), fs_path) == 500

    # only the unexpected-500 arm leaves a diagnostic behind
    with caplog.at_level(logging.ERROR, logger="asgi_webdav.provider.file_system"):
        _put_error_status(OSError(errno.EIO, "i/o"), fs_path)
    assert any("PUT write failed" in record.message for record in caplog.records)


def test_write_all_handles_partial_writes(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    # os.write may accept fewer bytes than handed — the loop must keep
    # pushing the remainder
    real_write = os.write
    written: list[bytes] = []

    def one_byte_write(fd: int, data: "bytes | bytearray | memoryview") -> int:
        view = memoryview(data)
        written.append(bytes(view[:1]))
        return real_write(fd, bytes(view[:1]))

    mocker.patch("os.write", side_effect=one_byte_write)

    target = tmp_path / "partial.bin"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT, 0o666)
    try:
        _write_all(fd, b"chunked!")
    finally:
        os.close(fd)

    assert b"".join(written) == b"chunked!"
    assert target.read_bytes() == b"chunked!"


def test_open_tmp_exclusive_names(tmp_path: Path) -> None:
    fs_path = tmp_path / "target.bin"
    fd, tmp_path_created = _open_tmp_exclusive(fs_path)
    try:
        os.write(fd, b"x")
    finally:
        os.close(fd)

    assert tmp_path_created.parent == tmp_path
    assert tmp_path_created.name.startswith("target.bin.")
    assert tmp_path_created.name.endswith(".davtmp")
    assert tmp_path_created.read_bytes() == b"x"


# ---- unit: PUT streaming probe workers ----


def test_put_start_write_single_chunk_creates(tmp_path: Path) -> None:
    target = tmp_path / "new.bin"

    stream = _put_start_write(target, b"body", True)

    assert stream.status == 201
    assert stream.fd == -1
    assert stream.tmp_path is None
    assert target.read_bytes() == b"body"


def test_put_start_write_single_chunk_overwrites(tmp_path: Path) -> None:
    target = tmp_path / "exist.bin"
    target.write_bytes(b"old")

    stream = _put_start_write(target, b"new", True)

    assert stream.status == 204
    assert target.read_bytes() == b"new"


def test_put_start_write_precheck_statuses(tmp_path: Path) -> None:
    a_dir = tmp_path / "d"
    a_dir.mkdir()

    assert _put_start_write(a_dir, b"x", True).status == 405
    assert _put_start_write(tmp_path / "no_parent" / "f", b"x", True).status == 409


def test_put_start_write_multi_chunk_in_progress(tmp_path: Path) -> None:
    target = tmp_path / "multi.bin"

    stream = _put_start_write(target, b"part1-", False)

    assert stream.status is None
    assert stream.fd >= 0
    assert stream.tmp_path is not None

    status = _put_stream_chunk(
        target, stream.fd, stream.tmp_path, b"part2", True, stream.target_exists
    )

    assert status == 201
    assert target.read_bytes() == b"part1-part2"


def test_put_start_write_open_failure_maps(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch("os.open", side_effect=OSError(errno.EACCES, "denied"))

    stream = _put_start_write(tmp_path / "x.bin", b"b", True)

    assert stream.status == 403
    assert stream.fd == -1


def test_put_start_write_write_failure_self_heals(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch("os.write", side_effect=OSError(errno.ENOSPC, "no space"))

    stream = _put_start_write(tmp_path / "w.bin", b"b", True)

    assert stream.status == 507
    assert stream.fd == -1
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.parametrize("is_last", [False, True])
def test_put_stream_chunk_failure_self_heals_and_maps(
    tmp_path: Path, mocker: MockerFixture, closed: list[int], is_last: bool
) -> None:
    target = tmp_path / "c.bin"
    target.write_bytes(b"original")
    stream = _put_start_write(target, b"p1-", False)
    assert stream.status is None and stream.tmp_path is not None

    mocker.patch("os.write", side_effect=OSError(errno.ENOSPC, "no space"))
    status = _put_stream_chunk(
        target, stream.fd, stream.tmp_path, b"x", is_last, stream.target_exists
    )

    assert status == 507
    assert closed == [stream.fd]
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.davtmp"))


def test_put_discard_tmp_close_failure_still_unlinks(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "discard.bin"
    stream = _put_start_write(target, b"p1-", False)
    assert stream.tmp_path is not None
    closed: list[int] = []
    real_close = os.close

    def failing_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)
        raise OSError(errno.EIO, "close failed")

    mocker.patch("os.close", side_effect=failing_close)

    _put_discard_tmp(stream.fd, stream.tmp_path)

    assert closed == [stream.fd]
    assert not stream.tmp_path.exists()
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_upload_close_idempotent_single_close(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "d.bin"
    stream = _put_start_write(target, b"x", False)
    upload = _PutUpload(target, stream)
    await upload.aclose()
    await upload.aclose()

    assert closed == [stream.fd]
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_upload_terminal_write_no_cleanup_task(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "final.bin"
    stream = _put_start_write(target, b"part1-", False)
    upload = _PutUpload(target, stream)
    discard = mocker.patch(
        "asgi_webdav.provider.file_system._put_discard_tmp",
        side_effect=AssertionError("discard must not run"),
    )

    status = await upload.write_chunk(b"part2", True)
    assert status == 201
    assert upload._close_task is None
    await upload.aclose()
    assert upload._close_task is None
    assert target.read_bytes() == b"part1-part2"
    discard.assert_not_called()


@pytest.mark.asyncio
async def test_put_start_cancel_discards_stream(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "c.bin"
    target.write_bytes(b"keep")
    real_start = _put_start_write
    started = threading.Event()
    release = threading.Event()

    def blocking_start(*args: Any) -> _PutStream:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return real_start(*args)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_start_write",
        side_effect=blocking_start,
    )
    task = asyncio.create_task(_run_put_start(target, b"partial-", False))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert len(closed) == 1
    assert not list(tmp_path.glob("*.davtmp"))
    assert target.read_bytes() == b"keep"


@pytest.mark.asyncio
async def test_put_start_second_cancellation_still_discards(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "c2.bin"
    real_start = _put_start_write
    started = threading.Event()
    release = threading.Event()

    def blocking_start(*args: Any) -> _PutStream:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return real_start(*args)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_start_write",
        side_effect=blocking_start,
    )
    task = asyncio.create_task(_run_put_start(target, b"partial-", False))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_start_single_chunk_cancel_self_contained(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "s.bin"
    real_start = _put_start_write
    started = threading.Event()
    release = threading.Event()

    def blocking_start(*args: Any) -> _PutStream:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return real_start(*args)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_start_write",
        side_effect=blocking_start,
    )
    task = asyncio.create_task(_run_put_start(target, b"final", True))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert target.read_bytes() == b"final"
    assert not list(tmp_path.glob("*.davtmp"))


def test_put_start_write_base_exception_self_heals(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch("os.write", side_effect=KeyboardInterrupt)

    with pytest.raises(KeyboardInterrupt):
        _put_start_write(tmp_path / "k.bin", b"b", True)

    assert not list(tmp_path.glob("*.davtmp"))


def test_put_stream_chunk_base_exception_self_heals(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "k2.bin"
    stream = _put_start_write(target, b"p1-", False)
    assert stream.status is None and stream.tmp_path is not None
    mocker.patch("os.write", side_effect=KeyboardInterrupt)

    with pytest.raises(KeyboardInterrupt):
        _put_stream_chunk(
            target, stream.fd, stream.tmp_path, b"x", False, stream.target_exists
        )

    assert closed == [stream.fd]
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_start_cancel_with_failing_worker(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "x.bin"
    started = threading.Event()
    release = threading.Event()

    def failing_write(fd: int, content: bytes) -> None:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        raise KeyboardInterrupt

    mocker.patch("os.write", side_effect=failing_write)
    task = asyncio.create_task(_run_put_start(target, b"b", False))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert len(closed) == 1
    assert not list(tmp_path.glob("*.davtmp"))


def test_put_start_replace_failure_closes_once(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "rep.bin"
    mocker.patch("os.replace", side_effect=OSError(errno.EIO, "replace failed"))

    stream = _put_start_write(target, b"body", True)

    assert stream.status == 500
    assert len(closed) == 1
    assert not target.exists()
    assert not list(tmp_path.glob("*.davtmp"))


def test_put_stream_chunk_replace_failure_closes_once(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "rep2.bin"
    stream = _put_start_write(target, b"p1-", False)
    assert stream.status is None and stream.tmp_path is not None
    mocker.patch("os.replace", side_effect=OSError(errno.EIO, "replace failed"))

    status = _put_stream_chunk(
        target, stream.fd, stream.tmp_path, b"p2", True, stream.target_exists
    )

    assert status == 500
    assert closed == [stream.fd]
    assert not target.exists()
    assert not list(tmp_path.glob("*.davtmp"))


def test_put_start_close_failure_skips_replace(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "close.bin"
    closed: list[int] = []
    real_close = os.close

    def failing_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)
        raise OSError(errno.EIO, "close failed")

    mocker.patch("os.close", side_effect=failing_close)
    replace = mocker.patch("os.replace")

    stream = _put_start_write(target, b"body", True)

    assert stream.status == 500
    assert len(closed) == 1
    replace.assert_not_called()
    assert not list(tmp_path.glob("*.davtmp"))


def test_put_stream_chunk_close_failure_skips_replace(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "close2.bin"
    stream = _put_start_write(target, b"p1-", False)
    assert stream.status is None and stream.tmp_path is not None
    closed: list[int] = []
    real_close = os.close

    def failing_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)
        raise OSError(errno.EIO, "close failed")

    mocker.patch("os.close", side_effect=failing_close)
    replace = mocker.patch("os.replace")

    status = _put_stream_chunk(
        target, stream.fd, stream.tmp_path, b"p2", True, stream.target_exists
    )

    assert status == 500
    assert closed == [stream.fd]
    replace.assert_not_called()
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_wake_put_waiters_skips_done() -> None:
    waiter = asyncio.get_running_loop().create_future()
    waiter.set_result(None)
    _wake_put_waiters([waiter])


@pytest.mark.asyncio
async def test_put_op_sync_submit_error_revokes(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()
    called: list[int] = []

    def fail_submit(*args: Any, **kwargs: Any) -> asyncio.Future[Any]:
        raise RuntimeError("submit boom")

    def worker() -> int:
        called.append(1)
        return 7

    mocker.patch.object(loop, "run_in_executor", side_effect=fail_submit)
    outcome = await _run_put_op(worker, (), revoke_on_cancel=False)

    assert outcome.revoked
    assert isinstance(outcome.submit_error, RuntimeError)
    assert not called


@pytest.mark.asyncio
async def test_put_op_sync_submit_error_revokes_captured_callable(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()
    called: list[int] = []
    captured: list[tuple[Callable[..., Any], Callable[..., Any], tuple[Any, ...]]] = []

    def worker() -> int:
        called.append(1)
        return 7

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        captured.append((gate_run, func, args))
        raise RuntimeError("submit boom")

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    outcome = await _run_put_op(worker, (), revoke_on_cancel=False)

    assert outcome.revoked
    assert isinstance(outcome.submit_error, RuntimeError)
    gate_run, func, args = captured[0]
    gate_run(func, args)
    assert not called


@pytest.mark.asyncio
async def test_put_op_sync_submit_error_after_claim(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        gate_run(func, args)
        raise RuntimeError("submit boom")

    def worker(value: int) -> int:
        return value + 1

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    outcome = await _run_put_op(worker, (41,), revoke_on_cancel=False)

    assert outcome.result == 42
    assert isinstance(outcome.submit_error, RuntimeError)
    assert not outcome.revoked


@pytest.mark.asyncio
async def test_put_op_sync_submit_error_waits_claimed_worker(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()
    started = threading.Event()
    release = threading.Event()
    threads: list[threading.Thread] = []

    def worker(value: int) -> int:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return value + 1

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        thread = threading.Thread(target=gate_run, args=(func, args))
        thread.start()
        threads.append(thread)
        assert started.wait(WAIT_TIMEOUT)
        raise RuntimeError("submit boom")

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    status_task = asyncio.create_task(
        _run_put_op(worker, (41,), revoke_on_cancel=False)
    )
    try:
        await asyncio.sleep(0)
        release.set()
        outcome = await asyncio.wait_for(status_task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(status_task)
        for thread in threads:
            thread.join(timeout=WAIT_TIMEOUT)

    assert outcome.result == 42
    assert isinstance(outcome.submit_error, RuntimeError)


@pytest.mark.asyncio
async def test_put_op_sync_submit_error_wait_cancelled(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()
    started = threading.Event()
    release = threading.Event()
    threads: list[threading.Thread] = []

    def worker(value: int) -> int:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return value + 1

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        thread = threading.Thread(target=gate_run, args=(func, args))
        thread.start()
        threads.append(thread)
        assert started.wait(WAIT_TIMEOUT)
        raise RuntimeError("submit boom")

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    status_task = asyncio.create_task(
        _run_put_op(worker, (41,), revoke_on_cancel=False)
    )
    try:
        await asyncio.sleep(0)
        status_task.cancel()
        await asyncio.sleep(0)
        assert not status_task.done()
        release.set()
        outcome = await asyncio.wait_for(status_task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(status_task)
        for thread in threads:
            thread.join(timeout=WAIT_TIMEOUT)

    assert outcome.cancelled
    assert outcome.result == 42
    assert isinstance(outcome.submit_error, RuntimeError)


@pytest.mark.asyncio
async def test_put_op_future_error_revokes_unclaimed(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()

    def fake_run_in_executor(*args: Any) -> asyncio.Future[Any]:
        future: asyncio.Future[Any] = loop.create_future()
        future.set_exception(RuntimeError("bridge error"))
        return future

    def worker() -> int:
        return 1

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    outcome = await _run_put_op(worker, (), revoke_on_cancel=False)

    assert outcome.revoked
    assert isinstance(outcome.submit_error, RuntimeError)


@pytest.mark.asyncio
async def test_put_op_future_cancelled_revokes_unclaimed(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()

    def fake_run_in_executor(*args: Any) -> asyncio.Future[Any]:
        future: asyncio.Future[Any] = loop.create_future()
        future.cancel()
        return future

    def worker() -> int:
        return 1

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    outcome = await _run_put_op(worker, (), revoke_on_cancel=False)

    assert outcome.revoked
    assert isinstance(outcome.submit_error, asyncio.CancelledError)


@pytest.mark.asyncio
async def test_put_op_future_error_after_worker_done(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        gate_run(func, args)
        future: asyncio.Future[Any] = loop.create_future()
        future.set_exception(RuntimeError("bridge error"))
        return future

    def worker() -> int:
        return 7

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    outcome = await _run_put_op(worker, (), revoke_on_cancel=False)

    assert outcome.result == 7
    assert isinstance(outcome.submit_error, RuntimeError)


@pytest.mark.asyncio
async def test_put_op_future_error_waits_claimed_worker(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()
    started = threading.Event()
    release = threading.Event()
    threads: list[threading.Thread] = []

    def worker(value: int) -> int:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return value + 1

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        thread = threading.Thread(target=gate_run, args=(func, args))
        thread.start()
        threads.append(thread)
        assert started.wait(WAIT_TIMEOUT)
        future: asyncio.Future[Any] = loop.create_future()
        future.set_exception(RuntimeError("bridge error"))
        return future

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    status_task = asyncio.create_task(_run_put_op(worker, (5,), revoke_on_cancel=False))
    try:
        await asyncio.sleep(0)
        release.set()
        outcome = await asyncio.wait_for(status_task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(status_task)
        for thread in threads:
            thread.join(timeout=WAIT_TIMEOUT)

    assert outcome.result == 6
    assert isinstance(outcome.submit_error, RuntimeError)


@pytest.mark.asyncio
async def test_put_op_worker_error_propagates(
    mocker: MockerFixture,
) -> None:
    def worker() -> int:
        raise RuntimeError("worker error")

    outcome = await _run_put_op(worker, (), revoke_on_cancel=False)

    assert isinstance(outcome.error, RuntimeError)
    assert outcome.submit_error is None


@pytest.mark.asyncio
async def test_put_op_cancel_revokes_queued(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()
    captured: list[
        tuple[
            Callable[..., Any],
            Callable[..., Any],
            tuple[Any, ...],
            asyncio.Future[Any],
        ]
    ] = []
    called: list[int] = []

    def worker() -> None:
        called.append(1)

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        future: asyncio.Future[Any] = loop.create_future()
        captured.append((gate_run, func, args, future))
        return future

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    task = asyncio.create_task(_run_put_op(worker, (), revoke_on_cancel=True))
    future: asyncio.Future[Any] | None = None
    try:
        await _wait_until(lambda: bool(captured))
        task.cancel()
        outcome = await asyncio.wait_for(task, WAIT_TIMEOUT)
        assert outcome.cancelled and outcome.revoked
        gate_run, func, args, future = captured[0]
        sentinel = gate_run(func, args)
        assert not called
        future.set_result(sentinel)
        await asyncio.sleep(0)
    finally:
        if future is None and captured:
            future = captured[0][3]
        if future is not None and not future.done():
            future.cancel()
        await _finish_task_quietly(task)


@pytest.mark.asyncio
async def test_put_op_cancel_waits_claimed_worker() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def worker() -> str:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(WAIT_TIMEOUT)
        return "done"

    task = asyncio.create_task(_run_put_op(worker, (), revoke_on_cancel=True))
    try:
        await asyncio.wait_for(started.wait(), WAIT_TIMEOUT)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        outcome = await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert outcome.cancelled and not outcome.revoked
    assert outcome.result == "done"
    assert outcome.error is None


@pytest.mark.asyncio
async def test_put_op_cancel_revoked_future_exception_consumed(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()
    captured: list[
        tuple[
            Callable[..., Any],
            Callable[..., Any],
            tuple[Any, ...],
            _RecordingFuture,
        ]
    ] = []
    called: list[int] = []

    def worker() -> None:
        called.append(1)

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        future = _RecordingFuture(loop)
        captured.append((gate_run, func, args, future))
        return future

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    task = asyncio.create_task(_run_put_op(worker, (), revoke_on_cancel=True))
    try:
        await _wait_until(lambda: bool(captured))
        task.cancel()
        outcome = await asyncio.wait_for(task, WAIT_TIMEOUT)
        assert outcome.cancelled and outcome.revoked
        assert outcome.submit_error is None
        gate_run, func, args, future = captured[0]
        gate_run(func, args)
        assert not called
        assert future.exception_reads == 0
        future.set_exception(RuntimeError("bridge error"))
        await asyncio.sleep(0)
        assert future.exception_reads == 1
    finally:
        if captured and not captured[0][3].done():
            captured[0][3].cancel()
            await asyncio.sleep(0)
        await _finish_task_quietly(task)


@pytest.mark.asyncio
async def test_put_op_cancel_revoked_future_cancel_consumed(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()
    captured: list[
        tuple[
            Callable[..., Any],
            Callable[..., Any],
            tuple[Any, ...],
            _RecordingFuture,
        ]
    ] = []
    called: list[int] = []
    handled: list[dict[str, Any]] = []

    def worker() -> None:
        called.append(1)

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        future = _RecordingFuture(loop)
        captured.append((gate_run, func, args, future))
        return future

    def exception_handler(
        _loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        handled.append(context)

    old_handler = loop.get_exception_handler()
    loop.set_exception_handler(exception_handler)
    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    task = asyncio.create_task(_run_put_op(worker, (), revoke_on_cancel=True))
    try:
        await _wait_until(lambda: bool(captured))
        task.cancel()
        outcome = await asyncio.wait_for(task, WAIT_TIMEOUT)
        assert outcome.cancelled and outcome.revoked
        gate_run, func, args, future = captured[0]
        gate_run(func, args)
        assert not called
        future.cancel()
        await asyncio.sleep(0)
        assert future.cancelled_checks >= 1
        assert handled == []
    finally:
        loop.set_exception_handler(old_handler)
        if captured and not captured[0][3].done():
            captured[0][3].cancel()
            await asyncio.sleep(0)
        await _finish_task_quietly(task)


@pytest.mark.asyncio
async def test_put_op_future_error_wait_cancelled(
    mocker: MockerFixture,
) -> None:
    loop = asyncio.get_running_loop()
    started = threading.Event()
    release = threading.Event()
    threads: list[threading.Thread] = []
    waiter_started = asyncio.Event()
    real_add_waiter = _PutOpGate.add_waiter

    def tracking_add_waiter(gate: _PutOpGate) -> asyncio.Future[None] | None:
        waiter_started.set()
        return real_add_waiter(gate)

    def worker(value: int) -> int:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return value + 1

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        thread = threading.Thread(target=gate_run, args=(func, args))
        thread.start()
        threads.append(thread)
        assert started.wait(WAIT_TIMEOUT)
        future: asyncio.Future[Any] = loop.create_future()
        future.set_exception(RuntimeError("bridge error"))
        return future

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    mocker.patch.object(_PutOpGate, "add_waiter", new=tracking_add_waiter)
    status_task = asyncio.create_task(
        _run_put_op(worker, (41,), revoke_on_cancel=False)
    )
    try:
        await asyncio.wait_for(waiter_started.wait(), WAIT_TIMEOUT)
        status_task.cancel()
        await asyncio.sleep(0)
        assert not status_task.done()
        release.set()
        outcome = await asyncio.wait_for(status_task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(status_task)
        for thread in threads:
            thread.join(timeout=WAIT_TIMEOUT)

    assert outcome.cancelled
    assert outcome.result == 42
    assert isinstance(outcome.submit_error, RuntimeError)


@pytest.mark.asyncio
async def test_put_start_cancel_then_bridge_error_discards_stream(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "cancel-bridge.bin"
    target.write_bytes(b"original")
    real_start = _put_start_write
    started = threading.Event()
    release = threading.Event()
    threads: list[threading.Thread] = []
    loop = asyncio.get_running_loop()
    captured: list[_RecordingFuture] = []
    real_run_in_executor = loop.run_in_executor
    wait_complete_entered = asyncio.Event()
    real_wait_complete = _wait_put_future_complete
    gate_wait_started = asyncio.Event()
    real_add_waiter = _PutOpGate.add_waiter

    def tracking_add_waiter(gate: _PutOpGate) -> asyncio.Future[None] | None:
        gate_wait_started.set()
        return real_add_waiter(gate)

    def blocking_start(*args: Any) -> _PutStream:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return real_start(*args)

    async def tracking_wait_complete(future: asyncio.Future[Any]) -> bool:
        wait_complete_entered.set()
        return await real_wait_complete(future)

    def fake_run_in_executor(
        executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        if captured:
            return real_run_in_executor(executor, gate_run, func, args)
        future = _RecordingFuture(loop)
        captured.append(future)
        thread = threading.Thread(target=gate_run, args=(func, args))
        thread.start()
        threads.append(thread)
        return future

    mocker.patch(
        "asgi_webdav.provider.file_system._put_start_write",
        side_effect=blocking_start,
    )
    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    mocker.patch.object(_PutOpGate, "add_waiter", new=tracking_add_waiter)
    mocker.patch(
        "asgi_webdav.provider.file_system._wait_put_future_complete",
        new=tracking_wait_complete,
    )
    task = asyncio.create_task(_run_put_start(target, b"partial-", False))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.wait_for(wait_complete_entered.wait(), WAIT_TIMEOUT)
        assert not task.done()
        captured[0].set_exception(RuntimeError("bridge error"))
        await _wait_until(lambda: gate_wait_started.is_set() or task.done())
        assert gate_wait_started.is_set()
        assert not task.done()
        assert not closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        if captured and not captured[0].done():
            captured[0].set_exception(RuntimeError("test cleanup"))
        await _finish_task_quietly(task)
        for thread in threads:
            thread.join(timeout=WAIT_TIMEOUT)

    assert len(closed) == 1
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_start_cancel_then_bridge_error_revokes_unclaimed(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "cancel-unclaimed.bin"
    loop = asyncio.get_running_loop()
    real_run_in_executor = loop.run_in_executor
    captured: list[
        tuple[
            Callable[..., Any],
            Callable[..., Any],
            tuple[Any, ...],
            _RecordingFuture,
        ]
    ] = []
    wait_complete_entered = asyncio.Event()
    real_wait_complete = _wait_put_future_complete

    async def tracking_wait_complete(future: asyncio.Future[Any]) -> bool:
        wait_complete_entered.set()
        return await real_wait_complete(future)

    def fake_run_in_executor(
        executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        if captured:
            return real_run_in_executor(executor, gate_run, func, args)
        future = _RecordingFuture(loop)
        captured.append((gate_run, func, args, future))
        return future

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    mocker.patch(
        "asgi_webdav.provider.file_system._wait_put_future_complete",
        new=tracking_wait_complete,
    )
    task = asyncio.create_task(_run_put_start(target, b"partial-", False))
    try:
        await _wait_until(lambda: bool(captured))
        task.cancel()
        await asyncio.wait_for(wait_complete_entered.wait(), WAIT_TIMEOUT)
        captured[0][3].set_exception(RuntimeError("bridge error"))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        if captured and not captured[0][3].done():
            captured[0][3].set_exception(RuntimeError("test cleanup"))
        await _finish_task_quietly(task)

    assert not target.exists()
    assert not closed
    gate_run, func, args, _future = captured[0]
    gate_run(func, args)
    assert not target.exists()
    assert not closed
    assert not list(tmp_path.glob("*.davtmp"))


async def _run_cancel_then_bridge_error_chunk(
    tmp_path: Path,
    mocker: MockerFixture,
    closed: list[int],
    *,
    is_last: bool,
) -> tuple[Path, _PutUpload, bool]:
    target = tmp_path / "cancel-chunk.bin"
    target.write_bytes(b"original")
    stream = _put_start_write(target, b"p1-", False)
    assert stream.status is None and stream.tmp_path is not None
    upload = _PutUpload(target, stream)
    real_chunk = _put_stream_chunk
    started = threading.Event()
    release = threading.Event()
    threads: list[threading.Thread] = []
    loop = asyncio.get_running_loop()
    captured: list[_RecordingFuture] = []
    real_run_in_executor = loop.run_in_executor
    wait_complete_entered = asyncio.Event()
    real_wait_complete = _wait_put_future_complete
    gate_wait_started = asyncio.Event()
    real_add_waiter = _PutOpGate.add_waiter

    def tracking_add_waiter(gate: _PutOpGate) -> asyncio.Future[None] | None:
        gate_wait_started.set()
        return real_add_waiter(gate)

    def blocking_chunk(*args: Any) -> int | None:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return real_chunk(*args)

    async def tracking_wait_complete(future: asyncio.Future[Any]) -> bool:
        wait_complete_entered.set()
        return await real_wait_complete(future)

    def fake_run_in_executor(
        executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        if captured:
            return real_run_in_executor(executor, gate_run, func, args)
        future = _RecordingFuture(loop)
        captured.append(future)
        thread = threading.Thread(target=gate_run, args=(func, args))
        thread.start()
        threads.append(thread)
        return future

    mocker.patch(
        "asgi_webdav.provider.file_system._put_stream_chunk",
        side_effect=blocking_chunk,
    )
    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    mocker.patch.object(_PutOpGate, "add_waiter", new=tracking_add_waiter)
    mocker.patch(
        "asgi_webdav.provider.file_system._wait_put_future_complete",
        new=tracking_wait_complete,
    )
    task = asyncio.create_task(upload.write_chunk(b"p2", is_last))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.wait_for(wait_complete_entered.wait(), WAIT_TIMEOUT)
        assert not task.done()
        captured[0].set_exception(RuntimeError("bridge error"))
        await _wait_until(lambda: gate_wait_started.is_set() or task.done())
        assert gate_wait_started.is_set()
        assert not task.done()
        assert not closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
        finished_before_close = upload._finished
        await upload.aclose()
    finally:
        release.set()
        if captured and not captured[0].done():
            captured[0].set_exception(RuntimeError("test cleanup"))
        await _finish_task_quietly(task)
        for thread in threads:
            thread.join(timeout=WAIT_TIMEOUT)
        with suppress(BaseException):
            await upload.aclose()

    return target, upload, finished_before_close


@pytest.mark.asyncio
async def test_put_upload_cancel_then_bridge_error_nonfinal_discards(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target, _upload, finished_before_close = await _run_cancel_then_bridge_error_chunk(
        tmp_path, mocker, closed, is_last=False
    )

    assert not finished_before_close
    assert len(closed) == 1
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_upload_cancel_then_bridge_error_final_commits(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target, _upload, finished_before_close = await _run_cancel_then_bridge_error_chunk(
        tmp_path, mocker, closed, is_last=True
    )

    assert finished_before_close
    assert len(closed) == 1
    assert target.read_bytes() == b"p1-p2"
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_upload_write_chunk_nonfinal_then_close(
    tmp_path: Path,
) -> None:
    target = tmp_path / "nf.bin"
    stream = _put_start_write(target, b"p1-", False)
    upload = _PutUpload(target, stream)

    assert await upload.write_chunk(b"p2-", False) is None
    assert not upload._finished
    await upload.aclose()

    assert not list(tmp_path.glob("*.davtmp"))
    assert not target.exists()


@pytest.mark.asyncio
async def test_put_upload_cancel_revoked_final_chunk_preserves_target(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "revoked.bin"
    target.write_bytes(b"original")
    stream = _put_start_write(target, b"new-", False)
    upload = _PutUpload(target, stream)
    loop = asyncio.get_running_loop()
    real_run_in_executor = loop.run_in_executor
    captured: list[
        tuple[
            Callable[..., Any],
            Callable[..., Any],
            tuple[Any, ...],
            asyncio.Future[Any],
        ]
    ] = []

    def fake_run_in_executor(
        executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        if captured:
            return real_run_in_executor(executor, gate_run, func, args)
        future: asyncio.Future[Any] = loop.create_future()
        captured.append((gate_run, func, args, future))
        return future

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)
    task = asyncio.create_task(upload.write_chunk(b"final", True))
    future: asyncio.Future[Any] | None = None
    try:
        await _wait_until(lambda: bool(captured))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
        assert not upload._finished
        gate_run, func, args, future = captured[0]
        sentinel = gate_run(func, args)
        assert target.read_bytes() == b"original"
        future.set_result(sentinel)
        await asyncio.sleep(0)
        await upload.aclose()
    finally:
        if future is None and captured:
            future = captured[0][3]
        if future is not None and not future.done():
            future.cancel()
        await _finish_task_quietly(task)
        with suppress(BaseException):
            await upload.aclose()

    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_upload_write_chunk_worker_error(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "we.bin"
    stream = _put_start_write(target, b"p1-", False)
    upload = _PutUpload(target, stream)
    mocker.patch("os.write", side_effect=KeyboardInterrupt)

    with pytest.raises(KeyboardInterrupt):
        await upload.write_chunk(b"x", False)

    assert upload._finished
    await upload.aclose()
    assert closed == [stream.fd]
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_upload_write_chunk_submit_error_active(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "se.bin"
    stream = _put_start_write(target, b"p1-", False)
    upload = _PutUpload(target, stream)
    loop = asyncio.get_running_loop()

    def fail_submit(*args: Any, **kwargs: Any) -> asyncio.Future[Any]:
        raise RuntimeError("submit boom")

    mocker.patch.object(loop, "run_in_executor", side_effect=fail_submit)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError):
            await upload.write_chunk(b"x", False)
        assert not upload._finished
        await upload.aclose()

    assert "PUT discard submit failed" in caplog.text
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_upload_write_chunk_submit_error_final_commits(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "sf.bin"
    stream = _put_start_write(target, b"p1-", False)
    upload = _PutUpload(target, stream)
    loop = asyncio.get_running_loop()

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        gate_run(func, args)
        future: asyncio.Future[Any] = loop.create_future()
        future.set_exception(RuntimeError("bridge error"))
        return future

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)

    with pytest.raises(RuntimeError):
        await upload.write_chunk(b"p2", True)

    assert upload._finished
    await upload.aclose()
    assert closed == [stream.fd]
    assert target.read_bytes() == b"p1-p2"
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_upload_aclose_cancel_waits_single_cleanup(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "ac.bin"
    stream = _put_start_write(target, b"x", False)
    upload = _PutUpload(target, stream)
    real_discard = _put_discard_tmp
    started = threading.Event()
    release = threading.Event()

    def blocking_discard(fd: int, tmp_path_value: Path) -> None:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        real_discard(fd, tmp_path_value)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_discard_tmp",
        side_effect=blocking_discard,
    )
    task = asyncio.create_task(upload.aclose())
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert closed == [stream.fd]
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_upload_close_logs_discard_error(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "le.bin"
    stream = _put_start_write(target, b"x", False)
    upload = _PutUpload(target, stream)

    async def fake_run_put_op(*args: Any, **kwargs: Any) -> _PutOpOutcome:
        return _PutOpOutcome(submit_error=RuntimeError("discard failed"))

    mocker.patch(
        "asgi_webdav.provider.file_system._run_put_op",
        side_effect=fake_run_put_op,
    )
    try:
        with caplog.at_level(logging.WARNING):
            await upload.aclose()
    finally:
        os.close(stream.fd)
        if stream.tmp_path is not None:
            stream.tmp_path.unlink(missing_ok=True)

    assert "PUT discard failed" in caplog.text


@pytest.mark.asyncio
async def test_put_upload_close_logs_unexpected_error(
    tmp_path: Path, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "lue.bin"
    stream = _put_start_write(target, b"x", False)
    upload = _PutUpload(target, stream)

    async def raising_run_put_op(*args: Any, **kwargs: Any) -> _PutOpOutcome:
        raise RuntimeError("cleanup boom")

    mocker.patch(
        "asgi_webdav.provider.file_system._run_put_op",
        side_effect=raising_run_put_op,
    )
    try:
        with caplog.at_level(logging.WARNING):
            await upload.aclose()
    finally:
        os.close(stream.fd)
        if stream.tmp_path is not None:
            stream.tmp_path.unlink(missing_ok=True)

    assert "PUT cleanup failed" in caplog.text


@pytest.mark.asyncio
async def test_put_start_submit_error_active_discards(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    target = tmp_path / "se2.bin"
    loop = asyncio.get_running_loop()

    def fake_run_in_executor(
        _executor: Any,
        gate_run: Callable[..., Any],
        func: Callable[..., Any],
        args: tuple[Any, ...],
    ) -> asyncio.Future[Any]:
        gate_run(func, args)
        future: asyncio.Future[Any] = loop.create_future()
        future.set_exception(RuntimeError("bridge error"))
        return future

    mocker.patch.object(loop, "run_in_executor", side_effect=fake_run_in_executor)

    with pytest.raises(RuntimeError):
        await _run_put_start(target, b"partial", False)

    assert len(closed) == 1
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_start_worker_error_propagates(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    mocker.patch("os.write", side_effect=KeyboardInterrupt)

    with pytest.raises(KeyboardInterrupt):
        await _run_put_start(tmp_path / "we2.bin", b"partial", False)

    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_put_start_second_cancel_during_cleanup(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    target = tmp_path / "cc.bin"
    real_start = _put_start_write
    start_started = threading.Event()
    start_release = threading.Event()
    real_discard = _put_discard_tmp
    discard_started = threading.Event()
    discard_release = threading.Event()

    def blocking_start(*args: Any) -> _PutStream:
        start_started.set()
        assert start_release.wait(WAIT_TIMEOUT)
        return real_start(*args)

    def blocking_discard(fd: int, tmp_path_value: Path) -> None:
        discard_started.set()
        assert discard_release.wait(WAIT_TIMEOUT)
        real_discard(fd, tmp_path_value)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_start_write",
        side_effect=blocking_start,
    )
    mocker.patch(
        "asgi_webdav.provider.file_system._put_discard_tmp",
        side_effect=blocking_discard,
    )
    task = asyncio.create_task(_run_put_start(target, b"partial", False))
    try:
        await _wait_until(start_started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        start_release.set()
        await _wait_until(discard_started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        discard_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        start_release.set()
        discard_release.set()
        await _finish_task_quietly(task)

    assert not list(tmp_path.glob("*.davtmp"))


# ---- unit: _do_put body streaming ----


def make_put_events_request(events: list[dict[str, Any]]) -> DAVRequest:
    request = create_dav_request_object(method="PUT", path="/put.bin")
    request.dist_src_path = DAVPath("/put.bin")
    request.user = DAVUser("testuser", "password", [], False)
    iterator = iter(events)

    async def receive() -> dict[str, Any]:
        return next(iterator)

    request.receive = receive  # type: ignore[assignment]
    return request


@pytest.mark.asyncio
async def test_do_put_disconnect_before_first_chunk(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    request = make_put_events_request([{"type": "http.disconnect"}])

    assert await provider._do_put(request) == 400
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_do_put_disconnect_mid_stream_discards(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "put.bin"
    target.write_bytes(b"original")
    request = make_put_events_request(
        [
            {"type": "http.request", "body": b"part1-", "more_body": True},
            {"type": "http.disconnect"},
        ]
    )

    assert await provider._do_put(request) == 400
    assert target.read_bytes() == b"original"
    assert len(closed) == 1
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_do_put_multi_chunk_roundtrip(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    request = make_put_events_request(
        [
            {"type": "http.request", "body": b"a" * 10, "more_body": True},
            {"type": "http.request", "body": b"", "more_body": True},
            {"type": "http.request", "body": b"b" * 10, "more_body": False},
        ]
    )

    assert await provider._do_put(request) == 201
    assert (tmp_path / "put.bin").read_bytes() == b"a" * 10 + b"b" * 10


@pytest.mark.asyncio
async def test_do_put_single_chunk_submit_count(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    provider = make_fs_provider(tmp_path)
    request = make_put_events_request(
        [{"type": "http.request", "body": b"single", "more_body": False}]
    )
    loop = asyncio.get_running_loop()
    real_run_in_executor = loop.run_in_executor
    submits = 0

    def counting_run_in_executor(
        executor: Any, func: Callable[..., Any], *args: Any
    ) -> asyncio.Future[Any]:
        nonlocal submits
        submits += 1
        return real_run_in_executor(executor, func, *args)

    mocker.patch.object(loop, "run_in_executor", side_effect=counting_run_in_executor)

    assert await provider._do_put(request) == 201
    assert (tmp_path / "put.bin").read_bytes() == b"single"
    assert submits == 1


@pytest.mark.asyncio
async def test_do_put_multi_chunk_submit_count(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    provider = make_fs_provider(tmp_path)
    request = make_put_events_request(
        [
            {"type": "http.request", "body": b"a" * 10, "more_body": True},
            {"type": "http.request", "body": b"", "more_body": True},
            {"type": "http.request", "body": b"b" * 10, "more_body": False},
        ]
    )
    loop = asyncio.get_running_loop()
    real_run_in_executor = loop.run_in_executor
    submits = 0

    def counting_run_in_executor(
        executor: Any, func: Callable[..., Any], *args: Any
    ) -> asyncio.Future[Any]:
        nonlocal submits
        submits += 1
        return real_run_in_executor(executor, func, *args)

    mocker.patch.object(loop, "run_in_executor", side_effect=counting_run_in_executor)

    assert await provider._do_put(request) == 201
    assert (tmp_path / "put.bin").read_bytes() == b"a" * 10 + b"b" * 10
    assert submits == 2


@pytest.mark.asyncio
async def test_do_put_cancel_during_nonfinal_chunk_waits_and_discards(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "put.bin"
    target.write_bytes(b"original")
    started = threading.Event()
    release = threading.Event()
    real_chunk = _put_stream_chunk

    def blocking_chunk(*args: Any) -> int | None:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return real_chunk(*args)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_stream_chunk",
        side_effect=blocking_chunk,
    )
    request = make_put_events_request(
        [
            {"type": "http.request", "body": b"part1-", "more_body": True},
            {"type": "http.request", "body": b"part2-", "more_body": True},
            {"type": "http.request", "body": b"part3", "more_body": False},
        ]
    )
    task = asyncio.create_task(provider._do_put(request))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert len(closed) == 1
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_do_put_cancel_during_final_chunk_commits(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "put.bin"
    started = threading.Event()
    release = threading.Event()
    real_chunk = _put_stream_chunk

    def blocking_chunk(*args: Any) -> int | None:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return real_chunk(*args)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_stream_chunk",
        side_effect=blocking_chunk,
    )
    request = make_put_events_request(
        [
            {"type": "http.request", "body": b"part1-", "more_body": True},
            {"type": "http.request", "body": b"part2", "more_body": False},
        ]
    )
    task = asyncio.create_task(provider._do_put(request))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert len(closed) == 1
    assert target.read_bytes() == b"part1-part2"
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_do_put_cancel_during_final_chunk_failure_cleans_once(
    tmp_path: Path, mocker: MockerFixture, closed: list[int]
) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "put.bin"
    target.write_bytes(b"original")
    started = threading.Event()
    release = threading.Event()
    real_chunk = _put_stream_chunk
    real_write = os.write
    writes = 0

    def failing_final_write(fd: int, content: bytes) -> int:
        nonlocal writes
        writes += 1
        if writes >= 2:
            raise OSError(errno.ENOSPC, "no space")
        return real_write(fd, content)

    def blocking_chunk(*args: Any) -> int | None:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return real_chunk(*args)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_stream_chunk",
        side_effect=blocking_chunk,
    )
    mocker.patch("os.write", side_effect=failing_final_write)
    request = make_put_events_request(
        [
            {"type": "http.request", "body": b"part1-", "more_body": True},
            {"type": "http.request", "body": b"part2", "more_body": False},
        ]
    )
    task = asyncio.create_task(provider._do_put(request))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert len(closed) == 1
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_do_put_disconnect_cleanup_receives_first_cancel(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "put.bin"
    target.write_bytes(b"original")
    real_discard = _put_discard_tmp
    started = threading.Event()
    release = threading.Event()

    def blocking_discard(fd: int, tmp_path_value: Path) -> None:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        real_discard(fd, tmp_path_value)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_discard_tmp",
        side_effect=blocking_discard,
    )
    request = make_put_events_request(
        [
            {"type": "http.request", "body": b"part1-", "more_body": True},
            {"type": "http.disconnect"},
        ]
    )
    task = asyncio.create_task(provider._do_put(request))
    try:
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        await _finish_task_quietly(task)

    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.davtmp"))


@pytest.mark.asyncio
async def test_do_put_cancel_during_receive_cleanup_second_cancel(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "put.bin"
    target.write_bytes(b"original")
    real_discard = _put_discard_tmp
    started = threading.Event()
    release = threading.Event()

    def blocking_discard(fd: int, tmp_path_value: Path) -> None:
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        real_discard(fd, tmp_path_value)

    mocker.patch(
        "asgi_webdav.provider.file_system._put_discard_tmp",
        side_effect=blocking_discard,
    )
    request = make_put_events_request([])
    calls = 0
    park = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": b"part1-", "more_body": True}
        await park.wait()
        return {"type": "http.disconnect"}

    request.receive = receive  # type: ignore[assignment]
    task = asyncio.create_task(provider._do_put(request))
    try:
        await _wait_until(lambda: calls >= 2)
        task.cancel()
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        park.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT)
    finally:
        release.set()
        park.set()
        await _finish_task_quietly(task)

    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob("*.davtmp"))


# ---- PROPFIND batch, selection and depth tests ----


def make_propfind_request(
    path: str, headers: dict[str, str] | None = None
) -> DAVRequest:
    request = create_dav_request_object(method="PROPFIND", path=path, headers=headers)
    request.dist_src_path = DAVPath(path)
    request.user = DAVUser("testuser", "password", ["+"], False)
    return request


def make_fs_provider_with(
    tmp_root: Path,
    *,
    ignore_property_extra: bool = False,
    max_depth: int = DEFAULT_PROVIDER_MAX_DEPTH,
) -> FileSystemProvider:
    config = Config()
    return FileSystemProvider(
        config=config,
        prefix=DAVPath("/"),
        uri=f"file://{tmp_root}",
        home_dir=False,
        read_only=False,
        ignore_property_extra=ignore_property_extra,
        max_depth=max_depth,
    )


@pytest.mark.asyncio
async def test_propfind_allprop_dead_properties_and_depth(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    (tmp_path / "root.txt").write_text("root", encoding="utf-8")
    (tmp_path / "dir" / "sub").mkdir(parents=True)
    (tmp_path / "dir" / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "dir" / "sub" / "b.txt").write_text("b", encoding="utf-8")
    provider._get_fs_properties_path(tmp_path / "dir" / "a.txt").write_text(
        '{"property": [[["urn:x", "author"], "alice"]]}', encoding="utf-8"
    )

    request = make_propfind_request("/", {"depth": "infinity"})
    result = await provider._do_propfind(request)
    assert set(result) == {
        DAVPath("/"),
        DAVPath("/root.txt"),
        DAVPath("/dir"),
        DAVPath("/dir/a.txt"),
        DAVPath("/dir/sub"),
        DAVPath("/dir/sub/b.txt"),
    }
    assert result[DAVPath("/dir/a.txt")].extra_data == {("urn:x", "author"): "alice"}

    result_d1 = await provider._do_propfind(make_propfind_request("/", {"depth": "1"}))
    assert set(result_d1) == {DAVPath("/"), DAVPath("/root.txt"), DAVPath("/dir")}

    result_d0 = await provider._do_propfind(make_propfind_request("/", {"depth": "0"}))
    assert set(result_d0) == {DAVPath("/")}

    result_default = await provider._do_propfind(make_propfind_request("/"))
    assert len(result_default) == 6


@pytest.mark.asyncio
async def test_propfind_ignore_property_extra_true(tmp_path: Path) -> None:
    provider = make_fs_provider_with(tmp_path, ignore_property_extra=True)
    target = tmp_path / "a.txt"
    target.write_text("a", encoding="utf-8")
    provider._get_fs_properties_path(target).write_text(
        '{"property": [[["urn:x", "author"], "alice"]]}', encoding="utf-8"
    )

    allprop = await provider._do_propfind(
        make_propfind_request("/a.txt", {"depth": "0"})
    )
    prop = allprop[DAVPath("/a.txt")]
    assert prop.extra_data == {}
    assert prop.extra_not_found == []

    named = make_propfind_request("/a.txt", {"depth": "0"})
    named.propfind_mode = PropfindMode.NAMED
    named.propfind_extra_keys = [("urn:x", "author")]
    result = await provider._do_propfind(named)
    prop = result[DAVPath("/a.txt")]
    assert prop.extra_data == {}
    assert prop.extra_not_found == [("urn:x", "author")]

    include = make_propfind_request("/a.txt", {"depth": "0"})
    include.propfind_include_keys = [("urn:x", "author")]
    result = await provider._do_propfind(include)
    prop = result[DAVPath("/a.txt")]
    assert prop.extra_data == {}
    assert prop.extra_not_found == [("urn:x", "author")]

    propname = make_propfind_request("/a.txt", {"depth": "0"})
    propname.propfind_mode = PropfindMode.PROPNAME
    result = await provider._do_propfind(propname)
    prop = result[DAVPath("/a.txt")]
    assert prop.extra_data == {}
    assert prop.basic_data.content_type == "application/octet-stream"


@pytest.mark.asyncio
async def test_propfind_named_propname_and_include(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    target = tmp_path / "a.txt"
    target.write_text("hello", encoding="utf-8")
    provider._get_fs_properties_path(target).write_text(
        '{"property": [[["urn:x", "author"], "alice"], [["urn:x", "extra"], "v"]]}',
        encoding="utf-8",
    )

    named = make_propfind_request("/a.txt", {"depth": "0"})
    named.propfind_mode = PropfindMode.NAMED
    named.propfind_basic_keys = {"displayname", "getcontenttype"}
    named.propfind_extra_keys = [("urn:x", "author"), ("urn:x", "missing")]
    result = await provider._do_propfind(named)
    prop = result[DAVPath("/a.txt")]
    assert prop.basic_data.content_type == "text/plain"
    assert prop.extra_data == {("urn:x", "author"): "alice"}
    assert prop.extra_not_found == [("urn:x", "missing")]

    propname = make_propfind_request("/a.txt", {"depth": "0"})
    propname.propfind_mode = PropfindMode.PROPNAME
    result = await provider._do_propfind(propname)
    prop = result[DAVPath("/a.txt")]
    assert set(prop.extra_data) == {("urn:x", "author"), ("urn:x", "extra")}
    assert prop.basic_data.content_type == "application/octet-stream"

    include = make_propfind_request("/a.txt", {"depth": "0"})
    include.propfind_include_keys = [("urn:x", "author"), ("urn:x", "missing")]
    result = await provider._do_propfind(include)
    prop = result[DAVPath("/a.txt")]
    assert set(prop.extra_data) == {("urn:x", "author"), ("urn:x", "extra")}
    assert prop.extra_not_found == [("urn:x", "missing")]


@pytest.mark.asyncio
async def test_propfind_max_depth_and_symlink_loop(tmp_path: Path) -> None:
    (tmp_path / "dir" / "sub").mkdir(parents=True)
    (tmp_path / "dir" / "sub" / "file.txt").write_text("x", encoding="utf-8")
    provider = make_fs_provider_with(tmp_path, max_depth=1)
    request = make_propfind_request("/", {"depth": "infinity"})
    with pytest.raises(DAVExceptionPropfindFiniteDepth):
        await provider._do_propfind(request)

    provider_deep = make_fs_provider_with(
        tmp_path, max_depth=DEFAULT_PROVIDER_MAX_DEPTH
    )
    (tmp_path / "dir" / "loop").symlink_to(tmp_path, target_is_directory=True)
    result = await provider_deep._do_propfind(
        make_propfind_request("/", {"depth": "infinity"})
    )
    assert DAVPath("/dir/loop") in result
    assert DAVPath("/dir/loop/dir") not in result


@pytest.mark.asyncio
async def test_propfind_reserved_filtering(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    (tmp_path / "visible.txt").write_text("x", encoding="utf-8")
    (tmp_path / "hidden.davext").write_text("x", encoding="utf-8")
    (tmp_path / "hidden.davtmp").write_text("x", encoding="utf-8")
    (tmp_path / "hidden.WebDAV").write_text("x", encoding="utf-8")

    result = await provider._do_propfind(make_propfind_request("/", {"depth": "1"}))
    assert set(result) == {DAVPath("/"), DAVPath("/visible.txt")}
    assert (
        await provider._do_propfind(
            make_propfind_request("/hidden.davext", {"depth": "0"})
        )
        == {}
    )


@pytest.mark.asyncio
async def test_propfind_large_directory_sharding_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = make_fs_provider(tmp_path)
    for i in range(PROPFIND_FANOUT_THRESHOLD + 2):
        (tmp_path / f"file-{i:04d}.txt").write_text("x", encoding="utf-8")

    calls: list[int] = []
    from asgi_webdav.helpers import run_bounded_executor as original_run

    async def counting_run(function: Any) -> Any:
        calls.append(1)
        return await original_run(function)

    monkeypatch.setattr(
        "asgi_webdav.provider.file_system.run_bounded_executor", counting_run
    )
    request = make_propfind_request("/", {"depth": "1"})
    result = await provider._do_propfind(request)
    assert len(result) == PROPFIND_FANOUT_THRESHOLD + 3
    assert len(calls) == 4
    assert list(result)[0] == DAVPath("/")
    assert DAVPath("/file-0000.txt") in result
    assert DAVPath("/file-0101.txt") in result

    async def failing_run(function: Any) -> Any:
        raise RuntimeError("executor unavailable")

    monkeypatch.setattr(
        "asgi_webdav.provider.file_system.run_bounded_executor", failing_run
    )
    fallback = await provider._do_propfind(make_propfind_request("/", {"depth": "1"}))
    assert list(fallback) == list(result)


def test_load_extra_property_sync_errors(tmp_path: Path) -> None:
    from asgi_webdav.provider.file_system import _load_extra_property_sync

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    assert _load_extra_property_sync(corrupt) == {}
    assert _load_extra_property_sync(tmp_path) == {}
    assert _load_extra_property_sync(tmp_path / "missing.json") == {}


@pytest.mark.asyncio
async def test_propfind_charset_default_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "text.txt"
    target.write_text("text", encoding="utf-8")
    provider = make_fs_provider(tmp_path, charset_detect=True)

    monkeypatch.setattr(
        "asgi_webdav.provider.file_system.detect_charset_sync",
        lambda *args, **kwargs: None,
    )
    request = make_propfind_request("/text.txt", {"depth": "0"})
    request.propfind_mode = PropfindMode.NAMED
    request.propfind_basic_keys = {"getcontenttype"}
    prop = await provider._create_dav_property_obj(
        request, DAVPath("/text.txt"), target, target.stat()
    )
    assert prop.basic_data.content_charset == "utf-8"

    get_request = make_get_request("/text.txt")
    get_prop = await provider._create_dav_property_obj(
        get_request, DAVPath("/text.txt"), target, target.stat(), fetch_extra=False
    )
    assert get_prop.basic_data.content_charset == "utf-8"


@pytest.mark.asyncio
async def test_propfind_depth_out_of_budget_reserved_only_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "hidden.davext").write_text("x", encoding="utf-8")
    provider = make_fs_provider_with(tmp_path, max_depth=1)
    result = await provider._do_propfind(
        make_propfind_request("/", {"depth": "infinity"})
    )
    assert set(result) == {DAVPath("/"), DAVPath("/dir")}

    real_scandir = os.scandir

    def failing_scandir(path: Any) -> Any:
        if Path(path) == tmp_path / "dir":
            raise OSError("denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", failing_scandir)
    result = await provider._do_propfind(
        make_propfind_request("/", {"depth": "infinity"})
    )
    assert set(result) == {DAVPath("/"), DAVPath("/dir")}


@pytest.mark.asyncio
async def test_propfind_entry_stat_and_scandir_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    visible = tmp_path / "visible.txt"
    visible.write_text("x", encoding="utf-8")
    broken = tmp_path / "broken.txt"
    broken.symlink_to(tmp_path / "missing-target")
    provider = make_fs_provider(tmp_path)

    result = await provider._do_propfind(make_propfind_request("/", {"depth": "1"}))
    assert set(result) == {DAVPath("/"), DAVPath("/visible.txt")}

    def failing_scandir(path: Any) -> Any:
        raise OSError("denied")

    monkeypatch.setattr(os, "scandir", failing_scandir)
    result = await provider._do_propfind(make_propfind_request("/", {"depth": "1"}))
    assert set(result) == {DAVPath("/")}


@pytest.mark.asyncio
async def test_propfind_max_depth_zero_and_legacy_helpers(tmp_path: Path) -> None:
    (tmp_path / "file.txt").write_text("x", encoding="utf-8")
    provider = make_fs_provider(tmp_path)

    request = make_propfind_request("/", {"depth": "1"})
    request.propfind_max_depth = 0
    with pytest.raises(DAVExceptionPropfindFiniteDepth):
        await provider._do_propfind(request)

    d0_request = make_propfind_request("/file.txt", {"depth": "0"})
    prop = await provider._get_dav_property_d0(
        d0_request, DAVPath("/file.txt"), tmp_path / "file.txt"
    )
    assert prop.href_path == DAVPath("/file.txt")

    dav_properties: dict[DAVPath, DAVProperty] = {}
    await provider._get_dav_property_d1_infinity(
        dav_properties,
        make_propfind_request("/missing", {"depth": "infinity"}),
        DAVPath("/missing"),
        tmp_path / "missing",
        infinity=True,
    )
    assert dav_properties == {}

    for index in range(PROPFIND_FANOUT_THRESHOLD + 2):
        (tmp_path / f"large-{index:04d}.txt").write_text("x", encoding="utf-8")
    large_properties: dict[DAVPath, DAVProperty] = {}
    await provider._get_dav_property_d1_infinity(
        large_properties,
        make_propfind_request("/", {"depth": "infinity"}),
        DAVPath("/"),
        tmp_path,
        infinity=False,
    )
    assert len(large_properties) == PROPFIND_FANOUT_THRESHOLD + 3
    assert DAVPath("/") not in large_properties
    assert DAVPath("/file.txt") in large_properties


@pytest.mark.asyncio
async def test_get_dav_property_d1_infinity_small_directory(tmp_path: Path) -> None:
    provider = make_fs_provider(tmp_path)
    (tmp_path / "file.txt").write_text("x", encoding="utf-8")
    dav_properties: dict[DAVPath, DAVProperty] = {}
    await provider._get_dav_property_d1_infinity(
        dav_properties,
        make_propfind_request("/", {"depth": "1"}),
        DAVPath("/"),
        tmp_path,
        infinity=False,
    )
    assert set(dav_properties) == {DAVPath("/file.txt")}
