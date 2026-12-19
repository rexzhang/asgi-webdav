from __future__ import annotations

import importlib
import warnings
from typing import Any


def deprecated_getattr(
    module_name: str,
    name: str,
    compat_names: frozenset[str],
    replacement: str,
    removal_version: str,
) -> Any:
    if name not in compat_names:
        raise AttributeError(f"module {module_name!r} has no attribute {name!r}")

    warnings.warn(
        f"{module_name}.{name} is deprecated and will be removed in "
        f"{removal_version}; import from {replacement} instead",
        DeprecationWarning,
        stacklevel=3,
    )
    return getattr(importlib.import_module(replacement), name)
