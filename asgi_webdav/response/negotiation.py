from __future__ import annotations

import re

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    DEFAULT_COMPRESSION_CONTENT_TYPE_RULE,
    DAVResponseContentEncoding,
)

from .common import EncodingDecision


def _enabled_compression_encodings(
    config: Config,
) -> list[tuple[DAVResponseContentEncoding, str, int]]:
    encodings: list[tuple[DAVResponseContentEncoding, str, int]] = list()
    if config.compression.enable_zstd:
        encodings.append((DAVResponseContentEncoding.ZSTD, "zstd", 0))
    if config.compression.enable_deflate:
        encodings.append((DAVResponseContentEncoding.DEFLATE, "deflate", 1))
    if config.compression.enable_gzip:
        encodings.append((DAVResponseContentEncoding.GZIP, "gzip", 2))
    return encodings


def _select_content_encoding(
    config: Config, qualities: dict[str, float] | None
) -> EncodingDecision:
    if qualities is None:
        return EncodingDecision(DAVResponseContentEncoding.IDENTITY, True)

    enabled = _enabled_compression_encodings(config)

    wildcard_quality = qualities.get("*")
    candidates: list[tuple[float, int, DAVResponseContentEncoding]] = list()
    for encoding, token, order in enabled:
        quality = qualities.get(token, wildcard_quality)
        if quality is not None and quality > 0:
            candidates.append((quality, -order, encoding))

    if "identity" in qualities:
        identity_quality: float | None = qualities["identity"]
    elif wildcard_quality is not None:
        identity_quality = wildcard_quality
    else:
        identity_quality = None
    identity_acceptable = identity_quality is None or identity_quality > 0

    if candidates:
        best_quality, _order, best_encoding = max(candidates)
        if identity_quality is not None and identity_quality > best_quality:
            return EncodingDecision(
                DAVResponseContentEncoding.IDENTITY, identity_acceptable
            )
        return EncodingDecision(best_encoding, identity_acceptable)

    if identity_acceptable:
        return EncodingDecision(DAVResponseContentEncoding.IDENTITY, True)
    return EncodingDecision(None, False)


def can_be_compressed(
    content_type_from_header: str, content_type_user_rule: str
) -> bool:
    media_type = content_type_from_header.split(";", 1)[0].strip().lower()
    if re.match(
        DEFAULT_COMPRESSION_CONTENT_TYPE_RULE,
        media_type,
        flags=re.IGNORECASE,
    ):
        return True
    if content_type_user_rule != "" and re.match(
        content_type_user_rule, content_type_from_header
    ):
        return True
    return False
