from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from logging import getLogger
from urllib.parse import quote
from zoneinfo import ZoneInfo

from asgi_webdav import __version__
from asgi_webdav.config import Config, Provider
from asgi_webdav.constants import (
    DAVDepth,
    DAVLockObj,
    DAVMethod,
    DAVPath,
    DAVResponseContentType,
    DAVTime,
)
from asgi_webdav.exceptions import (
    DAVException,
    DAVExceptionPropfindFiniteDepth,
    DAVExceptionProviderInitFailed,
    DAVRequestParseError,
)
from asgi_webdav.helpers import get_timezone, is_browser_user_agent
from asgi_webdav.property import (
    DAVProperty,
    render_propfind_finite_depth_error,
)
from asgi_webdav.provider.common import (
    DAVProvider,
    child_propfind_depth_budget,
    clamp_propfind_depth,
)
from asgi_webdav.provider.file_system import FileSystemProvider
from asgi_webdav.provider.memory import MemoryProvider
from asgi_webdav.provider.webhdfs import WebHDFSProvider
from asgi_webdav.request import DAVRequest
from asgi_webdav.response import (
    DAVHideFileInDir,
    DAVResponse,
    DAVResponseMethodNotAllowed,
)
from asgi_webdav.template import TemplateLoader

logger = getLogger(__name__)


_HTTP_PROVIDERS = {p.type: p for p in [WebHDFSProvider]}


@dataclass(slots=True)
class PrefixProviderInfo:
    prefix: DAVPath
    prefix_weight: int
    provider: DAVProvider
    home_dir: bool
    read_only: bool
    ignore_property_extra: bool

    def __str__(self) -> str:
        flag_list = list()
        if self.home_dir:
            flag_list.append("home_dir")
        if self.read_only:
            flag_list.append("read_only")
        if self.ignore_property_extra:
            flag_list.append("ignore_property_extra")

        flag_str = ",".join(flag_list)
        if flag_str:
            flag_str = f" ,[{flag_str}]"

        return f"{self.prefix} ==> {self.provider}{flag_str}"


class WebDAV:
    timezone: ZoneInfo

    def __init__(
        self, config: Config, template_loader: TemplateLoader | None = None
    ) -> None:
        # init prefix => provider; the mapping is per-instance — providers
        # must never leak across WebDAV instances
        self.prefix_provider_mapping: list[PrefixProviderInfo] = list()
        for p_config in config.provider_mapping:
            try:
                provider_class = self.match_provider_class(p_config)
            except DAVExceptionProviderInitFailed as e:
                logger.error(f"{e}, please check your config, skip!")
                continue

            try:
                prefix = DAVPath(p_config.prefix)
                provider = provider_class(
                    config=config,
                    prefix=prefix,
                    uri=p_config.uri,
                    home_dir=p_config.home_dir,
                    read_only=p_config.read_only,
                    ignore_property_extra=p_config.ignore_property_extra,
                    max_depth=p_config.max_depth,
                )
            except DAVExceptionProviderInitFailed as e:
                logger.error(f"Provider init failed: {p_config}, {e}, skip!")
                continue

            ppi = PrefixProviderInfo(
                prefix=prefix,
                prefix_weight=len(p_config.prefix),
                provider=provider,
                home_dir=p_config.home_dir,
                read_only=p_config.read_only,
                ignore_property_extra=p_config.ignore_property_extra,
            )
            self.prefix_provider_mapping.append(ppi)
            logger.info(f"Mapping Prefix: {ppi}")

        self.prefix_provider_mapping.sort(
            key=lambda x: getattr(x, "prefix_weight"), reverse=True
        )

        # init dir browser config
        self.enable_dir_browser = config.enable_dir_browser

        # init hide file in dir
        self._hide_file_in_dir = DAVHideFileInDir(config)

        # init template loader
        self._template_loader = template_loader or TemplateLoader(
            config.template_dir, config.template_failure_policy
        )

        # check environment variable
        try:
            self.timezone = get_timezone()
        except DAVException as e:
            DAVException(f"Please check environment variable: TZ, {e}")

    @staticmethod
    def match_provider_class(
        p_config: Provider,
    ) -> type[DAVProvider]:
        if p_config.uri.startswith("file://"):
            return FileSystemProvider

        elif p_config.uri.startswith("memory://"):
            return MemoryProvider

        elif p_config.uri.startswith("http://") or p_config.uri.startswith("https://"):
            provider_class = _HTTP_PROVIDERS.get(p_config.type)
            if provider_class is None:
                raise DAVExceptionProviderInitFailed(
                    f"Provider not found: {p_config}",
                )

            return provider_class

        raise DAVExceptionProviderInitFailed(f"Provider uri not supported: {p_config}")

    def match_provider(self, request: DAVRequest) -> DAVProvider | None:
        weight = None
        provider = None

        # match provider
        for ppi in self.prefix_provider_mapping:
            if not ppi.prefix.is_parent_of_or_is_self(request.src_path):
                continue

            if weight is None:  # or ppm.weight < weight:
                weight = ppi.prefix_weight
                provider = ppi.provider
                break  # self.prefix_provider_mapping is sorted!

        if weight is None:
            return None

        return provider

    async def distribute(self, request: DAVRequest) -> DAVResponse:
        # match provider
        provider = self.match_provider(request)
        if provider is None:
            message = f"Please mapping [{request.path}] to one provider"
            logger.error(message)
            return DAVResponse(404, content=message.encode())

        # check permission
        if not provider.home_dir:
            paths = [request.src_path]
            if isinstance(request.dst_path, DAVPath):
                paths.append(request.dst_path)

            if not request.user.check_paths_permission(paths):
                # not allow
                logger.debug(request)
                if request.user.anonymous:
                    # is anonymous user
                    return DAVResponse(status=401)
                else:
                    return DAVResponse(status=403)

        # update request distribute information
        request.update_distribute_info(provider.prefix)

        # parser body
        await request.parser_body()
        if request.headers.get(b"if") is not None:
            try:
                request.lock_ifs
            except DAVRequestParseError as exc:
                logger.warning(f"invalid If header: {exc}")
                return DAVResponse(400, content=str(exc).encode())
        logger.debug(request)

        # call method
        # high freq interface ---
        if request.method == DAVMethod.HEAD:
            response = await provider.do_head(request)

        elif request.method == DAVMethod.GET:
            response = await self.do_get(request, provider)

        elif request.method == DAVMethod.PROPFIND:
            response = await self.do_propfind(request, provider)

        elif request.method == DAVMethod.PROPPATCH:
            response = await provider.do_proppatch(request)

        elif request.method == DAVMethod.LOCK:
            response = await provider.do_lock(request)

        elif request.method == DAVMethod.UNLOCK:
            response = await provider.do_unlock(request)

        # low freq interface ---
        elif request.method == DAVMethod.MKCOL:
            response = await provider.do_mkcol(request)

        elif request.method == DAVMethod.DELETE:
            response = await provider.do_delete(request)

        elif request.method == DAVMethod.PUT:
            response = await provider.do_put(request)

        elif request.method == DAVMethod.COPY:
            response = await provider.do_copy(request)

        elif request.method == DAVMethod.MOVE:
            response = await provider.do_move(request)

        # other interface ---
        elif request.method == DAVMethod.OPTIONS:
            response = await provider.get_options(request)

        else:
            response = DAVResponseMethodNotAllowed(request.method)

        return response

    def get_depth_1_child_provider(self, prefix: DAVPath) -> list[DAVProvider]:
        providers = list()
        for ppm in self.prefix_provider_mapping:
            if prefix.is_parent_of(ppm.prefix):
                if ppm.prefix.get_child(prefix).parts_count == 1:
                    providers.append(ppm.provider)

        return providers

    async def do_propfind(
        self, request: DAVRequest, provider: DAVProvider
    ) -> DAVResponse:
        if not request.body_is_parsed_success:
            reason = request.propfind_parse_error or "invalid PROPFIND request body"
            logger.warning("PROPFIND body parse failed: %s", reason)
            return DAVResponse(400, content=reason.encode("utf-8"))

        try:
            dav_properties, lock_objs_by_path = await self._collect_propfind(
                request, provider, provider.max_depth
            )
        except DAVExceptionPropfindFiniteDepth:
            logger.warning("PROPFIND depth limit exceeded: %s", request.src_path)
            return DAVResponse(
                403,
                content=render_propfind_finite_depth_error(),
                response_type=DAVResponseContentType.XML,
            )

        match len(dav_properties):
            case 0:
                return DAVResponse(404)
            case _:
                response_status = 207

        message = await provider.create_propfind_response(
            request, dav_properties, lock_objs_by_path
        )
        response = DAVResponse(
            status=response_status,
            content=message,
            response_type=DAVResponseContentType.XML,
        )
        return response

    async def _do_propfind_hide_file_in_dir(
        self, request: DAVRequest, data: dict[DAVPath, DAVProperty]
    ) -> dict[DAVPath, DAVProperty]:
        pattern = await self._hide_file_in_dir.resolve_rule(request.client_user_agent)
        if pattern is None:
            return data
        for k in list(data.keys()):
            if pattern.match(k.name) is not None:
                data.pop(k)

        return data

    async def _collect_propfind(
        self,
        request: DAVRequest,
        provider: DAVProvider,
        remaining_depth: int,
        *,
        apply_hide: bool = True,
    ) -> tuple[
        dict[DAVPath, DAVProperty],
        dict[DAVPath, tuple[DAVLockObj, ...]],
    ]:
        provider_request = copy(request)
        provider_request.propfind_max_depth = remaining_depth

        dav_properties = await provider.do_propfind(provider_request)
        lock_objs_by_path = provider.collect_propfind_lock_objs(dav_properties)

        if provider.home_dir:
            if apply_hide:
                dav_properties = await self._do_propfind_hide_file_in_dir(
                    request, dav_properties
                )
            return dav_properties, lock_objs_by_path

        # remove disallow item in base path
        for path in list(dav_properties.keys()):
            if not request.user.check_path_permission(path):
                dav_properties.pop(path)

        if request.depth != DAVDepth.ZERO:
            for child_provider in self.get_depth_1_child_provider(request.src_path):
                cost = child_provider.prefix.parts_count - request.src_path.parts_count
                effective_budget = child_propfind_depth_budget(
                    remaining_depth, cost, child_provider.max_depth
                )

                child_request = copy(request)
                child_request.propfind_max_depth = effective_budget
                if request.depth == DAVDepth.ONE:
                    child_request.depth = DAVDepth.ZERO
                child_request.src_path = child_provider.prefix
                child_request.update_distribute_info(child_provider.prefix)

                child_dav_properties, child_locks = await self._collect_propfind(
                    child_request,
                    child_provider,
                    effective_budget,
                    apply_hide=False,
                )

                for path, dav_property in child_dav_properties.items():
                    if path in dav_properties:
                        continue
                    dav_properties[path] = dav_property
                    lock_objs_by_path[path] = child_locks.get(path, ())

        if apply_hide:
            dav_properties = await self._do_propfind_hide_file_in_dir(
                request, dav_properties
            )

        return dav_properties, lock_objs_by_path

    async def _do_propfind(
        self, request: DAVRequest, provider: DAVProvider
    ) -> dict[DAVPath, DAVProperty]:
        remaining_depth = clamp_propfind_depth(
            request.propfind_max_depth, provider.max_depth
        )
        dav_properties, _ = await self._collect_propfind(
            request, provider, remaining_depth
        )
        return dav_properties

    async def do_get(self, request: DAVRequest, provider: DAVProvider) -> DAVResponse:
        http_status, property_basic_data, body_generator, response_content_range = (
            await provider.do_get(request)
        )
        if http_status not in {200, 206, 416}:
            # TODO bug
            return DAVResponse(http_status)

        if property_basic_data is None:
            raise DAVException(
                f"http_status:{http_status}, property_basic_data is None, please check code base"
            )

        if http_status == 416:
            # Range is not satisfiable for the current representation
            # https://datatracker.ietf.org/doc/html/rfc7233#section-4.4
            return DAVResponse(
                416,
                headers={
                    b"Content-Range": f"*/{property_basic_data.content_length}".encode()
                },
            )

        # is a file
        if body_generator is not None:
            headers = property_basic_data.get_get_head_response_headers()
            if response_content_range is None:
                # response the entire file
                return DAVResponse(
                    http_status,
                    headers=headers,
                    content=body_generator,
                    content_length=property_basic_data.content_length,
                    content_range=None,
                    content_range_support=provider.feature.content_range,
                    response_type=DAVResponseContentType.ANY,
                )

            # response file with range
            return DAVResponse(
                http_status,
                headers=headers,
                content=body_generator,
                content_length=property_basic_data.content_length,
                content_range=response_content_range,
                content_range_support=provider.feature.content_range,
                response_type=DAVResponseContentType.ANY,
            )

        # is a dir
        if body_generator is None and (
            not self.enable_dir_browser
            or not is_browser_user_agent(request.headers.get(b"user-agent"))
        ):
            headers = property_basic_data.get_get_head_response_headers()
            return DAVResponse(200, headers=headers, content=b"")

        # response dir browser content
        new_request = copy(request)
        new_request.change_from_get_to_propfind_d1_for_dir_browser()

        dav_properties = await self._do_propfind(new_request, provider)
        content = await self._create_dir_browser_content(
            request.client_user_agent, request.src_path, dav_properties
        )

        property_basic_data.content_type = "text/html"
        property_basic_data.content_length = len(content)

        headers = property_basic_data.get_get_head_response_headers()
        return DAVResponse(
            200,
            headers=headers,
            content=content,
            content_length=property_basic_data.content_length,
        )

    async def _create_dir_browser_content(
        self,
        client_user_agent: str,
        root_path: DAVPath,
        dav_properties: dict[DAVPath, DAVProperty],
    ) -> bytes:

        items = []
        hide_pattern = await self._hide_file_in_dir.resolve_rule(client_user_agent)

        for dav_path, prop in dav_properties.items():
            basic = prop.basic_data

            if dav_path == root_path:
                continue
            if (
                hide_pattern is not None
                and hide_pattern.match(basic.display_name) is not None
            ):
                continue

            item = {
                "href": quote(dav_path.raw, safe="/"),
                "name": basic.display_name,
                "type": basic.content_type,
                "size": basic.content_length,
                "modified": basic.last_modified.display(self.timezone),
                "is_collection": basic.is_collection,
            }
            items.append((not basic.is_collection, basic.display_name.lower(), item))

        items.sort(key=lambda x: (x[0], x[1]))
        html = self._template_loader.get_template("dir_browser", "index.html").render(
            path=root_path.raw,
            parent=(
                {"href": quote(root_path.parent.raw, safe="/")}
                if root_path.parts_count > 0
                else None
            ),
            items=[item[2] for item in items],
            version=__version__,
            current_time=DAVTime().display(self.timezone),
        )

        return html.encode("utf-8")
