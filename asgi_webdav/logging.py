from __future__ import annotations

import logging
import sys
from collections import deque
from dataclasses import dataclass
from typing import Any

import click

from asgi_webdav.config import Config
from asgi_webdav.constants import LoggingLevel

ADMIN_LOG_FORMAT = "%(asctime)s %(levelname)s: [%(name)s] %(message)s"
_ADMIN_LOG_FORMATTER = logging.Formatter(fmt=ADMIN_LOG_FORMAT)
RECENT_LOG_MESSAGES_MAXLEN = 100

_LEVEL_MAP: dict[LoggingLevel, int] = {
    LoggingLevel.DEBUG: logging.DEBUG,
    LoggingLevel.INFO: logging.INFO,
    LoggingLevel.WARNING: logging.WARNING,
    LoggingLevel.ERROR: logging.ERROR,
    LoggingLevel.CRITICAL: logging.CRITICAL,
}
_LEVEL_COLORS: dict[int, str] = {
    logging.DEBUG: "cyan",
    logging.INFO: "green",
    logging.WARNING: "yellow",
    logging.ERROR: "red",
    logging.CRITICAL: "bright_red",
}
_DISABLED_LEVEL = logging.CRITICAL + 1
_MANAGED_LOGGER_NAMES = (
    "asgi_webdav",
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
)


def _python_level(level: LoggingLevel) -> int:
    return _LEVEL_MAP[level]


def _join_exception(message: str, exception: str | None) -> str:
    if exception:
        return f"{message}\n{exception}"
    return message


def _record_exception(record: logging.LogRecord) -> str | None:
    if record.exc_text:
        return record.exc_text
    if record.exc_info:
        return logging.Formatter().formatException(record.exc_info)
    return None


class LogFormatter(logging.Formatter):
    def __init__(
        self,
        *,
        display_datetime: bool = True,
        use_colors: bool = False,
    ) -> None:
        super().__init__()
        self.display_datetime = display_datetime
        self.use_colors = use_colors and sys.stderr.isatty()

    def format(self, record: logging.LogRecord) -> str:
        message = _join_exception(record.getMessage(), _record_exception(record))
        if record.stack_info:
            message = f"{message}\n{self.formatStack(record.stack_info)}"

        levelname = record.levelname
        if self.use_colors:
            levelname = click.style(
                levelname, fg=_LEVEL_COLORS.get(record.levelno, "bright_red")
            )

        if self.display_datetime:
            asctime = self.formatTime(record, self.datefmt)
            return f"{asctime} {levelname}: [{record.name}] {message}"
        return f"{levelname}: [{record.name}] {message}"


@dataclass(frozen=True, slots=True)
class LogEntry:
    created: float
    levelname: str
    name: str
    message: str
    exception: str | None = None

    def format(self) -> str:
        record = logging.LogRecord(
            name=self.name,
            level=logging.getLevelNamesMapping().get(self.levelname, logging.NOTSET),
            pathname="",
            lineno=0,
            msg=_join_exception(self.message, self.exception),
            args=(),
            exc_info=None,
        )
        record.created = self.created
        record.msecs = int((self.created - int(self.created)) * 1000)
        record.levelname = self.levelname
        return _ADMIN_LOG_FORMATTER.format(record)


_recent_log_entries: deque[LogEntry] = deque(maxlen=RECENT_LOG_MESSAGES_MAXLEN)


class AdminLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            if not self.filter(record):
                return
            _recent_log_entries.append(
                LogEntry(
                    created=record.created,
                    levelname=record.levelname,
                    name=record.name,
                    message=record.getMessage(),
                    exception=_record_exception(record),
                )
            )
        except Exception:
            self.handleError(record)


def get_recent_log_messages() -> list[str]:
    messages: list[str] = []
    for entry in _recent_log_entries:
        try:
            messages.append(entry.format())
        except Exception:
            continue
    return messages


def clear_recent_log_messages() -> None:
    _recent_log_entries.clear()


def _detach_handlers(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            continue


def _make_stream_handler(
    level: int, formatter: LogFormatter
) -> logging.StreamHandler[Any]:
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(formatter)
    return handler


def configure_logging(config: Config) -> None:
    loggers = {name: logging.getLogger(name) for name in _MANAGED_LOGGER_NAMES}
    for logger in loggers.values():
        _detach_handlers(logger)
        logger.propagate = False

    app_logger = loggers["asgi_webdav"]
    uvicorn_logger = loggers["uvicorn"]
    uvicorn_error_logger = loggers["uvicorn.error"]
    uvicorn_access_logger = loggers["uvicorn.access"]

    if not config.logging.enable:
        for logger in loggers.values():
            logger.setLevel(_DISABLED_LEVEL)
        clear_recent_log_messages()
        return

    app_level = _python_level(config.logging.level)
    formatter = LogFormatter(
        display_datetime=config.logging.display_datetime,
        use_colors=config.logging.use_colors,
    )

    app_logger.setLevel(app_level)
    app_logger.addHandler(_make_stream_handler(app_level, formatter))
    if config.logging.admin_log:
        admin_handler = AdminLogHandler()
        admin_handler.setLevel(app_level)
        app_logger.addHandler(admin_handler)
    else:
        clear_recent_log_messages()

    uvicorn_level = max(app_level, logging.WARNING)
    uvicorn_logger.setLevel(uvicorn_level)
    uvicorn_logger.addHandler(_make_stream_handler(uvicorn_level, formatter))
    uvicorn_error_logger.setLevel(uvicorn_level)
    uvicorn_error_logger.propagate = True
    uvicorn_access_logger.setLevel(_DISABLED_LEVEL)
