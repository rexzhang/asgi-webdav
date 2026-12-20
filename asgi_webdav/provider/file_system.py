from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from stat import S_ISDIR
from typing import Any, BinaryIO, cast
from uuid import uuid4

import aiofiles
import aiofiles.os
import aiofiles.ospath
from asgiref.typing import HTTPDisconnectEvent, HTTPRequestEvent

from asgi_webdav.constants import (
    DAV_RESERVED_FILE_SUFFIX_EXTENSION,
    DAV_RESERVED_FILE_SUFFIX_EXTENSION_LEGACY,
    DAV_RESERVED_FILE_SUFFIX_TEMPORARY,
    DAV_RESERVED_FILE_SUFFIXES,
    RESPONSE_DATA_BLOCK_SIZE,
    DAVDepth,
    DAVPath,
    DAVResponseBodyStream,
    DAVResponseContentRange,
    DAVTime,
)
from asgi_webdav.exceptions import DAVExceptionProviderInitFailed
from asgi_webdav.helpers import detect_charset, generate_etag, guess_type
from asgi_webdav.property import DAVProperty, DAVPropertyBasicData
from asgi_webdav.property.types import DAVPropertyIdentity, DAVPropertyPatchEntry
from asgi_webdav.provider.common import (
    DAVProvider,
    DAVProviderFeature,
    get_response_content_range,
)
from asgi_webdav.request import DAVRequest

logger = getLogger(__name__)

"""dav extension info file format: JSON
{
    'property': [
        [[namespace, key], value],
    ]
}
"""


def _is_reserved_file(name: str) -> bool:
    """reserved files: the property sidecar (.davext) and the upload
    temporary (.davtmp)"""
    return name.endswith(DAV_RESERVED_FILE_SUFFIXES)


_PUT_TMP_OPEN_ATTEMPTS = 3  # uuid4 collisions are ~2^-122; bounded anyway


@dataclass(frozen=True)
class _PutPrecheckResult:
    # status: 405 target is a dir / 409 parent missing or not a dir / None ok
    # target_exists: RFC 4918 9.7.1 — overwrite answers 204, create answers 201
    status: int | None
    target_exists: bool


def _put_precheck(fs_path: Path) -> _PutPrecheckResult:
    """Sync; always called in a worker thread. stat errors are treated as
    missing/unreachable: a missing target is creatable, a missing or
    non-directory parent answers 409."""
    try:
        target_stat: os.stat_result | None = os.stat(fs_path)
    except OSError:
        # missing (or unreachable) target is fine for PUT
        target_stat = None

    if target_stat is not None:
        if S_ISDIR(target_stat.st_mode):
            return _PutPrecheckResult(405, True)
        return _PutPrecheckResult(None, True)

    try:
        parent_stat = os.stat(fs_path.parent)
    except OSError:
        return _PutPrecheckResult(409, False)
    if not S_ISDIR(parent_stat.st_mode):
        return _PutPrecheckResult(409, False)

    return _PutPrecheckResult(None, False)


def _put_error_status(e: OSError, fs_path: Path) -> int:
    # RFC 4918 10.6: 507 is exclusively for storage exhaustion (ENOSPC, or
    # EDQUOT when a filesystem quota is exhausted)
    if isinstance(e, PermissionError):
        return 403
    if e.errno in (errno.ENOSPC, errno.EDQUOT):
        return 507
    # unexpected OS error — answer 500 and leave a diagnostic behind
    logger.error(f"PUT write failed on {fs_path}: {e}")
    return 500


def _tmp_path_for(fs_path: Path) -> Path:
    # fresh uuid-named sibling: never visible at the target path, and the
    # .davtmp reserved suffix keeps it out of listings (see _is_reserved_file)
    return fs_path.with_name(
        f"{fs_path.name}.{uuid4().hex}{DAV_RESERVED_FILE_SUFFIX_TEMPORARY}"
    )


def _open_tmp_exclusive(fs_path: Path) -> tuple[int, Path]:
    # O_EXCL-create a fresh .davtmp sibling; bounded uuid retry on EEXIST
    for _ in range(_PUT_TMP_OPEN_ATTEMPTS):
        tmp_path = _tmp_path_for(fs_path)
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            return fd, tmp_path
        except FileExistsError:
            continue  # uuid collision — try a fresh name

    raise OSError(f"temp file name collision for {fs_path}")


def _write_all(fd: int, content: bytes) -> None:
    # os.write may accept fewer bytes than handed
    view = memoryview(content)
    while view:
        view = view[os.write(fd, view) :]


def _remove_tmp_quiet(path: Path) -> None:
    # best effort: the directory may be unwritable or the file already gone
    with suppress(OSError):
        os.remove(path)


@dataclass(frozen=True)
class _PutStream:
    """single-hop PUT start result.

    status None -> the write is in progress (fd/tmp_path valid);
    status set -> the request is finished or failed (fd == -1, no temp
    left behind)."""

    status: int | None
    fd: int
    tmp_path: Path | None
    target_exists: bool


def _put_start_write(fs_path: Path, first_chunk: bytes, is_last: bool) -> _PutStream:
    """precheck + O_EXCL temp + write the first chunk (+ close and
    replace when the body is a single chunk) in ONE worker-thread hop —
    the whole PUT for single-chunk bodies.  Every failure path cleans up
    after itself and returns the mapped HTTP status."""
    precheck = _put_precheck(fs_path)
    if precheck.status is not None:
        return _PutStream(precheck.status, -1, None, precheck.target_exists)

    try:
        fd, tmp_path = _open_tmp_exclusive(fs_path)
    except OSError as e:
        return _PutStream(
            _put_error_status(e, fs_path), -1, None, precheck.target_exists
        )

    try:
        _write_all(fd, first_chunk)
        if is_last:
            os.close(fd)
            os.replace(tmp_path, fs_path)
            return _PutStream(
                204 if precheck.target_exists else 201,
                -1,
                None,
                precheck.target_exists,
            )
        return _PutStream(None, fd, tmp_path, precheck.target_exists)
    except OSError as e:
        with suppress(OSError):
            os.close(fd)
        _remove_tmp_quiet(tmp_path)
        return _PutStream(
            _put_error_status(e, fs_path), -1, None, precheck.target_exists
        )
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        _remove_tmp_quiet(tmp_path)
        raise


def _put_stream_chunk(
    fs_path: Path,
    fd: int,
    tmp_path: Path,
    chunk: bytes,
    is_last: bool,
    target_exists: bool,
) -> int | None:
    """write one body chunk; the final chunk closes the temp and
    replaces the target in the same hop (returns the response status),
    otherwise returns None (write still in progress).  Failures clean up
    and return the mapped status."""
    try:
        _write_all(fd, chunk)
        if is_last:
            os.close(fd)
            os.replace(tmp_path, fs_path)
            return 204 if target_exists else 201
        return None
    except OSError as e:
        with suppress(OSError):
            os.close(fd)
        _remove_tmp_quiet(tmp_path)
        return _put_error_status(e, fs_path)


def _put_discard_tmp(fd: int, tmp_path: Path) -> None:
    # best effort: idempotent for an already-closed descriptor
    with suppress(OSError):
        os.close(fd)
    _remove_tmp_quiet(tmp_path)


# aiofiles.os.wrap is aiofiles' public run_in_executor wrapper (same
# mechanism and default executor as every other aiofiles call)
_put_start_write_async = aiofiles.os.wrap(_put_start_write)
_put_stream_chunk_async = aiofiles.os.wrap(_put_stream_chunk)
_put_discard_tmp_async = aiofiles.os.wrap(_put_discard_tmp)


async def _run_put_start(
    fs_path: Path, first_chunk: bytes, is_last: bool
) -> _PutStream:
    """run the PUT start hop with cancellation drainage: the executor
    item completes even after the await is cancelled, and the reaper
    discards whatever stream it produced however many cancellations land
    on the drain (precedent: _run_probe).  A single-chunk body
    (is_last=True) is self-contained — the write already happened and
    the completed rename stands, mirroring the atomic buffered write it
    replaces."""
    inner_task = asyncio.ensure_future(
        _put_start_write_async(fs_path, first_chunk, is_last)
    )
    try:
        return await asyncio.shield(inner_task)
    except asyncio.CancelledError:

        def _reap_discard(task: asyncio.Future[_PutStream]) -> None:
            if task.cancelled() or task.exception() is not None:
                return
            stream = task.result()
            if stream.fd >= 0 and stream.tmp_path is not None:
                asyncio.get_running_loop().run_in_executor(
                    None, _put_discard_tmp, stream.fd, stream.tmp_path
                )

        inner_task.add_done_callback(_reap_discard)
        with suppress(BaseException):
            drained = await asyncio.shield(inner_task)
            if drained.fd >= 0:
                await asyncio.shield(
                    _put_discard_tmp_async(drained.fd, drained.tmp_path)
                )
        raise


async def _discard_stream(stream: _PutStream) -> None:
    # ensure_future is synchronous: once created the discard work item
    # can not be cancelled out of the executor queue
    if stream.tmp_path is None:
        return
    discard_task = asyncio.ensure_future(
        _put_discard_tmp_async(stream.fd, stream.tmp_path)
    )
    with suppress(BaseException):
        await asyncio.shield(discard_task)


@dataclass(frozen=True)
class _FileProbe:
    """single-hop GET probe result.

    stat_result None -> the path is missing or unusable (caller answers
    404); fp None -> the target is a directory, or the whole file was
    already read and the fp closed in the worker; otherwise fp is still
    open at the offset past first_data."""

    stat_result: os.stat_result | None
    fp: BinaryIO | None
    first_data: bytes


def _stat_open_read_block(fs_path: Path, block_size: int) -> _FileProbe:
    """stat + open + first block read (+ close when the short read proves
    EOF) in ONE worker-thread hop — the whole probe for plain GET."""
    try:
        stat_result = os.stat(fs_path)
    except OSError:
        return _FileProbe(None, None, b"")

    if S_ISDIR(stat_result.st_mode):
        return _FileProbe(stat_result, None, b"")

    try:
        fp = open(fs_path, "rb")
    except OSError:
        # vanished or inaccessible between stat and open — the caller's
        # 404 mapping matches the former exists() semantics
        return _FileProbe(None, None, b"")

    try:
        data = fp.read(block_size)
    except BaseException:
        fp.close()
        raise
    if len(data) < block_size:
        # short read proves EOF: the caller never owns the fp
        fp.close()
        return _FileProbe(stat_result, None, data)
    return _FileProbe(stat_result, fp, data)


def _stat_open_tmp(fs_path: Path, block_size: int) -> _FileProbe:
    """stat + open in ONE worker-thread hop — the probe for ranged GET
    (the seek offset depends on the stat, so the first ranged read runs
    inside the generator)."""
    try:
        stat_result = os.stat(fs_path)
    except OSError:
        return _FileProbe(None, None, b"")

    if S_ISDIR(stat_result.st_mode):
        return _FileProbe(stat_result, None, b"")

    try:
        return _FileProbe(stat_result, open(fs_path, "rb"), b"")
    except OSError:
        return _FileProbe(None, None, b"")


def _read_block(
    fp: BinaryIO, size: int, is_last: bool, seek_to: int | None = None
) -> bytes:
    """(seek +) read one block in a worker-thread hop; the final read
    closes the fp in the same hop, so the caller never needs a separate
    close round trip."""
    try:
        if seek_to is not None:
            fp.seek(seek_to)
        data = fp.read(size)
    except BaseException:
        fp.close()
        raise
    if is_last:
        fp.close()
    return data


# aiofiles.os.wrap is aiofiles' public run_in_executor wrapper (same
# mechanism and default executor as every other aiofiles call)
_stat_open_read_block_async = aiofiles.os.wrap(_stat_open_read_block)
_stat_open_tmp_async = aiofiles.os.wrap(_stat_open_tmp)
_read_block_async = aiofiles.os.wrap(_read_block)


async def _run_probe(fs_path: Path, ranged: bool, block_size: int) -> _FileProbe:
    """run the single-hop probe with cancellation drainage: the executor
    hop completes even after the await is cancelled, and the reaper
    closes whatever fp it produced however many cancellations land on
    the drain (precedent: _open_tmp_stream)."""
    if ranged:
        inner_task = asyncio.ensure_future(_stat_open_tmp_async(fs_path, block_size))
    else:
        inner_task = asyncio.ensure_future(
            _stat_open_read_block_async(fs_path, block_size)
        )
    try:
        return await asyncio.shield(inner_task)
    except asyncio.CancelledError:

        def _reap_close(task: asyncio.Future[_FileProbe]) -> None:
            if task.cancelled() or task.exception() is not None:
                return
            fp_done = task.result().fp
            if fp_done is not None and not fp_done.closed:
                # queued run_in_executor items always run
                asyncio.get_running_loop().run_in_executor(None, fp_done.close)

        inner_task.add_done_callback(_reap_close)
        with suppress(BaseException):
            await asyncio.shield(inner_task)
        raise


async def _close_fp(fp: BinaryIO) -> None:
    # ensure_future is synchronous: once created the close work item can
    # not be cancelled out of the executor queue
    close_task = asyncio.ensure_future(aiofiles.os.wrap(fp.close)())
    try:
        await asyncio.shield(close_task)
    except OSError:
        pass


def _parser_property_from_json(data: dict[str, Any]) -> dict[DAVPropertyIdentity, str]:
    try:
        if not isinstance(data, dict):
            raise ValueError

        props = data.get("property")
        if not isinstance(props, list):
            raise ValueError

    except ValueError:
        return dict()

    return {tuple(k): v for k, v in props}


async def _load_extra_property(file: Path) -> dict[DAVPropertyIdentity, str]:
    async with aiofiles.open(file, "r") as fp:
        tmp = await fp.read()
        try:
            data = json.loads(tmp)

        except json.JSONDecodeError as e:
            logger.warning(f"load extra property failed: {e}")
            return dict()

    return _parser_property_from_json(data)


async def _update_extra_property(
    file: Path, property_patches: list[DAVPropertyPatchEntry]
) -> bool:
    if not await aiofiles.ospath.exists(file):
        file.touch()  # TODO: aiofiles

    async with aiofiles.open(file, "r+") as fp:
        tmp = await fp.read()
        if len(tmp) == 0:
            data = dict()

        else:
            try:
                data = json.loads(tmp)

            except json.JSONDecodeError as e:
                logger.critical(f"update extra property failed: {e}")
                return False

            data = _parser_property_from_json(data)

        for sn_key, value, is_set_method in property_patches:
            if is_set_method:
                # set/update
                data[sn_key] = value
            else:
                # remove
                data.pop(sn_key, None)

        data = {"property": [tuple((tuple(k), v)) for k, v in data.items()]}
        tmp = json.dumps(data)
        await fp.seek(0)
        await fp.write(tmp)
        await fp.truncate()

    return True


class _FileResponseBodyStream:
    """Own a probe-opened file and make close safe before first iteration."""

    def __init__(
        self,
        probe: _FileProbe,
        file_size: int,
        content_range: DAVResponseContentRange | None = None,
        block_size: int = RESPONSE_DATA_BLOCK_SIZE,
    ) -> None:
        self._fp = probe.fp
        self._first_data = probe.first_data
        self._file_size = file_size
        self._content_range = content_range
        self._block_size = block_size
        self._first_pending = content_range is None
        self._served = 0
        self._seek_to = (
            content_range.content_start if content_range is not None else None
        )
        self._finished = False
        self._closed = False
        self._pending_task: asyncio.Future[bytes] | None = None
        self._pending_requested = 0
        self._pending_is_last = False
        self._close_task: asyncio.Future[None] | None = None

    def __aiter__(self) -> AsyncIterator[tuple[bytes, bool]]:
        return self

    async def __anext__(self) -> tuple[bytes, bool]:
        if self._closed or self._close_task is not None:
            raise StopAsyncIteration

        if self._first_pending:
            self._first_pending = False
            self._served = len(self._first_data)
            more_body = self._fp is not None and self._served < self._file_size
            if not more_body:
                self._finished = True
            return self._first_data, more_body

        if self._finished:
            if self._fp is not None and not self._fp.closed:
                await self.aclose()
            else:
                self._closed = True
            raise StopAsyncIteration

        if self._content_range is None:
            requested = min(self._block_size, self._file_size - self._served)
            is_last = self._served + requested >= self._file_size
            seek_to: int | None = None
        else:
            remain = self._content_range.content_length - self._served
            if self._fp is None or remain <= 0:
                self._finished = True
                raise StopAsyncIteration
            requested = min(self._block_size, remain)
            is_last = self._served + requested >= self._content_range.content_length
            seek_to = self._seek_to

        if self._pending_task is None:
            new_task = asyncio.ensure_future(
                _read_block_async(self._fp, requested, is_last, seek_to=seek_to)
            )
            self._pending_task = new_task
            self._pending_requested = requested
            self._pending_is_last = is_last
            self._seek_to = None

        pending_task = self._pending_task
        assert pending_task is not None
        try:
            data = await asyncio.shield(pending_task)
        except asyncio.CancelledError:
            raise
        except BaseException:
            self._pending_task = None
            self._finished = True
            raise

        self._pending_task = None
        self._served += len(data)
        if self._pending_is_last or len(data) < self._pending_requested:
            self._finished = True
        return data, not self._finished

    def _ensure_close_task(self) -> asyncio.Future[None]:
        if self._close_task is not None:
            return self._close_task

        async def _drain_and_close() -> None:
            pending_task = self._pending_task
            self._pending_task = None
            if pending_task is not None and not pending_task.done():
                try:
                    await pending_task
                except BaseException:
                    pass
            fp = self._fp
            if fp is not None and not fp.closed:
                try:
                    await _close_fp(fp)
                except Exception as e:
                    logger.warning(f"close file response stream failed: {e}")

        self._close_task = asyncio.ensure_future(_drain_and_close())
        return self._close_task

    async def aclose(self) -> None:
        self._closed = True
        close_task = self._ensure_close_task()
        cancelled = False
        while True:
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                cancelled = True
                continue
            else:
                break
        if cancelled:
            raise asyncio.CancelledError


def _dav_response_body_stream(
    probe: _FileProbe,
    file_size: int,
    content_range: DAVResponseContentRange | None = None,
    block_size: int = RESPONSE_DATA_BLOCK_SIZE,
) -> DAVResponseBodyStream:
    return _FileResponseBodyStream(probe, file_size, content_range, block_size)


class FileSystemProvider(DAVProvider):
    type = "fs"
    feature = DAVProviderFeature(
        content_range=True,
        home_dir=True,
    )

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.root_path = Path(self.uri[7:])

        if not self.root_path.exists():
            raise DAVExceptionProviderInitFailed(
                'Init FileSystemProvider failed, "{}" is not exists.'.format(
                    self.root_path
                )
            )

    def __repr__(self) -> str:
        if self.home_dir:
            return f"file://{self.root_path}/{{user name}}"
        else:
            return f"file://{self.root_path}"

    def _get_fs_path(self, path: DAVPath, username: str | None) -> Path:
        if self.home_dir and username:
            return self.root_path.joinpath(username, *path.parts)

        return self.root_path.joinpath(*path.parts)

    def _request_targets_reserved(self, request: DAVRequest) -> bool:
        # reserved files (the property sidecar and the upload temporary) —
        # and legacy pre-rename sidecars on disk — are shielded: any request
        # naming one is answered 404
        paths = [request.dist_src_path]
        dst_path = getattr(request, "dist_dst_path", None)
        if dst_path is not None:
            paths.append(dst_path)

        return any(
            _is_reserved_file(path.name)
            or path.name.endswith(DAV_RESERVED_FILE_SUFFIX_EXTENSION_LEGACY)
            for path in paths
        )

    async def _get_res_etag(self, request: DAVRequest) -> str:
        fs_path = self._get_fs_path(request.dist_src_path, request.user.username)
        stat_result = await aiofiles.os.stat(fs_path)
        return generate_etag(stat_result.st_size, stat_result.st_mtime)

    async def _parent_collection_exists(
        self, request: DAVRequest, parent_dist_path: DAVPath
    ) -> bool:
        fs_path = self._get_fs_path(parent_dist_path, request.username)
        try:
            stat_result = await aiofiles.os.stat(fs_path)
        except FileNotFoundError:
            return False
        return S_ISDIR(stat_result.st_mode)

    async def _lock_target_exists(
        self, request: DAVRequest, target_dist_path: DAVPath
    ) -> bool:
        fs_path = self._get_fs_path(target_dist_path, request.username)
        try:
            await aiofiles.os.stat(fs_path)
        except FileNotFoundError:
            return False
        return True

    async def _get_res_etag_from_res_dist_path(
        self, res_dist_path: DAVPath, username: str | None = None
    ) -> str:
        fs_path = self._get_fs_path(res_dist_path, username)
        stat_result = await aiofiles.os.stat(fs_path)
        return generate_etag(stat_result.st_size, stat_result.st_mtime)

    @staticmethod
    def _get_fs_properties_path(path: Path) -> Path:
        return path.parent.joinpath(f"{path.name}{DAV_RESERVED_FILE_SUFFIX_EXTENSION}")

    async def _create_dav_property_obj(
        self,
        request: DAVRequest,
        href_path: DAVPath,
        fs_path: Path,
        stat_result: os.stat_result,
        *,
        fetch_extra: bool = True,
    ) -> DAVProperty:
        is_collection = S_ISDIR(stat_result.st_mode)

        # basic
        if is_collection:
            basic_data = DAVPropertyBasicData(
                is_collection=is_collection,
                display_name=href_path.name,
                creation_date=DAVTime(stat_result.st_ctime),
                last_modified=DAVTime(stat_result.st_mtime),
            )

        else:
            content_type, content_encoding = guess_type(self.config, fs_path)
            if self.config.text_file_charset_detect.enable:
                charset = await detect_charset(fs_path, content_type)
                if charset is None:
                    charset = self.config.text_file_charset_detect.default
            else:
                charset = None

            basic_data = DAVPropertyBasicData(
                is_collection=is_collection,
                display_name=href_path.name,
                creation_date=DAVTime(stat_result.st_ctime),
                last_modified=DAVTime(stat_result.st_mtime),
                content_type="" if content_type is None else content_type,
                content_charset=charset,
                content_length=stat_result.st_size,
                content_encoding=content_encoding,
            )

        dav_property = DAVProperty(
            href_path=href_path, is_collection=is_collection, basic_data=basic_data
        )

        # extra
        # GET/HEAD pass fetch_extra=False: their responses carry basic data
        # only, so the sidecar probe would be discarded work
        if (
            not fetch_extra
            or self.ignore_property_extra
            or request.propfind_only_fetch_basic
        ):
            return dav_property

        # extra properties live in a sidecar file; a request for named
        # properties must report 404 for the missing ones even when no
        # sidecar exists yet
        properties_path = self._get_fs_properties_path(fs_path)
        extra_data: dict[DAVPropertyIdentity, str] = {}
        if await aiofiles.ospath.exists(properties_path):
            extra_data = await _load_extra_property(properties_path)
            dav_property.extra_data = extra_data

        s = set(request.propfind_extra_keys) - set(extra_data.keys())
        dav_property.extra_not_found = list(s)

        return dav_property

    async def _get_dav_property_d0(
        self, request: DAVRequest, href_path: DAVPath, fs_path: Path
    ) -> DAVProperty:
        stat_result = await aiofiles.os.stat(fs_path)

        return await self._create_dav_property_obj(
            request, href_path, fs_path, stat_result
        )

    async def _get_dav_property_d1_infinity(
        self,
        dav_properties: dict[DAVPath, DAVProperty],
        request: DAVRequest,
        href_path_base: DAVPath,
        fs_path_base: Path,
        infinity: bool,
        depth_limit: int = 99,  # TODO into config
    ) -> None:
        sub_dir_names: list[str] = list()
        dir_entry_iter = await aiofiles.os.scandir(fs_path_base)
        for dir_entry in dir_entry_iter:
            # reserved files (the property sidecar and the upload
            # temporary) and legacy sidecars
            # from before the .davext rename never surface as resources
            if _is_reserved_file(dir_entry.name) or dir_entry.name.endswith(
                DAV_RESERVED_FILE_SUFFIX_EXTENSION_LEGACY
            ):
                continue

            href_path = href_path_base.add_child(dir_entry.name)
            fs_path = fs_path_base.joinpath(dir_entry.name)
            dav_properties[href_path] = await self._create_dav_property_obj(
                request, href_path, fs_path, dir_entry.stat()
            )

            if dir_entry.is_dir() and infinity:
                sub_dir_names.append(dir_entry.name)

        dir_entry_iter.close()

        if not infinity and depth_limit <= 0:
            return

        for sub_dir_name in sub_dir_names:
            await self._get_dav_property_d1_infinity(
                dav_properties=dav_properties,
                request=request,
                href_path_base=href_path_base.add_child(sub_dir_name),
                fs_path_base=fs_path_base.joinpath(sub_dir_name),
                infinity=infinity,
                depth_limit=depth_limit - 1,
            )

        return

    async def _do_propfind(self, request: DAVRequest) -> dict[DAVPath, DAVProperty]:
        if self._request_targets_reserved(request):
            return dict()

        dav_properties: dict[DAVPath, DAVProperty] = dict()

        base_fs_path = self._get_fs_path(request.dist_src_path, request.user.username)
        if not await aiofiles.ospath.exists(base_fs_path):
            return dav_properties

        dav_properties[request.src_path] = await self._get_dav_property_d0(
            request, request.src_path, base_fs_path
        )

        if request.depth != DAVDepth.ZERO and await aiofiles.ospath.isdir(base_fs_path):
            # is not d0 and is dir
            await self._get_dav_property_d1_infinity(
                dav_properties=dav_properties,
                request=request,
                href_path_base=request.src_path,
                fs_path_base=base_fs_path,
                infinity=request.depth == DAVDepth.INFINITY,
            )

        return dav_properties

    async def _do_proppatch(self, request: DAVRequest) -> int:
        if self._request_targets_reserved(request):
            return 404

        if self.ignore_property_extra:
            return 207

        fs_path = self._get_fs_path(request.dist_src_path, request.user.username)
        properties_path = self._get_fs_properties_path(fs_path)
        if not await aiofiles.ospath.exists(fs_path):
            return 404

        success = await _update_extra_property(
            properties_path, request.proppatch_entries
        )
        if success:
            return 207

        return 409

    async def _do_mkcol(self, request: DAVRequest) -> int:
        if self._request_targets_reserved(request):
            return 404

        fs_path = self._get_fs_path(request.dist_src_path, request.user.username)

        try:
            await aiofiles.os.mkdir(fs_path)

        except FileExistsError:
            logger.debug(f"directory already exists: {fs_path}")
            return 405

        except FileNotFoundError:
            logger.debug(f"miss parent path: {fs_path.parent}")
            return 409

        return 201

    async def _do_get(self, request: DAVRequest) -> tuple[
        int,
        DAVPropertyBasicData | None,
        DAVResponseBodyStream | None,
        DAVResponseContentRange | None,
    ]:
        if self._request_targets_reserved(request):
            return 404, None, None, None

        fs_path = self._get_fs_path(request.dist_src_path, request.user.username)
        ranged = len(request.ranges) > 0

        # stat + open + first block read fused in ONE worker-thread hop
        probe = await _run_probe(fs_path, ranged, RESPONSE_DATA_BLOCK_SIZE)
        if probe.stat_result is None:
            # parity with the former exists() precheck: every OSError
            # (missing path, EACCES, EIO, ...) maps to 404
            return 404, None, None, None

        dav_property = await self._create_dav_property_obj(
            request, request.src_path, fs_path, probe.stat_result, fetch_extra=False
        )

        # target is dir ---
        if dav_property.is_collection:
            return 200, dav_property.basic_data, None, None

        # target is file ---
        file_size = dav_property.basic_data.content_length
        if not ranged:
            # plain GET: the probe already read the first block; a short
            # read proved EOF and the worker closed the fp
            return (
                200,
                dav_property.basic_data,
                _dav_response_body_stream(probe, file_size),
                None,
            )

        response_content_range = get_response_content_range(
            request_ranges=request.ranges,
            file_size=file_size,
        )
        if response_content_range is None:
            # Range is not satisfiable — the ranged probe opened the fp
            # already
            if probe.fp is not None:
                await _close_fp(probe.fp)
            # https://datatracker.ietf.org/doc/html/rfc7233#section-4.4
            return (416, dav_property.basic_data, None, None)

        if request.if_range and not request.if_range.match(
            etag=dav_property.basic_data.etag,
            last_modified=dav_property.basic_data.last_modified.http_date,
        ):
            # If-Range validator does not match: ignore Range,
            # response the entire file — the ranged probe left the fp
            # unread at offset 0, close it and re-probe as a plain GET
            # https://datatracker.ietf.org/doc/html/rfc7233#section-3.2
            if probe.fp is not None:
                await _close_fp(probe.fp)
            probe = await _run_probe(fs_path, False, RESPONSE_DATA_BLOCK_SIZE)
            return (
                200,
                dav_property.basic_data,
                _dav_response_body_stream(probe, file_size),
                None,
            )

        # --- response file in range
        return (
            206,
            dav_property.basic_data,
            _dav_response_body_stream(probe, file_size, response_content_range),
            response_content_range,
        )

    async def _do_head(
        self, request: DAVRequest
    ) -> tuple[int, DAVPropertyBasicData | None]:
        if self._request_targets_reserved(request):
            return 404, None

        fs_path = self._get_fs_path(request.dist_src_path, request.user.username)
        try:
            # TODO macOS 不区分大小写
            stat_result = await aiofiles.os.stat(fs_path)
        except OSError:
            return 404, None

        dav_property = await self._create_dav_property_obj(
            request, request.src_path, fs_path, stat_result, fetch_extra=False
        )
        return 200, dav_property.basic_data

    async def _fs_delete(self, path: DAVPath, username: str | None) -> int:
        fs_path = self._get_fs_path(path, username)
        properties_path = self._get_fs_properties_path(fs_path)
        if not await aiofiles.ospath.exists(fs_path):
            return 404

        if await aiofiles.ospath.isdir(fs_path):
            shutil.rmtree(fs_path)  # TODO aiofile
            try:
                await aiofiles.os.remove(properties_path)
            except FileNotFoundError:
                pass

        else:
            await aiofiles.os.remove(fs_path)
            try:
                await aiofiles.os.remove(properties_path)
            except FileNotFoundError:
                pass

        return 204

    async def _do_delete(self, request: DAVRequest) -> int:
        if request.dist_src_path.raw == "/":
            # RFC 4918 9.6.1: the root carries the whole URI mapping and MAY
            # be excluded from DELETE
            return 403

        if self._request_targets_reserved(request):
            return 404

        return await self._fs_delete(request.dist_src_path, request.user.username)

    async def _do_put(self, request: DAVRequest) -> int:
        if self._request_targets_reserved(request):
            return 404

        fs_path = self._get_fs_path(request.dist_src_path, request.user.username)

        # receive the first chunk before any filesystem work: an aborted
        # upload costs zero syscalls and no temp file ever exists
        request_data = cast(
            "HTTPRequestEvent | HTTPDisconnectEvent", await request.receive()
        )
        if request_data["type"] == "http.disconnect":
            return 400

        # precheck + O_EXCL temp + first chunk write fused in ONE
        # worker-thread hop; a single-chunk body finishes the whole PUT
        # in that hop (a short body never hits the per-chunk loop)
        first = request_data["body"]
        stream = await _run_put_start(fs_path, first, not request_data["more_body"])
        if stream.status is not None:
            return stream.status

        try:
            while True:
                # the http scope only ever yields these two event types
                request_data = cast(
                    "HTTPRequestEvent | HTTPDisconnectEvent", await request.receive()
                )
                if request_data["type"] == "http.disconnect":
                    # client went away mid-upload — persist nothing
                    await _discard_stream(stream)
                    return 400

                is_last = not request_data["more_body"]
                chunk = request_data["body"]
                if not chunk and not is_last:
                    # empty mid-stream event: nothing to write
                    continue

                status = await _put_stream_chunk_async(
                    fs_path,
                    stream.fd,
                    stream.tmp_path,
                    chunk,
                    is_last,
                    stream.target_exists,
                )
                if status is not None:
                    stream = _PutStream(status, -1, None, stream.target_exists)
                    return status

        finally:
            # task cancellation (or any unexpected exit): close the
            # descriptor and remove the partial temp — the disconnect
            # path above already discarded, the fd guard makes this a
            # no-op there
            if stream.fd >= 0:
                await _discard_stream(stream)

    @staticmethod
    def _copy_dir_depth0(
        src_path: Path, dst_path: Path, overwrite: bool = False
    ) -> bool:
        try:
            dst_path.mkdir(exist_ok=overwrite)  # TODO aiofile
            shutil.copystat(src_path, dst_path)  # TODO aiofile
        except (FileExistsError, FileNotFoundError):
            return False

        return True

    async def _copy_property_file(self, src_path: Path, des_path: Path) -> None:
        property_src_path = self._get_fs_properties_path(src_path)
        if not await aiofiles.ospath.exists(property_src_path):
            return

        property_des_path = self._get_fs_properties_path(des_path)
        if await aiofiles.ospath.exists(property_des_path):
            await aiofiles.os.remove(property_des_path)

        shutil.copy2(property_src_path, property_des_path)  # TODO: aiofiles
        return

    async def _do_copy(self, request: DAVRequest) -> int:
        if self._request_targets_reserved(request):
            return 404

        def success_return(dst_existed: bool) -> int:
            # RFC 4918 9.8.4: 201 for a new resource, 204 when an existing
            # one was overwritten
            if request.overwrite and dst_existed:
                return 204
            else:
                return 201

        # check src_path
        src_fs_path = self._get_fs_path(request.dist_src_path, request.user.username)
        if not await aiofiles.ospath.exists(src_fs_path):
            return 404

        # check dst_path
        dst_fs_path = self._get_fs_path(request.dist_dst_path, request.user.username)
        if not await aiofiles.ospath.exists(dst_fs_path.parent):
            return 409
        dst_existed = await aiofiles.ospath.exists(dst_fs_path)
        if not request.overwrite and dst_existed:
            return 412

        # below ---
        # overwrite or not dst_fs_path.exists()

        # copy file
        if not await aiofiles.ospath.isdir(src_fs_path):
            shutil.copy2(src_fs_path, dst_fs_path)  # TODO aiofile
            await self._copy_property_file(src_fs_path, dst_fs_path)
            return success_return(dst_existed)

        # copy dir
        if request.depth != DAVDepth.ZERO:  # TODO .d1 .infinity
            # TODO aiofile
            shutil.copytree(
                src_fs_path,
                dst_fs_path,
                dirs_exist_ok=request.overwrite,
                # the upload temporary does not travel with copies
                ignore=shutil.ignore_patterns(f"*{DAV_RESERVED_FILE_SUFFIX_TEMPORARY}"),
            )
            await self._copy_property_file(src_fs_path, dst_fs_path)
            return success_return(dst_existed)

        if self._copy_dir_depth0(src_fs_path, dst_fs_path, request.overwrite):
            await self._copy_property_file(src_fs_path, dst_fs_path)
            return success_return(dst_existed)

        return 412  # pragma: no cover  # the gates above already 412 this

    async def _move_property_file(self, src_path: Path, des_path: Path) -> None:
        property_src_path = self._get_fs_properties_path(src_path)
        if not await aiofiles.ospath.exists(property_src_path):
            return

        property_des_path = self._get_fs_properties_path(des_path)
        if await aiofiles.ospath.exists(property_des_path):
            await aiofiles.os.remove(property_des_path)

        await aiofiles.os.rename(property_src_path, property_des_path)
        return

    async def _do_move(self, request: DAVRequest) -> int:
        if self._request_targets_reserved(request):
            return 404

        def success_return(dst_existed: bool) -> int:
            # RFC 4918 9.9.4: 201 for a new resource, 204 when an existing
            # one was overwritten
            if request.overwrite and dst_existed:
                return 204
            else:
                return 201

        # https://tools.ietf.org/html/rfc4918#page-58
        # If a resource exists at the destination and the Overwrite header is
        #    "T", then prior to performing the move, the server MUST perform a
        #    DELETE with "Depth: infinity" on the destination resource
        # if overwrite:
        #     self._fs_delete(dst_path)

        src_fs_path = self._get_fs_path(request.dist_src_path, request.user.username)
        dst_fs_path = self._get_fs_path(request.dist_dst_path, request.user.username)
        src_exists = await aiofiles.ospath.exists(src_fs_path)
        # src_is_dir = await aiofiles.ospath.isdir(src_fs_path)
        dst_exists = await aiofiles.ospath.exists(dst_fs_path)
        dst_is_dir = await aiofiles.ospath.isdir(dst_fs_path)

        # check src_path
        if not src_exists:
            return 404

        # check dst_path
        if not await aiofiles.ospath.exists(dst_fs_path.parent):
            return 409
        if not request.overwrite and dst_exists:
            return 412

        # below ---
        # overwrite is True or dst_absolute_path.exists() is False

        # move it
        # if not overwrite and dst_exists and (src_is_dir != dst_is_dir):
        #     return 999

        if dst_exists:
            if dst_is_dir:
                # It's not a MERGE
                shutil.rmtree(dst_fs_path)  # TODO aiofile
            else:
                await aiofiles.os.remove(dst_fs_path)

        await aiofiles.os.rename(src_fs_path, dst_fs_path)
        await self._move_property_file(src_fs_path, dst_fs_path)
        return success_return(dst_exists)
