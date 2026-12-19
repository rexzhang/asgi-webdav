from __future__ import annotations

from typing import Any

from asgi_webdav._compat import deprecated_getattr as _deprecated_getattr

_COMPAT_NAMES = frozenset({"DAVProperty", "DAVPropertyBasicData"})
_REPLACEMENT = "asgi_webdav.property.models"


def __getattr__(name: str) -> Any:
    return _deprecated_getattr(
        __name__,
        name,
        _COMPAT_NAMES,
        _REPLACEMENT,
        "v2.5.0",
    )
