from __future__ import annotations

import asyncio
import hashlib
import re
import sys
import threading
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from logging import getLogger
from os import getenv
from pathlib import Path
from typing import Any, TypeVar, cast
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# https://docs.python.org/zh-cn/3/library/mimetypes.html#mimetypes.guess_type
# Deprecated since version 3.13: Passing a file path instead of URL is soft deprecated. Use guess_file_type() for this.
if sys.version_info >= (3, 13):
    from mimetypes import (
        guess_file_type as mimetypes_guess_file_type,  # pragma: no cover
    )

else:
    from mimetypes import guess_type as mimetypes_guess_file_type  # pragma: no cover

import aiofiles
import aiofiles.os
from asgiref.typing import (
    ASGIReceiveCallable,
    HTTPDisconnectEvent,
    HTTPRequestEvent,
)
from chardet import UniversalDetector

from asgi_webdav._compat import deprecated_getattr as _deprecated_getattr
from asgi_webdav.config import Config

logger = getLogger(__name__)

PROPFIND_FANOUT_THRESHOLD = 128
PROPFIND_SHARD_CONCURRENCY = 4
PROPFIND_RENDER_OFFLOAD_THRESHOLD = 128

_T = TypeVar("_T")


@dataclass(slots=True)
class _LoopAdmission:
    limit: int
    active: int = 0
    waiters: deque[asyncio.Future[None]] = field(default_factory=deque)

    async def acquire(self) -> None:
        if self.active < self.limit and not self.waiters:
            self.active += 1
            return

        waiter = asyncio.get_running_loop().create_future()
        self.waiters.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                self.release()
            else:
                with suppress(ValueError):
                    self.waiters.remove(waiter)
            raise

    def release(self) -> None:
        while self.waiters:
            waiter = self.waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return
        self.active -= 1


@dataclass(frozen=True, slots=True)
class _ExecutorSubmissionState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    started: threading.Event = field(default_factory=threading.Event)
    released: threading.Event = field(default_factory=threading.Event)

    def mark_started(self) -> None:
        with self.lock:
            self.started.set()

    def release_once(
        self,
        loop: asyncio.AbstractEventLoop,
        admission: _LoopAdmission,
    ) -> None:
        with self.lock:
            if self.released.is_set():
                return
            self.released.set()
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(admission.release)


_admissions: WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopAdmission] = (
    WeakKeyDictionary()
)


async def run_bounded_executor(function: Callable[[], _T]) -> _T:
    """Run ``function`` on the loop default executor under a shared budget.

    Slots are released only after the worker finishes, including when the
    awaiting task is cancelled; cancellation discards the result.
    """
    loop = asyncio.get_running_loop()
    admission = _admissions.get(loop)
    if admission is None:
        admission = _LoopAdmission(PROPFIND_SHARD_CONCURRENCY)
        _admissions[loop] = admission

    await admission.acquire()
    state = _ExecutorSubmissionState()

    def wrapped() -> _T:
        state.mark_started()
        try:
            return function()
        finally:
            state.release_once(loop, admission)

    try:
        future = loop.run_in_executor(None, wrapped)
    except BaseException:
        state.release_once(loop, admission)
        raise

    def on_done(done: asyncio.Future[_T]) -> None:
        if done.cancelled():
            if not state.started.is_set():
                state.release_once(loop, admission)
            return
        with suppress(BaseException):
            done.exception()

    future.add_done_callback(on_done)
    return await asyncio.shield(future)


async def receive_all_data_in_one_call(receive: ASGIReceiveCallable) -> bytes | None:
    """Read the whole request body; None when the client disconnected."""
    chunks: list[bytes] = []
    more_body = True
    while more_body:
        # the http scope only ever yields these two event types
        request_data = cast("HTTPRequestEvent | HTTPDisconnectEvent", await receive())
        if request_data["type"] == "http.disconnect":
            return None

        chunks.append(request_data["body"])
        more_body = request_data["more_body"]

    return b"".join(chunks)


def generate_etag(f_size: int, f_modify_time: float) -> str:
    """
    https://tools.ietf.org/html/rfc7232#section-2.3 ETag
    https://developer.mozilla.org/zh-CN/docs/Web/HTTP/Headers/ETag
    """
    return 'W/"{}"'.format(hashlib.md5(f"{f_size}{f_modify_time}".encode()).hexdigest())


def is_etag(etag: str) -> bool:
    return re.match(r'W/"[a-f0-9]{32}"', etag) is not None


def guess_type_from_mappings(
    file: Path,
    *,
    enable: bool,
    filename_mapping: Mapping[str, str],
    suffix_mapping: Mapping[str, str],
) -> tuple[str | None, str | None]:
    content_encoding = None

    if enable:
        # extension guess
        content_type = filename_mapping.get(file.name)
        if content_type:
            return content_type, content_encoding

        content_type = suffix_mapping.get(file.suffix)
        if content_type:
            return content_type, content_encoding

    # basic guess
    content_type, content_encoding = mimetypes_guess_file_type(file, strict=False)
    return content_type, content_encoding


def guess_type(config: Config, file: str | Path) -> tuple[str | None, str | None]:
    """
    https://tools.ietf.org/html/rfc6838
    https://developer.mozilla.org/zh-CN/docs/Web/HTTP/Basics_of_HTTP/MIME_types
    https://www.iana.org/assignments/media-types/media-types.xhtml
    """

    if isinstance(file, str):
        file = Path(file)

    elif not isinstance(file, Path):
        raise  # TODO

    extension = config.guess_type_extension
    return guess_type_from_mappings(
        file,
        enable=extension.enable,
        filename_mapping=extension.filename_mapping,
        suffix_mapping=extension.suffix_mapping,
    )


CHARSET_DETECT_SAMPLE_BYTES = 64 * 1024


def detect_charset_sync(file: str | Path, content_type: str | None) -> str | None:
    """
    https://docs.python.org/3/library/codecs.html
    """
    if isinstance(file, str):
        return None

    if content_type is None or not content_type.startswith("text/"):
        return None

    detector = UniversalDetector()
    remaining = CHARSET_DETECT_SAMPLE_BYTES
    with file.open("rb") as fp:
        while remaining > 0:
            chunk = fp.read(min(CHARSET_DETECT_SAMPLE_BYTES, remaining))
            if not chunk:
                break
            detector.feed(chunk)
            remaining -= len(chunk)
            if detector.done:
                break

    detector.close()
    if detector.result.get("confidence") >= 0.6:
        return detector.result.get("encoding")

    return None


async def detect_charset(file: str | Path, content_type: str | None) -> str | None:
    """
    https://docs.python.org/3/library/codecs.html
    """
    return await aiofiles.os.wrap(detect_charset_sync)(file, content_type)


USER_AGENT_PATTERN = r"firefox|chrome|safari"


def is_browser_user_agent(user_agent: str | bytes | None) -> bool:
    match user_agent:
        case None:
            return False
        case str():
            if re.search(USER_AGENT_PATTERN, user_agent.lower()) is None:
                return False
        case bytes():
            if re.search(USER_AGENT_PATTERN, user_agent.decode().lower()) is None:
                return False

    return True


def get_timezone() -> ZoneInfo:
    # TODO: support get zone info from config, maybe?
    env_value = getenv("TZ")
    if env_value is None:
        env_value = "UTC"
        logger.info("get timezone from env failed, set default timezone: UTC")

    try:
        timezone = ZoneInfo(env_value)

    except ZoneInfoNotFoundError:
        logger.error(f"get invalid timezone from env: {env_value}")
        timezone = ZoneInfo("UTC")

    return timezone


def get_str_from_first_brackets(input: str, start: str, end: str) -> str | None:
    begin_index = input.find(start)
    end_index = input.find(end)

    if begin_index == -1 or end_index == -1:
        return None

    return input[begin_index + 1 : end_index]


_XML_COMPAT_NAMES = frozenset({"get_dict_from_xml", "get_xml_from_dict"})


def __getattr__(name: str) -> Any:
    return _deprecated_getattr(
        __name__,
        name,
        _XML_COMPAT_NAMES,
        "asgi_webdav.property.xml",
        "v2.5.0",
    )
