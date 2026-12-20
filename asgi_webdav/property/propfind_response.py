"""PROPFIND 207 multistatus renderer (RFC 4918 9.1).

Direct string writer for PROPFIND responses; LOCK responses still go
through asgi_webdav.property.xml.get_xml_from_dict (xmltodict).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from logging import getLogger
from xml.sax.saxutils import escape

from asgi_webdav.constants import (
    DAVCreationDatePrecision,
    DAVLockObj,
    format_davtime_http_date,
    format_davtime_iso_8601,
)
from asgi_webdav.helpers import generate_etag
from asgi_webdav.property.models import DAVProperty, DAVPropertyBasicData
from asgi_webdav.property.types import (
    DAV_NAMESPACE,
    DAV_PROPERTY_LIVE_KEYS,
    DAVPropertyIdentity,
    PropfindMode,
    PropfindPolicy,
    PropfindSelection,
)
from asgi_webdav.property.xml import (
    STATUS_OK,
    allocate_namespace_prefix,
    quote_href,
    render_multistatus_document,
)

logger = getLogger(__name__)

_STATUS_NOT_FOUND = "HTTP/1.1 404 Not Found"

# basic property values are safe by construction (etag = md5 hex, dates in
# RFC 3339/1123 form by DAVTime, content types from mimetypes, ints) and
# skip escaping; displayname carries user-controlled text and must escape.
# a future as_dict() key lands here only if proven safe, otherwise it stays
# out of this set and escapes by default.
_BASIC_SAFE_KEYS = frozenset(
    {"getetag", "creationdate", "getlastmodified", "getcontenttype"}
)
_BASIC_VALUE_ORDER = (
    "displayname",
    "getetag",
    "creationdate",
    "getlastmodified",
    "getcontenttype",
)

# defense in depth for extra property names: keys parsed from a request body
# are valid XML names already (expat guarantees it), but never let an
# unvalidated name reach a tag. stricter than the XML Name production -- an
# exotic-but-legal name is dropped with a warning instead of rendered.
_EXTRA_NAME_RE = re.compile(r"\w[\w.\-]*\Z")


@dataclass(frozen=True, slots=True)
class PropfindEntry:
    dav_property: DAVProperty
    lock_objs: tuple[DAVLockObj, ...]


@dataclass(frozen=True, slots=True)
class PropfindRenderOptions(PropfindSelection):
    creationdate_precision: DAVCreationDatePrecision = (
        DAVCreationDatePrecision.MICROSECOND
    )

    @classmethod
    def from_policy(
        cls,
        policy: PropfindPolicy,
        creationdate_precision: DAVCreationDatePrecision = (
            DAVCreationDatePrecision.MICROSECOND
        ),
    ) -> PropfindRenderOptions:
        return cls(
            mode=policy.mode,
            basic_keys=policy.basic_keys,
            live_keys=policy.live_keys,
            extra_keys=policy.extra_keys,
            include_basic_keys=policy.include_basic_keys,
            include_live_keys=policy.include_live_keys,
            include_extra_keys=policy.include_extra_keys,
            creationdate_precision=creationdate_precision,
        )


def _extra_element_name(ns_map: dict[str, str], ns: str, key: str) -> str | None:
    """Prefixed element name for an extra property; None when the key must
    be dropped (invalid XML name -> logged warning, never markup)."""
    if _EXTRA_NAME_RE.match(key) is None:
        logger.warning("drop property with invalid XML name: %s", key)
        return None

    if ns == DAV_NAMESPACE:
        return f"D:{key}"

    if len(ns) == 0:
        # no namespace -> bare local name
        return key

    ns_id = allocate_namespace_prefix(ns_map, ns)
    return f"{ns_id}:{key}"


def _render_activelock(lock_obj: DAVLockObj) -> str:
    # keep element order in sync with DAVProvider._create_data_lock_discovery
    # (provider/common.py, LOCK response path)
    lockroot_href = quote_href(lock_obj.path.raw)
    return (
        "<D:activelock>"
        "<D:locktype><D:write/></D:locktype>"
        f"<D:lockscope><D:{lock_obj.scope.value}/></D:lockscope>"
        f"<D:depth>{lock_obj.depth.value}</D:depth>"
        f"<D:owner>{escape(lock_obj.owner)}</D:owner>"
        f"<D:timeout>Second-{lock_obj.timeout}</D:timeout>"
        "<D:locktoken>"
        f"<D:href>opaquelocktoken:{lock_obj.token}</D:href>"
        "</D:locktoken>"
        f"<D:lockroot><D:href>{lockroot_href}</D:href></D:lockroot>"
        "</D:activelock>"
    )


def _render_lock_discovery(lock_objs: Sequence[DAVLockObj]) -> str:
    if not lock_objs:
        return "<D:lockdiscovery/>"
    activelocks = "".join(_render_activelock(lock_obj) for lock_obj in lock_objs)
    return f"<D:lockdiscovery>{activelocks}</D:lockdiscovery>"


PropfindBasicDataGenerator = Callable[[DAVPropertyBasicData], dict[str, str | int]]


def _make_basic_data_generator(
    precision: DAVCreationDatePrecision,
) -> PropfindBasicDataGenerator:
    def generate(basic_data: DAVPropertyBasicData) -> dict[str, str | int]:
        data = basic_data.as_dict()
        data["creationdate"] = basic_data.creation_date.format_iso_8601(precision)
        return data

    return generate


# None selects the default path, which calls DAVPropertyBasicData.as_dict()
# directly without a per-entry generator call.
PROPFIND_BASIC_DATA_GENERATORS: dict[
    DAVCreationDatePrecision, PropfindBasicDataGenerator | None
] = {
    DAVCreationDatePrecision.MICROSECOND: None,
    DAVCreationDatePrecision.MILLISECOND: _make_basic_data_generator(
        DAVCreationDatePrecision.MILLISECOND
    ),
    DAVCreationDatePrecision.SECOND: _make_basic_data_generator(
        DAVCreationDatePrecision.SECOND
    ),
}


def _available_basic_value_keys(basic_data: DAVPropertyBasicData) -> tuple[str, ...]:
    if basic_data.is_collection:
        return _BASIC_VALUE_ORDER
    return _BASIC_VALUE_ORDER + ("getcontentlength",)


def _basic_property_value(
    key: str,
    basic_data: DAVPropertyBasicData,
    precision: DAVCreationDatePrecision,
) -> str | int:
    match key:
        case "displayname":
            return basic_data.display_name
        case "getetag":
            return generate_etag(
                basic_data.content_length, basic_data.last_modified.timestamp
            )
        case "creationdate":
            return format_davtime_iso_8601(
                basic_data.creation_date.timestamp, precision
            )
        case "getlastmodified":
            return format_davtime_http_date(basic_data.last_modified.timestamp)
        case "getcontenttype":
            return basic_data.content_type
        case "getcontentlength":
            return basic_data.content_length
        case _:
            raise ValueError(f"unsupported basic property: {key}")


def _render_basic_property(parts: list[str], key: str, value: str | int) -> None:
    if key in _BASIC_SAFE_KEYS or not isinstance(value, str):
        parts.append(f"<D:{key}>{value}</D:{key}>")
    else:
        parts.append(f"<D:{key}>{escape(value)}</D:{key}>")


def _render_resourcetype(parts: list[str], is_collection: bool) -> None:
    if is_collection:
        parts.append("<D:resourcetype><D:collection/></D:resourcetype>")
    else:
        parts.append("<D:resourcetype/>")


def _collect_not_found_identities(
    dav_property: DAVProperty,
    *,
    basic_keys: Collection[str],
    available_basic_identities: frozenset[str],
    live_keys: Collection[str],
    extra_keys: Collection[DAVPropertyIdentity],
) -> list[DAVPropertyIdentity]:
    not_found = list(dav_property.extra_not_found)
    for key in basic_keys:
        if key not in available_basic_identities:
            not_found.append((DAV_NAMESPACE, key))
    for key in live_keys:
        if key not in DAV_PROPERTY_LIVE_KEYS:
            not_found.append((DAV_NAMESPACE, key))
    for identity in extra_keys:
        if identity not in dav_property.extra_data:
            not_found.append(identity)
    return not_found


def _render_not_found(
    parts: list[str],
    ns_map: dict[str, str],
    not_found: list[DAVPropertyIdentity],
) -> None:
    seen: set[DAVPropertyIdentity] = set()
    names: list[str] = []
    for identity in not_found:
        if identity in seen:
            continue
        seen.add(identity)
        name = _extra_element_name(ns_map, identity[0], identity[1])
        if name is not None:
            names.append(name)
    if not names:
        return
    parts.append("<D:propstat><D:prop>")
    parts.extend(f"<{name}/>" for name in names)
    parts.append(f"</D:prop><D:status>{_STATUS_NOT_FOUND}</D:status></D:propstat>")


def _render_legacy_propfind_multistatus(
    entries: Sequence[PropfindEntry],
    basic_keys: Collection[str] | None,
    basic_data_generator: PropfindBasicDataGenerator | None,
) -> bytes:
    parts: list[str] = []
    ns_map: dict[str, str] = {}

    for entry in entries:
        dav_property = entry.dav_property
        parts.append("<D:response><D:href>")
        parts.append(quote_href(dav_property.href_path.raw))
        parts.append("</D:href><D:propstat><D:prop>")

        if basic_data_generator is None:
            basic_data = dav_property.basic_data.as_dict()
        else:
            basic_data = basic_data_generator(dav_property.basic_data)
        for k, v in basic_data.items():
            if basic_keys is not None and k not in basic_keys:
                continue
            if k in _BASIC_SAFE_KEYS or not isinstance(v, str):
                parts.append(f"<D:{k}>{v}</D:{k}>")
            else:
                parts.append(f"<D:{k}>{escape(v)}</D:{k}>")

        if basic_keys is None or "resourcetype" in basic_keys:
            _render_resourcetype(parts, dav_property.is_collection)

        for (ns, key), value in dav_property.extra_data.items():
            name = _extra_element_name(ns_map, ns, key)
            if name is None:
                continue
            parts.append(f"<{name}>{escape(value)}</{name}>")

        parts.append(_render_lock_discovery(entry.lock_objs))

        parts.append(f"</D:prop><D:status>{STATUS_OK}</D:status></D:propstat>")

        _render_not_found(parts, ns_map, list(dav_property.extra_not_found))

        parts.append("</D:response>")

    # namespaces are known in full only after the body is rendered, so they
    # are declared once on the root element here
    return render_multistatus_document(ns_map, "".join(parts))


def _render_propfind_options_entry(
    parts: list[str],
    ns_map: dict[str, str],
    entry: PropfindEntry,
    options: PropfindRenderOptions,
) -> None:
    dav_property = entry.dav_property
    basic_data = dav_property.basic_data
    available_keys = _available_basic_value_keys(basic_data)
    available_basic_identities = frozenset((*available_keys, "resourcetype"))
    precision = options.creationdate_precision

    parts.append("<D:response><D:href>")
    parts.append(quote_href(dav_property.href_path.raw))
    parts.append("</D:href><D:propstat><D:prop>")

    if options.mode == PropfindMode.PROPNAME:
        for key in available_keys:
            parts.append(f"<D:{key}/>")
        parts.append("<D:resourcetype/>")
        for ns, key in dav_property.extra_data:
            name = _extra_element_name(ns_map, ns, key)
            if name is not None:
                parts.append(f"<{name}/>")
        parts.append("<D:lockdiscovery/>")
        parts.append(f"</D:prop><D:status>{STATUS_OK}</D:status></D:propstat>")
        parts.append("</D:response>")
        return

    if options.mode == PropfindMode.ALLPROP:
        for key in available_keys:
            _render_basic_property(
                parts, key, _basic_property_value(key, basic_data, precision)
            )
        _render_resourcetype(parts, dav_property.is_collection)
        for (ns, key), value in dav_property.extra_data.items():
            name = _extra_element_name(ns_map, ns, key)
            if name is None:
                continue
            parts.append(f"<{name}>{escape(value)}</{name}>")
        parts.append(_render_lock_discovery(entry.lock_objs))
        parts.append(f"</D:prop><D:status>{STATUS_OK}</D:status></D:propstat>")

        not_found = _collect_not_found_identities(
            dav_property,
            basic_keys=options.include_basic_keys,
            available_basic_identities=available_basic_identities,
            live_keys=options.include_live_keys,
            extra_keys=options.include_extra_keys,
        )
        _render_not_found(parts, ns_map, not_found)
    else:
        for key in available_keys:
            if key in options.basic_keys:
                _render_basic_property(
                    parts, key, _basic_property_value(key, basic_data, precision)
                )
        if "resourcetype" in options.basic_keys:
            _render_resourcetype(parts, dav_property.is_collection)
        for identity in options.extra_keys:
            extra_value = dav_property.extra_data.get(identity)
            if extra_value is None:
                continue
            name = _extra_element_name(ns_map, identity[0], identity[1])
            if name is not None:
                parts.append(f"<{name}>{escape(extra_value)}</{name}>")
        if "lockdiscovery" in options.live_keys:
            parts.append(_render_lock_discovery(entry.lock_objs))
        parts.append(f"</D:prop><D:status>{STATUS_OK}</D:status></D:propstat>")

        not_found = _collect_not_found_identities(
            dav_property,
            basic_keys=options.basic_keys,
            available_basic_identities=available_basic_identities,
            live_keys=options.live_keys,
            extra_keys=options.extra_keys,
        )
        _render_not_found(parts, ns_map, not_found)

    parts.append("</D:response>")


def _render_propfind_options_multistatus(
    entries: Sequence[PropfindEntry], options: PropfindRenderOptions
) -> bytes:
    parts: list[str] = []
    ns_map: dict[str, str] = {}
    for entry in entries:
        _render_propfind_options_entry(parts, ns_map, entry, options)
    return render_multistatus_document(ns_map, "".join(parts))


def render_propfind_multistatus(
    entries: Sequence[PropfindEntry],
    basic_keys: Collection[str] | None,
    basic_data_generator: PropfindBasicDataGenerator | None = None,
    *,
    options: PropfindRenderOptions | None = None,
) -> bytes:
    """Render a PROPFIND 207 multistatus body.

    When ``options`` is None the legacy behavior applies: basic_keys=None
    means allprop, otherwise only basic properties named in the collection are
    emitted, resourcetype is emitted in allprop mode or when requested, and
    lockdiscovery is always emitted. When ``options`` is provided, modes and
    property selection are governed by :class:`PropfindRenderOptions`.
    """
    if options is None:
        return _render_legacy_propfind_multistatus(
            entries, basic_keys, basic_data_generator
        )
    return _render_propfind_options_multistatus(entries, options)
