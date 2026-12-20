from __future__ import annotations

import mimetypes
import urllib.parse
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from logging import getLogger
from types import MappingProxyType
from typing import Any
from uuid import UUID

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    DEFAULT_PROVIDER_MAX_DEPTH,
    DAVDepth,
    DAVLockObj,
    DAVMethod,
    DAVPath,
    DAVRangeType,
    DAVRequestIf,
    DAVRequestIfCondition,
    DAVRequestIfConditionType,
    DAVRequestRange,
    DAVResponseBodyStream,
    DAVResponseContentRange,
    DAVResponseContentType,
)
from asgi_webdav.exceptions import (
    DAVCodingError,
    DAVException,
    DAVExceptionPropfindFiniteDepth,
)
from asgi_webdav.helpers import (
    PROPFIND_RENDER_OFFLOAD_THRESHOLD,
    receive_all_data_in_one_call,
    run_bounded_executor,
)
from asgi_webdav.lock import DAVLockKeeper, DAVLockSnapshot
from asgi_webdav.property import (
    DAVProperty,
    DAVPropertyBasicData,
    render_proppatch_multistatus,
)
from asgi_webdav.property.propfind_response import (
    PROPFIND_BASIC_DATA_GENERATORS,
    PropfindEntry,
    PropfindRenderOptions,
    render_propfind_multistatus,
)
from asgi_webdav.property.types import (
    GuessTypePolicy,
    PropfindMode,
    PropfindPolicy,
    classify_propfind_identities,
)
from asgi_webdav.property.xml import (
    get_xml_from_dict,
    quote_href,
    render_multistatus_document,
)
from asgi_webdav.request import DAVRequest
from asgi_webdav.response import DAVResponse

logger = getLogger(__name__)

_MESSAGE_PROVIDER_READ_ONLY = b"Provider is read-only"
_MESSAGE_PROVIDER_CROSS_NOT_ALLOWED = b"Do not allow cross provider instance"


def _parse_lock_token(data: str) -> UUID | None:
    try:
        return UUID(data)
    except ValueError:
        return None


def _iter_positive_lock_tokens(request_ifs: list[DAVRequestIf]) -> Iterator[UUID]:
    for request_if in request_ifs:
        for condition_and_group in request_if.conditions:
            for condition in condition_and_group:
                if (
                    condition.is_not is False
                    and condition.type == DAVRequestIfConditionType.TOKEN
                ):
                    token = _parse_lock_token(condition.data)
                    if token is not None:
                        yield token


def clamp_propfind_depth(requested: int | None, provider_max_depth: int) -> int:
    if requested is None:
        return provider_max_depth
    return min(provider_max_depth, requested)


def child_propfind_depth_budget(
    remaining_depth: int, cost: int, child_max_depth: int
) -> int:
    child_budget = remaining_depth - cost
    if child_budget < 0:
        raise DAVExceptionPropfindFiniteDepth("PROPFIND depth limit exceeded")
    return min(child_budget, child_max_depth)


def get_response_content_range(
    request_ranges: list[DAVRequestRange], file_size: int
) -> DAVResponseContentRange | None:
    # TODO: support multi-range
    try:
        first_range = request_ranges[0]
    except IndexError:
        raise DAVCodingError()

    if file_size <= 1:
        return None

    range_max = file_size - 1
    range_start = first_range.range_start
    range_end = first_range.range_end
    suffix_length = first_range.suffix_length
    match first_range.type, range_start, range_end, suffix_length:
        case DAVRangeType.RANGE, int(), int(), _:
            if range_start >= range_max or range_end > range_max:
                # TODO rasie exception
                return None

            return DAVResponseContentRange(
                type=DAVRangeType.RANGE,
                content_start=range_start,
                content_end=range_end,
                file_size=file_size,
            )

        case DAVRangeType.RANGE, int(), None, _:
            if range_start >= range_max:
                # TODO rasie exception
                return None

            return DAVResponseContentRange(
                type=DAVRangeType.RANGE,
                content_start=range_start,
                content_end=range_max,
                file_size=file_size,
            )

        case DAVRangeType.SUFFIX, _, _, int():
            if suffix_length > file_size:
                # TODO rasie exception
                return None

            return DAVResponseContentRange(
                type=DAVRangeType.SUFFIX,
                content_start=file_size - suffix_length,
                content_end=range_max,
                file_size=file_size,
            )

        case _:
            raise DAVCodingError()  # pragma: no cover


@dataclass(slots=True)
class DAVProviderFeature:
    # support HTTP Range header with one or more ranges
    # - https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Range
    content_range: bool

    home_dir: bool


class DAVProvider:
    type: str  # TODO: rename => name

    feature: DAVProviderFeature = DAVProviderFeature(
        content_range=False,
        home_dir=False,
    )

    def __init__(
        self,
        config: Config,
        prefix: DAVPath,
        uri: str,
        home_dir: bool,
        read_only: bool,
        ignore_property_extra: bool,
        max_depth: int = DEFAULT_PROVIDER_MAX_DEPTH,
    ):
        self.config = config
        self._propfind_creationdate_precision = (
            config.compatibility.creationdate_precision
        )
        self._propfind_basic_data_generator = PROPFIND_BASIC_DATA_GENERATORS[
            config.compatibility.creationdate_precision
        ]
        mimetypes.init()

        self.prefix = prefix
        self.uri = uri

        if not self.feature.home_dir and home_dir:
            raise DAVException(f"provider {self.type} does not support home_dir")

        self.home_dir = home_dir

        # this "readonly" is not WebDAV's ACL read only.
        #   force return HTTP status code: 401
        # WebDAV's ACL:
        #   https://www.rfc-editor.org/rfc/rfc3744
        #   Web Distributed Authoring and Versioning (WebDAV) Access Control Protocol
        self.read_only = read_only
        if read_only:
            self.header_allow_methods = ",".join(
                DAVMethod.names_webdav_read_only()
            ).encode()
        else:
            self.header_allow_methods = ",".join(
                DAVMethod.names_webdav_read_write()
            ).encode()

        self.ignore_property_extra = ignore_property_extra
        self.max_depth = max_depth

        self.lock_keeper = DAVLockKeeper()

    def __repr__(self) -> str:
        raise NotImplementedError  # pragma: no cover

    def get_dist_path(self, path: DAVPath) -> DAVPath:
        return path.get_child(self.prefix)

    async def _get_res_etag(self, request: DAVRequest) -> str:
        """get resource(file)'s etag"""
        raise NotImplementedError  # pragma: no cover

    async def _get_res_etag_from_res_path(
        self, res_path: DAVPath, username: str | None = None
    ) -> str:
        """get resource(file)'s etag
        username: for fearture: home_dir
        """
        return await self._get_res_etag_from_res_dist_path(
            self.get_dist_path(res_path), username
        )

    async def _get_res_etag_from_res_dist_path(
        self, res_dist_path: DAVPath, username: str | None = None
    ) -> str:
        """get resource(file)'s etag
        username: for fearture: home_dir
        """
        raise NotImplementedError  # pragma: no cover

    @staticmethod
    def _create_data_lock_discovery(lock_obj: DAVLockObj) -> dict[str, Any]:
        # keep element order in sync with _render_lock_discovery
        # (property/propfind_response.py, PROPFIND response path)
        return {
            "D:activelock": {
                "D:locktype": {"D:write": None},
                "D:lockscope": {f"D:{lock_obj.scope.value}": None},
                "D:depth": lock_obj.depth.value,
                "D:owner": lock_obj.owner,
                "D:timeout": f"Second-{lock_obj.timeout}",
                "D:locktoken": {
                    "D:href": f"opaquelocktoken:{lock_obj.token}",
                },
                # RFC 4918 14.12: lockroot is mandatory in activelock
                "D:lockroot": {
                    "D:href": urllib.parse.quote(lock_obj.path.raw, encoding="utf-8"),
                },
            },
        }

    # - https://datatracker.ietf.org/doc/html/rfc4918#section-12.1
    # 12.1.  412 Precondition Failed
    #
    #    Any request can contain a conditional header defined in HTTP (If-
    #    Match, If-Modified-Since, etc.) or the "If" or "Overwrite"
    #    conditional headers defined in this specification.  If the server
    #    evaluates a conditional header, and if that condition fails to hold,
    #    then this error code MUST be returned.  On the other hand, if the
    #    client did not include a conditional header in the request, then the
    #    server MUST NOT use this status code.
    # - https://datatracker.ietf.org/doc/html/rfc4918#section-11.3
    # 11.3.  423 Locked
    #
    #    The 423 (Locked) status code means the source or destination resource
    #    of a method is locked.  This response SHOULD contain an appropriate
    #    precondition or postcondition code, such as 'lock-token-submitted' or
    #    'no-conflicting-lock'.
    async def _check_request_ifs_with_res_paths(
        self,
        request_ifs: list[DAVRequestIf],
        res_paths: list[DAVPath],
        extra_lock_objs: Collection[DAVLockObj] = (),
        snapshot: DAVLockSnapshot | None = None,
    ) -> tuple[bool, bool]:
        """check DAVRequestIf list with res_paths.
        - return: locked, precondition_failed
        """
        if snapshot is None:
            snapshot = self.lock_keeper.snapshot()
        if not request_ifs and snapshot.is_empty and not extra_lock_objs:
            return False, False

        unchecked_tokens: set[UUID] = set()
        for res_path in res_paths:
            unchecked_tokens.update(
                lock_obj.token for lock_obj in snapshot.locks_for_path(res_path)
            )
        unchecked_tokens.update(lock_obj.token for lock_obj in extra_lock_objs)

        if self.config.dav_lock.request_ifs_strict:
            if request_ifs and not await self._evaluate_if_conditions(
                request_ifs, snapshot, strict=True
            ):
                return False, True
            if not self._check_lock_tokens_submitted(request_ifs, unchecked_tokens):
                return True, False
            return False, False

        precondition_failed, locked = False, False

        for request_if in request_ifs:  # AND logic
            locked, precondition_failed, checked_tokens = (
                await self._check_request_if_with_res_paths(request_if, snapshot)
            )
            if precondition_failed is True or locked is True:
                # any error
                return locked, precondition_failed

            unchecked_tokens -= checked_tokens

        if len(unchecked_tokens) > 0:
            # - 未能找到所有锁的告警优先高于条件未满足的告警
            # - 当资源有锁,同时请求的If为空,应该返回 423 Locked
            return True, False

        # all pass
        return False, False

    def _check_lock_tokens_submitted(
        self,
        request_ifs: list[DAVRequestIf],
        required_tokens: Collection[UUID],
    ) -> bool:
        submitted_tokens = set(_iter_positive_lock_tokens(request_ifs))
        return not (set(required_tokens) - submitted_tokens)

    async def _check_request_if_with_res_paths(
        self,
        request_if: DAVRequestIf,
        snapshot: DAVLockSnapshot | None = None,
    ) -> tuple[bool, bool, set[UUID]]:
        """check lock and etag from request's If header's ONE recode.
        - return: locked, precondition_failed, checked_tokens
        """
        if snapshot is None:
            snapshot = self.lock_keeper.snapshot()
        checked_tokens: set[UUID] = set()
        precondition_failed = False
        locked = False

        for condition_and_group in request_if.conditions:  # OR logic
            precondition_failed = False
            locked = False

            for condition in condition_and_group:  # AND logic
                if await self._evaluate_if_condition(
                    condition, request_if.res_path, snapshot, strict=False
                ):
                    if (
                        condition.is_not is False
                        and condition.type == DAVRequestIfConditionType.TOKEN
                    ):
                        lock_token = _parse_lock_token(condition.data)
                        if lock_token is not None:
                            checked_tokens.add(lock_token)
                    continue

                if condition.type == DAVRequestIfConditionType.NO_LOCK:
                    if condition.is_not:
                        locked = True
                    else:
                        precondition_failed = True
                elif condition.type == DAVRequestIfConditionType.TOKEN:
                    if _parse_lock_token(condition.data) is None:
                        precondition_failed = True
                    else:
                        locked = True
                else:
                    precondition_failed = True
                break

            if locked is False and precondition_failed is False:
                # because OR logic, if one group passed, then passed
                return False, False, checked_tokens

        return locked, precondition_failed, checked_tokens

    """
    https://tools.ietf.org/html/rfc4918#page-35
    9.1.1.  PROPFIND Status Codes

       This section, as with similar sections for other methods, provides
       some guidance on error codes and preconditions or postconditions
       (defined in Section 16) that might be particularly useful with
       PROPFIND.

       403 Forbidden - A server MAY reject PROPFIND requests on collections
       with depth header of "Infinity", in which case it SHOULD use this
       error with the precondition code 'propfind-finite-depth' inside the
       error body.

    9.1.2.  Status Codes for Use in 'propstat' Element

       In PROPFIND responses, information about individual properties_list is
       returned inside 'propstat' elements (see Section 14.22), each
       containing an individual 'status' element containing information
       about the properties_list appearing in it. The list below summarizes the
       most common status codes used inside 'propstat'; however, clients
       should be prepared to handle other 2/3/4/5xx series status codes as
       well.

       200 OK - A property exists and/or its value is successfully returned.

       401 Unauthorized - The property cannot be viewed without appropriate
       authorization.

       403 Forbidden - The property cannot be viewed regardless of
       authentication.

       404 Not Found - The property does not exist.

    https://www.rfc-editor.org/rfc/rfc4918#section-11
    11.  Status Code Extensions to HTTP/1.1

       The following status codes are added to those defined in HTTP/1.1
       [RFC2616].

    11.1.  207 Multi-Status

       The 207 (Multi-Status) status code provides status for multiple
       independent operations (see Section 13 for more information).

    11.2.  422 Unprocessable Entity

       The 422 (Unprocessable Entity) status code means the server
       understands the content type of the request entity (hence a
       415(Unsupported Media Type) status code is inappropriate), and the
       syntax of the request entity is correct (thus a 400 (Bad Request)
       status code is inappropriate) but was unable to process the contained
       instructions.  For example, this error condition may occur if an XML
       request body contains well-formed (i.e., syntactically correct), but
       semantically erroneous, XML instructions.

    11.3.  423 Locked

       The 423 (Locked) status code means the source or destination resource
       of a method is locked.  This response SHOULD contain an appropriate
       precondition or postcondition code, such as 'lock-token-submitted' or
       'no-conflicting-lock'.

    11.4.  424 Failed Dependency

       The 424 (Failed Dependency) status code means that the method could
       not be performed on the resource because the requested action
       depended on another action and that action failed.  For example, if a
       command in a PROPPATCH method fails, then, at minimum, the rest of
       the commands will also fail with 424 (Failed Dependency).

    11.5.  507 Insufficient Storage

       The 507 (Insufficient Storage) status code means the method could not
       be performed on the resource because the server is unable to store
       the representation needed to successfully complete the request.  This
       condition is considered to be temporary.  If the request that
       received this status code was the result of a user action, the
       request MUST NOT be repeated until it is requested by a separate user
       action.
    """

    async def _evaluate_if_condition(
        self,
        condition: DAVRequestIfCondition,
        res_path: DAVPath,
        snapshot: DAVLockSnapshot,
        *,
        strict: bool,
    ) -> bool:
        match condition.type:
            case DAVRequestIfConditionType.NO_LOCK:
                if strict:
                    # RFC 4918 10.4.8: DAV:no-lock never matches; Not DAV:no-lock is always true
                    return condition.is_not
                return condition.is_not and snapshot.has_lock(res_path)

            case DAVRequestIfConditionType.TOKEN:
                lock_token = _parse_lock_token(condition.data)
                if lock_token is None:
                    return False
                matched = snapshot.is_valid_lock_token(lock_token, res_path)
                return not matched if condition.is_not else matched

            case DAVRequestIfConditionType.ETAG:
                etag = await self._get_res_etag_from_res_path(res_path)
                matched = etag == condition.data
                return not matched if condition.is_not else matched

            case _:  # pragma: no cover
                logger.critical(condition)
                raise DAVCodingError()

    async def _evaluate_if_group(
        self,
        conditions: list[DAVRequestIfCondition],
        res_path: DAVPath,
        snapshot: DAVLockSnapshot,
        *,
        strict: bool,
    ) -> bool:
        for condition in conditions:
            if not await self._evaluate_if_condition(
                condition, res_path, snapshot, strict=strict
            ):
                return False
        return True

    async def _evaluate_if_conditions(
        self,
        request_ifs: list[DAVRequestIf],
        snapshot: DAVLockSnapshot,
        *,
        strict: bool,
    ) -> bool:
        if not request_ifs:
            return True

        if strict:
            # RFC 4918 10.4.3: any List production may satisfy the header.
            for request_if in request_ifs:
                for condition_and_group in request_if.conditions:
                    if await self._evaluate_if_group(
                        condition_and_group,
                        request_if.res_path,
                        snapshot,
                        strict=True,
                    ):
                        return True
            return False

        # Legacy compatibility path: request_if entries are combined with AND.
        for request_if in request_ifs:
            passed = False
            for condition_and_group in request_if.conditions:
                if await self._evaluate_if_group(
                    condition_and_group,
                    request_if.res_path,
                    snapshot,
                    strict=False,
                ):
                    passed = True
                    break
            if not passed:
                return False
        return True

    def build_propfind_policy(self, request: DAVRequest) -> PropfindPolicy:
        include_basic, include_live, include_extra = classify_propfind_identities(
            request.propfind_include_keys
        )
        effective_max_depth = clamp_propfind_depth(
            request.propfind_max_depth, self.max_depth
        )

        fetch_extra = not self.ignore_property_extra and (
            request.propfind_mode in (PropfindMode.ALLPROP, PropfindMode.PROPNAME)
            or bool(request.propfind_extra_keys)
            or bool(request.propfind_include_keys)
        )

        guess_config = self.config.guess_type_extension
        guess_policy = GuessTypePolicy(
            enable=guess_config.enable,
            filename_mapping=MappingProxyType(dict(guess_config.filename_mapping)),
            suffix_mapping=MappingProxyType(dict(guess_config.suffix_mapping)),
        )
        charset_config = self.config.text_file_charset_detect

        return PropfindPolicy(
            mode=request.propfind_mode,
            basic_keys=frozenset(request.propfind_basic_keys),
            live_keys=frozenset(request.propfind_live_keys),
            extra_keys=tuple(request.propfind_extra_keys),
            include_basic_keys=frozenset(include_basic),
            include_live_keys=frozenset(include_live),
            include_extra_keys=tuple(include_extra),
            ignore_property_extra=self.ignore_property_extra,
            fetch_extra=fetch_extra,
            charset_detect_enabled=charset_config.enable,
            charset_detect_default=charset_config.default,
            max_depth=effective_max_depth,
            guess_type=guess_policy,
        )

    def collect_propfind_lock_objs(
        self, dav_properties: dict[DAVPath, DAVProperty]
    ) -> dict[DAVPath, tuple[DAVLockObj, ...]]:
        snapshot = self.lock_keeper.snapshot()
        return {
            path: snapshot.locks_for_path(dav_property.href_path)
            for path, dav_property in dav_properties.items()
        }

    async def do_propfind(self, request: DAVRequest) -> dict[DAVPath, DAVProperty]:
        # len(dav_properties) == 0 --> 404 Not Found
        return await self._do_propfind(request)

    async def _do_propfind(self, request: DAVRequest) -> dict[DAVPath, DAVProperty]:
        raise NotImplementedError  # pragma: no cover

    async def create_propfind_response(
        self,
        request: DAVRequest,
        dav_properties: dict[DAVPath, DAVProperty],
        lock_objs_by_path: Mapping[DAVPath, tuple[DAVLockObj, ...]] | None = None,
    ) -> bytes:
        snapshot = self.lock_keeper.snapshot()
        entries: list[PropfindEntry] = []
        for dav_property in dav_properties.values():
            if lock_objs_by_path is None:
                lock_objs = snapshot.locks_for_path(dav_property.href_path)
            else:
                lock_objs = lock_objs_by_path.get(dav_property.href_path, ())
            entries.append(
                PropfindEntry(
                    dav_property=dav_property,
                    lock_objs=lock_objs,
                )
            )

        policy = self.build_propfind_policy(request)
        options = PropfindRenderOptions.from_policy(
            policy,
            creationdate_precision=self._propfind_creationdate_precision,
        )
        return await self._render_propfind(
            entries,
            options,
        )

    async def _render_propfind(
        self,
        entries: list[PropfindEntry],
        options: PropfindRenderOptions,
    ) -> bytes:
        if len(entries) >= PROPFIND_RENDER_OFFLOAD_THRESHOLD:
            try:
                return await run_bounded_executor(
                    lambda: render_propfind_multistatus(
                        entries, None, None, options=options
                    )
                )
            except Exception as e:
                logger.warning(
                    "PROPFIND render offload failed, falling back to loop: %s", e
                )
        return render_propfind_multistatus(entries, None, None, options=options)

    """
    https://tools.ietf.org/html/rfc4918#page-44
    9.2.  PROPPATCH Method
    9.2.1.  Status Codes for Use in 'propstat' Element

       In PROPPATCH responses, information about individual properties_list is
       returned inside 'propstat' elements (see Section 14.22), each
       containing an individual 'status' element containing information
       about the properties_list appearing in it. The list below summarizes the
       most common status codes used inside 'propstat'; however, clients
       should be prepared to handle other 2/3/4/5xx series status codes as
       well.

       200 (OK) - The property set or change succeeded.  Note that if this
       appears for one property, it appears for every property in the
       response, due to the atomicity of PROPPATCH.

       403 (Forbidden) - The client, for reasons the server chooses not to
       specify, cannot alter one of the properties_list.

       403 (Forbidden): The client has attempted to set a protected
       property, such as DAV:getetag.  If returning this error, the server
       SHOULD use the precondition code 'cannot-modify-protected-property'
       inside the response body.

       409 (Conflict) - The client has provided a value whose semantics are
       not appropriate for the property.

       424 (Failed Dependency) - The property change could not be made
       because of another property change that failed.

       507 (Insufficient Storage) - The server did not have sufficient space
       to record the property.
    """

    async def do_proppatch(self, request: DAVRequest) -> DAVResponse:
        if self.read_only:
            return DAVResponse(403, content=_MESSAGE_PROVIDER_READ_ONLY)

        if not request.body_is_parsed_success:
            return DAVResponse(400)

        locked, precondition_failed = await self._check_request_ifs_with_res_paths(
            request_ifs=request.lock_ifs, res_paths=[request.src_path]
        )
        if precondition_failed:
            return DAVResponse(412)
        if locked:
            return DAVResponse(423)

        http_status = await self._do_proppatch(request)
        if http_status == 207:
            property_ids = [entry[0] for entry in request.proppatch_entries]
            message = render_proppatch_multistatus(request.src_path, property_ids)
        else:
            message = b""

        return DAVResponse(
            http_status, content=message, response_type=DAVResponseContentType.XML
        )

    async def _do_proppatch(self, request: DAVRequest) -> int:
        raise NotImplementedError  # pragma: no cover

    """
    https://tools.ietf.org/html/rfc4918#page-46
    9.3.1.  MKCOL Status Codes

       In addition to the general status codes possible, the following
       status codes have specific applicability to MKCOL:

       201 (Created) - The collection was created.

       403 (Forbidden) - This indicates at least one of two conditions: 1)
       the server does not allow the creation of collections at the given
       location in its URL namespace, or 2) the parent collection of the
       Request-URI exists but cannot accept members.

       405 (Method Not Allowed) - MKCOL can only be executed on an unmapped
       URL.

       409 (Conflict) - A collection cannot be made at the Request-URI until
       one or more intermediate collections have been created.  The server
       MUST NOT create those intermediate collections automatically.

       415 (Unsupported Media Type) - The server does not support the
       request body type (although bodies are legal on MKCOL requests, since
       this specification doesn't define any, the server is likely not to
       support any given body type).

       507 (Insufficient Storage) - The resource does not have sufficient
       space to record the state of the resource after the execution of this
       method.
    """

    async def do_mkcol(self, request: DAVRequest) -> DAVResponse:
        if self.read_only:
            return DAVResponse(403, content=_MESSAGE_PROVIDER_READ_ONLY)

        request_data = await receive_all_data_in_one_call(request.receive)
        if request_data is None:
            # client disconnected mid-body
            return DAVResponse(400)

        if len(request_data) > 0:
            # https://tools.ietf.org/html/rfc2518#page-33
            # https://tools.ietf.org/html/rfc4918#page-46
            return DAVResponse(415)

        http_status = await self._do_mkcol(request)
        return DAVResponse(http_status)

    async def _do_mkcol(self, request: DAVRequest) -> int:  # pragma: no cover
        raise NotImplementedError

    """
    https://tools.ietf.org/html/rfc4918#page-48
    9.4.  GET, HEAD for Collections

       The semantics of GET are unchanged when applied to a collection,
       since GET is defined as, "retrieve whatever information (in the form
       of an entity) is identified by the Request-URI" [RFC2616].  GET, when
       applied to a collection, may return the contents of an "index.html"
       resource, a human-readable view of the contents of the collection, or
       something else altogether.  Hence, it is possible that the result of
       a GET on a collection will bear no correlation to the membership of
       the collection.

       Similarly, since the definition of HEAD is a GET without a response
       message body, the semantics of HEAD are unmodified when applied to
       collection resources.

    https://tools.ietf.org/html/rfc2616#page-53
    9.3 GET

       The GET method means retrieve whatever information (in the form of an
       entity) is identified by the Request-URI. If the Request-URI refers
       to a data-producing process, it is the produced data which shall be
       returned as the entity in the response and not the source text of the
       process, unless that text happens to be the output of the process.

       The semantics of the GET method change to a "conditional GET" if the
       request message includes an If-Modified-Since, If-Unmodified-Since,
       If-Match, If-None-Match, or If-Range header field. A conditional GET
       method requests that the entity be transferred only under the
       circumstances described by the conditional header field(s). The
       conditional GET method is intended to reduce unnecessary network
       usage by allowing cached entities to be refreshed without requiring
       multiple requests or transferring data already held by the client.

       The semantics of the GET method change to a "partial GET" if the
       request message includes a Range header field. A partial GET requests
       that only part of the entity be transferred, as described in section
       14.35. The partial GET method is intended to reduce unnecessary
       network usage by allowing partially-retrieved entities to be
       completed without transferring data already held by the client.

       The response to a GET request is cacheable if and only if it meets
       the requirements for HTTP caching described in section 13.

       See section 15.1.3 for security considerations when used for forms.

    https://datatracker.ietf.org/doc/html/rfc7233#section-4.2
    4.2.  Content-Range

       The "Content-Range" header field is sent in a single part 206
       (Partial Content) response to indicate the partial range of the
       selected representation enclosed as the message payload, sent in each
       part of a multipart 206 response to indicate the range enclosed
       within each body part, and sent in 416 (Range Not Satisfiable)
       responses to provide information about the selected representation.

         Content-Range       = byte-content-range
                             / other-content-range

         byte-content-range  = bytes-unit SP
                               ( byte-range-resp / unsatisfied-range )

         byte-range-resp     = byte-range "/" ( complete-length / "*" )
         byte-range          = first-byte-pos "-" last-byte-pos
         unsatisfied-range   = "*/" complete-length

         complete-length     = 1*DIGIT

         other-content-range = other-range-unit SP other-range-resp
         other-range-resp    = *CHAR
    """

    async def do_get(self, request: DAVRequest) -> tuple[
        int,
        DAVPropertyBasicData | None,
        DAVResponseBodyStream | None,
        DAVResponseContentRange | None,
    ]:
        return await self._do_get(request)

    async def _do_get(self, request: DAVRequest) -> tuple[
        int,
        DAVPropertyBasicData | None,
        DAVResponseBodyStream | None,
        DAVResponseContentRange | None,
    ]:
        # 404, None, None, False
        # 200, DAVPropertyBasicData, None, False  # is_dir
        # 200/206, DAVPropertyBasicData, DAVResponseBodyGenerator, True/False  # is_file
        raise NotImplementedError  # pragma: no cover

    async def do_head(self, request: DAVRequest) -> DAVResponse:
        http_status, property_basic_data = await self._do_head(request)
        if http_status == 200:
            assert property_basic_data is not None
            headers = property_basic_data.get_get_head_response_headers()
            response = DAVResponse(
                status=http_status,
                headers=headers,
                representation_length=(
                    None
                    if property_basic_data.is_collection
                    else property_basic_data.content_length
                ),
                content_range_support=self.feature.content_range,
                response_type=DAVResponseContentType.ANY,
            )
        else:
            response = DAVResponse(404)  # TODO

        return response

    async def _do_head(
        self, request: DAVRequest
    ) -> tuple[int, DAVPropertyBasicData | None]:
        raise NotImplementedError  # pragma: no cover

    """
    https://tools.ietf.org/html/rfc4918#page-48
    9.6.  DELETE Requirements

       DELETE is defined in [RFC2616], Section 9.7, to "delete the resource
       identified by the Request-URI".  However, WebDAV changes some DELETE
       handling requirements.

       A server processing a successful DELETE request:

          MUST destroy locks rooted on the deleted resource

          MUST remove the mapping from the Request-URI to any resource.

       Thus, after a successful DELETE operation (and in the absence of
       other actions), a subsequent GET/HEAD/PROPFIND request to the target
       Request-URI MUST return 404 (Not Found).

    9.6.1.  DELETE for Collections

       The DELETE method on a collection MUST act as if a "Depth: infinity"
       header was used on it.  A client MUST NOT submit a Depth header with
       a DELETE on a collection with any value but infinity.

       DELETE instructs that the collection specified in the Request-URI and
       all resources identified by its internal member URLs are to be
       deleted.

       If any resource identified by a member URL cannot be deleted, then
       all of the member's ancestors MUST NOT be deleted, so as to maintain
       URL namespace consistency.

       Any headers included with DELETE MUST be applied in processing every
       resource to be deleted.

       When the DELETE method has completed processing, it MUST result in a
       consistent URL namespace.

       If an error occurs deleting a member resource (a resource other than
       the resource identified in the Request-URI), then the response can be
       a 207 (Multi-Status).  Multi-Status is used here to indicate which
       internal resources could NOT be deleted, including an error code,
       which should help the client understand which resources caused the
       failure.  For example, the Multi-Status body could include a response
       with status 423 (Locked) if an internal resource was locked.

       The server MAY return a 4xx status response, rather than a 207, if
       the request failed completely.

       424 (Failed Dependency) status codes SHOULD NOT be in the 207 (Multi-
       Status) response for DELETE.  They can be safely left out because the
       client will know that the ancestors of a resource could not be
       deleted when the client receives an error for the ancestor's progeny.
       Additionally, 204 (No Content) errors SHOULD NOT be returned in the
       207 (Multi-Status).  The reason for this prohibition is that 204 (No
       Content) is the default success code.

    https://tools.ietf.org/html/rfc2616#section-9.7
    9.7 DELETE

       The DELETE method requests that the origin server delete the resource
       identified by the Request-URI. This method MAY be overridden by human
       intervention (or other means) on the origin server. The client cannot
       be guaranteed that the operation has been carried out, even if the
       status code returned from the origin server indicates that the action
       has been completed successfully. However, the server SHOULD NOT
       indicate success unless, at the time the response is given, it
       intends to delete the resource or move it to an inaccessible
       location.

       A successful response SHOULD be 200 (OK) if the response includes an
       entity describing the status, 202 (Accepted) if the action has not
       yet been enacted, or 204 (No Content) if the action has been enacted
       but the response does not include an entity.

       If the request passes through a cache and the Request-URI identifies
       one or more currently cached entities, those entries SHOULD be
       treated as stale. Responses to this method are not cacheable.
    """

    async def do_delete(self, request: DAVRequest) -> DAVResponse:
        """litmus test warning:
        9. delete_fragment....... WARNING: DELETE removed collection resource with Request-URI including fragment; unsafe

        litmus request with: DELETE /provider/memory/litmus/frag/#ment HTTP/1.1

        BUT, The ASGI server does not pass fragments through scope to the backend.
        """
        if self.read_only:
            return DAVResponse(403, content=_MESSAGE_PROVIDER_READ_ONLY)

        snapshot = self.lock_keeper.snapshot()
        locked, precondition_failed = await self._check_request_ifs_with_res_paths(
            request_ifs=request.lock_ifs,
            res_paths=[request.src_path],
            extra_lock_objs=snapshot.locks_for_path_tree(request.src_path),
            snapshot=snapshot,
        )
        if precondition_failed:
            return DAVResponse(412)
        if locked:
            return DAVResponse(423)

        http_status = await self._do_delete(request)
        if http_status in {200, 202, 204}:
            self.lock_keeper.release_locks_rooted_under(request.src_path)
        return DAVResponse(http_status)

    async def _do_delete(self, request: DAVRequest) -> int:
        raise NotImplementedError  # pragma: no cover

    """
    https://tools.ietf.org/html/rfc4918#page-50
    9.7.  PUT Requirements

    9.7.1.  PUT for Non-Collection Resources

       A PUT performed on an existing resource replaces the GET response
       entity of the resource.  Properties defined on the resource may be
       recomputed during PUT processing but are not otherwise affected.  For
       example, if a server recognizes the content type of the request body,
       it may be able to automatically extract information that could be
       profitably exposed as properties_list.

       A PUT that would result in the creation of a resource without an
       appropriately scoped parent collection MUST fail with a 409
       (Conflict).

       A PUT request allows a client to indicate what media type an entity
       body has, and whether it should change if overwritten.  Thus, a
       client SHOULD provide a Content-Type for a new resource if any is
       known.  If the client does not provide a Content-Type for a new
       resource, the server MAY create a resource with no Content-Type
       assigned, or it MAY attempt to assign a Content-Type.

       Note that although a recipient ought generally to treat metadata
       supplied with an HTTP request as authoritative, in practice there's
       no guarantee that a server will accept client-supplied metadata
       (e.g., any request header beginning with "Content-").  Many servers
       do not allow configuring the Content-Type on a per-resource basis in
       the first place.  Thus, clients can't always rely on the ability to
       directly influence the content type by including a Content-Type
       request header.

    9.7.2.  PUT for Collections

       This specification does not define the behavior of the PUT method for
       existing collections.  A PUT request to an existing collection MAY be
       treated as an error (405 Method Not Allowed).

       The MKCOL method is defined to create collections.
    """

    async def do_put(self, request: DAVRequest) -> DAVResponse:
        if self.read_only:
            return DAVResponse(403, content=_MESSAGE_PROVIDER_READ_ONLY)

        locked, precondition_failed = await self._check_request_ifs_with_res_paths(
            request_ifs=request.lock_ifs, res_paths=[request.src_path]
        )
        if precondition_failed:
            return DAVResponse(412)
        if locked:
            return DAVResponse(423)

        http_status = await self._do_put(request)
        return DAVResponse(http_status)

    async def _do_put(self, request: DAVRequest) -> int:
        raise NotImplementedError  # pragma: no cover

    """
    https://tools.ietf.org/html/rfc4918#page-51
    9.8.  COPY Method
    9.8.5.  Status Codes

       In addition to the general status codes possible, the following
       status codes have specific applicability to COPY:

       201 (Created) - The source resource was successfully copied.  The
       COPY operation resulted in the creation of a new resource.

       204 (No Content) - The source resource was successfully copied to a
       preexisting destination resource.

       207 (Multi-Status) - Multiple resources were to be affected by the
       COPY, but errors on some of them prevented the operation from taking
       place.  Specific error messages, together with the most appropriate
       of the source and destination URLs, appear in the body of the multi-
       status response.  For example, if a destination resource was locked
       and could not be overwritten, then the destination resource URL
       appears with the 423 (Locked) status.

       403 (Forbidden) - The operation is forbidden.  A special case for
       COPY could be that the source and destination resources are the same
       resource.

       409 (Conflict) - A resource cannot be created at the destination
       until one or more intermediate collections have been created.  The
       server MUST NOT create those intermediate collections automatically.

       412 (Precondition Failed) - A precondition header check failed, e.g.,
       the Overwrite header is "F" and the destination URL is already mapped
       to a resource.

       423 (Locked) - The destination resource, or resource within the
       destination collection, was locked.  This response SHOULD contain the
       'lock-token-submitted' precondition element.

       502 (Bad Gateway) - This may occur when the destination is on another
       server, repository, or URL namespace.  Either the source namespace
       does not support copying to the destination namespace, or the
       destination namespace refuses to accept the resource.  The client may
       wish to try GET/PUT and PROPFIND/PROPPATCH instead.

       507 (Insufficient Storage) - The destination resource does not have
       sufficient space to record the state of the resource after the
       execution of this method.
    """

    async def do_copy(self, request: DAVRequest) -> DAVResponse:
        if self.read_only:
            return DAVResponse(403, content=_MESSAGE_PROVIDER_READ_ONLY)

        if request.dst_path is None:
            return DAVResponse(400, content=b"miss target(dest) path")

        if not self.prefix.is_parent_of(request.dst_path):
            # Do not support between DAVProvider instance
            return DAVResponse(400, content=_MESSAGE_PROVIDER_CROSS_NOT_ALLOWED)

        if request.depth is None:  # pragma: no cover
            # request.depth is a parsed enum property and can not be None
            return DAVResponse(403)

        locked, precondition_failed = await self._check_request_ifs_with_res_paths(
            request_ifs=request.lock_ifs, res_paths=[request.dst_path]
        )
        if precondition_failed:
            # Preserve legacy COPY mapping unless strict RFC mode is enabled.
            return DAVResponse(412 if self.config.dav_lock.request_ifs_strict else 423)
        if locked:
            return DAVResponse(423)

        http_status = await self._do_copy(request)
        return DAVResponse(http_status)

    async def _do_copy(self, request: DAVRequest) -> int:
        raise NotImplementedError  # pragma: no cover

    """
    https://tools.ietf.org/html/rfc4918#page-56
    9.9.  MOVE Method
    9.9.4.  Status Codes

       In addition to the general status codes possible, the following
       status codes have specific applicability to MOVE:

       201 (Created) - The source resource was successfully moved, and a new
       URL mapping was created at the destination.

       204 (No Content) - The source resource was successfully moved to a
       URL that was already mapped.

       207 (Multi-Status) - Multiple resources were to be affected by the
       MOVE, but errors on some of them prevented the operation from taking
       place.  Specific error messages, together with the most appropriate
       of the source and destination URLs, appear in the body of the multi-
       status response.  For example, if a source resource was locked and
       could not be moved, then the source resource URL appears with the 423
       (Locked) status.

       403 (Forbidden) - Among many possible reasons for forbidding a MOVE
       operation, this status code is recommended for use when the source
       and destination resources are the same.

       409 (Conflict) - A resource cannot be created at the destination
       until one or more intermediate collections have been created.  The
       server MUST NOT create those intermediate collections automatically.
       Or, the server was unable to preserve the behavior of the live
       properties_list and still move the resource to the destination (see
       'preserved-live-properties_list' postcondition).

       412 (Precondition Failed) - A condition header failed.  Specific to
       MOVE, this could mean that the Overwrite header is "F" and the
       destination URL is already mapped to a resource.

       423 (Locked) - The source or the destination resource, the source or
       destination resource parent, or some resource within the source or
       destination collection, was locked.  This response SHOULD contain the
       'lock-token-submitted' precondition element.

       502 (Bad Gateway) - This may occur when the destination is on another
       server and the destination server refuses to accept the resource.
       This could also occur when the destination is on another sub-section
       of the same server namespace.
    """

    async def do_move(self, request: DAVRequest) -> DAVResponse:
        if self.read_only:
            return DAVResponse(403, content=_MESSAGE_PROVIDER_READ_ONLY)

        if request.dst_path is None:
            return DAVResponse(400, content=b"miss target(dest) path")

        if not self.prefix.is_parent_of(request.dst_path):
            # Do not support between DAVProvider instance
            return DAVResponse(400, content=_MESSAGE_PROVIDER_CROSS_NOT_ALLOWED)

        locked, precondition_failed = await self._check_request_ifs_with_res_paths(
            request_ifs=request.lock_ifs, res_paths=[request.src_path, request.dst_path]
        )
        if precondition_failed:
            # Preserve legacy MOVE mapping unless strict RFC mode is enabled.
            return DAVResponse(412 if self.config.dav_lock.request_ifs_strict else 423)
        if locked:
            return DAVResponse(423)

        http_status = await self._do_move(request)
        return DAVResponse(http_status)

    async def _do_move(self, request: DAVRequest) -> int:
        raise NotImplementedError  # pragma: no cover

    """
    https://tools.ietf.org/html/rfc4918#page-61
    9.10.  LOCK Method
    9.10.6.  LOCK Responses

       In addition to the general status codes possible, the following
       status codes have specific applicability to LOCK:

       200 (OK) - The LOCK request succeeded and the value of the DAV:
       lockdiscovery property is included in the response body.

       201 (Created) - The LOCK request was to an unmapped URL, the request
       succeeded and resulted in the creation of a new resource, and the
       value of the DAV:lockdiscovery property is included in the response
       body.

       409 (Conflict) - A resource cannot be created at the destination
       until one or more intermediate collections have been created.  The
       server MUST NOT create those intermediate collections automatically.

       423 (Locked), potentially with 'no-conflicting-lock' precondition
       code - There is already a lock on the resource that is not compatible
       with the requested lock (see lock compatibility table above).

       412 (Precondition Failed), with 'lock-token-matches-request-uri'
       precondition code - The LOCK request was made with an If header,
       indicating that the client wishes to refresh the given lock.
       However, the Request-URI did not fall within the scope of the lock
       identified by the token.  The lock may have a scope that does not
       include the Request-URI, or the lock could have disappeared, or the
       token may be invalid.

    https://datatracker.ietf.org/doc/html/rfc4918#section-9.10.2
    9.10.2.  Refreshing Locks

        A lock is refreshed by sending a LOCK request to the URL of a
        resource within the scope of the lock.  This request MUST NOT have a
        body and it MUST specify which lock to refresh by using the 'If'
        header with a single lock token (only one lock may be refreshed at a
        time).  The request MAY contain a Timeout header, which a server MAY
        accept to change the duration remaining on the lock to the new value.
        A server MUST ignore the Depth header on a LOCK refresh.

        If the resource has other (shared) locks, those locks are unaffected
        by a lock refresh.  Additionally, those locks do not prevent the
        named lock from being refreshed.

        The Lock-Token header is not returned in the response for a
        successful refresh LOCK request, but the LOCK response body MUST
        contain the new value for the DAV:lockdiscovery property.
    """

    async def _parent_collection_exists(
        self, request: DAVRequest, parent_dist_path: DAVPath
    ) -> bool:
        return True

    async def _lock_target_exists(
        self, request: DAVRequest, target_dist_path: DAVPath
    ) -> bool:
        return False

    def _normalize_new_lock_timeout(self, timeout: int) -> int:
        max_timeout = self.config.dav_lock.timeout_max
        if timeout <= 0 or timeout > max_timeout:
            return max_timeout
        return timeout

    def _normalize_refresh_lock_timeout(self, timeout: int) -> int | None:
        if timeout <= 0:
            return None
        return min(timeout, self.config.dav_lock.timeout_max)

    async def do_lock(self, request: DAVRequest) -> DAVResponse:
        if self.read_only:
            return DAVResponse(403, content=_MESSAGE_PROVIDER_READ_ONLY)

        request_ifs = request.lock_ifs
        strict = self.config.dav_lock.request_ifs_strict
        refresh_token: UUID | None = None

        if not strict and self._is_simple_lock_if(request_ifs):
            request_if = request_ifs[0]
            condition = request_if.conditions[0][0]
            token = _parse_lock_token(condition.data)
            if token is None:
                return DAVResponse(412, content=b"invalid lock token")
            lock_obj = self.lock_keeper.get(token)
            if lock_obj is None:
                return DAVResponse(412, content=b"lock token not found")
            if lock_obj.is_locking_path(request.src_path) is False:
                # litmus:
                #   indirect refresh LOCK on /provider/memory/litmus/lockcoll/ via /provider/memory/litmus/lockcoll/lockme.txt
                # so: cannot simply check: lock_obj.path == request.src_path
                return DAVResponse(423, content=b"lock token not match request URL")
            refresh_token = token
        elif request_ifs:
            snapshot = self.lock_keeper.snapshot()
            positive_tokens = list(_iter_positive_lock_tokens(request_ifs))

            if len(positive_tokens) > 1:
                return DAVResponse(412, content=b"multiple lock tokens")

            if not await self._evaluate_if_conditions(
                request_ifs, snapshot, strict=strict
            ):
                return DAVResponse(412)

            if len(positive_tokens) == 1:
                candidate = snapshot.get(positive_tokens[0])
                if candidate is not None and candidate.is_locking_path(
                    request.src_path
                ):
                    refresh_token = positive_tokens[0]

            if refresh_token is None:
                locked, precondition_failed = (
                    await self._check_request_ifs_with_res_paths(
                        request_ifs=request_ifs,
                        res_paths=[request.src_path],
                        snapshot=snapshot,
                    )
                )
                if (
                    precondition_failed
                ):  # pragma: no cover - condition eval already passed
                    return DAVResponse(412)
                if locked:
                    return DAVResponse(423)

        if refresh_token is not None:
            lock_obj = self.lock_keeper.refresh(
                refresh_token,
                self._normalize_refresh_lock_timeout(request.timeout),
            )
            if lock_obj is None:
                return DAVResponse(412, content=b"lock token not found")
            return DAVResponse(
                status=200,
                headers={b"Lock-Token": f"opaquelocktoken:{lock_obj.token}".encode()},
                content=self._create_lock_response(lock_obj),
                response_type=DAVResponseContentType.XML,
            )

        # request a new lock
        if request.body_lock is None:
            return DAVResponse(412, content=b"miss lock info in request body")

        if request.depth not in {DAVDepth.ZERO, DAVDepth.INFINITY}:
            return DAVResponse(
                412, content=f"depth:{request.depth} not supported".encode()
            )

        if request.src_path.parts_count > 0:
            parent_dist_path = self.get_dist_path(request.src_path.parent)
            if not await self._parent_collection_exists(request, parent_dist_path):
                return DAVResponse(409, content=b"parent collection not found")

        target_dist_path = self.get_dist_path(request.src_path)
        target_exists = await self._lock_target_exists(request, target_dist_path)
        result = self.lock_keeper.create(
            owner=request.body_lock.owner,
            path=request.src_path,
            depth=request.depth,
            scope=request.body_lock.scope,
            timeout=self._normalize_new_lock_timeout(request.timeout),
        )
        if result.lock_obj is None:
            if result.blocked_by is not None:
                return self._create_lock_conflict_multistatus(
                    request.src_path, result.blocked_by
                )
            return DAVResponse(423)

        http_status = 200 if target_exists or result.path_had_locks else 201
        lock_obj = result.lock_obj
        return DAVResponse(
            status=http_status,
            headers={b"Lock-Token": f"opaquelocktoken:{lock_obj.token}".encode()},
            content=self._create_lock_response(lock_obj),
            response_type=DAVResponseContentType.XML,
        )

    def _create_lock_response(self, lock_obj: DAVLockObj) -> bytes:
        lock_discovery = self._create_data_lock_discovery(lock_obj)
        data = {
            "D:prop": {
                "@xmlns:D": "DAV:",
                "D:lockdiscovery": lock_discovery,
            }
        }
        return get_xml_from_dict(data)

    def _is_simple_lock_if(self, request_ifs: list[DAVRequestIf]) -> bool:
        if len(request_ifs) != 1:
            return False
        request_if = request_ifs[0]
        if len(request_if.conditions) != 1 or len(request_if.conditions[0]) != 1:
            return False
        condition = request_if.conditions[0][0]
        return (
            condition.is_not is False
            and condition.type == DAVRequestIfConditionType.TOKEN
        )

    def _create_lock_conflict_multistatus(
        self, request_path: DAVPath, blocker_path: DAVPath
    ) -> DAVResponse:
        blocker_body = (
            f"<D:response><D:href>{quote_href(blocker_path.raw)}</D:href>"
            "<D:status>HTTP/1.1 423 Locked</D:status></D:response>"
        )
        request_body = (
            f"<D:response><D:href>{quote_href(request_path.raw)}</D:href>"
            "<D:status>HTTP/1.1 424 Failed Dependency</D:status></D:response>"
        )
        return DAVResponse(
            207,
            content=render_multistatus_document({}, blocker_body + request_body),
            response_type=DAVResponseContentType.XML,
        )

    """
    https://datatracker.ietf.org/doc/html/rfc4918#section-9.11.1
    9.11.  UNLOCK Method
    9.11.1.  Status Codes

       In addition to the general status codes possible, the following
       status codes have specific applicability to UNLOCK:

       204 (No Content) - Normal success response (rather than 200 OK, since
       200 OK would imply a response body, and an UNLOCK success response
       does not normally contain a body).

       400 (Bad Request) - No lock token was provided.

       403 (Forbidden) - The currently authenticated principal does not have
       permission to remove the lock.

       409 (Conflict), with 'lock-token-matches-request-uri' precondition -
       The resource was not locked, or the request was made to a Request-URI
       that was not within the scope of the lock.
    """

    async def do_unlock(self, request: DAVRequest) -> DAVResponse:
        if self.read_only:
            return DAVResponse(403, content=_MESSAGE_PROVIDER_READ_ONLY)

        if request.lock_token is None:
            return DAVResponse(
                400, content=b"can not found lock token in request header"
            )

        snapshot = self.lock_keeper.snapshot()
        lock_obj = snapshot.get(request.lock_token)
        if lock_obj is None or not lock_obj.is_locking_path(request.src_path):
            return self._create_lock_token_matches_request_uri_response()

        if request.lock_ifs and not await self._evaluate_if_conditions(
            request.lock_ifs,
            snapshot,
            strict=self.config.dav_lock.request_ifs_strict,
        ):
            return DAVResponse(412)

        if self.lock_keeper.release(request.lock_token):
            return DAVResponse(204)

        return self._create_lock_token_matches_request_uri_response()

    @staticmethod
    def _create_lock_token_matches_request_uri_response() -> DAVResponse:
        return DAVResponse(
            409,
            content=(
                b'<?xml version="1.0" encoding="utf-8"?>'
                b'<D:error xmlns:D="DAV:">'
                b"<D:lock-token-matches-request-uri/>"
                b"</D:error>"
            ),
            response_type=DAVResponseContentType.XML,
        )

    async def get_options(self, _: DAVRequest) -> DAVResponse:
        # LOCK (class 2) is a write operation: a read-only provider must not
        # advertise it
        dav_header = b"1" if self.read_only else b"1, 2"
        return DAVResponse(
            status=200,
            headers={b"DAV": dav_header, b"Allow": self.header_allow_methods},
        )
