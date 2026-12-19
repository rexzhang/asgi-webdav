"""Tests for deprecated property compatibility re-exports."""

import inspect
import warnings
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

import asgi_webdav.constants as constants
import asgi_webdav.helpers as helpers
import asgi_webdav.property.common as property_common
from asgi_webdav.property import (
    DAV_PROPERTY_BASIC_KEYS,
    DAVProperty,
    DAVPropertyBasicData,
    DAVPropertyIdentity,
    DAVPropertyPatchEntry,
    get_dict_from_xml,
    get_xml_from_dict,
)
from asgi_webdav.property import models as property_models
from asgi_webdav.property import types as property_types
from asgi_webdav.property import xml as property_xml

REMOVAL_MESSAGE = "will be removed in v2.5.0"

COMPAT_CASES: list[tuple[ModuleType, ModuleType, str]] = [
    (constants, property_types, "DAV_PROPERTY_BASIC_KEYS"),
    (constants, property_types, "DAVPropertyIdentity"),
    (constants, property_types, "DAVPropertyPatchEntry"),
    (helpers, property_xml, "get_dict_from_xml"),
    (helpers, property_xml, "get_xml_from_dict"),
    (property_common, property_models, "DAVProperty"),
    (property_common, property_models, "DAVPropertyBasicData"),
]


def _capture_legacy_access(
    module: ModuleType, name: str
) -> tuple[object, list[warnings.WarningMessage], int]:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        frame = inspect.currentframe()
        assert frame is not None
        expected_line = frame.f_lineno + 1
        value = getattr(module, name)
    return value, caught, expected_line


@pytest.mark.parametrize(("legacy_module", "replacement_module", "name"), COMPAT_CASES)
def test_compat_reexports_warn_and_return_canonical_symbol(
    legacy_module: ModuleType,
    replacement_module: ModuleType,
    name: str,
) -> None:
    value, caught, expected_line = _capture_legacy_access(legacy_module, name)

    assert value is getattr(replacement_module, name)
    assert len(caught) == 1
    warning = caught[0]
    assert issubclass(warning.category, DeprecationWarning)
    message = str(warning.message)
    assert f"{legacy_module.__name__}.{name}" in message
    assert replacement_module.__name__ in message
    assert REMOVAL_MESSAGE in message
    assert Path(warning.filename).resolve() == Path(__file__).resolve()
    assert warning.lineno == expected_line


def _from_constants() -> object:
    from asgi_webdav.constants import DAVPropertyIdentity

    return DAVPropertyIdentity


def _from_helpers() -> object:
    from asgi_webdav.helpers import get_dict_from_xml

    return get_dict_from_xml


def _from_property_common() -> object:
    from asgi_webdav.property.common import DAVProperty

    return DAVProperty


@pytest.mark.parametrize(
    ("importer", "expected"),
    [
        (_from_constants, DAVPropertyIdentity),
        (_from_helpers, get_dict_from_xml),
        (_from_property_common, DAVProperty),
    ],
)
def test_compat_from_import_warns(
    importer: Callable[[], object], expected: object
) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        value = importer()

    assert value is expected
    assert len(caught) >= 1
    assert all(issubclass(warning.category, DeprecationWarning) for warning in caught)


@pytest.mark.parametrize("legacy_module", [constants, helpers, property_common])
def test_compat_unknown_attribute_raises_without_warning(
    legacy_module: ModuleType,
) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        with pytest.raises(AttributeError):
            getattr(legacy_module, "NOT_A_COMPAT_PROPERTY_NAME")

    assert caught == []


def test_deprecated_getattr_uses_removal_version() -> None:
    from asgi_webdav._compat import deprecated_getattr

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        value = deprecated_getattr(
            "legacy.module",
            "DAVPropertyIdentity",
            frozenset({"DAVPropertyIdentity"}),
            "asgi_webdav.property.types",
            "v9.9.9",
        )

    assert value is property_types.DAVPropertyIdentity
    assert len(caught) == 1
    assert "will be removed in v9.9.9" in str(caught[0].message)


def test_canonical_property_exports_are_available() -> None:
    assert DAV_PROPERTY_BASIC_KEYS
    assert DAVProperty is not None
    assert DAVPropertyBasicData is not None
    assert get_dict_from_xml is not None
    assert get_xml_from_dict is not None
    assert DAVPropertyIdentity is not None
    assert DAVPropertyPatchEntry is not None
