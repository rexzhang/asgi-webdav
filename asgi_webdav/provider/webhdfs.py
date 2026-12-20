from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from logging import getLogger
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, cast
from urllib.parse import quote, urlencode

from asgiref.typing import HTTPDisconnectEvent, HTTPRequestEvent
from lazy_imports import LazyModule as _LazyModule

from asgi_webdav.constants import (
    DEFAULT_PROVIDER_MAX_DEPTH,
    DAVDepth,
    DAVPath,
    DAVResponseBodyGenerator,
    DAVResponseBodyStream,
    DAVResponseContentRange,
    DAVTime,
)
from asgi_webdav.exceptions import (
    DAVExceptionPropfindFiniteDepth,
    DAVExceptionProviderInitFailed,
)
from asgi_webdav.helpers import guess_type
from asgi_webdav.property import DAVProperty, DAVPropertyBasicData
from asgi_webdav.property.types import (
    DAVPropertyIdentity,
    PropfindPolicy,
    select_propfind_extra,
)
from asgi_webdav.provider.common import (
    DAVProvider,
    DAVProviderFeature,
    get_response_content_range,
)
from asgi_webdav.request import DAVRequest

logger = getLogger(__name__)

if TYPE_CHECKING:
    import httpx2

    class _Httpx2Namespace(Protocol):
        AsyncClient: type[httpx2.AsyncClient]
        HTTPError: type[httpx2.HTTPError]
        HTTPStatusError: type[httpx2.HTTPStatusError]
        HTTPKerberosAuth: type[Any]

    _httpx2: _Httpx2Namespace
else:
    _httpx2 = _LazyModule(
        "from httpx2 import AsyncClient, HTTPError, HTTPStatusError\n"
        "from httpx2_kerberos import HTTPKerberosAuth",
        name=__name__,
    )


class FileStatus(TypedDict):
    fileId: int
    length: int
    modificationTime: int
    type: str


class WebHDFSProvider(DAVProvider):
    type = "webhdfs"
    feature = DAVProviderFeature(
        content_range=True,
        home_dir=True,
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        try:
            async_client = _httpx2.AsyncClient
            kerberos_auth = _httpx2.HTTPKerberosAuth
        except ImportError as exc:
            raise DAVExceptionProviderInitFailed(
                "httpx2 and httpx2_kerberos are required for WebHDFSProvider, please check your installation"
            ) from exc

        super().__init__(*args, **kwargs)
        self.uri = self.uri.rstrip("/")
        self.client = async_client(auth=kerberos_auth())

    def __repr__(self) -> str:
        return self.uri

    def _get_url_path(self, path: DAVPath, user_name: str | None) -> DAVPath:
        """Prepend the requested path with the home directory (if needed)."""
        if self.home_dir and user_name:
            return DAVPath(quote(f"/user/{user_name}")).add_child(
                quote(str(path), safe="/")
            )
        return DAVPath(quote(str(path), safe="/"))

    async def _get_dav_property_d1_infinity(
        self,
        dav_properties: dict[DAVPath, DAVProperty],
        request: DAVRequest,
        url_path: DAVPath,
        infinity: bool,
        depth_limit: int = DEFAULT_PROVIDER_MAX_DEPTH,
        policy: PropfindPolicy | None = None,
    ) -> None:
        if infinity:
            raise DAVExceptionPropfindFiniteDepth("PROPFIND depth limit exceeded")

        actual_url = self.uri + f"{url_path}?op=LISTSTATUS&doAs={request.user.username}"

        try:
            response = await self.client.get(actual_url)
            response.raise_for_status()
            data = response.json()

        except _httpx2.HTTPError:
            logger.exception("Exception in get dav property d1 infinity.")
            return

        for file_status in data["FileStatuses"]["FileStatus"]:
            sub_path = url_path.add_child(file_status.get("pathSuffix"))

            dav_properties[sub_path] = await self._create_dav_property_obj(
                request, sub_path, file_status, policy=policy
            )

        return

    async def _get_dav_property_d0(
        self,
        request: DAVRequest,
        url_path: DAVPath,
        policy: PropfindPolicy | None = None,
    ) -> tuple[int, DAVProperty]:
        status_code, file_status = await self._do_filestatus(request, url_path)
        return status_code, await self._create_dav_property_obj(
            request, url_path, file_status, policy=policy
        )

    async def _do_filestatus(
        self,
        request: DAVRequest,
        url_path: DAVPath,
        username: str | None = None,
    ) -> tuple[int, FileStatus]:
        if username is None:
            username = request.username or ""
        actual_url = self.uri + f"{url_path}?op=GETFILESTATUS&doAs={username}"
        response = await self.client.get(actual_url)
        response.raise_for_status()
        return response.status_code, response.json()["FileStatus"]

    async def _get_lock_target_status(
        self, request: DAVRequest, path: DAVPath
    ) -> FileStatus | None:
        username = request.username
        url_path = self._get_url_path(path, username)
        try:
            _, status = await self._do_filestatus(request, url_path, username=username)
        except _httpx2.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        return status

    async def _parent_collection_exists(
        self, request: DAVRequest, parent_dist_path: DAVPath
    ) -> bool:
        status = await self._get_lock_target_status(request, parent_dist_path)
        return status is not None and status.get("type") == "DIRECTORY"

    async def _lock_target_exists(
        self, request: DAVRequest, target_dist_path: DAVPath
    ) -> bool:
        return await self._get_lock_target_status(request, target_dist_path) is not None

    async def _create_dav_property_obj(
        self,
        request: DAVRequest,
        url_path: DAVPath,
        file_status: FileStatus,
        *,
        policy: PropfindPolicy | None = None,
    ) -> DAVProperty:
        if policy is None:
            policy = self.build_propfind_policy(request)

        is_collection = file_status.get("type") == "DIRECTORY"

        if is_collection:
            basic_data = DAVPropertyBasicData(
                is_collection=is_collection,
                display_name=url_path.name,
                creation_date=DAVTime.from_milliseconds(
                    float(file_status.get("modificationTime", 0.0))
                ),
                last_modified=DAVTime.from_milliseconds(
                    float(file_status.get("modificationTime", 0.0))
                ),
            )

        else:
            content_type, content_encoding = guess_type(self.config, url_path.name)
            charset = None

            basic_data = DAVPropertyBasicData(
                is_collection=is_collection,
                display_name=url_path.name,
                creation_date=DAVTime.from_milliseconds(
                    float(file_status.get("modificationTime", 0.0))
                ),
                last_modified=DAVTime.from_milliseconds(
                    float(file_status.get("modificationTime", 0.0))
                ),
                content_type=content_type or "",
                content_charset=charset,
                content_length=file_status.get("length", 0),
                content_encoding=content_encoding,
            )

        dav_property = DAVProperty(
            href_path=url_path, is_collection=is_collection, basic_data=basic_data
        )

        source_extra = _get_extra_property(file_status) if policy.fetch_extra else None
        extra_result = select_propfind_extra(policy, source_extra)
        dav_property.extra_data = extra_result.data
        dav_property.extra_not_found = extra_result.not_found

        return dav_property

    @staticmethod
    def _reject_propfind_infinity_depth(request: DAVRequest) -> None:
        if request.depth == DAVDepth.INFINITY:
            raise DAVExceptionPropfindFiniteDepth("PROPFIND depth limit exceeded")

    async def _do_propfind(self, request: DAVRequest) -> dict[DAVPath, DAVProperty]:
        self._reject_propfind_infinity_depth(request)

        dav_properties: dict[DAVPath, DAVProperty] = dict()
        policy = self.build_propfind_policy(request)

        url_path = self._get_url_path(request.dist_src_path, request.user.username)
        try:
            status_code, dav_property = await self._get_dav_property_d0(
                request, url_path, policy=policy
            )

            dav_properties[request.src_path] = dav_property

            if (
                request.depth != DAVDepth.ZERO
                and dav_properties[request.src_path].is_collection
            ):
                # is not d0 and is dir
                await self._get_dav_property_d1_infinity(
                    dav_properties=dav_properties,
                    request=request,
                    url_path=url_path,
                    infinity=request.depth == DAVDepth.INFINITY,
                    policy=policy,
                )

            return dav_properties

        except _httpx2.HTTPError:
            logger.exception("Exception in do propfind.")
            return dav_properties

    async def _do_proppatch(self, request: DAVRequest) -> int:
        # WebDAV does not natively support the access time property, but HDFS does.
        # Since WebDAV clients cannot provide an access time, we set HDFS access time to match the modification time.

        # WebDAV does not include a 'group' property as part of its standard properties.
        # WebDAV does not expose the ability to modify 'owner'

        # HDFS does not support creation time, while WebDAV does.
        # WebDAV allows setting the creation time as a separate property,
        # but this information is unavailable or unsupported in HDFS.

        # Permissions are managed through the 'acl' property, which is part of the WebDAV ACL extension.
        # The 'acl' property is not supported in this implementation.

        parent_exists, file_exists, is_collection = await self._precheck_source(request)
        if not file_exists:
            return 404

        return 207

    async def _do_mkcol(self, request: DAVRequest) -> int:
        parent_exists, dir_exists, _ = await self._precheck_source(request)
        url_path = self._get_url_path(request.dist_src_path, request.user.username)
        actual_url = self.uri + f"{url_path}?op=MKDIRS&doAs={request.user.username}"
        if not parent_exists:
            return 409
        if dir_exists:
            return 405
        # NOTE: dead code kept on purpose — MKCOL never parses a body, so
        # body_is_parsed_success is always False here and this receive can
        # not run; the 415-on-body and the disconnect handling live in the
        # base do_mkcol gate
        # if request.body_is_parsed_success and await request.receive():
        #     return 415

        try:
            response = await self.client.put(actual_url)
            response.raise_for_status()
            return 201

        except _httpx2.HTTPError as error:
            logger.exception("Exception in do mkcol.")
            if isinstance(error, _httpx2.HTTPStatusError):
                return error.response.status_code
            return 500

    async def _do_get(self, request: DAVRequest) -> tuple[
        int,
        DAVPropertyBasicData | None,
        DAVResponseBodyStream | None,
        DAVResponseContentRange | None,
    ]:
        url_path = self._get_url_path(request.dist_src_path, request.user.username)
        try:
            status_response, dav_property = await self._get_dav_property_d0(
                request, url_path
            )
            if dav_property.is_collection:
                return status_response, dav_property.basic_data, None, None

            content_length = dav_property.basic_data.content_length

            if not request.ranges:
                # no Range header: response the entire file
                return (
                    200,
                    dav_property.basic_data,
                    self._dav_response_data_generator(
                        request, url_path, 0, content_length - 1
                    ),
                    None,
                )

            response_content_range = get_response_content_range(
                request_ranges=request.ranges,
                file_size=content_length,
            )
            if response_content_range is None:
                # Range is not satisfiable
                # https://datatracker.ietf.org/doc/html/rfc7233#section-4.4
                return (416, dav_property.basic_data, None, None)

            if request.if_range and not request.if_range.match(
                etag=dav_property.basic_data.etag,
                last_modified=dav_property.basic_data.last_modified.http_date,
            ):
                # If-Range validator does not match: ignore Range,
                # response the entire file
                # https://datatracker.ietf.org/doc/html/rfc7233#section-3.2
                return (
                    200,
                    dav_property.basic_data,
                    self._dav_response_data_generator(
                        request, url_path, 0, content_length - 1
                    ),
                    None,
                )

            # --- response file in range
            body_generator = self._dav_response_data_generator(
                request,
                url_path,
                response_content_range.content_start,
                response_content_range.content_end,
            )
            return (
                206,
                dav_property.basic_data,
                body_generator,
                response_content_range,
            )

        except _httpx2.HTTPError as error:
            logger.exception("Exception in do get.")
            if isinstance(error, _httpx2.HTTPStatusError):
                return error.response.status_code, None, None, None
            return 500, None, None, None

    async def _dav_response_data_generator(
        self,
        request: DAVRequest,
        url_path: DAVPath,
        content_range_start: int | None = None,
        content_range_end: int | None = None,
    ) -> DAVResponseBodyGenerator:
        actual_url = self.uri + f"{url_path}?op=OPEN&doAs={request.user.username}"

        if content_range_start:
            actual_url += f"&offset={content_range_start}"
            if content_range_end:
                actual_url += f"&length={content_range_end - content_range_start + 1}"
        elif content_range_end:
            actual_url += f"&length={content_range_end + 1}"

        async with self.client.stream(
            "GET", actual_url, follow_redirects=True
        ) as response:
            response.raise_for_status()
            previous_chunk = None
            async for chunk in response.aiter_bytes():
                if not previous_chunk:
                    previous_chunk = chunk
                    continue
                yield previous_chunk, True
                previous_chunk = chunk

            yield previous_chunk or b"", False

    async def _do_head(
        self, request: DAVRequest
    ) -> tuple[int, DAVPropertyBasicData | None]:
        url_path = self._get_url_path(request.dist_src_path, request.user.username)
        try:
            status_response, dav_property = await self._get_dav_property_d0(
                request, url_path
            )
            return 200, dav_property.basic_data

        except _httpx2.HTTPError as error:
            logger.exception("Exception in do head.")
            if isinstance(error, _httpx2.HTTPStatusError):
                return error.response.status_code, None
            return 500, None

    async def _do_delete(self, request: DAVRequest) -> int:
        parent_exists, file_exists, is_collection = await self._precheck_source(request)
        if not file_exists:
            return 404

        url_path = self._get_url_path(request.dist_src_path, request.user.username)
        actual_url = (
            self.uri
            + f"{url_path}?op=DELETE&recursive=true&doAs={request.user.username}"
        )
        try:
            response = await self.client.delete(actual_url)
            response.raise_for_status()
            return 204

        except _httpx2.HTTPError:
            logger.exception("Exception in do delete.")
            return 424

    async def _do_put(self, request: DAVRequest) -> int:
        parent_exists, file_exists, _ = await self._precheck_source(request)
        if not parent_exists:
            return 409

        url_path = self._get_url_path(request.dist_src_path, request.user.username)
        actual_url = (
            self.uri
            + f"{url_path}?op=CREATE&overwrite=true&doAs={request.user.username}"
        )  # PUT requests are always overwriting.
        try:
            # WebHDFS redirects on PUT
            response = await self.client.put(actual_url)
            if response.status_code != 307:
                response.raise_for_status()

            location = response.headers["location"]

            # The data should be sent in the second request
            # Location path already includes the required parameters
            response = await self.client.put(location, content=_stream_body(request))
            response.raise_for_status()
            if file_exists:
                return 204
            return 201

        except _ClientDisconnect:
            logger.info("client disconnected, abort upload")
            return 400

        except _httpx2.HTTPError as error:
            logger.exception("Exception in do put.")
            if isinstance(error, _httpx2.HTTPStatusError):
                return error.response.status_code
            return 500

    async def _get_res_etag(self, request: DAVRequest) -> str:
        url_path = self._get_url_path(request.dist_src_path, request.user.username)

        status_code, file_status = await self._do_filestatus(request, url_path)
        return 'W/"{}"'.format(
            hashlib.md5(
                f"{file_status['fileId']}{file_status['modificationTime']}".encode()
            ).hexdigest()
        )

    async def _do_copy(self, request: DAVRequest) -> int:
        # TODO: Should not overwrite if header "Overwrite: F" is specified.
        raise NotImplementedError

    async def _do_move(self, request: DAVRequest) -> int:
        parent_exists, equal_paths, file_exists = await self._precheck_destination(
            request
        )
        if equal_paths:
            return 403
        if not parent_exists:
            return 409
        if file_exists and not request.overwrite:
            # Should not overwrite if header "Overwrite: F" is specified.
            return 412
        if file_exists:
            # Delete existing file, we will overwrite
            url_path = self._get_url_path(request.dist_dst_path, request.user.username)
            actual_url = self.uri + f"{url_path}?op=DELETE&recursive=true"
            try:
                response = await self.client.delete(actual_url)
                response.raise_for_status()
            except _httpx2.HTTPError:
                # Not able to overwrite
                logger.exception("Exception in do move.")
                return 403

        src_path = self._get_url_path(request.dist_src_path, request.user.username)
        dst_path = self._get_url_path(request.dist_dst_path, request.user.username)
        actual_url = (
            self.uri
            + f"{src_path}?op=RENAME&doAs={request.user.username}&"
            + urlencode({"destination": dst_path})
        )
        try:
            # Rename method in WebHDFS does not overwrite the existing file.
            resp = await self.client.put(actual_url)
            resp.raise_for_status()
            if file_exists:
                return 204
            return 201

        except _httpx2.HTTPError as error:
            logger.exception("Exception in do move.")
            if isinstance(error, _httpx2.HTTPStatusError):
                return error.response.status_code
            return 500

    async def _precheck_source(self, request: DAVRequest) -> tuple[bool, bool, bool]:
        parent_exists = True
        file_exists = True
        try:
            parent_state, _ = await self._do_filestatus(
                request,
                self._get_url_path(request.dist_src_path.parent, request.user.username),
            )
        except _httpx2.HTTPStatusError:
            parent_exists = False
        try:
            status_state, file_status = await self._do_filestatus(
                request,
                self._get_url_path(request.dist_src_path, request.user.username),
            )
            is_collection = file_status.get("type") == "DIRECTORY"
        except _httpx2.HTTPStatusError:
            is_collection = False
            file_exists = False
        return parent_exists, file_exists, is_collection

    async def _precheck_destination(
        self, request: DAVRequest
    ) -> tuple[bool, bool, bool]:
        parent_exists = True
        file_exists = True
        try:
            parent_state, _ = await self._do_filestatus(
                request,
                self._get_url_path(request.dist_dst_path.parent, request.user.username),
            )
        except _httpx2.HTTPStatusError:
            parent_exists = False
        if not parent_exists:
            return False, False, False
        equal_paths = bool(
            request.dist_dst_path and request.dist_dst_path == request.dist_src_path
        )
        try:
            status_state, _ = await self._do_filestatus(
                request,
                self._get_url_path(request.dist_dst_path, request.user.username),
            )
        except _httpx2.HTTPStatusError:
            file_exists = False
        return parent_exists, equal_paths, file_exists


def _get_extra_property(file_status: FileStatus) -> dict[DAVPropertyIdentity, str]:
    return {}


class _ClientDisconnect(Exception):
    """Raised when the client disconnects while streaming an upload body."""


async def _stream_body(request: DAVRequest) -> AsyncIterator[bytes]:
    more_body = True
    while more_body:
        # the http scope only ever yields these two event types
        request_data = cast(
            "HTTPRequestEvent | HTTPDisconnectEvent", await request.receive()
        )
        if request_data["type"] == "http.disconnect":
            raise _ClientDisconnect("client disconnected mid-upload")

        more_body = request_data["more_body"]
        yield request_data["body"]
