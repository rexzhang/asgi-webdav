import random
from pathlib import Path

from asgi_webdav.constants import (
    DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH,
    DAVResponseBodyStream,
)

CLIENT_UA_FIREFOX = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:107.0) Gecko/20100101 Firefox/107.0"
CLIENT_UA_SAFARI = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.1 Safari/605.1.15"
CLIENT_UA_CHROME = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/107.0.0.0 Safari/537.36"

CLIENT_UA_MACOS_FINDER = "WebDAVFS/3.0.0 (03008000) Darwin/21.3.0 (x86_64)"
CLIENT_UA_WINDOWS_EXPLORER = "Microsoft-WebDAV-MiniRedir/10.0.19043"

PROJECT_ROOT_PATH = Path(__file__).parent.parent.parent

MANAGED_LOGGER_NAMES = (
    "asgi_webdav",
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
)


def get_bytes(length: int = DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH) -> bytes:
    return b"b0" * length


async def get_all_data_from_response_body_generator(
    body_generator: DAVResponseBodyStream,
) -> bytes:
    result = b""
    async for data, more_body in body_generator:
        result += data

    return result


def get_generate_random_bytes(length: int) -> bytes:
    return random.randbytes(length)
