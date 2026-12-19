from pathlib import Path

import pytest
from asgiref.typing import ASGIReceiveEvent
from icecream import ic
from pytest_mock import MockerFixture

from asgi_webdav.config import get_global_config
from asgi_webdav.constants import AppEntryParameters
from asgi_webdav.helpers import (
    detect_charset,
    get_str_from_first_brackets,
    get_timezone,
    guess_type,
    is_browser_user_agent,
    receive_all_data_in_one_call,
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
