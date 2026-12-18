"""Benchmark workload table (request shapes per isolated hot spot)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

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


def resolve_workloads(names: Sequence[str], *, quick: bool) -> tuple[Workload, ...]:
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
