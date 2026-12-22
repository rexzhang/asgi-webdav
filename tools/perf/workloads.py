"""Benchmark workload table (request shapes per isolated hot spot)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from tools.common.error import ToolError

PROPFIND_ALLPROP_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>'
)
PROPFIND_BASIC_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<D:propfind xmlns:D="DAV:"><D:prop>'
    "<D:displayname/><D:resourcetype/><D:getcontentlength/>"
    "</D:prop></D:propfind>"
)


@dataclass(frozen=True)
class Workload:
    name: str
    method: str
    path: str
    body: str | None = None
    content_type: str | None = None
    count_mode: int | None = None  # when set, run -n instead of -z
    headers: tuple[tuple[str, str], ...] = ()
    accept_encoding: str | None = None
    expected_status: int | None = None
    expected_content_encoding: str | None = None
    decode_probe_every: int = 0
    driver_only: bool = False


WORKLOAD_TABLE: dict[str, Workload] = {
    w.name: w
    for w in (
        Workload("options", "OPTIONS", "/"),
        Workload("head-4k", "HEAD", "/fs/4k.bin"),
        Workload("get-4k", "GET", "/fs/4k.bin"),
        Workload("get-64m", "GET", "/fs/64m.bin", count_mode=100),
        Workload(
            "put-4k",
            "PUT",
            "/fs/put-4k.bin",
            body="a" * 4096,
            content_type="application/octet-stream",
        ),
        Workload(
            "propfind-0",
            "PROPFIND",
            "/fs/dir-100/entry-0000.txt",
            body=PROPFIND_ALLPROP_BODY,
            content_type="application/xml",
        ),
        Workload(
            "propfind-1-10",
            "PROPFIND",
            "/fs/dir-10",
            body=PROPFIND_ALLPROP_BODY,
            content_type="application/xml",
            headers=(("Depth", "1"),),
        ),
        Workload(
            "propfind-1-100",
            "PROPFIND",
            "/fs/dir-100",
            body=PROPFIND_ALLPROP_BODY,
            content_type="application/xml",
            headers=(("Depth", "1"),),
        ),
        Workload(
            "propfind-1-1000",
            "PROPFIND",
            "/fs/dir-1000",
            body=PROPFIND_ALLPROP_BODY,
            content_type="application/xml",
            headers=(("Depth", "1"),),
        ),
        Workload(
            "propfind-basic-1000",
            "PROPFIND",
            "/fs/dir-1000",
            body=PROPFIND_BASIC_BODY,
            content_type="application/xml",
            headers=(("Depth", "1"),),
        ),
        Workload(
            "propfind-mem-1000",
            "PROPFIND",
            "/memory/dir-1000",
            body=PROPFIND_ALLPROP_BODY,
            content_type="application/xml",
            headers=(("Depth", "1"),),
        ),
        Workload(
            "copy-4k",
            "COPY",
            "/fs/4k.bin",
        ),
        Workload(
            "get-4k-text-gzip",
            "GET",
            "/fs/4k.txt",
            accept_encoding="gzip",
            expected_status=200,
            expected_content_encoding="gzip",
            decode_probe_every=5,
            driver_only=True,
        ),
        Workload(
            "get-64m-text-gzip",
            "GET",
            "/fs/64m.txt",
            count_mode=10,
            accept_encoding="gzip",
            expected_status=200,
            expected_content_encoding="gzip",
            decode_probe_every=10,
            driver_only=True,
        ),
        Workload(
            "get-64m-text-gzip-stream",
            "GET",
            "/fs/64m.txt",
            accept_encoding="gzip",
            expected_status=200,
            expected_content_encoding="gzip",
            decode_probe_every=10,
            driver_only=True,
        ),
        Workload(
            "get-64m-text-identity",
            "GET",
            "/fs/64m.txt",
            count_mode=10,
            accept_encoding="identity",
            expected_status=200,
            expected_content_encoding="identity",
            driver_only=True,
        ),
        Workload(
            "get-4k-html-gzip",
            "GET",
            "/fs/4k.html",
            accept_encoding="gzip",
            expected_status=200,
            expected_content_encoding="gzip",
            decode_probe_every=5,
            driver_only=True,
        ),
        Workload(
            "get-1m-incompressible-gzip",
            "GET",
            "/fs/1m-incompressible.txt",
            count_mode=50,
            accept_encoding="gzip",
            expected_status=200,
            expected_content_encoding="gzip",
            decode_probe_every=10,
            driver_only=True,
        ),
        Workload(
            "get-64m-bypass-identity",
            "GET",
            "/fs/64m.bin",
            count_mode=10,
            accept_encoding="gzip",
            expected_status=200,
            expected_content_encoding="identity",
            driver_only=True,
        ),
        Workload(
            "propfind-1-1000-gzip",
            "PROPFIND",
            "/fs/dir-1000",
            body=PROPFIND_ALLPROP_BODY,
            content_type="application/xml",
            headers=(("Depth", "1"),),
            accept_encoding="gzip",
            expected_status=207,
            expected_content_encoding="gzip",
            decode_probe_every=10,
            driver_only=True,
        ),
    )
}


def _compression_workload(
    name: str,
    path: str,
    encoding: str,
    *,
    accept_encoding: str | None = None,
    count_mode: int | None = None,
    expected_content_encoding: str | None,
    decode_probe_every: int = 10,
) -> Workload:
    return Workload(
        name=name,
        method="GET",
        path=path,
        count_mode=count_mode,
        accept_encoding=encoding if accept_encoding is None else accept_encoding,
        expected_status=200,
        expected_content_encoding=expected_content_encoding,
        decode_probe_every=decode_probe_every,
        driver_only=True,
    )


_COMPRESSION_FIXTURE_WORKLOADS: tuple[tuple[str, str, int | None, int], ...] = (
    ("512b-text", "/fs/512b.txt", None, 10),
    ("1k-text", "/fs/1k.txt", None, 10),
    ("2k-text", "/fs/2k.txt", None, 10),
    ("4k-text", "/fs/4k.txt", None, 5),
    ("16k-text", "/fs/16k.txt", None, 10),
    ("64k-text", "/fs/64k.txt", None, 10),
    ("4k-json", "/fs/4k.json", None, 10),
    ("64k-json", "/fs/64k.json", None, 10),
    ("4k-html", "/fs/4k.html", None, 5),
    ("1m-incompressible", "/fs/1m-incompressible.txt", 50, 10),
    ("64m-text", "/fs/64m.txt", 10, 10),
)
_THRESHOLD_FIXTURES: tuple[tuple[str, str], ...] = (
    ("512b-text", "/fs/512b.txt"),
    ("1k-text", "/fs/1k.txt"),
    ("2k-text", "/fs/2k.txt"),
    ("4k-text", "/fs/4k.txt"),
    ("16k-text", "/fs/16k.txt"),
    ("64k-text", "/fs/64k.txt"),
    ("4k-json", "/fs/4k.json"),
    ("64k-json", "/fs/64k.json"),
    ("4k-html", "/fs/4k.html"),
)
_COMPRESSION_ENCODINGS: tuple[str, ...] = ("gzip", "deflate", "zstd")

for _encoding in _COMPRESSION_ENCODINGS:
    for _prefix, _path, _count_mode, _probe_every in _COMPRESSION_FIXTURE_WORKLOADS:
        _name = f"get-{_prefix}-{_encoding}"
        if _name not in WORKLOAD_TABLE:
            WORKLOAD_TABLE[_name] = _compression_workload(
                _name,
                _path,
                _encoding,
                count_mode=_count_mode,
                expected_content_encoding=_encoding,
                decode_probe_every=_probe_every,
            )
    _stream_name = f"get-64m-text-{_encoding}-stream"
    if _stream_name not in WORKLOAD_TABLE:
        WORKLOAD_TABLE[_stream_name] = _compression_workload(
            _stream_name,
            "/fs/64m.txt",
            _encoding,
            expected_content_encoding=_encoding,
        )
    _incompressible_stream_name = f"get-1m-incompressible-{_encoding}-stream"
    if _incompressible_stream_name not in WORKLOAD_TABLE:
        WORKLOAD_TABLE[_incompressible_stream_name] = _compression_workload(
            _incompressible_stream_name,
            "/fs/1m-incompressible.txt",
            _encoding,
            expected_content_encoding=_encoding,
        )
    _forced_name = f"get-512b-text-forced-{_encoding}"
    if _forced_name not in WORKLOAD_TABLE:
        WORKLOAD_TABLE[_forced_name] = _compression_workload(
            _forced_name,
            "/fs/512b.txt",
            _encoding,
            accept_encoding=f"{_encoding}, identity;q=0",
            expected_content_encoding=_encoding,
        )
    for _prefix, _path in _THRESHOLD_FIXTURES:
        _threshold_name = f"get-{_prefix}-{_encoding}-threshold"
        WORKLOAD_TABLE[_threshold_name] = _compression_workload(
            _threshold_name,
            _path,
            _encoding,
            expected_content_encoding=None,
        )

_boundary_identity = "get-512b-text-identity"
if _boundary_identity not in WORKLOAD_TABLE:
    WORKLOAD_TABLE[_boundary_identity] = _compression_workload(
        _boundary_identity,
        "/fs/512b.txt",
        "gzip",
        expected_content_encoding="identity",
    )
_incompressible_identity = "get-1m-incompressible-identity"
if _incompressible_identity not in WORKLOAD_TABLE:
    WORKLOAD_TABLE[_incompressible_identity] = _compression_workload(
        _incompressible_identity,
        "/fs/1m-incompressible.txt",
        "identity",
        expected_content_encoding="identity",
    )

_propfind_gzip = WORKLOAD_TABLE["propfind-1-1000-gzip"]
for _encoding in ("deflate", "zstd"):
    _name = f"propfind-1-1000-{_encoding}"
    WORKLOAD_TABLE[_name] = replace(
        _propfind_gzip,
        name=_name,
        accept_encoding=_encoding,
        expected_content_encoding=_encoding,
    )

WORKLOAD_TABLE["propfind-1-1000-identity"] = replace(
    _propfind_gzip,
    name="propfind-1-1000-identity",
    accept_encoding="identity",
    expected_content_encoding="identity",
    decode_probe_every=0,
)
WORKLOAD_TABLE["get-4k-text-identity"] = _compression_workload(
    "get-4k-text-identity",
    "/fs/4k.txt",
    "identity",
    expected_content_encoding="identity",
    decode_probe_every=0,
)
WORKLOAD_TABLE["get-64m-text-identity-stream"] = _compression_workload(
    "get-64m-text-identity-stream",
    "/fs/64m.txt",
    "identity",
    expected_content_encoding="identity",
    decode_probe_every=0,
)
WORKLOAD_TABLE["get-64m-bypass-identity-stream"] = _compression_workload(
    "get-64m-bypass-identity-stream",
    "/fs/64m.bin",
    "gzip",
    expected_content_encoding="identity",
)
for _encoding in _COMPRESSION_ENCODINGS:
    _head_name = f"head-4k-text-{_encoding}"
    WORKLOAD_TABLE[_head_name] = Workload(
        name=_head_name,
        method="HEAD",
        path="/fs/4k.txt",
        accept_encoding=_encoding,
        expected_status=200,
        expected_content_encoding=_encoding,
        driver_only=True,
    )
WORKLOAD_TABLE["get-4k-text-refused"] = Workload(
    name="get-4k-text-refused",
    method="GET",
    path="/fs/4k.txt",
    accept_encoding="identity;q=0",
    expected_status=406,
    expected_content_encoding="identity",
    driver_only=True,
)

COMPRESSION_WORKLOADS: tuple[str, ...] = tuple(
    name
    for _encoding in _COMPRESSION_ENCODINGS
    for name in (
        f"get-4k-text-{_encoding}",
        f"get-64m-text-{_encoding}-stream",
        f"get-1m-incompressible-{_encoding}-stream",
        f"propfind-1-1000-{_encoding}",
    )
) + (
    "get-4k-text-identity",
    "get-64m-text-identity-stream",
    "get-1m-incompressible-identity",
    "propfind-1-1000-identity",
    "get-64m-bypass-identity-stream",
)
COMPRESSION_BOUNDARY_WORKLOADS: tuple[str, ...] = (
    "get-512b-text-identity",
    "get-1k-text-gzip",
    "get-1k-text-deflate",
    "get-1k-text-zstd",
    "get-512b-text-forced-gzip",
    "get-512b-text-forced-deflate",
    "get-512b-text-forced-zstd",
    "head-4k-text-gzip",
    "head-4k-text-deflate",
    "head-4k-text-zstd",
    "get-4k-text-refused",
)
COMPRESSION_THRESHOLD_WORKLOADS: tuple[str, ...] = tuple(
    f"get-{entry[0]}-{encoding}-threshold"
    for encoding in _COMPRESSION_ENCODINGS
    for entry in _THRESHOLD_FIXTURES
)
WORKLOAD_SUITES: dict[str, tuple[str, ...]] = {
    "compression": COMPRESSION_WORKLOADS,
    "compression-boundary": COMPRESSION_BOUNDARY_WORKLOADS,
    "compression-threshold": COMPRESSION_THRESHOLD_WORKLOADS,
}
WORKLOAD_SUITE_NAMES: tuple[str, ...] = tuple(WORKLOAD_SUITES)

DEFAULT_WORKLOADS: tuple[str, ...] = (
    "options",
    "head-4k",
    "get-4k",
    "get-64m",
    "put-4k",
    "propfind-0",
    "propfind-1-10",
    "propfind-1-100",
    "propfind-1-1000",
)
QUICK_WORKLOADS: tuple[str, ...] = ("get-4k", "propfind-1-100")


def resolve_workloads(
    names: Sequence[str], *, quick: bool, suite: str | None = None
) -> tuple[Workload, ...]:
    if suite is not None:
        if names:
            raise ToolError("workload suite cannot be combined with -w/--workload")
        if quick:
            raise ToolError("workload suite cannot be combined with --quick")
        try:
            chosen = WORKLOAD_SUITES[suite]
        except KeyError:
            raise ToolError(f"unknown workload suite {suite!r}") from None
    else:
        chosen = (
            tuple(names) if names else (QUICK_WORKLOADS if quick else DEFAULT_WORKLOADS)
        )
    workloads: list[Workload] = []
    for name in chosen:
        workload = WORKLOAD_TABLE.get(name)
        if workload is None:
            raise ToolError(f"unknown workload {name!r}")
        workloads.append(workload)
    return tuple(workloads)


def resolve_concurrencies(
    concurrencies: Sequence[int],
    *,
    default: Sequence[int],
    quick: bool,
) -> tuple[int, ...]:
    chosen = (
        tuple(concurrencies) if concurrencies else ((1,) if quick else tuple(default))
    )
    if any(value <= 0 for value in chosen):
        raise ToolError("concurrency must be positive")
    return tuple(dict.fromkeys(chosen))


# ---------------------------------------------------------------------------
# bench samples
