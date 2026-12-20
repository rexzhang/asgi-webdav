from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from logging import getLogger
from typing import Any

from asgi_webdav.property.types import (
    DAVPropertyIdentity,
    DAVPropertyPatchEntry,
    PropfindMode,
    classify_propfind_identities,
)
from asgi_webdav.property.xml import get_dict_from_xml, parse_xml_document

logger = getLogger(__name__)

_XML_NAME_SPACE_TAG = "@xmlns"
_PROPFIND_SELECTION_KEYS = frozenset(
    {"DAV::propname", "DAV::allprop", "DAV::prop", "DAV::include"}
)


@dataclass(slots=True)
class DAVPropfindRequest:
    mode: PropfindMode = PropfindMode.ALLPROP
    basic_keys: set[str] = field(default_factory=set)
    live_keys: set[str] = field(default_factory=set)
    extra_keys: list[DAVPropertyIdentity] = field(default_factory=list)
    include_keys: list[DAVPropertyIdentity] = field(default_factory=list)
    parse_error: str | None = None


@dataclass(slots=True)
class DAVProppatchRequest:
    entries: list[DAVPropertyPatchEntry] = field(default_factory=list)


def _cut_ns_key(ns_key: str) -> tuple[str, str]:
    index = ns_key.rfind(":")
    if index == -1:
        return "", ns_key
    else:
        return ns_key[:index], ns_key[index + 1 :]


def _is_metadata_key(ns_key: str) -> bool:
    return ns_key.startswith("@") or ns_key.startswith("#")


def _iter_container_items(container: Any) -> Iterator[tuple[str, Any]]:
    if container is None:
        return

    if isinstance(container, dict):
        yield from container.items()
        return

    if isinstance(container, list):
        for item in container:
            if isinstance(item, dict):
                yield from item.items()
            elif not isinstance(item, str):
                logger.debug("ignore non-string PROPFIND prop item: %r", item)
            else:
                logger.debug("ignore non-mapping PROPFIND prop item: %r", item)
        return

    logger.debug("ignore non-container PROPFIND prop value: %r", container)


def _collect_prop_identities(
    container: Any,
) -> tuple[list[DAVPropertyIdentity], str | None]:
    if container is not None and not isinstance(container, (dict, list)):
        return [], "invalid prop element"

    identities: list[DAVPropertyIdentity] = []
    for ns_key, _ in _iter_container_items(container):
        if not isinstance(ns_key, str):
            logger.debug("ignore non-string PROPFIND property key: %r", ns_key)
            continue
        if _is_metadata_key(ns_key):
            continue
        ns, key = _cut_ns_key(ns_key)
        if not key:
            logger.debug("ignore empty PROPFIND property key: %r", ns_key)
            continue
        identities.append((ns, key))
    return identities, None


def _unique_identities(
    identities: list[DAVPropertyIdentity],
) -> list[DAVPropertyIdentity]:
    seen: set[DAVPropertyIdentity] = set()
    result: list[DAVPropertyIdentity] = []
    for identity in identities:
        if identity not in seen:
            seen.add(identity)
            result.append(identity)
    return result


def _parse_propfind_include(
    include_node: Any,
) -> tuple[list[DAVPropertyIdentity], str | None]:
    if include_node is None:
        return [], "include element is empty"

    if isinstance(include_node, list):
        identities: list[DAVPropertyIdentity] = []
        for item in include_node:
            parsed, error = _parse_propfind_include(item)
            if error is not None:
                return [], error
            identities.extend(parsed)
        return _unique_identities(identities), None

    if not isinstance(include_node, dict):
        return [], "invalid include element"

    prop_container = include_node.get("DAV::prop")
    if prop_container is None:
        return [], "include element missing prop"

    identities, error = _collect_prop_identities(prop_container)
    if error is not None:
        return [], error
    return _unique_identities(identities), None


def parse_propfind_body(body: bytes) -> DAVPropfindRequest:
    """
    A client may choose not to submit a request body.  An empty PROPFIND
    request body MUST be treated as if it were an 'allprop' request.
    """
    if len(body) == 0:
        return DAVPropfindRequest()

    result = parse_xml_document(body, "propfind")
    if result.error is not None:
        return DAVPropfindRequest(parse_error=result.error)

    data = result.data
    selection_keys = [key for key in data if not _is_metadata_key(key)]
    unknown_keys = [
        key for key in selection_keys if key not in _PROPFIND_SELECTION_KEYS
    ]
    if unknown_keys:
        return DAVPropfindRequest(
            parse_error=f"invalid propfind element: {unknown_keys[0]}"
        )

    has_propname = "DAV::propname" in data
    has_allprop = "DAV::allprop" in data
    has_prop = "DAV::prop" in data
    has_include = "DAV::include" in data

    if has_propname and (has_allprop or has_prop or has_include):
        return DAVPropfindRequest(
            parse_error="propname cannot be combined with allprop or prop"
        )
    if has_allprop and has_prop:
        return DAVPropfindRequest(parse_error="allprop and prop are mutually exclusive")
    if not (has_propname or has_allprop or has_prop):
        return DAVPropfindRequest(parse_error="missing propfind selection")
    if has_include and not has_allprop:
        return DAVPropfindRequest(parse_error="include requires allprop")

    if has_propname:
        return DAVPropfindRequest(mode=PropfindMode.PROPNAME)

    if has_allprop:
        include_keys: list[DAVPropertyIdentity] = []
        if has_include:
            include_keys, error = _parse_propfind_include(data["DAV::include"])
            if error is not None:
                return DAVPropfindRequest(parse_error=error)
        return DAVPropfindRequest(
            mode=PropfindMode.ALLPROP,
            include_keys=include_keys,
        )

    identities, error = _collect_prop_identities(data["DAV::prop"])
    if error is not None:
        return DAVPropfindRequest(parse_error=error)

    basic_keys, live_keys, extra_keys = classify_propfind_identities(identities)
    return DAVPropfindRequest(
        mode=PropfindMode.NAMED,
        basic_keys=basic_keys,
        live_keys=live_keys,
        extra_keys=extra_keys,
    )


def parse_proppatch_body(body: bytes) -> DAVProppatchRequest | None:
    data = get_dict_from_xml(body, "propertyupdate")
    if not data:
        return None

    parsed = DAVProppatchRequest()
    for action, action_data in data.items():
        if action == _XML_NAME_SPACE_TAG:
            continue

        _, action_method = _cut_ns_key(action)
        if action_method == "set":
            method = True
        else:
            # remove
            method = False

        if isinstance(action_data, dict):
            # single action arrives as a dict; wrap it in a list for uniform handling
            action_data = [action_data]

        for action_item in action_data:

            prop_container = action_item["DAV::prop"]
            # single-key dict: one property; list: several properties
            # (clients that declare namespaces on the root element)
            prop_items = (
                list(prop_container.items())
                if isinstance(prop_container, dict)
                else [
                    (ns_key, prop_value)
                    for single in prop_container
                    for ns_key, prop_value in single.items()
                ]
            )

            for ns_key, dav_prop_data in prop_items:
                ns, key = _cut_ns_key(ns_key)

                # value = value.get("#text")
                value = None
                if isinstance(dav_prop_data, dict):
                    # the element carries attributes or child elements
                    for prop_key, prop_value in dav_prop_data.items():
                        if prop_key == _XML_NAME_SPACE_TAG:
                            continue
                        if prop_key == "#text":
                            value = prop_value
                        else:
                            _, value = _cut_ns_key(prop_key)
                else:
                    # plain text (or None for a self-closing element)
                    value = dav_prop_data

                if not isinstance(value, str):
                    value = str(value)  # TODO: maybe conversion is unnecessary?

                parsed.entries.append(((ns, key), value, method))

    return parsed
