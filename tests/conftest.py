from __future__ import annotations

import logging
from collections.abc import Generator

import pytest

from asgi_webdav.logging import clear_recent_log_messages
from tests.kits.common import MANAGED_LOGGER_NAMES


@pytest.fixture()
def restore_managed_logging() -> Generator[None]:
    snapshot = {
        name: (
            logging.getLogger(name).level,
            list(logging.getLogger(name).handlers),
            logging.getLogger(name).propagate,
        )
        for name in MANAGED_LOGGER_NAMES
    }
    clear_recent_log_messages()
    yield
    for name, (level, handlers, propagate) in snapshot.items():
        logger = logging.getLogger(name)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
        for handler in handlers:
            logger.addHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate
    clear_recent_log_messages()
