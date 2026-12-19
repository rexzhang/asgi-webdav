from __future__ import annotations

import pprint
from dataclasses import dataclass, field
from logging import getLogger

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    DAVMethod,
    DAVResponseBodyStream,
    DAVResponseContentEncoding,
    DAVResponseContentRange,
    DAVResponseContentType,
    DAVSenderName,
)
from asgi_webdav.request import DAVRequest

from .common import get_response_body_generator
from .compression import process_response_compression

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

    async def process(self, config: Config, request: DAVRequest) -> None:
        if request.authorization_info:
            self.headers[b"Authentication-Info"] = request.authorization_info
        await process_response_compression(self, config, request)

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
