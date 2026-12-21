import asyncio
import logging
import re

import pytest

from asgi_webdav.config import Config, generate_config_from_dict
from asgi_webdav.constants import (
    CLIENT_USER_AGENT_RE_CHROME,
    CLIENT_USER_AGENT_RE_FIREFOX,
    CLIENT_USER_AGENT_RE_MACOS_FINDER,
    CLIENT_USER_AGENT_RE_SAFARI,
    CLIENT_USER_AGENT_RE_WINDOWS_EXPLORER,
    HIDE_FILE_IN_DIR_RULE_ASGI_WEBDAV,
    HIDE_FILE_IN_DIR_RULE_MACOS,
)
from asgi_webdav.response import DAVHideFileInDir

from .kits.common import (
    CLIENT_UA_CHROME,
    CLIENT_UA_FIREFOX,
    CLIENT_UA_MACOS_FINDER,
    CLIENT_UA_SAFARI,
    CLIENT_UA_WINDOWS_EXPLORER,
)


def test_user_agent_regex() -> None:
    data = {
        CLIENT_UA_FIREFOX: CLIENT_USER_AGENT_RE_FIREFOX,
        CLIENT_UA_SAFARI: CLIENT_USER_AGENT_RE_SAFARI,
        CLIENT_UA_CHROME: CLIENT_USER_AGENT_RE_CHROME,
        CLIENT_UA_MACOS_FINDER: CLIENT_USER_AGENT_RE_MACOS_FINDER,
        CLIENT_UA_WINDOWS_EXPLORER: CLIENT_USER_AGENT_RE_WINDOWS_EXPLORER,
    }

    for ua in data.keys():
        for regex in data.values():
            print(regex, ua)
            if data[ua] == regex:
                assert re.match(regex, ua) is not None

            else:
                assert re.match(regex, ua) is None


def test_hide_file_in_dir_rule() -> None:
    assert re.match(HIDE_FILE_IN_DIR_RULE_ASGI_WEBDAV, "aa.davext") is not None
    assert re.match(HIDE_FILE_IN_DIR_RULE_ASGI_WEBDAV, ".WebDAV") is None

    assert re.match(HIDE_FILE_IN_DIR_RULE_MACOS, "._file") is not None
    assert re.match(HIDE_FILE_IN_DIR_RULE_MACOS, "._") is None


@pytest.mark.asyncio
async def test_hide_file_in_dir_default_rules() -> None:
    hide_file_in_dir = DAVHideFileInDir(Config())

    # Common
    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_MACOS_FINDER, "aa.davext"
    )
    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_WINDOWS_EXPLORER, "aa.davext"
    )

    # hit skipped ua in cache
    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_FIREFOX, "aa.davext"
    )
    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_FIREFOX, "aa.davext"
    )

    # macOS
    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_MACOS_FINDER, "Thumbs.db"
    )

    # Windows
    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_WINDOWS_EXPLORER, ".DS_Store"
    )
    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_WINDOWS_EXPLORER, "._test"
    )

    # Synology
    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_MACOS_FINDER, "#recycle"
    )
    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_WINDOWS_EXPLORER, "@eaDir"
    )


@pytest.mark.asyncio
async def test_hide_file_in_dir_disable_default_rules() -> None:
    config = generate_config_from_dict(
        {
            "hide_file_in_dir": {"enable_default_rules": False},
        }
    )
    hide_file_in_dir = DAVHideFileInDir(config)
    assert not await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_MACOS_FINDER, "aa.davext"
    )
    assert not await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_MACOS_FINDER, "Thumbs.db"
    )


@pytest.mark.asyncio
async def test_hide_file_in_dir_disable_all() -> None:
    config = generate_config_from_dict(
        {
            "hide_file_in_dir": {"enable": False},
        }
    )
    hide_file_in_dir = DAVHideFileInDir(config)
    assert not await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_MACOS_FINDER, "aa.davext"
    )
    assert not await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_MACOS_FINDER, "Thumbs.db"
    )


@pytest.mark.asyncio
async def test_hide_file_in_dir_user_rules() -> None:
    config = generate_config_from_dict(
        {
            "hide_file_in_dir": {
                "user_rules": {"": r".+\.hide$", "AnOtherClient": r"^hide.*"}
            },
        }
    )
    hide_file_in_dir = DAVHideFileInDir(config)

    assert await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_MACOS_FINDER, "file.hide"
    )
    assert not await hide_file_in_dir.is_match_hide_file_in_dir(
        CLIENT_UA_MACOS_FINDER, "file.display"
    )


def test_merge_rules_with_none_rules_a() -> None:
    # a None rule is replaced, a set rule is extended
    assert DAVHideFileInDir._merge_rules(None, "b") == "b"
    assert DAVHideFileInDir._merge_rules("a", "b") == "a|b"


@pytest.mark.asyncio
async def test_hide_resolve_rule_cache_and_debug_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hide_file_in_dir = DAVHideFileInDir(Config())
    assert hide_file_in_dir.get_rule_by_client_user_agent(CLIENT_UA_FIREFOX)
    assert hide_file_in_dir.get_rule_by_client_user_agent("unknown-agent")

    no_rules = DAVHideFileInDir(
        generate_config_from_dict({"hide_file_in_dir": {"enable_default_rules": False}})
    )
    assert no_rules.get_rule_by_client_user_agent("unknown-agent") is None

    pattern = await hide_file_in_dir.resolve_rule(CLIENT_UA_FIREFOX)
    assert pattern is not None
    assert await hide_file_in_dir.resolve_rule(CLIENT_UA_FIREFOX) is pattern

    # second check inside the lock: a cache entry written while waiting
    other = DAVHideFileInDir(Config())
    await other._ua_to_rule_mapping_lock.acquire()
    task = asyncio.create_task(other.resolve_rule("waiting-agent"))
    await asyncio.sleep(0)
    other._ua_to_rule_mapping["waiting-agent"] = re.compile(r".*\.hide$")
    other._ua_to_rule_mapping_lock.release()
    assert (await task).pattern == r".*\.hide$"  # type: ignore[union-attr]

    with caplog.at_level(logging.DEBUG):
        assert DAVHideFileInDir.is_match_file_name(r".*\.hide$", "file.hide")
        assert not DAVHideFileInDir.is_match_file_name(
            re.compile(r".*\.hide$"), "file.txt"
        )
        assert DAVHideFileInDir.is_match_file_name(r".*\.hide$", "other.hide")


def test_hide_debug_logging_when_logger_enabled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hide_logger = logging.getLogger("asgi_webdav.response.hide")
    original_level = hide_logger.level
    hide_logger.setLevel(logging.DEBUG)
    try:
        with caplog.at_level(logging.DEBUG, logger=hide_logger.name):
            assert DAVHideFileInDir.is_match_file_name(r".*\.hide$", "file.hide")
    finally:
        hide_logger.setLevel(original_level)

    assert "Rule:.*\\.hide$" in caplog.text
    assert "hide it" in caplog.text


@pytest.mark.asyncio
async def test_hide_rules_precompile_ua_and_file_patterns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = generate_config_from_dict(
        {
            "hide_file_in_dir": {
                "enable_default_rules": False,
                "user_rules": {
                    "": r".*\.hide$",
                    r"^CustomClient/": r"^custom.*",
                },
            }
        }
    )
    hide_file_in_dir = DAVHideFileInDir(config)

    assert hide_file_in_dir._compiled_rules
    for rule in hide_file_in_dir._compiled_rules:
        assert isinstance(rule.ua_pattern, re.Pattern)
        assert isinstance(rule.file_pattern, re.Pattern)
        assert isinstance(rule.raw_rule, str)
    assert isinstance(hide_file_in_dir._compiled_basic_rule, re.Pattern)

    def fail_re_match(*args: object, **kwargs: object) -> None:
        raise AssertionError("UA matching must use precompiled patterns")

    monkeypatch.setattr(re, "match", fail_re_match)
    assert hide_file_in_dir.get_rule_by_client_user_agent("CustomClient/1")
    assert hide_file_in_dir.get_rule_by_client_user_agent("unknown-agent")
    custom_pattern = await hide_file_in_dir.resolve_rule("CustomClient/1")
    assert custom_pattern is not None
    assert custom_pattern.pattern == r".*\.hide$|^custom.*"
    basic_pattern = await hide_file_in_dir.resolve_rule("unknown-agent")
    assert basic_pattern is not None
    assert basic_pattern.pattern == r".*\.hide$"
