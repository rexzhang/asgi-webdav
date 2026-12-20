"""Unit tests for shared property XML helpers."""

import pytest

from asgi_webdav.property import (
    allocate_namespace_prefix,
    get_dict_from_xml,
    get_xml_from_dict,
    parse_xml_document,
    render_namespace_declarations,
    render_propfind_finite_depth_error,
    safe_body_preview,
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


def test_parse_xml_document_errors_and_safe_preview() -> None:
    assert parse_xml_document(b"", "propfind").error == "empty XML body"
    assert parse_xml_document(b"<broken>", "propfind").error == "malformed XML"
    assert (
        parse_xml_document(
            b'<!DOCTYPE foo [<!ENTITY x "y">]><D:propfind xmlns:D="DAV:"/>',
            "propfind",
        ).error
        == "invalid XML content"
    )
    assert (
        parse_xml_document(b"<foo/>", "propfind").error == "unexpected XML root element"
    )
    assert (
        parse_xml_document(
            b'<D:propfind xmlns:D="DAV:">text</D:propfind>', "propfind"
        ).data.get("#text")
        == "text"
    )
    assert (
        parse_xml_document(
            b'<D:propfind xmlns:D="DAV:">\xff\xfe</D:propfind>', "propfind"
        ).error
        == "malformed XML"
    )
    preview = safe_body_preview(b"a" * 300)
    assert preview.endswith("...")
    assert len(preview) == 203
    assert "\ufffd" in safe_body_preview(b"\xff")


def test_render_propfind_finite_depth_error() -> None:
    assert render_propfind_finite_depth_error() == (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<D:error xmlns:D="DAV:"><D:propfind-finite-depth/></D:error>'
    )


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


def test_parse_xml_document_empty_root_and_shape_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = parse_xml_document(b'<D:propfind xmlns:D="DAV:"/>', "propfind")
    assert result.data == {"@xmlns": {"D": "DAV:"}}
    assert result.error is None

    monkeypatch.setattr("asgi_webdav.property.xml.xmltodict.parse", lambda *a, **k: [])
    assert parse_xml_document(b"<x/>", "propfind").error == "invalid XML content"

    monkeypatch.setattr(
        "asgi_webdav.property.xml.xmltodict.parse",
        lambda *a, **k: {"DAV::propfind": "text"},
    )
    assert parse_xml_document(b"<x/>", "propfind").error == "invalid XML content"


def test_parse_xml_document_none_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "asgi_webdav.property.xml.xmltodict.parse",
        lambda *a, **k: {"DAV::propfind": None},
    )
    result = parse_xml_document(b"<D:propfind/>", "propfind")
    assert result.data == {}
    assert result.error is None
