from __future__ import annotations

import urllib.parse
import xml.parsers.expat
from logging import getLogger
from typing import Any
from xml.sax.saxutils import quoteattr

import xmltodict

logger = getLogger(__name__)

XML_DECLARATION = '<?xml version="1.0" encoding="utf-8"?>'
STATUS_OK = "HTTP/1.1 200 OK"


def allocate_namespace_prefix(ns_map: dict[str, str], ns: str) -> str:
    return ns_map.setdefault(ns, f"ns{len(ns_map) + 1}")


def render_namespace_declarations(ns_map: dict[str, str]) -> str:
    return "".join(f" xmlns:{prefix}={quoteattr(ns)}" for ns, prefix in ns_map.items())


def quote_href(raw_path: str) -> str:
    return urllib.parse.quote(raw_path, encoding="utf-8")


def render_multistatus_document(ns_map: dict[str, str], body: str) -> bytes:
    return (
        f'{XML_DECLARATION}<D:multistatus xmlns:D="DAV:"'
        f"{render_namespace_declarations(ns_map)}>{body}</D:multistatus>"
    ).encode()


def get_xml_from_dict(data: dict[str, Any]) -> bytes:
    return (
        xmltodict.unparse(data, short_empty_elements=True)
        .replace("\n", "")
        .encode("utf-8")
    )


def get_dict_from_xml(data: bytes, propert_type: str) -> dict[str, Any]:
    try:
        result = xmltodict.parse(data, process_namespaces=True)

    except (xmltodict.ParsingInterrupted, xml.parsers.expat.ExpatError) as e:
        logger.warning(f"parser XML {propert_type} failed: {e}, xml: {data.decode()}")
        return {}

    try:
        result = result[f"DAV::{propert_type}"]

    except (ValueError, KeyError) as e:
        logger.warning(f"parser XML {propert_type} failed: {e}, xml: {data.decode()}")
        return {}

    return result  # type: ignore
