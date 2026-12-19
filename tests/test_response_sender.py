import gzip
import sys
import zlib

import pytest
from icecream import ic

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    # bare ignore on purpose: mypy analyzes as py3.11 so this else branch
    # is live and backports may be missing; drop when mypy python_version
    # moves to 3.15
    from backports import zstd  # type: ignore  # pragma: no cover

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH,
    DAVCompressLevel,
    DAVRangeType,
    DAVResponseContentEncoding,
    DAVResponseContentRange,
)
from asgi_webdav.response import (
    DAVResponse,
    DAVSenderAbc,
    DAVSenderCompressionAbc,
    DAVSenderDeflate,
    DAVSenderGzip,
    DAVSenderRaw,
    DAVSenderZstd,
)
from asgi_webdav.response.compression import compression_level_for

from .kits.asgi import ASGIFakeSend
from .kits.common import get_bytes, get_generate_random_bytes

DECOMPRESS_CONTENT_1 = get_bytes(DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH)
DECOMPRESS_CONTENT_2 = get_generate_random_bytes(
    DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH
)


class BaseTestSender:
    sender_name: bytes

    def get_dav_sender(self, config: Config, response: DAVResponse) -> DAVSenderAbc:
        raise NotImplementedError


class TestDAVSenderRaw(BaseTestSender):
    sender_name = b"DAVSenderRaw"

    def get_dav_sender(self, config: Config, response: DAVResponse) -> DAVSenderAbc:
        return DAVSenderRaw(config, response)

    async def test_empty_content(self) -> None:
        dav_sender = self.get_dav_sender(Config(), DAVResponse(200))
        fake_send = ASGIFakeSend()

        await dav_sender.send_it(fake_send)
        ic(fake_send)

        assert fake_send.status == 200
        headers = dict(fake_send.headers)
        assert headers[b"content-type"] == b"text/html"
        assert headers[b"content-length"] == b"0"
        assert fake_send.start_event is not None
        assert "trailers" not in fake_send.start_event
        assert fake_send.bodys == [b""]
        assert fake_send.body_content_length == 0

    async def test_have_content(self) -> None:
        # have content
        body_content = DECOMPRESS_CONTENT_1
        body_content_lenght = len(body_content)
        config = Config()
        config.compression.enable = False

        dav_sender = self.get_dav_sender(config, DAVResponse(200, content=body_content))
        fake_send = ASGIFakeSend()

        await dav_sender.send_it(fake_send)
        ic(fake_send)

        assert fake_send.status == 200
        headers = dict(fake_send.headers)
        assert headers[b"content-type"] == b"text/html"
        assert headers[b"content-length"] == f"{body_content_lenght}".encode()
        assert fake_send.start_event is not None
        assert "trailers" not in fake_send.start_event
        assert fake_send.bodys != [b""]
        assert fake_send.body_content_length == body_content_lenght

    async def test_have_content_with_content_range(self) -> None:
        # have content
        body_content = DECOMPRESS_CONTENT_1
        body_content_lenght = len(body_content)
        config = Config()
        config.compression.enable = False

        dav_sender = self.get_dav_sender(
            config,
            DAVResponse(
                200,
                content=body_content,
                content_range=DAVResponseContentRange(
                    DAVRangeType.RANGE, 0, 100, body_content_lenght
                ),
            ),
        )
        fake_send = ASGIFakeSend()

        await dav_sender.send_it(fake_send)
        ic(fake_send)

        headers = dict(fake_send.headers)
        assert (
            headers[b"content-range"] == f"bytes 0-100/{body_content_lenght}".encode()
        )
        assert headers[b"content-length"] == b"101"


class BaseTestCompressionSender(BaseTestSender):
    minimum_magic_block_size: int

    def get_dav_sender(
        self, config: Config, response: DAVResponse
    ) -> DAVSenderCompressionAbc:
        raise NotImplementedError

    def get_decompress_content(self, bodys: list[bytes]) -> bytes:
        raise NotImplementedError

    async def test_empty_content(self) -> None:
        dav_sender = self.get_dav_sender(Config(), DAVResponse(200))
        fake_send = ASGIFakeSend()

        await dav_sender.send_it(fake_send)
        ic(fake_send)

        assert fake_send.status == 200
        headers = dict(fake_send.headers)
        assert headers[b"content-type"] == b"text/html"
        assert fake_send.start_event is not None
        assert "trailers" not in fake_send.start_event
        # --- magic token
        ic(fake_send.bodys)
        assert fake_send.body_content_length >= self.minimum_magic_block_size

    async def base_test_have_content(self, config: Config, body_content: bytes) -> None:
        body_content_lenght = len(body_content)

        dav_sender = self.get_dav_sender(config, DAVResponse(200, content=body_content))
        fake_send = ASGIFakeSend()

        await dav_sender.send_it(fake_send)
        ic(fake_send)

        assert fake_send.status == 200
        headers = dict(fake_send.headers)
        assert headers[b"content-type"] == b"text/html"
        assert headers[b"content-encoding"] == self.sender_name
        assert int(headers[b"content-length"]) == fake_send.body_content_length
        assert b"transfer-encoding" not in headers
        assert (
            headers[b"x-uncompressed-content-length"]
            == f"{body_content_lenght}".encode()
        )
        assert fake_send.start_event is not None
        assert "trailers" not in fake_send.start_event
        assert fake_send.bodys != [b""]

        # --- uncompressed content
        decompress_content = self.get_decompress_content(fake_send.bodys)
        assert decompress_content == body_content
        assert len(decompress_content) == body_content_lenght

    def _get_default_config(self) -> Config:
        config = Config()
        config.compression.enable = True
        config.compression.enable_zstd = True
        config.compression.enable_deflate = False
        config.compression.enable_gzip = False

        return config

    async def test_have_content_1_recommend(self) -> None:
        config = self._get_default_config()
        await self.base_test_have_content(config, DECOMPRESS_CONTENT_1)

    async def test_have_content_1_fast(self) -> None:
        config = self._get_default_config()
        config.compression.level = DAVCompressLevel.FAST
        await self.base_test_have_content(config, DECOMPRESS_CONTENT_1)

    async def test_have_content_1_best(self) -> None:
        config = self._get_default_config()
        config.compression.level = DAVCompressLevel.BEST
        await self.base_test_have_content(config, DECOMPRESS_CONTENT_1)

    async def test_have_content_2_recommend(self) -> None:
        config = self._get_default_config()
        await self.base_test_have_content(config, DECOMPRESS_CONTENT_2)

    async def test_have_content_2_fast(self) -> None:
        config = self._get_default_config()
        config.compression.level = DAVCompressLevel.FAST
        await self.base_test_have_content(config, DECOMPRESS_CONTENT_2)

    async def test_have_content_2_best(self) -> None:
        config = self._get_default_config()
        config.compression.level = DAVCompressLevel.BEST
        await self.base_test_have_content(config, DECOMPRESS_CONTENT_2)


class TestCompressionSenderZstd(BaseTestCompressionSender):
    sender_name: bytes = b"zstd"
    minimum_magic_block_size: int = 9

    def get_dav_sender(
        self, config: Config, response: DAVResponse
    ) -> DAVSenderCompressionAbc:
        return DAVSenderZstd(config, response)

    def get_decompress_content(self, bodys: list[bytes]) -> bytes:
        return zstd.decompress(b"".join(bodys))


class TestCompressionSenderDeflate(BaseTestCompressionSender):
    sender_name: bytes = b"deflate"
    minimum_magic_block_size: int = 1

    def get_dav_sender(
        self, config: Config, response: DAVResponse
    ) -> DAVSenderCompressionAbc:
        return DAVSenderDeflate(config, response)

    def get_decompress_content(self, bodys: list[bytes]) -> bytes:
        return zlib.decompress(b"".join(bodys))


class TestCompressionSenderGzip(BaseTestCompressionSender):
    sender_name: bytes = b"gzip"
    minimum_magic_block_size: int = 1

    def get_dav_sender(
        self, config: Config, response: DAVResponse
    ) -> DAVSenderCompressionAbc:
        return DAVSenderGzip(config, response)

    def get_decompress_content(self, bodys: list[bytes]) -> bytes:
        return gzip.decompress(b"".join(bodys))


def test_compression_level_mapping() -> None:
    expected = {
        DAVCompressLevel.FAST: {
            DAVResponseContentEncoding.GZIP: 1,
            DAVResponseContentEncoding.DEFLATE: zlib.Z_BEST_SPEED,
            DAVResponseContentEncoding.ZSTD: 1,
        },
        DAVCompressLevel.RECOMMEND: {
            DAVResponseContentEncoding.GZIP: 4,
            DAVResponseContentEncoding.DEFLATE: zlib.Z_DEFAULT_COMPRESSION,
            DAVResponseContentEncoding.ZSTD: zstd.COMPRESSION_LEVEL_DEFAULT,
        },
        DAVCompressLevel.BEST: {
            DAVResponseContentEncoding.GZIP: 9,
            DAVResponseContentEncoding.DEFLATE: zlib.Z_BEST_COMPRESSION,
            DAVResponseContentEncoding.ZSTD: 19,
        },
    }
    for level, encodings in expected.items():
        config = Config()
        config.compression.level = level
        response = DAVResponse(200, content=DECOMPRESS_CONTENT_1)
        senders = (
            DAVSenderGzip(config, response),
            DAVSenderDeflate(config, response),
            DAVSenderZstd(config, response),
        )
        actual = {
            DAVResponseContentEncoding.GZIP: senders[0].compress_level,
            DAVResponseContentEncoding.DEFLATE: senders[1].compress_level,
            DAVResponseContentEncoding.ZSTD: senders[2].compress_level,
        }
        assert actual == encodings


def test_compression_level_mapping_rejects_unsupported_encoding() -> None:
    with pytest.raises(ValueError):
        compression_level_for(
            DAVCompressLevel.FAST,
            DAVResponseContentEncoding.IDENTITY,
        )
