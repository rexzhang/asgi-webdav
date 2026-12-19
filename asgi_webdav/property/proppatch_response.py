from __future__ import annotations

import re
from collections.abc import Sequence
from logging import getLogger

from asgi_webdav.constants import DAVPath
from asgi_webdav.property.types import DAVPropertyIdentity
from asgi_webdav.property.xml import (
    STATUS_OK,
    allocate_namespace_prefix,
    quote_href,
    render_multistatus_document,
)

logger = getLogger(__name__)

DAV_NAMESPACE = "DAV:"
XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"
XMLNS_NAMESPACE = "http://www.w3.org/2000/xmlns/"

# XML 1.0 Fifth Edition NameStartChar/NameChar with colon removed
_XML_NCNAME_START = (
    r"[A-Za-z_\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u02FF"
    r"\u0370-\u037D\u037F-\u1FFF\u200C-\u200D\u2070-\u218F"
    r"\u2C00-\u2FEF\u3001-\uD7FF\uF900-\uFDCF\uFDF0-\uFFFD"
    r"\U00010000-\U000EFFFF]"
)
_XML_NCNAME_CHAR = rf"(?:{_XML_NCNAME_START}|[0-9.\-·\u0300-\u036F\u203F-\u2040])"
_XML_NCNAME_RE = re.compile(rf"{_XML_NCNAME_START}{_XML_NCNAME_CHAR}*\Z")


def _property_element_name(ns_map: dict[str, str], ns: str, key: str) -> str | None:
    if _XML_NCNAME_RE.match(key) is None:
        logger.warning(f"drop property with invalid XML name: {key!r}")
        return None

    if ns == DAV_NAMESPACE:
        return f"D:{key}"

    if ns == "":
        return key

    if ns == XML_NAMESPACE:
        return f"xml:{key}"

    if ns == XMLNS_NAMESPACE:
        logger.warning(f"drop property in reserved xmlns namespace: {key!r}")
        return None

    return f"{allocate_namespace_prefix(ns_map, ns)}:{key}"


def render_proppatch_multistatus(
    href: DAVPath, property_ids: Sequence[DAVPropertyIdentity]
) -> bytes:
    ns_map: dict[str, str] = {}
    names: list[str] = []
    seen: set[DAVPropertyIdentity] = set()

    for identity in property_ids:
        if identity in seen:
            continue
        seen.add(identity)
        name = _property_element_name(ns_map, identity[0], identity[1])
        if name is not None:
            names.append(name)

    href_text = quote_href(href.raw)
    prop = "".join(f"<{name}/>" for name in names)
    body = (
        f"<D:response><D:href>{href_text}</D:href>"
        f"<D:propstat><D:prop>{prop}</D:prop>"
        f"<D:status>{STATUS_OK}</D:status>"
        "</D:propstat></D:response>"
    )
    return render_multistatus_document(ns_map, body)
