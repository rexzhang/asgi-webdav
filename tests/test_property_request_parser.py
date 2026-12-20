"""Unit tests for the property request body parsers."""

from asgi_webdav.property import (
    DAVPropfindRequest,
    PropfindMode,
    parse_propfind_body,
    parse_proppatch_body,
)

PROPFIND_NAMED_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propfind xmlns:D="DAV:" xmlns:Z="http://example.com/ns">'
    b"<D:prop><D:displayname/><Z:author/></D:prop>"
    b"</D:propfind>"
)
PROPFIND_ALLPROP_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>'
)
PROPFIND_PROPNAME_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propfind xmlns:D="DAV:"><D:propname/></D:propfind>'
)
PROPFIND_ALLPROP_INCLUDE_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propfind xmlns:D="DAV:"><D:allprop/><D:include><D:prop>'
    b'<D:getetag/><D:lockdiscovery/><Z:foo xmlns:Z="urn:z"/>'
    b"</D:prop></D:include></D:propfind>"
)
PROPFIND_NAMED_DAV_LIVE_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propfind xmlns:D="DAV:" xmlns:Z="http://example.com/ns">'
    b"<D:prop><D:lockdiscovery/><Z:displayname/><D:encoding/></D:prop>"
    b"</D:propfind>"
)
PROPFIND_DOCTYPE_BODY = (
    b'<!DOCTYPE foo [<!ENTITY x "y">]>'
    b'<D:propfind xmlns:D="DAV:"><D:prop><D:displayname/></D:prop></D:propfind>'
)
PROPFIND_INVALID_COMBINATIONS = (
    b'<D:propfind xmlns:D="DAV:"><D:propname/><D:allprop/></D:propfind>',
    b'<D:propfind xmlns:D="DAV:"><D:propname/><D:prop><D:displayname/></D:prop></D:propfind>',
    b'<D:propfind xmlns:D="DAV:"><D:propname/><D:include><D:prop><D:getetag/></D:prop></D:include></D:propfind>',
    b'<D:propfind xmlns:D="DAV:"><D:allprop/><D:prop><D:displayname/></D:prop></D:propfind>',
    b'<D:propfind xmlns:D="DAV:"><D:include><D:prop><D:getetag/></D:prop></D:include></D:propfind>',
    b'<D:propfind xmlns:D="DAV:"><D:include/></D:propfind>',
    b'<D:propfind xmlns:D="DAV:"/>',
    b'<D:propfind xmlns:D="DAV:"><D:unknown/></D:propfind>',
)
PROPPATCH_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propertyupdate xmlns:D="DAV:" xmlns:Z="urn:schemas-microsoft-com:">'
    b"<D:set><D:prop><Z:first>v1</Z:first></D:prop></D:set>"
    b"<D:remove><D:prop><Z:first/></D:prop></D:remove>"
    b"</D:propertyupdate>"
)
PROPPATCH_DEFAULT_NS_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b"<propertyupdate xmlns='DAV:'><set><prop>"
    b"<nonamespace xmlns=''>randomvalue</nonamespace>"
    b"</prop></set></propertyupdate>"
)


def test_parse_propfind_empty_body_defaults_to_allprop() -> None:
    assert parse_propfind_body(b"") == DAVPropfindRequest()


def test_parse_propfind_allprop() -> None:
    assert parse_propfind_body(PROPFIND_ALLPROP_BODY) == DAVPropfindRequest()


def test_parse_propfind_named_properties() -> None:
    parsed = parse_propfind_body(PROPFIND_NAMED_BODY)

    assert parsed.mode == PropfindMode.NAMED
    assert parsed.basic_keys == {"displayname"}
    assert parsed.live_keys == set()
    assert parsed.extra_keys == [("http://example.com/ns", "author")]
    assert parsed.parse_error is None


def test_parse_propfind_invalid_xml_returns_parse_error() -> None:
    parsed = parse_propfind_body(b"<broken>")

    assert parsed.parse_error is not None
    assert parsed.mode == PropfindMode.ALLPROP


def test_parse_propfind_propname() -> None:
    parsed = parse_propfind_body(PROPFIND_PROPNAME_BODY)

    assert parsed.mode == PropfindMode.PROPNAME
    assert parsed.parse_error is None


def test_parse_propfind_allprop_include() -> None:
    parsed = parse_propfind_body(PROPFIND_ALLPROP_INCLUDE_BODY)

    assert parsed.mode == PropfindMode.ALLPROP
    assert parsed.include_keys == [
        ("DAV:", "getetag"),
        ("DAV:", "lockdiscovery"),
        ("urn:z", "foo"),
    ]
    assert parsed.parse_error is None


def test_parse_propfind_namespace_classification() -> None:
    parsed = parse_propfind_body(PROPFIND_NAMED_DAV_LIVE_BODY)

    assert parsed.mode == PropfindMode.NAMED
    assert parsed.live_keys == {"lockdiscovery"}
    assert parsed.basic_keys == set()
    assert parsed.extra_keys == [
        ("http://example.com/ns", "displayname"),
        ("DAV:", "encoding"),
    ]
    assert parsed.parse_error is None


def test_parse_propfind_doctype_rejected() -> None:
    parsed = parse_propfind_body(PROPFIND_DOCTYPE_BODY)

    assert parsed.parse_error == "invalid XML content"


def test_parse_propfind_wrong_root_and_malformed() -> None:
    assert parse_propfind_body(b"<foo/>").parse_error == ("unexpected XML root element")
    assert parse_propfind_body(b"<D:propfind xmlns:D='DAV:'>").parse_error == (
        "malformed XML"
    )
    assert (
        parse_propfind_body(
            b'<D:propfind xmlns:D="DAV:">\xff\xfe</D:propfind>'
        ).parse_error
        == "malformed XML"
    )


def test_parse_propfind_invalid_combinations() -> None:
    for body in PROPFIND_INVALID_COMBINATIONS:
        parsed = parse_propfind_body(body)
        assert parsed.parse_error is not None, body


def test_parse_propfind_include_errors() -> None:
    parsed = parse_propfind_body(
        b'<D:propfind xmlns:D="DAV:"><D:allprop/><D:include/></D:propfind>'
    )
    assert parsed.parse_error == "include element is empty"

    parsed = parse_propfind_body(
        b'<D:propfind xmlns:D="DAV:"><D:allprop/>'
        b"<D:include><D:unknown/></D:include></D:propfind>"
    )
    assert parsed.parse_error == "include element missing prop"


def test_parse_propfind_legacy_list_shape_and_non_string_entries() -> None:
    parsed = parse_propfind_body(
        b'<D:propfind xmlns:D="DAV:"><D:prop>'
        b"<D:displayname/><D:resourcetype/>"
        b"</D:prop></D:propfind>"
    )
    assert parsed.basic_keys == {"displayname", "resourcetype"}

    parsed = parse_propfind_body(
        b'<D:propfind xmlns:D="DAV:"><D:prop>'
        b"<D:displayname/><D:encoding/>"
        b"</D:prop></D:propfind>"
    )
    assert parsed.mode == PropfindMode.NAMED
    assert parsed.basic_keys == {"displayname"}
    assert parsed.extra_keys == [("DAV:", "encoding")]


def test_parse_proppatch_set_remove_entries() -> None:
    parsed = parse_proppatch_body(PROPPATCH_BODY)

    assert parsed is not None
    assert parsed.entries == [
        (("urn:schemas-microsoft-com:", "first"), "v1", True),
        (("urn:schemas-microsoft-com:", "first"), "None", False),
    ]


def test_parse_proppatch_default_and_empty_namespace() -> None:
    parsed = parse_proppatch_body(PROPPATCH_DEFAULT_NS_BODY)

    assert parsed is not None
    assert parsed.entries == [(("", "nonamespace"), "randomvalue", True)]


def test_parse_proppatch_invalid_xml_returns_none() -> None:
    assert parse_proppatch_body(b"<broken>") is None


def test_prop_identity_container_shapes() -> None:
    from asgi_webdav.property.request_parser import (
        _collect_prop_identities,
        _parse_propfind_include,
    )

    assert _collect_prop_identities(None) == ([], None)
    assert _collect_prop_identities("bad") == ([], "invalid prop element")
    identities, error = _collect_prop_identities(
        [
            {"@xmlns": {"D": "DAV:"}, "DAV::displayname": None},
            {"urn:x:author": None},
            {"DAV::": None},
            "ignored",
            123,
            {"#text": "ignored"},
        ]
    )
    assert error is None
    assert identities == [("DAV:", "displayname"), ("urn:x", "author")]

    include, error = _parse_propfind_include([{"DAV::prop": {"DAV::getetag": None}}])
    assert error is None
    assert include == [("DAV:", "getetag")]
    include, error = _parse_propfind_include(
        [
            {"DAV::prop": {"DAV::getetag": None}},
            {"DAV::prop": {"DAV::getetag": None}},
        ]
    )
    assert error is None
    assert include == [("DAV:", "getetag")]
    assert _parse_propfind_include({})[1] == "include element missing prop"


def test_prop_identity_container_invalid_branches() -> None:
    from asgi_webdav.property.request_parser import (
        _collect_prop_identities,
        _iter_container_items,
        _parse_propfind_include,
    )

    assert list(_iter_container_items("bad")) == []
    assert list(_iter_container_items([{"DAV::displayname": None}, "x", 1])) == [
        ("DAV::displayname", None)
    ]
    identities, error = _collect_prop_identities({1: None})
    assert identities == []
    assert error is None

    assert _parse_propfind_include([{}]) == ([], "include element missing prop")
    assert _parse_propfind_include("bad") == ([], "invalid include element")
    assert _parse_propfind_include({"DAV::prop": "bad"}) == (
        [],
        "invalid prop element",
    )


def test_parse_propfind_include_with_prop_and_invalid_prop() -> None:
    include_with_prop = (
        b'<D:propfind xmlns:D="DAV:"><D:prop><D:displayname/></D:prop>'
        b"<D:include><D:prop><D:getetag/></D:prop></D:include></D:propfind>"
    )
    assert parse_propfind_body(include_with_prop).parse_error == (
        "include requires allprop"
    )

    invalid_prop = b'<D:propfind xmlns:D="DAV:"><D:prop>text</D:prop></D:propfind>'
    assert parse_propfind_body(invalid_prop).parse_error == "invalid prop element"


def test_classify_propfind_identities() -> None:
    from asgi_webdav.property.types import classify_propfind_identities

    basic, live, extra = classify_propfind_identities(
        [
            ("DAV:", "displayname"),
            ("DAV:", "lockdiscovery"),
            ("urn:x", "author"),
            ("urn:x", "author"),
        ]
    )
    assert basic == {"displayname"}
    assert live == {"lockdiscovery"}
    assert extra == [("urn:x", "author")]
