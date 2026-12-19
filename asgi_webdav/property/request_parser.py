from __future__ import annotations

from dataclasses import dataclass, field

from asgi_webdav.property.types import (
    DAV_PROPERTY_BASIC_KEYS,
    DAVPropertyIdentity,
    DAVPropertyPatchEntry,
)
from asgi_webdav.property.xml import get_dict_from_xml

_XML_NAME_SPACE_TAG = "@xmlns"


@dataclass(slots=True)
class DAVPropfindRequest:
    only_fetch_property_name: bool = False
    fetch_all_property: bool = True
    only_fetch_basic: bool = False
    basic_keys: set[str] = field(default_factory=set)
    extra_keys: list[DAVPropertyIdentity] = field(default_factory=list)


@dataclass(slots=True)
class DAVProppatchRequest:
    entries: list[DAVPropertyPatchEntry] = field(default_factory=list)


def _cut_ns_key(ns_key: str) -> tuple[str, str]:
    index = ns_key.rfind(":")
    if index == -1:
        return "", ns_key
    else:
        return ns_key[:index], ns_key[index + 1 :]


def parse_propfind_body(body: bytes) -> DAVPropfindRequest | None:
    """
    A client may choose not to submit a request body.  An empty PROPFIND
       request body MUST be treated as if it were an 'allprop' request.
    """
    if len(body) == 0:
        # allprop
        return DAVPropfindRequest()

    data = get_dict_from_xml(body, "propfind")
    if not data:
        return None

    parsed = DAVPropfindRequest()
    if "propname" in data:
        parsed.only_fetch_property_name = True
        return parsed

    if "DAV::allprop" in data:
        return parsed
    else:
        parsed.fetch_all_property = False

    if "DAV::prop" not in data:
        # TODO error
        return None

    for ns_key in data["DAV::prop"]:
        if not isinstance(ns_key, str):
            # app filebar: {'@xmlns': {'D': 'DAV:'}, 'DAV::prop': [{'DAV::quota-used-bytes': None}, {'DAV::quota-available-bytes': None}, {'DAV::resourcetype': None}]}
            # TODO: temporary workaround: drop non-string entries; align with PROPPATCH handling later
            continue

        ns, key = _cut_ns_key(ns_key)
        if key in DAV_PROPERTY_BASIC_KEYS:
            parsed.basic_keys.add(key)
        else:
            parsed.extra_keys.append((ns, key))

    if len(parsed.extra_keys) == 0:
        parsed.only_fetch_basic = True

    return parsed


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
