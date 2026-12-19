"""Unit tests for the PROPPATCH 207 multistatus renderer."""

import logging
from xml.etree import ElementTree

import pytest

from asgi_webdav.constants import DAVPath
from asgi_webdav.property import DAVPropertyIdentity, render_proppatch_multistatus

XML_DECLARATION = b'<?xml version="1.0" encoding="utf-8"?>'
XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"
XMLNS_NAMESPACE = "http://www.w3.org/2000/xmlns/"
MICROSOFT_NAMESPACE = "urn:schemas-microsoft-com:"
EXAMPLE_NAMESPACE = "http://example.com/ns"
OTHER_NAMESPACE = "http://other.example/ns"
NON_ASCII_HREF = "/fs/目录 文件.txt"
NON_ASCII_HREF_ENCODED = "/fs/%E7%9B%AE%E5%BD%95%20%E6%96%87%E4%BB%B6.txt"


def _prop_element(content: bytes) -> ElementTree.Element:
    root = ElementTree.fromstring(content)
    prop = root.find("{DAV:}response/{DAV:}propstat/{DAV:}prop")
    assert prop is not None
    return prop


def test_render_proppatch_exact_bytes() -> None:
    result = render_proppatch_multistatus(DAVPath("/fs/a"), [("DAV:", "author")])

    assert result == (
        XML_DECLARATION
        + b'<D:multistatus xmlns:D="DAV:">'
        + b"<D:response><D:href>/fs/a</D:href>"
        + b"<D:propstat><D:prop><D:author/></D:prop>"
        + b"<D:status>HTTP/1.1 200 OK</D:status>"
        + b"</D:propstat></D:response></D:multistatus>"
    )


def test_render_proppatch_namespaces_and_order() -> None:
    property_ids: list[DAVPropertyIdentity] = [
        ("DAV:", "author"),
        ("", "nonamespace"),
        (XML_NAMESPACE, "lang"),
        (MICROSOFT_NAMESPACE, "Win32LastModifiedTime"),
        (EXAMPLE_NAMESPACE, "first"),
        (EXAMPLE_NAMESPACE, "second"),
        (OTHER_NAMESPACE, "first"),
        ("DAV:", "author"),
    ]

    result = render_proppatch_multistatus(DAVPath("/fs/a"), property_ids)
    prop = _prop_element(result)

    assert [child.tag for child in prop] == [
        "{DAV:}author",
        "nonamespace",
        f"{{{XML_NAMESPACE}}}lang",
        f"{{{MICROSOFT_NAMESPACE}}}Win32LastModifiedTime",
        f"{{{EXAMPLE_NAMESPACE}}}first",
        f"{{{EXAMPLE_NAMESPACE}}}second",
        f"{{{OTHER_NAMESPACE}}}first",
    ]
    assert all(child.text is None and len(child) == 0 for child in prop)
    assert result.count(b"<D:author/>") == 1

    assert result.count(b'xmlns:D="DAV:"') == 1
    assert result.count(b'xmlns:ns1="urn:schemas-microsoft-com:"') == 1
    assert result.count(b'xmlns:ns2="http://example.com/ns"') == 1
    assert result.count(b'xmlns:ns3="http://other.example/ns"') == 1
    assert b'xmlns=""' not in result
    assert b"xmlns:xml" not in result
    root_start = result.index(b"<D:multistatus")
    response_start = result.index(b"<D:response>")
    assert root_start < result.index(b"xmlns:ns1=") < response_start
    assert result.index(b"xmlns:ns1=") < result.index(b"xmlns:ns2=")
    assert result.index(b"xmlns:ns2=") < result.index(b"xmlns:ns3=")


def test_render_proppatch_empty_property_list() -> None:
    result = render_proppatch_multistatus(DAVPath("/fs/empty"), [])

    prop = _prop_element(result)
    assert list(prop) == []
    assert b"<D:status>HTTP/1.1 200 OK</D:status>" in result
    assert b"<D:prop></D:prop>" in result


def test_render_proppatch_href_encoding() -> None:
    result = render_proppatch_multistatus(
        DAVPath("/fs/a b&c%<d>.txt"), [("DAV:", "author")]
    )

    assert b"<D:href>/fs/a%20b%26c%25%3Cd%3E.txt</D:href>" in result
    ElementTree.fromstring(result)


def test_render_proppatch_non_ascii_href_encoding() -> None:
    result = render_proppatch_multistatus(DAVPath(NON_ASCII_HREF), [("DAV:", "author")])

    assert f"<D:href>{NON_ASCII_HREF_ENCODED}</D:href>".encode() in result
    root = ElementTree.fromstring(result)
    href = root.find("{DAV:}response/{DAV:}href")
    assert href is not None
    assert href.text == NON_ASCII_HREF_ENCODED


def test_render_proppatch_namespace_uri_escaping() -> None:
    ns = "http://example.com/a&b\"c'd"
    result = render_proppatch_multistatus(DAVPath("/fs/a"), [(ns, "prop")])

    prop = _prop_element(result)
    assert [child.tag for child in prop] == [f"{{{ns}}}prop"]
    assert b"&amp;" in result
    ElementTree.fromstring(result)


def test_render_proppatch_valid_ncname() -> None:
    result = render_proppatch_multistatus(DAVPath("/fs/a"), [("DAV:", "a·b")])

    prop = _prop_element(result)
    assert [child.tag for child in prop] == ["{DAV:}a·b"]
    assert "<D:a·b/>".encode() in result
    ElementTree.fromstring(result)


def test_render_proppatch_invalid_names_skipped_without_prefix(
    caplog: pytest.LogCaptureFixture,
) -> None:
    property_ids: list[DAVPropertyIdentity] = [
        ("http://bad.example/ns", "1key"),
        ("http://bad.example/ns", "a:b"),
        ("http://bad.example/ns", "bad name"),
        ("http://bad.example/ns", "a<b"),
        (XMLNS_NAMESPACE, "reserved"),
        (EXAMPLE_NAMESPACE, "ok"),
    ]

    with caplog.at_level(logging.WARNING):
        result = render_proppatch_multistatus(DAVPath("/fs/a"), property_ids)

    assert b"1key" not in result
    assert b"a:b" not in result
    assert b"bad name" not in result
    assert b"a<b" not in result
    assert b"reserved" not in result
    assert b"http://bad.example/ns" not in result
    assert b'xmlns:ns1="http://example.com/ns"' in result
    assert b"<ns1:ok/>" in result
    assert (
        len([record for record in caplog.records if record.levelno == logging.WARNING])
        == 5
    )
    ElementTree.fromstring(result)
