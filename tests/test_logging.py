from __future__ import annotations

import io
import logging
import re
import sys
import time
from types import TracebackType
from typing import cast

import click
import pytest

import asgi_webdav.logging as logging_module
from asgi_webdav.config import Config, generate_config_from_dict
from asgi_webdav.constants import LoggingLevel
from asgi_webdav.logging import (
    ADMIN_LOG_FORMAT,
    RECENT_LOG_MESSAGES_MAXLEN,
    AdminLogHandler,
    LogEntry,
    LogFormatter,
    clear_recent_log_messages,
    configure_logging,
    get_recent_log_messages,
)
from tests.kits.common import MANAGED_LOGGER_NAMES

LOGGER_NAME = "asgi_webdav"
TEST_LOGGER_NAME = "asgi_webdav.test"
LOG_MESSAGE = "hello log"
LOG_MESSAGE_WITH_ARGS = "value=%s"
LOG_ARG = 42
FORMATTED_MESSAGE_WITH_ARGS = "value=42"
LOG_LEVEL = logging.INFO
LOG_LEVEL_NAME = str(logging.getLevelName(LOG_LEVEL))
LOG_CREATED = 1_700_000_000.123
LOG_CREATED_TIMESTAMP = (
    f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(LOG_CREATED))},"
    f"{int((LOG_CREATED - int(LOG_CREATED)) * 1000):03d}"
)
TIMESTAMP_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}$")
EXPECTED_COLOR = "cyan"
UNKNOWN_LEVEL = 25
UNKNOWN_LEVEL_NAME = str(logging.getLevelName(UNKNOWN_LEVEL))
DISABLED_LEVEL = logging.CRITICAL + 1

pytestmark = pytest.mark.usefixtures("restore_managed_logging")


def make_record(
    *,
    msg: object = LOG_MESSAGE,
    args: tuple[object, ...] = (),
    level: int = LOG_LEVEL,
    name: str = TEST_LOGGER_NAME,
    exc_info: (
        tuple[type[BaseException], BaseException, TracebackType | None] | None
    ) = None,
    stack_info: str | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name=name,
        level=level,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=exc_info,
        sinfo=stack_info,
    )
    record.created = LOG_CREATED
    return record


def test_log_formatter_no_colors_without_datetime() -> None:
    formatter = LogFormatter(display_datetime=False, use_colors=False)

    result = formatter.format(make_record())

    assert (
        result
        == f"{logging.getLevelName(LOG_LEVEL)}: [{TEST_LOGGER_NAME}] {LOG_MESSAGE}"
    )


def test_log_formatter_with_datetime_and_args() -> None:
    formatter = LogFormatter(display_datetime=True, use_colors=False)

    result = formatter.format(make_record(msg=LOG_MESSAGE_WITH_ARGS, args=(LOG_ARG,)))

    assert TIMESTAMP_PATTERN.match(result[:23])
    assert result[24:] == (
        f"{logging.getLevelName(LOG_LEVEL)}: [{TEST_LOGGER_NAME}] "
        f"{FORMATTED_MESSAGE_WITH_ARGS}"
    )


def test_log_formatter_colors_levelname(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    formatter = LogFormatter(display_datetime=False, use_colors=True)

    result = formatter.format(make_record(level=logging.DEBUG))

    assert (
        click.style(str(logging.getLevelName(logging.DEBUG)), fg=EXPECTED_COLOR)
        in result
    )
    assert TEST_LOGGER_NAME in result


def test_log_formatter_colors_unknown_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    formatter = LogFormatter(display_datetime=False, use_colors=True)

    result = formatter.format(make_record(level=UNKNOWN_LEVEL))

    assert "\x1b[" in result
    assert UNKNOWN_LEVEL_NAME in result


def test_log_formatter_disables_colors_when_not_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    formatter = LogFormatter(display_datetime=False, use_colors=True)

    result = formatter.format(make_record())

    assert "\x1b[" not in result


def test_log_formatter_formats_exception_and_stack() -> None:
    try:
        raise ValueError(LOG_MESSAGE)
    except ValueError:
        exc_info = cast(
            tuple[type[BaseException], BaseException, TracebackType | None],
            sys.exc_info(),
        )
        record = make_record(exc_info=exc_info, stack_info="stack-info")
    formatter = LogFormatter(display_datetime=False, use_colors=False)

    result = formatter.format(record)

    assert LOG_MESSAGE in result
    assert "ValueError" in result
    assert "stack-info" in result


def test_log_formatter_uses_cached_exception_text() -> None:
    record = make_record()
    record.exc_text = "cached-exception"
    formatter = LogFormatter(display_datetime=False, use_colors=False)

    result = formatter.format(record)

    assert "cached-exception" in result


def test_log_entry_formats_message_and_exception() -> None:
    entry = LogEntry(
        created=LOG_CREATED,
        levelname=LOG_LEVEL_NAME,
        name=TEST_LOGGER_NAME,
        message=LOG_MESSAGE,
        exception="exception-text",
    )

    result = entry.format()

    assert result == (
        f"{LOG_CREATED_TIMESTAMP} {LOG_LEVEL_NAME}: "
        f"[{TEST_LOGGER_NAME}] {LOG_MESSAGE}\nexception-text"
    )


def test_log_entry_format_uses_admin_log_format_layout() -> None:
    entry = LogEntry(
        created=LOG_CREATED,
        levelname=LOG_LEVEL_NAME,
        name=TEST_LOGGER_NAME,
        message=LOG_MESSAGE,
    )

    result = entry.format()

    assert result == (
        f"{LOG_CREATED_TIMESTAMP} {LOG_LEVEL_NAME}: "
        f"[{TEST_LOGGER_NAME}] {LOG_MESSAGE}"
    )
    assert "%(asctime)s" in ADMIN_LOG_FORMAT
    assert "%(message)s" in ADMIN_LOG_FORMAT


def test_log_entry_format_preserves_unknown_levelname() -> None:
    entry = LogEntry(
        created=LOG_CREATED,
        levelname=UNKNOWN_LEVEL_NAME,
        name=TEST_LOGGER_NAME,
        message=LOG_MESSAGE,
    )

    result = entry.format()

    assert result == (
        f"{LOG_CREATED_TIMESTAMP} {UNKNOWN_LEVEL_NAME}: "
        f"[{TEST_LOGGER_NAME}] {LOG_MESSAGE}"
    )


def test_admin_log_handler_captures_lazily_and_respects_maxlen() -> None:
    handler = AdminLogHandler()
    for index in range(RECENT_LOG_MESSAGES_MAXLEN + 5):
        handler.emit(make_record(msg=f"{LOG_MESSAGE}-{index}", name=LOGGER_NAME))

    messages = get_recent_log_messages()

    assert len(messages) == RECENT_LOG_MESSAGES_MAXLEN
    assert f"{LOG_MESSAGE}-5" in messages[0]
    assert f"{LOG_MESSAGE}-{RECENT_LOG_MESSAGES_MAXLEN + 4}" in messages[-1]
    assert len(logging_module._recent_log_entries) == RECENT_LOG_MESSAGES_MAXLEN


def test_admin_log_handler_filter_and_exception_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = AdminLogHandler()
    handler.addFilter(lambda record: False)
    handler.emit(make_record())
    assert get_recent_log_messages() == []

    handler = AdminLogHandler()
    errors: list[logging.LogRecord] = []
    monkeypatch.setattr(handler, "handleError", errors.append)
    handler.emit(make_record(msg="%d", args=("not-an-int",)))
    assert len(errors) == 1


def test_admin_log_handler_captures_exception_text() -> None:
    try:
        raise ValueError(LOG_MESSAGE)
    except ValueError:
        exc_info = cast(
            tuple[type[BaseException], BaseException, TracebackType | None],
            sys.exc_info(),
        )
        record = make_record(exc_info=exc_info)
    handler = AdminLogHandler()

    handler.emit(record)

    messages = get_recent_log_messages()
    assert len(messages) == 1
    assert LOG_MESSAGE in messages[0]
    assert "ValueError" in messages[0]


def test_get_recent_log_messages_skips_broken_entries() -> None:
    _recent_log_entries_append_broken()
    logging_module._recent_log_entries.append(
        LogEntry(
            created=LOG_CREATED,
            levelname=LOG_LEVEL_NAME,
            name=LOGGER_NAME,
            message=LOG_MESSAGE,
        )
    )

    messages = get_recent_log_messages()

    assert len(messages) == 1
    assert LOG_MESSAGE in messages[0]


def _recent_log_entries_append_broken() -> None:
    logging_module._recent_log_entries.append(
        LogEntry(
            created="broken",  # type: ignore[arg-type]
            levelname=LOG_LEVEL_NAME,
            name=LOGGER_NAME,
            message=LOG_MESSAGE,
        )
    )


def test_configure_logging_disables_uvicorn_info_and_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    config = generate_config_from_dict(
        {"logging": {"level": LoggingLevel.DEBUG.value, "admin_log": True}}
    )

    configure_logging(config)

    uvicorn_logger = logging.getLogger("uvicorn")
    uvicorn_error_logger = logging.getLogger("uvicorn.error")
    uvicorn_access_logger = logging.getLogger("uvicorn.access")
    assert uvicorn_logger.level == logging.WARNING
    assert uvicorn_error_logger.getEffectiveLevel() == logging.WARNING
    assert uvicorn_access_logger.level == DISABLED_LEVEL
    assert uvicorn_access_logger.handlers == []

    uvicorn_error_logger.debug("uvicorn-debug-hidden")
    uvicorn_error_logger.info("uvicorn-info-hidden")
    uvicorn_error_logger.warning("uvicorn-warning-shown")
    output = stream.getvalue()
    assert "uvicorn-debug-hidden" not in output
    assert "uvicorn-info-hidden" not in output
    assert "uvicorn-warning-shown" in output


def test_configure_logging_admin_log_default_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    app_logger = logging.getLogger(LOGGER_NAME)
    app_logger.info("before-configure")
    clear_recent_log_messages()
    configure_logging(Config())

    app_logger.info(LOG_MESSAGE)

    assert len(app_logger.handlers) == 1
    assert not any(isinstance(h, AdminLogHandler) for h in app_logger.handlers)
    assert get_recent_log_messages() == []
    assert LOG_MESSAGE in stream.getvalue()


def test_configure_logging_admin_log_enabled_and_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    config = generate_config_from_dict({"logging": {"admin_log": True}})

    configure_logging(config)
    configure_logging(config)
    app_logger = logging.getLogger(LOGGER_NAME)
    app_logger.info(LOG_MESSAGE)

    assert len(app_logger.handlers) == 2
    messages = get_recent_log_messages()
    assert len(messages) == 1
    assert LOG_MESSAGE in messages[0]
    assert TIMESTAMP_PATTERN.match(messages[0][:23])


def test_configure_logging_admin_log_false_clears_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    configure_logging(generate_config_from_dict({"logging": {"admin_log": True}}))
    logging.getLogger(LOGGER_NAME).info(LOG_MESSAGE)
    assert len(get_recent_log_messages()) == 1

    configure_logging(Config())

    assert get_recent_log_messages() == []


def test_configure_logging_disable_and_reenable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    configure_logging(generate_config_from_dict({"logging": {"admin_log": True}}))
    logging.getLogger(LOGGER_NAME).info(LOG_MESSAGE)

    configure_logging(generate_config_from_dict({"logging": {"enable": False}}))
    for name in MANAGED_LOGGER_NAMES:
        logger = logging.getLogger(name)
        assert logger.level == DISABLED_LEVEL
        assert logger.handlers == []
    assert get_recent_log_messages() == []
    logging.getLogger(LOGGER_NAME).info("disabled-hidden")
    assert "disabled-hidden" not in stream.getvalue()

    configure_logging(generate_config_from_dict({"logging": {"admin_log": True}}))
    logging.getLogger(LOGGER_NAME).info(LOG_MESSAGE)
    assert len(get_recent_log_messages()) == 1


def test_configure_logging_level_mapping() -> None:
    for level in LoggingLevel:
        configure_logging(
            generate_config_from_dict({"logging": {"level": level.value}})
        )
        app_logger = logging.getLogger(LOGGER_NAME)
        assert app_logger.level == getattr(logging, level.value)
        uvicorn_logger = logging.getLogger("uvicorn")
        assert uvicorn_logger.level == max(
            getattr(logging, level.value), logging.WARNING
        )


def test_detach_handlers_continues_when_close_fails() -> None:
    logger = logging.getLogger("test.logging.close-failure")
    logger.handlers.clear()

    class BrokenHandler(logging.Handler):
        def close(self) -> None:
            raise OSError("close failed")

        def emit(self, record: logging.LogRecord) -> None:
            pass

    handler = BrokenHandler()
    logger.addHandler(handler)

    logging_module._detach_handlers(logger)

    assert logger.handlers == []
