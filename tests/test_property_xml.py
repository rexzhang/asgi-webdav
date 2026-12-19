"""Unit tests for shared property XML helpers."""

from asgi_webdav.property import (
    allocate_namespace_prefix,
    get_dict_from_xml,
    get_xml_from_dict,
    render_namespace_declarations,
)
from asgi_webdav.property.xml import quote_href, render_multistatus_document

PROPERTYUPDATE_XML = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propertyupdate xmlns:D="DAV:"><D:set><D:prop>'
    b'<random xmlns="http://webdav.org/neon/litmus/">foobar</random>'
    b"</D:prop></D:set></D:propertyupdate>"
)


def test_get_dict_from_xml_parses_dav_namespace() -> None:
    assert get_dict_from_xml(PROPERTYUPDATE_XML, "propertyupdate") == {
        "@xmlns": {"D": "DAV:"},
        "DAV::set": {
            "DAV::prop": {
                "http://webdav.org/neon/litmus/:random": {
                    "@xmlns": {"": "http://webdav.org/neon/litmus/"},
                    "#text": "foobar",
                }
            }
        },
    }


def test_get_dict_from_xml_invalid_or_wrong_root() -> None:
    assert get_dict_from_xml(b"", "propertyupdate") == {}
    assert get_dict_from_xml(PROPERTYUPDATE_XML, "propfind") == {}


def test_get_xml_from_dict_short_empty_elements() -> None:
    assert get_xml_from_dict({"D:prop": {"D:author": None}}) == (
        b'<?xml version="1.0" encoding="utf-8"?>' b"<D:prop><D:author/></D:prop>"
    )


def test_namespace_prefix_allocation_and_declarations() -> None:
    ns_map: dict[str, str] = {}

    assert allocate_namespace_prefix(ns_map, "http://example.com/a") == "ns1"
    assert allocate_namespace_prefix(ns_map, "http://example.com/a") == "ns1"
    assert allocate_namespace_prefix(ns_map, "http://example.com/b&c") == "ns2"
    assert render_namespace_declarations(ns_map) == (
        ' xmlns:ns1="http://example.com/a"' ' xmlns:ns2="http://example.com/b&amp;c"'
    )


def test_quote_href_encodes_utf8_and_preserves_separators() -> None:
    assert quote_href("/fs/目录 文件.txt") == (
        "/fs/%E7%9B%AE%E5%BD%95%20%E6%96%87%E4%BB%B6.txt"
    )
    assert quote_href("/fs/a b&c%<d>.txt") == "/fs/a%20b%26c%25%3Cd%3E.txt"


def test_render_multistatus_document_assembles_root_and_namespaces() -> None:
    ns_map = {
        "http://example.com/a": "ns1",
        "http://example.com/b&c": "ns2",
    }
    result = render_multistatus_document(ns_map, "<D:displayname>目录</D:displayname>")

    assert result == (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<D:multistatus xmlns:D="DAV:"'
        b' xmlns:ns1="http://example.com/a"'
        b' xmlns:ns2="http://example.com/b&amp;c">'
        b"<D:displayname>" + "目录".encode() + b"</D:displayname></D:multistatus>"
    )


def test_render_multistatus_document_without_extra_namespaces() -> None:
    result = render_multistatus_document({}, "<D:response/>")

    assert result == (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<D:multistatus xmlns:D="DAV:"><D:response/></D:multistatus>'
    )
