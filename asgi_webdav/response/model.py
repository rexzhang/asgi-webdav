from __future__ import annotations

import pprint
from dataclasses import dataclass, field
from logging import getLogger

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH,
    DAVMethod,
    DAVResponseBodyStream,
    DAVResponseContentEncoding,
    DAVResponseContentRange,
    DAVResponseContentType,
    DAVSenderName,
)
from asgi_webdav.request import DAVRequest

from .common import (
    EncodingDecision,
    get_header,
    get_response_body_generator,
    merge_vary_header,
    remove_header,
    set_header,
)
from .negotiation import (
    _enabled_compression_encodings,
    _select_content_encoding,
    can_be_compressed,
)

logger = getLogger(__name__)


@dataclass(slots=True)
class DAVResponse:
    """provider.implement => provider.DavProvider => WebDAV
    - when content is stream, better provide content_length
    """

    status: int
    headers: dict[bytes, bytes] = field(default_factory=dict)

    content: bytes | DAVResponseBodyStream = b""
    content_body_generator: DAVResponseBodyStream = field(init=False)
    content_length: int | None = None  # for content_range is None
    representation_length: int | None = None
    content_range: DAVResponseContentRange | None = None
    content_range_support: bool = False

    response_type: DAVResponseContentType = DAVResponseContentType.HTML
    matched_sender_name: DAVSenderName = field(init=False)
    content_encoding: DAVResponseContentEncoding | None = field(
        init=False, default=None
    )

    def __post_init__(self) -> None:
        if isinstance(self.content, bytes):
            self.content_body_generator = get_response_body_generator(self.content)
            if self.content_length is None:
                self.content_length = len(self.content)
        else:
            self.content_body_generator = self.content

        if self.content_range_support:
            self.headers[b"Accept-Ranges"] = b"bytes"

        match self.response_type:
            case DAVResponseContentType.HTML:
                self.headers[b"Content-Type"] = b"text/html"
            case DAVResponseContentType.XML:
                self.headers[b"Content-Type"] = b"application/xml"

    async def aclose(self) -> None:
        try:
            await self.content_body_generator.aclose()
        except Exception as e:
            logger.warning(f"close response body generator failed: {e}")

    def _is_compressible_response(self, config: Config, *, length: int | None) -> bool:
        if not config.compression.enable or not _enabled_compression_encodings(config):
            return False
        if self.status < 200 or self.status in {204, 205, 206, 304, 416}:
            return False
        if self.content_range is not None:
            return False
        if get_header(self.headers, b"Content-Encoding") is not None:
            return False
        if length == 0:
            return False
        content_type = get_header(self.headers, b"Content-Type")
        if content_type is None:
            return False
        return can_be_compressed(
            content_type.decode("latin-1"),
            config.compression.content_type_user_rule,
        )

    def _choose_encoding(
        self,
        config: Config,
        qualities: dict[str, float] | None,
        *,
        length: int | None,
    ) -> EncodingDecision:
        decision = _select_content_encoding(config, qualities)
        if (
            length is not None
            and length < DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH
            and decision.identity_acceptable
        ):
            return EncodingDecision(DAVResponseContentEncoding.IDENTITY, True)
        return decision

    def _apply_encoded_headers(self, encoding: DAVResponseContentEncoding) -> None:
        set_header(
            self.headers,
            b"Content-Encoding",
            encoding.value.encode("ascii"),
        )
        etag = get_header(self.headers, b"ETag")
        if etag is not None and not etag.startswith(b"W/"):
            set_header(self.headers, b"ETag", b"W/" + etag)

    async def _reject_not_acceptable(self) -> None:
        await self.aclose()
        retained: dict[bytes, bytes] = dict()
        for key, value in self.headers.items():
            if key.lower() in {
                b"authentication-info",
                b"www-authenticate",
                b"vary",
            }:
                retained[key] = value
        self.headers = retained
        self.status = 406
        self.content = b""
        self.content_body_generator = get_response_body_generator(b"")
        self.content_length = 0
        self.content_range = None
        self.representation_length = None
        self.content_encoding = None
        self.matched_sender_name = DAVSenderName.RAW

    def _process_head(
        self, config: Config, request: DAVRequest, length: int
    ) -> EncodingDecision:
        if not self._is_compressible_response(config, length=length):
            self.matched_sender_name = DAVSenderName.RAW
            self.content_length = length if length > 0 else 0
            return EncodingDecision(DAVResponseContentEncoding.IDENTITY, True)

        decision = self._choose_encoding(
            config, request.accept_encoding_qualities, length=length
        )
        merge_vary_header(self.headers, b"Accept-Encoding")
        if decision.encoding is None:
            return decision

        self.content_encoding = decision.encoding
        self.matched_sender_name = DAVSenderName.RAW
        if decision.encoding is DAVResponseContentEncoding.IDENTITY:
            self.content_length = length
            return decision

        self.content_length = None
        remove_header(self.headers, b"Content-Length")
        self._apply_encoded_headers(decision.encoding)
        return decision

    async def process(self, config: Config, request: DAVRequest) -> None:
        if request.authorization_info:
            self.headers[b"Authentication-Info"] = request.authorization_info

        self.content_encoding = None
        if request.method == DAVMethod.HEAD:
            if self.representation_length is None:
                self.matched_sender_name = DAVSenderName.RAW
                return
            decision = self._process_head(config, request, self.representation_length)
            if decision.encoding is None:
                await self._reject_not_acceptable()
            return

        length = self.content_length
        if not self._is_compressible_response(config, length=length):
            self.matched_sender_name = DAVSenderName.RAW
            return

        decision = self._choose_encoding(
            config, request.accept_encoding_qualities, length=length
        )
        merge_vary_header(self.headers, b"Accept-Encoding")
        if decision.encoding is None:
            await self._reject_not_acceptable()
            return

        self.content_encoding = decision.encoding
        if decision.encoding is DAVResponseContentEncoding.IDENTITY:
            self.matched_sender_name = DAVSenderName.RAW
            return

        self._apply_encoded_headers(decision.encoding)
        match decision.encoding:
            case DAVResponseContentEncoding.ZSTD:
                self.matched_sender_name = DAVSenderName.ZSTD
            case DAVResponseContentEncoding.DEFLATE:
                self.matched_sender_name = DAVSenderName.DEFLATE
            case DAVResponseContentEncoding.GZIP:
                self.matched_sender_name = DAVSenderName.GZIP

    def __repr__(self) -> str:
        fields = [
            self.status,
            "bytes" if isinstance(self.content, bytes) else "DAVResponseBodyStream",
            self.content_length,
            self.content_range,
            self.response_type,
            (
                self.matched_sender_name
                if hasattr(self, "matched_sender_name")
                else "UNSET"
            ),
        ]
        s = "|".join([str(field) for field in fields])
        s += f"\n{pprint.pformat(self.headers)}"
        return s


class DAVResponseMethodNotAllowed(DAVResponse):
    def __init__(self, method: DAVMethod):
        content = f"method:{method.value} is not support method".encode()
        super().__init__(status=405, content=content, content_length=len(content))
