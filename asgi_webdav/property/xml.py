from __future__ import annotations

import urllib.parse
import xml.parsers.expat
from dataclasses import dataclass
from logging import getLogger
from typing import Any
from xml.sax.saxutils import quoteattr

import xmltodict

logger = getLogger(__name__)

XML_DECLARATION = '<?xml version="1.0" encoding="utf-8"?>'
STATUS_OK = "HTTP/1.1 200 OK"
_BODY_PREVIEW_LIMIT = 200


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


def render_propfind_finite_depth_error() -> bytes:
    return (
        f'{XML_DECLARATION}<D:error xmlns:D="DAV:">'
        "<D:propfind-finite-depth/></D:error>"
    ).encode()


def safe_body_preview(data: bytes) -> str:
    preview = data[:_BODY_PREVIEW_LIMIT].decode("utf-8", errors="replace")
    if len(data) > _BODY_PREVIEW_LIMIT:
        return f"{preview}..."
    return preview


@dataclass(frozen=True, slots=True)
class XMLParseResult:
    data: dict[str, Any]
    error: str | None = None


def parse_xml_document(data: bytes, propert_type: str) -> XMLParseResult:
    if len(data) == 0:
        logger.warning("parser XML %s failed: empty body", propert_type)
        return XMLParseResult({}, "empty XML body")

    try:
        result = xmltodict.parse(data, process_namespaces=True)

    except (xmltodict.ParsingInterrupted, xml.parsers.expat.ExpatError) as e:
        logger.warning(
            "parser XML %s failed: %s, xml preview: %r",
            propert_type,
            e,
            safe_body_preview(data),
        )
        return XMLParseResult({}, "malformed XML")

    except (ValueError, TypeError) as e:
        logger.warning(
            "parser XML %s failed: %s, xml preview: %r",
            propert_type,
            e,
            safe_body_preview(data),
        )
        return XMLParseResult({}, "invalid XML content")

    if not isinstance(result, dict):
        logger.warning(
            "parser XML %s failed: unexpected result type, xml preview: %r",
            propert_type,
            safe_body_preview(data),
        )
        return XMLParseResult({}, "invalid XML content")

    root_key = f"DAV::{propert_type}"
    if root_key not in result:
        logger.warning(
            "parser XML %s failed: unexpected root element, xml preview: %r",
            propert_type,
            safe_body_preview(data),
        )
        return XMLParseResult({}, "unexpected XML root element")

    root = result[root_key]
    if root is None:
        return XMLParseResult({})
    if not isinstance(root, dict):
        logger.warning(
            "parser XML %s failed: unexpected document structure, xml preview: %r",
            propert_type,
            safe_body_preview(data),
        )
        return XMLParseResult({}, "invalid XML content")
    return XMLParseResult(root)


def get_xml_from_dict(data: dict[str, Any]) -> bytes:
    return (
        xmltodict.unparse(data, short_empty_elements=True)
        .replace("\n", "")
        .encode("utf-8")
    )


def get_dict_from_xml(data: bytes, propert_type: str) -> dict[str, Any]:
    return parse_xml_document(data, propert_type).data
