from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from asgi_webdav.constants import (
    RESPONSE_DATA_BLOCK_SIZE,
    DAVResponseBodyGenerator,
    DAVResponseContentEncoding,
)


def find_header_key(headers: dict[bytes, bytes], name: bytes) -> bytes | None:
    target = name.lower()
    for key in headers:
        if key.lower() == target:
            return key
    return None


def get_header(headers: dict[bytes, bytes], name: bytes) -> bytes | None:
    key = find_header_key(headers, name)
    if key is None:
        return None
    return headers[key]


def set_header(headers: dict[bytes, bytes], name: bytes, value: bytes) -> None:
    key = find_header_key(headers, name)
    if key is not None and key != name:
        del headers[key]
    headers[name] = value


def remove_header(headers: dict[bytes, bytes], name: bytes) -> None:
    key = find_header_key(headers, name)
    if key is not None:
        del headers[key]


def merge_vary_value(existing: bytes | None, field: bytes) -> bytes:
    if existing is None:
        return field

    existing_tokens = [
        token.strip().lower() for token in existing.split(b",") if token.strip()
    ]
    if not existing_tokens:
        return field
    if b"*" in existing_tokens or field.lower() in existing_tokens:
        return existing
    return existing + b", " + field


def merge_vary_header(headers: dict[bytes, bytes], field: bytes) -> None:
    key = find_header_key(headers, b"Vary")
    if key is None:
        headers[b"Vary"] = field
        return
    headers[key] = merge_vary_value(headers[key], field)


def response_start_headers(headers: dict[bytes, bytes]) -> list[tuple[bytes, bytes]]:
    merged: dict[bytes, bytes] = dict()
    for raw_key, value in headers.items():
        key = raw_key.lower()
        existing = merged.get(key)
        if existing is not None:
            if key == b"vary":
                merged[key] = merge_vary_value(existing, value)
            else:
                merged[key] = value
        else:
            merged[key] = value
    return list(merged.items())


async def get_response_body_generator(
    content: bytes | None = None,
    content_range_start: int | None = None,
    content_range_end: int | None = None,
    block_size: int = RESPONSE_DATA_BLOCK_SIZE,
) -> DAVResponseBodyGenerator:
    if content is None:
        # return empty response
        yield b"", False
        return

    # have content
    if content_range_start is None:
        start = 0
    else:
        start = content_range_start
    if content_range_end is None:
        content_range_end = len(content) - 1

    more_body = True
    while more_body:
        end = start + block_size - 1
        if end >= content_range_end:
            end = content_range_end
            body = content[start : end + 1]

            more_body = False

        else:
            body = content[start : end + 1]

            more_body = True
            start += block_size

        yield body, more_body


@dataclass(frozen=True, slots=True)
class EncodingDecision:
    encoding: DAVResponseContentEncoding | None
    identity_acceptable: bool


class CompressorLike(Protocol):
    def compress(self, data: bytes | memoryview) -> bytes: ...  # pragma: no cover

    def flush(self) -> bytes: ...  # pragma: no cover
