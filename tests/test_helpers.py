import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest
from asgiref.typing import ASGIReceiveEvent
from icecream import ic
from pytest_mock import MockerFixture

import asgi_webdav.helpers as helpers_module
from asgi_webdav.config import get_global_config
from asgi_webdav.constants import AppEntryParameters
from asgi_webdav.helpers import (
    CHARSET_DETECT_SAMPLE_BYTES,
    detect_charset,
    detect_charset_sync,
    get_str_from_first_brackets,
    get_timezone,
    guess_type,
    guess_type_from_mappings,
    is_browser_user_agent,
    receive_all_data_in_one_call,
    run_bounded_executor,
)
from asgi_webdav.property.xml import get_dict_from_xml
from asgi_webdav.response.common import merge_vary_value

from .kits.common import (
    CLIENT_UA_CHROME,
    CLIENT_UA_FIREFOX,
    CLIENT_UA_MACOS_FINDER,
    CLIENT_UA_SAFARI,
    CLIENT_UA_WINDOWS_EXPLORER,
)


class _ScriptedReceive:
    """Yield scripted ASGI receive events in order."""

    def __init__(self, *events: ASGIReceiveEvent) -> None:
        self.events = list(events)

    async def __call__(self) -> ASGIReceiveEvent:
        return self.events.pop(0)


async def test_receive_all_data_in_one_call_chunks() -> None:
    receive = _ScriptedReceive(
        {"type": "http.request", "body": b"abc", "more_body": True},
        {"type": "http.request", "body": b"def", "more_body": False},
    )
    assert await receive_all_data_in_one_call(receive) == b"abcdef"


async def test_receive_all_data_in_one_call_disconnect() -> None:
    receive = _ScriptedReceive(
        {"type": "http.request", "body": b"abc", "more_body": True},
        {"type": "http.disconnect"},
    )
    assert await receive_all_data_in_one_call(receive) is None


def test_guess_type() -> None:
    config = get_global_config()
    config.update_from_app_args_and_env_and_default_value(AppEntryParameters())

    content_type, encoding = guess_type(config, "README")
    assert isinstance(content_type, str)

    content_type, encoding = guess_type(config, "test.md")
    assert isinstance(content_type, str)

    content_type, encoding = guess_type(config, "../BuildDocker.sh")
    assert isinstance(content_type, str)


detect_charset_filename_template = "tests/test_zone/charset-{}.txt"
detect_charset_target_encoding_list = ["utf-8", "gb2312", "gbk", "gb18030"]
detect_charset_content = {
    "utf-8": "只有民族的，才是世界的。",
    "ascii": "Only the nation's is the world's.",
}


def detect_charset_init() -> None:
    for encoding, content in detect_charset_content.items():
        filename = detect_charset_filename_template.format(encoding)
        with open(filename, "w", encoding=encoding) as fp:
            fp.write(content)
            fp.close()

    return


@pytest.mark.asyncio
async def test_detect_charset(tmp_path: Path) -> None:
    for encoding, content in detect_charset_content.items():
        file_path = tmp_path / f"charset-{encoding}.txt"
        file_path.write_text(content, encoding=encoding)

    charset = await detect_charset(tmp_path / "charset-utf-8.txt", None)
    assert charset is None

    charset = await detect_charset(tmp_path / "charset-utf-8.txt", "bad/xxx")
    assert charset is None

    # TODO
    # for encoding in detect_charset_content.keys():
    #     print("current encoding: {}".format(encoding))
    #     charset = await detect_charset(
    #         Path(detect_charset_filename_template.format(encoding)), text_charset
    #     )
    #     assert charset == encoding


def test_is_browser_user_agent() -> None:
    browser_user_agent_data = [
        CLIENT_UA_FIREFOX,
        CLIENT_UA_SAFARI,
        CLIENT_UA_CHROME,
    ]

    browser_user_agent_data_bytes = [
        CLIENT_UA_FIREFOX.encode(),
        CLIENT_UA_SAFARI.encode(),
        CLIENT_UA_CHROME.encode(),
    ]
    other_user_agent_data = [
        None,
        b"",
        CLIENT_UA_MACOS_FINDER,
        CLIENT_UA_WINDOWS_EXPLORER,
    ]

    for user_agent in browser_user_agent_data:
        assert is_browser_user_agent(user_agent)

    for user_agent_bytes in browser_user_agent_data_bytes:
        assert is_browser_user_agent(user_agent_bytes)

    for user_agent_other in other_user_agent_data:
        assert not is_browser_user_agent(user_agent_other)


def test_get_dav_property_data_from_xml() -> None:
    # all good
    assert get_dict_from_xml(
        data=b'<?xml version="1.0" encoding="utf-8" ?>\n<D:propertyupdate xmlns:D="DAV:"><D:set><D:prop><random xmlns="http://webdav.org/neon/litmus/">foobar</random></D:prop></D:set>\n</D:propertyupdate>\n',
        propert_type="propertyupdate",
    ) == {
        "@xmlns": {"D": "DAV:"},
        "DAV::set": {
            "DAV::prop": {
                "http://webdav.org/neon/litmus/:random": {
                    "@xmlns": {"": "http://webdav.org/neon/litmus/"},
                    "#text": "foobar",
                }
            }
        },
    }

    # bad
    assert get_dict_from_xml(data=b"", propert_type="propertyupdate") == {}

    assert (
        get_dict_from_xml(
            data=b'<?xml version="1.0" encoding="utf-8" ?>\n<D:propertyupdate xmlns:D="DAV:"><D:set><D:prop><random xmlns="http://webdav.org/neon/litmus/">foobar</random></D:prop></D:set>\n</D:propertyupdate>\n',
            propert_type="bad",
        )
        == {}
    )


def test_get_timezone(mocker: MockerFixture) -> None:
    # normal
    mocker.patch("asgi_webdav.helpers.getenv", return_value="Asia/Shanghai")
    timezone = get_timezone()
    ic(timezone)
    assert timezone.key == "Asia/Shanghai"

    # empty
    mocker.patch("asgi_webdav.helpers.getenv", return_value=None)
    timezone = get_timezone()
    ic(timezone)
    assert timezone.key == "UTC"

    # invalid
    mocker.patch("asgi_webdav.helpers.getenv", return_value="Invalid/TimeZone")
    timezone = get_timezone()
    ic(timezone)
    assert timezone.key == "UTC"


def test_get_str_from_first_brackets() -> None:
    assert get_str_from_first_brackets("a[b]c", "[", "]") == "b"
    assert get_str_from_first_brackets("a<b>c", "<", ">") == "b"

    # cannot found
    assert get_str_from_first_brackets("a<bc", "<", ">") is None


def test_merge_vary_value_dedupes_and_handles_empty() -> None:
    assert merge_vary_value(None, b"Accept-Encoding") == b"Accept-Encoding"
    assert merge_vary_value(b"", b"Accept-Encoding") == b"Accept-Encoding"
    assert merge_vary_value(b"  , ", b"Accept-Encoding") == b"Accept-Encoding"
    original = b"Origin, accept-encoding"
    assert merge_vary_value(original, b"Accept-Encoding") == original
    assert merge_vary_value(b"*", b"Origin") == b"*"
    assert merge_vary_value(b"Origin", b"Accept-Encoding") == b"Origin, Accept-Encoding"


def test_detect_charset_sync_and_sampling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "text.txt"
    target.write_text("hello text " * 1000, encoding="utf-8")
    assert detect_charset_sync("not-a-path", "text/plain") is None
    assert detect_charset_sync(target, None) is None
    assert detect_charset_sync(target, "application/octet-stream") is None
    assert detect_charset_sync(target, "text/plain") is not None

    target.write_bytes(b"a" * (CHARSET_DETECT_SAMPLE_BYTES + 100))
    fed: list[int] = []

    class FakeDetector:
        done = False
        result = {"confidence": 0.9, "encoding": "utf-8"}

        def feed(self, chunk: bytes) -> None:
            fed.append(len(chunk))

        def close(self) -> None:
            return None

    monkeypatch.setattr(helpers_module, "UniversalDetector", FakeDetector)
    assert detect_charset_sync(target, "text/plain") == "utf-8"
    assert sum(fed) == CHARSET_DETECT_SAMPLE_BYTES


def test_guess_type_from_mappings(tmp_path: Path) -> None:
    path = tmp_path / "file.custom"
    assert guess_type_from_mappings(
        path,
        enable=True,
        filename_mapping={},
        suffix_mapping={".custom": "text/custom"},
    ) == ("text/custom", None)
    assert (
        guess_type_from_mappings(
            path,
            enable=False,
            filename_mapping={},
            suffix_mapping={".custom": "text/custom"},
        )[0]
        is None
    )


@pytest.mark.asyncio
async def test_run_bounded_executor_success_and_error() -> None:
    assert await run_bounded_executor(lambda: 42) == 42

    def boom() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError):
        await run_bounded_executor(boom)
    assert await run_bounded_executor(lambda: "ok") == "ok"


@pytest.mark.asyncio
async def test_run_bounded_executor_cancel_releases_after_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(helpers_module, "PROPFIND_SHARD_CONCURRENCY", 1)
    helpers_module._admissions.clear()
    started = threading.Event()
    release = threading.Event()

    def blocking() -> str:
        started.set()
        release.wait(5)
        return "first"

    task = asyncio.create_task(run_bounded_executor(blocking))
    await asyncio.get_running_loop().run_in_executor(None, started.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    ran: list[str] = []

    def record() -> str:
        ran.append("ran")
        return "second"

    async def second() -> str:
        return await run_bounded_executor(record)

    second_task = asyncio.create_task(second())
    await asyncio.sleep(0.05)
    assert ran == []
    release.set()
    assert await second_task == "second"
    assert ran == ["ran"]


@pytest.mark.asyncio
async def test_loop_admission_cancel_paths() -> None:
    admission = helpers_module._LoopAdmission(1)
    await admission.acquire()

    task = asyncio.create_task(admission.acquire())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    admission.release()
    assert admission.active == 0

    await admission.acquire()
    task = asyncio.create_task(admission.acquire())
    await asyncio.sleep(0)
    admission.release()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert admission.active == 0


@pytest.mark.asyncio
async def test_loop_admission_release_skips_done_waiter() -> None:
    admission = helpers_module._LoopAdmission(1)
    await admission.acquire()
    cancelled = asyncio.get_running_loop().create_future()
    cancelled.cancel()
    admission.waiters.append(cancelled)

    admission.release()

    assert admission.active == 0
    assert list(admission.waiters) == []


@pytest.mark.asyncio
async def test_run_bounded_executor_cancelled_after_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helpers_module._admissions.clear()
    loop = asyncio.get_running_loop()
    cancelled = loop.create_future()
    cancelled.cancel()
    ran: list[str] = []

    def executor_started(executor: Any, function: Any) -> Any:
        ran.append(function())
        return cancelled

    monkeypatch.setattr(loop, "run_in_executor", executor_started)
    with pytest.raises(asyncio.CancelledError):
        await run_bounded_executor(lambda: "started")
    await asyncio.sleep(0.01)

    assert ran == ["started"]
    assert helpers_module._admissions[loop].active == 0


@pytest.mark.asyncio
async def test_run_bounded_executor_cancelled_before_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helpers_module._admissions.clear()
    loop = asyncio.get_running_loop()
    cancelled = loop.create_future()
    cancelled.cancel()
    monkeypatch.setattr(loop, "run_in_executor", lambda executor, function: cancelled)
    with pytest.raises(asyncio.CancelledError):
        await run_bounded_executor(lambda: 1)
    await asyncio.sleep(0.01)
    assert helpers_module._admissions[loop].active == 0


def test_detect_charset_sync_done_and_low_confidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "large.txt"
    target.write_bytes(b"a" * (CHARSET_DETECT_SAMPLE_BYTES + 10))
    fed: list[int] = []

    class DoneDetector:
        done = False
        result = {"confidence": 0.9, "encoding": "utf-8"}

        def feed(self, chunk: bytes) -> None:
            fed.append(len(chunk))
            self.done = True

        def close(self) -> None:
            return None

    monkeypatch.setattr(helpers_module, "UniversalDetector", DoneDetector)
    assert detect_charset_sync(target, "text/plain") == "utf-8"
    assert len(fed) == 1

    class LowConfidenceDetector(DoneDetector):
        result = {"confidence": 0.1, "encoding": "utf-8"}

        def feed(self, chunk: bytes) -> None:
            fed.append(len(chunk))

    monkeypatch.setattr(helpers_module, "UniversalDetector", LowConfidenceDetector)
    assert detect_charset_sync(target, "text/plain") is None


@pytest.mark.asyncio
async def test_run_bounded_executor_submit_failure_and_double_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helpers_module._admissions.clear()
    loop = asyncio.get_running_loop()

    def failing_executor(executor: Any, function: Any) -> Any:
        raise RuntimeError("executor unavailable")

    monkeypatch.setattr(loop, "run_in_executor", failing_executor)
    with pytest.raises(RuntimeError):
        await run_bounded_executor(lambda: 1)
    await asyncio.sleep(0.01)
    assert helpers_module._admissions[loop].active == 0

    helpers_module._admissions.clear()
    captured: list[Any] = []
    cancelled = loop.create_future()
    cancelled.cancel()

    def capture_executor(executor: Any, function: Any) -> Any:
        captured.append(function)
        return cancelled

    monkeypatch.setattr(loop, "run_in_executor", capture_executor)
    with pytest.raises(asyncio.CancelledError):
        await run_bounded_executor(lambda: "late")
    await asyncio.sleep(0.01)
    assert captured
    assert captured[0]() == "late"
