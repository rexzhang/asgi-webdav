"""Unit tests for the property request body parsers."""

from asgi_webdav.property import (
    DAVPropfindRequest,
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

    assert parsed is not None
    assert parsed.fetch_all_property is False
    assert parsed.basic_keys == {"displayname"}
    assert parsed.extra_keys == [("http://example.com/ns", "author")]
    assert parsed.only_fetch_basic is False


def test_parse_propfind_invalid_xml_returns_none() -> None:
    assert parse_propfind_body(b"<broken>") is None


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
