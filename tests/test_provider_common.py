from collections.abc import Generator
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from asgiref.typing import ASGIReceiveEvent
from icecream import ic
from pytest_mock import MockerFixture

from asgi_webdav.config import Config
from asgi_webdav.constants import (
    DAVCreationDatePrecision,
    DAVDepth,
    DAVLockObj,
    DAVLockScope,
    DAVPath,
    DAVRangeType,
    DAVRequestBodyLock,
    DAVRequestIf,
    DAVRequestIfCondition,
    DAVRequestIfConditionType,
    DAVRequestRange,
    DAVResponseContentRange,
    DAVTime,
)
from asgi_webdav.exceptions import DAVCodingError, DAVException
from asgi_webdav.lock import DAVLockKeeper
from asgi_webdav.property import DAVProperty, DAVPropertyBasicData, PropfindMode
from asgi_webdav.provider.common import DAVProvider, get_response_content_range
from asgi_webdav.request import DAVRequest
from asgi_webdav.response import DAVResponse

from .kits.asgi import create_dav_request_object
from .kits.lock import (
    HEADER_IF_ETAG_1,
    RES_OWNER_1,
    RES_PATH_1,
    RES_PATH_2,
)

DEFAULT_PREFIX = DAVPath("/prefix")
CREATIONDATE_TIMESTAMP = 1_767_225_600.879222
COLLECTION_PATH = DAVPath("/collection")
MEMBER_PATH = COLLECTION_PATH.add_child("member")
ANCESTOR_PATH = DAVPath("/ancestor")
ANCESTOR_CHILD_PATH = ANCESTOR_PATH.add_child("child")
CONFIGURED_LOCK_TIMEOUT_MAX = 100
OVER_LIMIT_LOCK_TIMEOUT = 999
REQUESTED_LOCK_TIMEOUT = 50
EXISTING_LOCK_TIMEOUT = 80


@pytest.fixture
def dav_provider() -> Generator[DAVProvider, None, None]:
    dav_provider = DAVProvider(
        config=Config(),
        prefix=DEFAULT_PREFIX,
        uri="",
        home_dir=False,
        read_only=False,
        ignore_property_extra=False,
    )

    yield dav_provider

    dav_provider.lock_keeper = DAVLockKeeper()


# ---- unit: infrastructure and small helpers (RFC 7233 range helper) ----


def test_get_response_content_range() -> None:
    assert (
        get_response_content_range([DAVRequestRange(DAVRangeType.RANGE, 0, 100)], 1)
        is None
    )


def test_get_response_content_range_range_mode() -> None:
    assert get_response_content_range(
        [DAVRequestRange(DAVRangeType.RANGE, 0, 100)], 200
    ) == DAVResponseContentRange(DAVRangeType.RANGE, 0, 100, 200)

    assert get_response_content_range(
        [DAVRequestRange(DAVRangeType.RANGE, 100, 199)], 200
    ) == DAVResponseContentRange(DAVRangeType.RANGE, 100, 199, 200)

    # out of range
    assert (
        get_response_content_range([DAVRequestRange(DAVRangeType.RANGE, 200, 300)], 200)
        is None
    )
    assert (
        get_response_content_range([DAVRequestRange(DAVRangeType.RANGE, 0, 300)], 200)
        is None
    )

    # start - ?
    assert get_response_content_range(
        [DAVRequestRange(DAVRangeType.RANGE, 0, None)], 200
    ) == DAVResponseContentRange(DAVRangeType.RANGE, 0, 199, 200)

    assert get_response_content_range(
        [DAVRequestRange(DAVRangeType.RANGE, 100, None)], 200
    ) == DAVResponseContentRange(DAVRangeType.RANGE, 100, 199, 200)

    # out of range
    assert (
        get_response_content_range(
            [DAVRequestRange(DAVRangeType.RANGE, 200, None)], 200
        )
        is None
    )


def test_get_response_content_range_suffix_mode() -> None:
    assert get_response_content_range(
        [DAVRequestRange(DAVRangeType.SUFFIX, None, None, 200)], 200
    ) == DAVResponseContentRange(DAVRangeType.SUFFIX, 0, 199, 200)

    assert get_response_content_range(
        [DAVRequestRange(DAVRangeType.SUFFIX, None, None, 100)], 200
    ) == DAVResponseContentRange(DAVRangeType.SUFFIX, 100, 199, 200)

    # out of range
    assert (
        get_response_content_range(
            [DAVRequestRange(DAVRangeType.SUFFIX, None, None, 300)], 200
        )
        is None
    )

    # wrong input data
    with pytest.raises(DAVCodingError):
        get_response_content_range([], 200)

    with pytest.raises(DAVCodingError):
        print(
            get_response_content_range(
                [DAVRequestRange(DAVRangeType.RANGE, None, None, 200)], 200
            )
        )


def test_DAVProvider_get_dist_path(dav_provider: DAVProvider) -> None:
    dist_path = DAVPath("/dist_path")
    assert dav_provider.get_dist_path(DEFAULT_PREFIX.add_child(dist_path)) == dist_path


def test_provider_home_dir_not_supported() -> None:
    class NoHomeDirProvider(DAVProvider):
        type = "test"

    with pytest.raises(DAVException):
        NoHomeDirProvider(
            config=Config(),
            prefix=DEFAULT_PREFIX,
            uri="",
            home_dir=True,
            read_only=False,
            ignore_property_extra=False,
        )


async def test_get_res_etag_from_res_path_delegates(
    mocker: MockerFixture, dav_provider: DAVProvider
) -> None:
    mock = mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_dist_path",
        new_callable=AsyncMock,
        return_value='"etag"',
    )
    # the delegate receives the provider-relative path (prefix stripped)
    full_path = DEFAULT_PREFIX.add_child(RES_PATH_1)
    assert await dav_provider._get_res_etag_from_res_path(full_path) == '"etag"'
    mock.assert_awaited_once_with(RES_PATH_1, None)


# ---- RFC 4918 10.4 If header: precondition evaluation ----


class TestDAVProvider_check_request_ifs_with_res_paths:
    async def test_basic(
        self, mocker: MockerFixture, dav_provider: DAVProvider
    ) -> None:
        mocker.patch(
            "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
            return_value=HEADER_IF_ETAG_1,
        )
        lock_obj1 = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
        assert lock_obj1 is not None

        # pass ---
        # check token & etag
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.TOKEN,
                                    str(lock_obj1.token),
                                ),
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.ETAG,
                                    HEADER_IF_ETAG_1,
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        assert locked is False
        assert precondition_failed is False

        # check token only
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.TOKEN,
                                    str(lock_obj1.token),
                                )
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        assert locked is False
        assert precondition_failed is False

        # no pass ---

        # invalid lock token: not UUID
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.TOKEN,
                                    "token not UUID",
                                ),
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.ETAG,
                                    HEADER_IF_ETAG_1,
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        ic(locked, precondition_failed)
        assert locked is False
        assert precondition_failed is True

        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    True,
                                    DAVRequestIfConditionType.TOKEN,
                                    "token not UUID",
                                ),
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.ETAG,
                                    HEADER_IF_ETAG_1,
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        ic(locked, precondition_failed)
        assert locked is False
        assert precondition_failed is True

        # invalid lock token: cannot match
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False, DAVRequestIfConditionType.TOKEN, str(uuid4())
                                ),
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.ETAG,
                                    HEADER_IF_ETAG_1,
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        assert locked is True
        assert precondition_failed is False

        # miss token
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.ETAG,
                                    HEADER_IF_ETAG_1,
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        assert locked is True
        assert precondition_failed is False

        # wrong etag
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.TOKEN,
                                    str(lock_obj1.token),
                                ),
                                DAVRequestIfCondition(
                                    False, DAVRequestIfConditionType.ETAG, "wrong etag"
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        ic(locked, precondition_failed)
        assert locked is False
        assert precondition_failed is True

    async def test_res_locked_if_empty(
        self, mocker: MockerFixture, dav_provider: DAVProvider
    ) -> None:
        """
        - 没有 header If,或者为空
        - 当资源有锁,同时请求的If为空,应该返回 423 Locked
        """
        _ = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)

        ic(dav_provider.lock_keeper)
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=list(), res_paths=[RES_PATH_1]
            )
        )
        ic(locked, precondition_failed, dav_provider.lock_keeper)
        assert locked is True
        assert precondition_failed is False

    async def test_res_locked_not_no_lock(
        self, mocker: MockerFixture, dav_provider: DAVProvider
    ) -> None:
        """If: (<opaquelocktoken:4e597a79-982b-4f94-ba3f-464ea455a61bx>) (Not <DAV:no-lock>)
        - 资源有锁
        - 第一轮条件中的 token 不正确, 需要第二轮通过
        - 第二轮要求 Not <DAV:no-lock>; 即资源不能没有锁
        - 所以应该返回 423
        """
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        res_path=RES_PATH_1,
                        conditions=[
                            [
                                DAVRequestIfCondition(
                                    is_not=False,
                                    type=DAVRequestIfConditionType.TOKEN,
                                    data=f"{str(uuid4())}",  # random token
                                )
                            ],
                            [
                                DAVRequestIfCondition(
                                    is_not=True,
                                    type=DAVRequestIfConditionType.NO_LOCK,
                                    data="",
                                )
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        ic(locked, precondition_failed)
        assert locked is True
        assert precondition_failed is False

        # 现在有锁了, 应该通过检查
        lock_obj1 = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
        assert lock_obj1 is not None
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        res_path=RES_PATH_1,
                        conditions=[
                            [
                                DAVRequestIfCondition(
                                    is_not=False,
                                    type=DAVRequestIfConditionType.TOKEN,
                                    data=f"{str(lock_obj1.token)}",
                                )
                            ],
                            [
                                DAVRequestIfCondition(
                                    is_not=True,
                                    type=DAVRequestIfConditionType.NO_LOCK,
                                    data="",
                                )
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        ic(locked, precondition_failed)
        assert locked is False
        assert precondition_failed is False

    async def test_res_locked_no_lock(
        self, mocker: MockerFixture, dav_provider: DAVProvider
    ) -> None:
        """If: (<DAV:no-lock>)
        - <DAV:no-lock> 为不正确的格式,视为条件不匹配,返回 412
        - RFC4918 没有说明是否应该支持还是不支持
        - 理论上应该支持,但是 litmus 似乎刻意地不支持
        """

        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        res_path=RES_PATH_1,
                        conditions=[
                            [
                                DAVRequestIfCondition(
                                    is_not=False,
                                    type=DAVRequestIfConditionType.NO_LOCK,
                                    data="",
                                )
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        ic(locked, precondition_failed)
        assert locked is False
        assert precondition_failed is True

    async def test_etag(self, mocker: MockerFixture, dav_provider: DAVProvider) -> None:
        mocker.patch(
            "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
            return_value=HEADER_IF_ETAG_1,
        )
        lock_obj1 = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
        assert lock_obj1 is not None

        # pass
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.TOKEN,
                                    str(lock_obj1.token),
                                ),
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.ETAG,
                                    HEADER_IF_ETAG_1,
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        assert locked is False
        assert precondition_failed is False

        # 412
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.TOKEN,
                                    str(lock_obj1.token),
                                ),
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.ETAG,
                                    "wrong etag",
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        assert locked is False
        assert precondition_failed is True

    async def test_not_etag(
        self, mocker: MockerFixture, dav_provider: DAVProvider
    ) -> None:
        mocker.patch(
            "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
            return_value=HEADER_IF_ETAG_1,
        )
        lock_obj1 = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
        assert lock_obj1 is not None

        # 412
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.TOKEN,
                                    str(lock_obj1.token),
                                ),
                                DAVRequestIfCondition(
                                    True,
                                    DAVRequestIfConditionType.ETAG,
                                    HEADER_IF_ETAG_1,
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        assert locked is False
        assert precondition_failed is True

        # pass
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=[
                    DAVRequestIf(
                        RES_PATH_1,
                        [
                            [
                                DAVRequestIfCondition(
                                    False,
                                    DAVRequestIfConditionType.TOKEN,
                                    str(lock_obj1.token),
                                ),
                                DAVRequestIfCondition(
                                    True,
                                    DAVRequestIfConditionType.ETAG,
                                    "wrong etag",
                                ),
                            ],
                        ],
                    )
                ],
                res_paths=[RES_PATH_1],
            )
        )
        assert locked is False
        assert precondition_failed is False

    async def test_rfc4918_example_10_4_6(
        self, mocker: MockerFixture, dav_provider: DAVProvider
    ) -> None:
        # - https://datatracker.ietf.org/doc/html/rfc4918#section-10.4.6
        # 10.4.6.  Example - No-tag Production
        lock_obj1 = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
        assert lock_obj1 is not None
        request_ifs = [
            DAVRequestIf(
                RES_PATH_1,
                [
                    [
                        DAVRequestIfCondition(
                            False,
                            DAVRequestIfConditionType.TOKEN,
                            str(lock_obj1.token),
                        ),
                        DAVRequestIfCondition(
                            False, DAVRequestIfConditionType.ETAG, '"I am an ETag"'
                        ),
                    ],
                    [
                        DAVRequestIfCondition(
                            False,
                            DAVRequestIfConditionType.ETAG,
                            '"I am another ETag"',
                        ),
                    ],
                ],
            )
        ]

        # 1
        mocker.patch(
            "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
            return_value='"I am an ETag"',
        )
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is False
        assert precondition_failed is False

        # cleanup
        mocker.stopall()

        # 2
        mocker.patch(
            "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
            return_value='"I am another ETag"',
        )
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is False
        assert precondition_failed is False

        # cleanup
        mocker.stopall()

        # fail
        mocker.patch(
            "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
            return_value='"wrong etag"',
        )
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is False
        assert precondition_failed is True

    async def test_rfc4918_example_10_4_7(
        self, mocker: MockerFixture, dav_provider: DAVProvider
    ) -> None:
        # - https://datatracker.ietf.org/doc/html/rfc4918#section-10.4.7
        # 10.4.7.  Example - Using "Not" with No-tag Production
        lock_obj1 = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
        assert lock_obj1 is not None
        lock_obj2 = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_2)
        assert lock_obj2 is not None

        # failed
        request_ifs = [
            DAVRequestIf(
                RES_PATH_1,
                [
                    [
                        DAVRequestIfCondition(
                            True,
                            DAVRequestIfConditionType.TOKEN,
                            str(lock_obj1.token),  # 被其锁定
                        ),
                        DAVRequestIfCondition(
                            False,
                            DAVRequestIfConditionType.TOKEN,
                            str(lock_obj1.token),
                        ),
                    ],
                ],
            )
        ]

        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is True
        assert precondition_failed is False

        # pass
        request_ifs = [
            DAVRequestIf(
                RES_PATH_1,
                [
                    [
                        DAVRequestIfCondition(
                            True,
                            DAVRequestIfConditionType.TOKEN,
                            str(lock_obj2.token),  # 未被其锁定
                        ),
                        DAVRequestIfCondition(
                            False,
                            DAVRequestIfConditionType.TOKEN,
                            str(lock_obj1.token),
                        ),
                    ],
                ],
            )
        ]

        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is False
        assert precondition_failed is False

    async def test_rfc4918_example_10_4_8(
        self, mocker: MockerFixture, dav_provider: DAVProvider
    ) -> None:
        # - https://datatracker.ietf.org/doc/html/rfc4918#section-10.4.8
        # 10.4.8.  Example - Causing a Condition to Always Evaluate to True

        # 没有锁,失败
        request_ifs = [
            DAVRequestIf(
                RES_PATH_1,
                [
                    [
                        DAVRequestIfCondition(
                            True, DAVRequestIfConditionType.NO_LOCK, ""
                        ),
                    ],
                ],
            )
        ]
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is True
        assert precondition_failed is False

        # pass
        lock_obj1 = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
        assert lock_obj1 is not None
        request_ifs = [
            DAVRequestIf(
                RES_PATH_1,
                [
                    [
                        DAVRequestIfCondition(
                            False,
                            DAVRequestIfConditionType.TOKEN,
                            str(lock_obj1.token),
                        ),
                    ],
                    [
                        DAVRequestIfCondition(
                            True, DAVRequestIfConditionType.NO_LOCK, ""
                        ),
                    ],
                ],
            )
        ]
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is False
        assert precondition_failed is False

    async def test_rfc4918_example_10_4_9(
        self, mocker: MockerFixture, dav_provider: DAVProvider
    ) -> None:
        # - https://datatracker.ietf.org/doc/html/rfc4918#section-10.4.9
        # 10.4.9.  Example - Tagged List If Header in COPY
        lock_obj1 = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
        assert lock_obj1 is not None

        request_ifs = [
            DAVRequestIf(
                DAVPath("/resource1"),
                [
                    [
                        DAVRequestIfCondition(
                            False,
                            DAVRequestIfConditionType.TOKEN,
                            str(lock_obj1.token),
                        ),
                        DAVRequestIfCondition(
                            False, DAVRequestIfConditionType.ETAG, 'W/"A weak ETag"'
                        ),
                    ],
                    [
                        DAVRequestIfCondition(
                            False, DAVRequestIfConditionType.ETAG, '"strong ETag"'
                        ),
                    ],
                ],
            )
        ]

        # pass 1
        mocker.patch(
            "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
            return_value='W/"A weak ETag"',
        )
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is False
        assert precondition_failed is False

        # cleanup
        mocker.stopall()

        # pass 2
        mocker.patch(
            "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
            return_value='"strong ETag"',
        )
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is False
        assert precondition_failed is False

        # cleanup
        mocker.stopall()

        # fail
        mocker.patch(
            "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
            return_value='"wrong etag"',
        )
        locked, precondition_failed = (
            await dav_provider._check_request_ifs_with_res_paths(
                request_ifs=request_ifs, res_paths=[RES_PATH_1]
            )
        )
        assert locked is False
        assert precondition_failed is True

    # 10.4.10.  Example - Matching Lock Tokens with Collection Locks
    # 10.4.11.  Example - Matching ETags on Unmapped URLs
    # 这两个需要从更前端的入口开始测试才有意义，所以这里略过


# ---- shared factory for the method-level tests ----


def make_dav_property(href_path: DAVPath, is_collection: bool) -> DAVProperty:
    return DAVProperty(
        href_path=href_path,
        is_collection=is_collection,
        basic_data=DAVPropertyBasicData(
            is_collection=is_collection,
            display_name=href_path.name,
            creation_date=DAVTime(),
            last_modified=DAVTime(),
            content_length=0 if is_collection else 10,
        ),
        extra_data={("http://example.com/ns", "author"): "tester"},
        extra_not_found=[("http://example.com/ns", "missing")],
    )


# ---- RFC 4918 9.1 PROPFIND ----


@pytest.mark.asyncio
async def test_create_propfind_response(dav_provider: DAVProvider) -> None:
    locked_file = DEFAULT_PREFIX.add_child("locked-file")
    free_file = DEFAULT_PREFIX.add_child("free-file")
    locked_dir = DEFAULT_PREFIX.add_child("locked-dir")

    lock_obj = dav_provider.lock_keeper.new(RES_OWNER_1, locked_file)
    assert lock_obj is not None

    request = create_dav_request_object(method="PROPFIND", path=locked_file.raw)

    result = await dav_provider.create_propfind_response(
        request,
        {
            locked_file: make_dav_property(locked_file, False),
            free_file: make_dav_property(free_file, False),
            locked_dir: make_dav_property(locked_dir, True),
        },
    )
    assert b"200 OK" in result
    assert b"404 Not Found" in result
    assert b"/prefix/locked-file" in result
    assert b"lockdiscovery" in result
    assert b"ns1:author" in result
    assert b"ns1:missing" in result
    assert b"D:collection" in result
    # extra namespaces are declared once on the root element
    assert b'xmlns:ns1="http://example.com/ns"' in result
    assert result.count(b"xmlns:ns1=") == 1

    # the request-keys branch of the basic keys selection: only the
    # requested basic properties are emitted
    request.propfind_mode = PropfindMode.NAMED
    request.propfind_basic_keys = {"displayname"}
    result = await dav_provider.create_propfind_response(
        request, {free_file: make_dav_property(free_file, False)}
    )
    assert b"200 OK" in result
    assert b"<D:getetag>" not in result


@pytest.mark.asyncio
async def test_create_propfind_response_creationdate_precision_binding() -> None:
    config = Config()
    config.compatibility.creationdate_precision = DAVCreationDatePrecision.SECOND
    provider = DAVProvider(
        config=config,
        prefix=DEFAULT_PREFIX,
        uri="",
        home_dir=False,
        read_only=False,
        ignore_property_extra=False,
    )

    path = DEFAULT_PREFIX.add_child("entry.txt")
    request = create_dav_request_object(method="PROPFIND", path=path.raw)

    fixed_time = DAVTime(CREATIONDATE_TIMESTAMP)
    dav_property = DAVProperty(
        href_path=path,
        is_collection=False,
        basic_data=DAVPropertyBasicData(
            is_collection=False,
            display_name="entry.txt",
            creation_date=fixed_time,
            last_modified=fixed_time,
        ),
        extra_data={},
        extra_not_found=[],
    )

    result = await provider.create_propfind_response(request, {path: dav_property})
    assert b"<D:creationdate>2026-01-01T00:00:00Z</D:creationdate>" in result
    assert (
        b"<D:getlastmodified>Thu, 01 Jan 2026 00:00:00 GMT</D:getlastmodified>"
        in result
    )

    config.compatibility.creationdate_precision = DAVCreationDatePrecision.MILLISECOND
    result_after_config_change = await provider.create_propfind_response(
        request, {path: dav_property}
    )
    assert (
        b"<D:creationdate>2026-01-01T00:00:00Z</D:creationdate>"
        in result_after_config_change
    )


# ---- RFC 4918 9.2 PROPPATCH ----


@pytest.mark.asyncio
async def test_do_proppatch_success(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(method="PROPPATCH", path=RES_PATH_1.raw)
    request.body_is_parsed_success = True
    request.proppatch_entries = [
        (("DAV:", "author"), "tester", True),
        (("http://example.com/ns", "status"), "draft", True),
    ]
    request.lock_ifs = []

    dav_provider._do_proppatch = AsyncMock(  # type: ignore[method-assign]
        return_value=207
    )

    response = await dav_provider.do_proppatch(request)

    assert response.status == 207
    assert response.headers[b"Content-Type"] == b"application/xml"
    content = response.content
    assert isinstance(content, bytes)
    assert b"D:multistatus" in content
    assert b"200 OK" in content
    assert b'xmlns:ns1="http://example.com/ns"' in content
    assert b"<D:author/>" in content
    assert b"<ns1:status/>" in content


@pytest.mark.asyncio
async def test_do_proppatch_locked(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(method="PROPPATCH", path=RES_PATH_1.raw)
    request.body_is_parsed_success = True
    request.lock_ifs = []

    dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)

    response = await dav_provider.do_proppatch(request)

    assert response.status == 423


@pytest.mark.asyncio
async def test_do_proppatch_body_not_parsed(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(method="PROPPATCH", path=RES_PATH_1.raw)
    request.body_is_parsed_success = False
    request.lock_ifs = []

    response = await dav_provider.do_proppatch(request)

    assert response.status == 400


@pytest.mark.asyncio
async def test_do_proppatch_precondition_412(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value=HEADER_IF_ETAG_1,
    )
    dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)

    request = create_dav_request_object(method="PROPPATCH", path=RES_PATH_1.raw)
    request.body_is_parsed_success = True
    request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False, DAVRequestIfConditionType.ETAG, "wrong etag"
                    ),
                ],
            ],
        )
    ]

    response = await dav_provider.do_proppatch(request)

    assert response.status == 412


@pytest.mark.asyncio
async def test_do_proppatch_non_207_empty_body(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(method="PROPPATCH", path=RES_PATH_1.raw)
    request.body_is_parsed_success = True
    request.proppatch_entries = [(("DAV:", "author"), "tester", True)]
    request.lock_ifs = []

    dav_provider._do_proppatch = AsyncMock(return_value=200)  # type: ignore[method-assign]

    response = await dav_provider.do_proppatch(request)

    assert response.status == 200
    assert response.content == b""
    assert response.headers[b"Content-Type"] == b"application/xml"


# ---- RFC 4918 9.3 MKCOL ----


@pytest.mark.asyncio
async def test_do_mkcol_dispatches_to_provider(
    dav_provider: DAVProvider,
) -> None:
    # the base class dispatches MKCOL to the provider implementation; the
    # base class itself does not implement it
    request = create_dav_request_object(method="MKCOL", path=RES_PATH_1.raw)
    request.lock_ifs = []

    with pytest.raises(NotImplementedError):
        await dav_provider.do_mkcol(request)


@pytest.mark.asyncio
async def test_do_mkcol_with_body_415(dav_provider: DAVProvider) -> None:
    # RFC 4918: MKCOL with a request body MUST fail with 415
    request = create_dav_request_object(method="MKCOL", path=RES_PATH_1.raw)
    request.lock_ifs = []

    async def receive() -> ASGIReceiveEvent:
        return {"type": "http.request", "body": b"unexpected body", "more_body": False}

    request.receive = receive

    response = await dav_provider.do_mkcol(request)

    assert response.status == 415


# ---- RFC 4918 9.5 PUT ----


@pytest.mark.asyncio
async def test_do_put_gates(dav_provider: DAVProvider, mocker: MockerFixture) -> None:
    # locked resource, request carries no If header -> 423
    request = create_dav_request_object(method="PUT", path=RES_PATH_1.raw)
    request.lock_ifs = []
    dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
    response = await dav_provider.do_put(request)
    assert response.status == 423

    # failed precondition (wrong etag on a locked resource) -> 412
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value=HEADER_IF_ETAG_1,
    )
    request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False, DAVRequestIfConditionType.ETAG, "wrong etag"
                    ),
                ],
            ],
        )
    ]
    response = await dav_provider.do_put(request)
    assert response.status == 412


# ---- RFC 4918 9.6 DELETE ----


def _create_delete_request(path: DAVPath, if_header: str | None = None) -> DAVRequest:
    headers = {"if": if_header} if if_header is not None else None
    return create_dav_request_object(method="DELETE", path=path.raw, headers=headers)


async def _new_provider_lock(
    dav_provider: DAVProvider,
    path: DAVPath = RES_PATH_1,
    *,
    depth: DAVDepth = DAVDepth.INFINITY,
    scope: DAVLockScope = DAVLockScope.EXCLUSIVE,
) -> DAVLockObj:
    lock_obj = dav_provider.lock_keeper.new(
        RES_OWNER_1,
        path,
        depth=depth,
        scope=scope,
    )
    assert lock_obj is not None
    return lock_obj


def _mock_provider_do_delete(
    dav_provider: DAVProvider,
    *,
    return_value: int = 204,
    side_effect: Exception | None = None,
) -> AsyncMock:
    mock_do_delete = AsyncMock(return_value=return_value, side_effect=side_effect)
    dav_provider._do_delete = mock_do_delete  # type: ignore[method-assign]
    return mock_do_delete


@pytest.mark.asyncio
async def test_do_delete_locked(dav_provider: DAVProvider) -> None:
    request = _create_delete_request(RES_PATH_1)
    dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)

    response = await dav_provider.do_delete(request)

    assert response.status == 423


@pytest.mark.asyncio
async def test_do_delete_requires_lock_token(dav_provider: DAVProvider) -> None:
    lock_obj = await _new_provider_lock(dav_provider)
    mock_do_delete = _mock_provider_do_delete(dav_provider)

    # no If header -> 423
    response = await dav_provider.do_delete(_create_delete_request(RES_PATH_1))
    assert response.status == 423

    # wrong token -> 423
    response = await dav_provider.do_delete(
        _create_delete_request(
            RES_PATH_1,
            if_header=f"(<opaquelocktoken:{uuid4()}>)",
        )
    )
    assert response.status == 423

    mock_do_delete.assert_not_awaited()
    assert dav_provider.lock_keeper.get(lock_obj.token) is lock_obj


@pytest.mark.asyncio
@pytest.mark.parametrize("http_status", [200, 202, 204])
async def test_do_delete_success_releases_locks(
    dav_provider: DAVProvider, http_status: int
) -> None:
    lock_obj = await _new_provider_lock(dav_provider)
    mock_do_delete = _mock_provider_do_delete(dav_provider, return_value=http_status)

    request = _create_delete_request(
        RES_PATH_1,
        if_header=f"(<opaquelocktoken:{lock_obj.token}>)",
    )
    response = await dav_provider.do_delete(request)

    assert response.status == http_status
    mock_do_delete.assert_awaited_once()
    assert dav_provider.lock_keeper.get(lock_obj.token) is None
    assert dav_provider.lock_keeper.snapshot().has_lock(RES_PATH_1) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("http_status", [201, 403, 404])
async def test_do_delete_other_status_keeps_locks(
    dav_provider: DAVProvider, http_status: int
) -> None:
    lock_obj = await _new_provider_lock(dav_provider)
    mock_do_delete = _mock_provider_do_delete(dav_provider, return_value=http_status)

    request = _create_delete_request(
        RES_PATH_1,
        if_header=f"(<opaquelocktoken:{lock_obj.token}>)",
    )
    response = await dav_provider.do_delete(request)

    assert response.status == http_status
    mock_do_delete.assert_awaited_once()
    assert dav_provider.lock_keeper.get(lock_obj.token) is lock_obj


@pytest.mark.asyncio
async def test_do_delete_exception_keeps_locks(dav_provider: DAVProvider) -> None:
    lock_obj = await _new_provider_lock(dav_provider)
    _mock_provider_do_delete(
        dav_provider,
        side_effect=RuntimeError("delete failed"),
    )

    request = _create_delete_request(
        RES_PATH_1,
        if_header=f"(<opaquelocktoken:{lock_obj.token}>)",
    )
    with pytest.raises(RuntimeError, match="delete failed"):
        await dav_provider.do_delete(request)

    assert dav_provider.lock_keeper.get(lock_obj.token) is lock_obj


@pytest.mark.asyncio
async def test_do_delete_precondition_failed_412(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    lock_obj = await _new_provider_lock(dav_provider)
    mock_do_delete = _mock_provider_do_delete(dav_provider)
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value=HEADER_IF_ETAG_1,
    )
    request = _create_delete_request(RES_PATH_1)
    request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False, DAVRequestIfConditionType.TOKEN, str(lock_obj.token)
                    ),
                    DAVRequestIfCondition(
                        False, DAVRequestIfConditionType.ETAG, "wrong etag"
                    ),
                ],
            ],
        )
    ]

    response = await dav_provider.do_delete(request)

    assert response.status == 412
    mock_do_delete.assert_not_awaited()
    assert dav_provider.lock_keeper.get(lock_obj.token) is lock_obj


@pytest.mark.asyncio
async def test_do_delete_shared_locks_require_all_tokens(
    dav_provider: DAVProvider,
) -> None:
    lock_obj1 = await _new_provider_lock(dav_provider, scope=DAVLockScope.SHARED)
    lock_obj2 = await _new_provider_lock(dav_provider, scope=DAVLockScope.SHARED)
    mock_do_delete = _mock_provider_do_delete(dav_provider)

    # only one of the shared lock tokens -> 423
    request = _create_delete_request(
        RES_PATH_1,
        if_header=f"(<opaquelocktoken:{lock_obj1.token}>)",
    )
    response = await dav_provider.do_delete(request)
    assert response.status == 423
    assert dav_provider.lock_keeper.get(lock_obj1.token) is lock_obj1
    assert dav_provider.lock_keeper.get(lock_obj2.token) is lock_obj2

    # both shared lock tokens -> 204, both released
    request = _create_delete_request(
        RES_PATH_1,
        if_header=(
            f"(<opaquelocktoken:{lock_obj1.token}> "
            f"<opaquelocktoken:{lock_obj2.token}>)"
        ),
    )
    response = await dav_provider.do_delete(request)
    assert response.status == 204
    mock_do_delete.assert_awaited_once()
    assert dav_provider.lock_keeper.get(lock_obj1.token) is None
    assert dav_provider.lock_keeper.get(lock_obj2.token) is None


@pytest.mark.asyncio
async def test_do_delete_collection_member_lock(
    dav_provider: DAVProvider,
) -> None:
    lock_obj = await _new_provider_lock(dav_provider, MEMBER_PATH)
    mock_do_delete = _mock_provider_do_delete(dav_provider)

    # no If header -> 423
    response = await dav_provider.do_delete(_create_delete_request(COLLECTION_PATH))
    assert response.status == 423

    # untagged If only matches Request-URI, not the locked member -> 423
    response = await dav_provider.do_delete(
        _create_delete_request(
            COLLECTION_PATH,
            if_header=f"(<opaquelocktoken:{lock_obj.token}>)",
        )
    )
    assert response.status == 423

    mock_do_delete.assert_not_awaited()
    assert dav_provider.lock_keeper.get(lock_obj.token) is lock_obj

    # tagged If pointing to the locked member -> 204, member lock released
    response = await dav_provider.do_delete(
        _create_delete_request(
            COLLECTION_PATH,
            if_header=(f"<{MEMBER_PATH.raw}>(<opaquelocktoken:{lock_obj.token}>)"),
        )
    )

    assert response.status == 204
    mock_do_delete.assert_awaited_once()
    assert dav_provider.lock_keeper.get(lock_obj.token) is None


@pytest.mark.asyncio
async def test_do_delete_collection_expired_member_lock(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    lock_obj = await _new_provider_lock(dav_provider, MEMBER_PATH)
    mocker.patch("asgi_webdav.constants.DAVLockObj.is_expired", return_value=True)
    mock_do_delete = _mock_provider_do_delete(dav_provider)

    response = await dav_provider.do_delete(_create_delete_request(COLLECTION_PATH))

    assert response.status == 204
    mock_do_delete.assert_awaited_once()
    assert dav_provider.lock_keeper.snapshot().contains_token(lock_obj.token) is False


@pytest.mark.asyncio
async def test_do_delete_retains_ancestor_infinity_lock(
    dav_provider: DAVProvider,
) -> None:
    lock_obj = await _new_provider_lock(
        dav_provider, ANCESTOR_PATH, depth=DAVDepth.INFINITY
    )
    mock_do_delete = _mock_provider_do_delete(dav_provider)

    request = _create_delete_request(
        ANCESTOR_CHILD_PATH,
        if_header=f"(<opaquelocktoken:{lock_obj.token}>)",
    )
    response = await dav_provider.do_delete(request)

    assert response.status == 204
    mock_do_delete.assert_awaited_once()
    assert dav_provider.lock_keeper.get(lock_obj.token) is lock_obj


@pytest.mark.asyncio
async def test_do_delete_ignores_ancestor_zero_lock(
    dav_provider: DAVProvider,
) -> None:
    lock_obj = await _new_provider_lock(
        dav_provider, ANCESTOR_PATH, depth=DAVDepth.ZERO
    )
    mock_do_delete = _mock_provider_do_delete(dav_provider)

    response = await dav_provider.do_delete(_create_delete_request(ANCESTOR_CHILD_PATH))

    assert response.status == 204
    mock_do_delete.assert_awaited_once()
    assert dav_provider.lock_keeper.get(lock_obj.token) is lock_obj


# ---- RFC 4918 9.8 COPY ----


@pytest.mark.asyncio
async def test_do_copy_gates(dav_provider: DAVProvider) -> None:
    dst = DEFAULT_PREFIX.add_child("copy-dst")

    # miss destination
    request = create_dav_request_object(method="COPY", path=RES_PATH_1.raw)
    response = await dav_provider.do_copy(request)
    assert response.status == 400

    # destination outside the provider prefix
    request.dst_path = DAVPath("/outside/dst")
    response = await dav_provider.do_copy(request)
    assert response.status == 400

    # destination locked, request carries no If header -> 423
    request.dst_path = dst
    request.lock_ifs = []
    dav_provider.lock_keeper.new(RES_OWNER_1, dst)
    response = await dav_provider.do_copy(request)
    assert response.status == 423


@pytest.mark.asyncio
async def test_do_copy_precondition_423(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value=HEADER_IF_ETAG_1,
    )
    dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)

    request = create_dav_request_object(method="COPY", path=RES_PATH_1.raw)
    request.dst_path = DEFAULT_PREFIX.add_child("copy-dst")
    request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False, DAVRequestIfConditionType.ETAG, "wrong etag"
                    ),
                ],
            ],
        )
    ]

    response = await dav_provider.do_copy(request)

    assert response.status == 423


# ---- RFC 4918 9.9 MOVE ----


@pytest.mark.asyncio
async def test_do_move_gates(dav_provider: DAVProvider, mocker: MockerFixture) -> None:
    # miss destination
    request = create_dav_request_object(method="MOVE", path=RES_PATH_1.raw)
    response = await dav_provider.do_move(request)
    assert response.status == 400

    # destination outside the provider prefix
    request.dst_path = DAVPath("/outside/dst")
    response = await dav_provider.do_move(request)
    assert response.status == 400

    # source locked, request carries no If header -> 423
    request.dst_path = DEFAULT_PREFIX.add_child("move-dst")
    request.lock_ifs = []
    dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
    response = await dav_provider.do_move(request)
    assert response.status == 423

    # failed precondition (wrong etag on the source) -> 423 in MOVE
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value=HEADER_IF_ETAG_1,
    )
    request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False, DAVRequestIfConditionType.ETAG, "wrong etag"
                    ),
                ],
            ],
        )
    ]
    response = await dav_provider.do_move(request)
    assert response.status == 423


# ---- RFC 4918 9.10/9.11 LOCK / UNLOCK ----


@pytest.mark.asyncio
async def test_do_lock_new_201(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(
        method="LOCK",
        path=RES_PATH_1.raw,
        headers={"timeout": "Second-600"},
    )
    request.lock_ifs = []
    request.body_lock = DAVRequestBodyLock(
        scope=DAVLockScope.EXCLUSIVE, owner=RES_OWNER_1
    )

    response = await dav_provider.do_lock(request)

    assert response.status == 201
    assert b"opaquelocktoken:" in response.headers[b"Lock-Token"]
    content = response.content
    assert isinstance(content, bytes)
    assert b"lockdiscovery" in content
    # RFC 4918 14.12: lockroot is mandatory in activelock
    assert b"lockroot" in content


@pytest.mark.asyncio
async def test_do_lock_existing_path_200(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(
        method="LOCK",
        path=RES_PATH_1.raw,
        headers={"timeout": "Second-600"},
    )
    request.lock_ifs = []
    request.body_lock = DAVRequestBodyLock(scope=DAVLockScope.SHARED, owner=RES_OWNER_1)

    assert (await dav_provider.do_lock(request)).status == 201
    # a second lock on the same path takes the refresh-style 200 branch
    assert (await dav_provider.do_lock(request)).status == 200


@pytest.mark.asyncio
async def test_do_lock_conflict_423(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(
        method="LOCK",
        path=RES_PATH_1.raw,
        headers={"timeout": "Second-600"},
    )
    request.lock_ifs = []
    request.body_lock = DAVRequestBodyLock(
        scope=DAVLockScope.EXCLUSIVE, owner=RES_OWNER_1
    )

    assert (await dav_provider.do_lock(request)).status == 201
    # exclusive lock already held on the path -> keeper.new returns None
    assert (await dav_provider.do_lock(request)).status == 423


@pytest.mark.asyncio
async def test_do_lock_missing_body_412(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(method="LOCK", path=RES_PATH_1.raw)
    request.lock_ifs = []
    request.body_lock = None

    response = await dav_provider.do_lock(request)

    assert response.status == 412


@pytest.mark.asyncio
async def test_do_lock_depth_412(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(
        method="LOCK",
        path=RES_PATH_1.raw,
        headers={"timeout": "Second-600", "depth": "1"},
    )
    request.lock_ifs = []
    request.body_lock = DAVRequestBodyLock(
        scope=DAVLockScope.EXCLUSIVE, owner=RES_OWNER_1
    )

    response = await dav_provider.do_lock(request)

    assert response.status == 412


@pytest.mark.asyncio
async def test_do_lock_bad_token_412(dav_provider: DAVProvider) -> None:
    request = create_dav_request_object(method="LOCK", path=RES_PATH_1.raw)
    request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False, DAVRequestIfConditionType.TOKEN, "token not UUID"
                    ),
                ],
            ],
        )
    ]
    request.body_lock = DAVRequestBodyLock(
        scope=DAVLockScope.EXCLUSIVE, owner=RES_OWNER_1
    )

    response = await dav_provider.do_lock(request)

    assert response.status == 412


@pytest.mark.asyncio
async def test_do_lock_refresh_200(dav_provider: DAVProvider) -> None:
    lock_obj = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
    assert lock_obj is not None

    refresh_request = create_dav_request_object(
        method="LOCK",
        path=RES_PATH_1.raw,
        headers={"timeout": "Second-1200"},
    )
    refresh_request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False,
                        DAVRequestIfConditionType.TOKEN,
                        str(lock_obj.token),
                    ),
                ],
            ],
        )
    ]

    response = await dav_provider.do_lock(refresh_request)

    assert response.status == 200
    assert (
        response.headers[b"Lock-Token"] == f"opaquelocktoken:{lock_obj.token}".encode()
    )


@pytest.mark.asyncio
async def test_do_lock_refresh_token_not_found_412(
    dav_provider: DAVProvider,
) -> None:
    refresh_request = create_dav_request_object(
        method="LOCK", path=RES_PATH_1.raw, headers={"timeout": "Second-600"}
    )
    refresh_request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False,
                        DAVRequestIfConditionType.TOKEN,
                        str(uuid4()),
                    ),
                ],
            ],
        )
    ]

    response = await dav_provider.do_lock(refresh_request)

    assert response.status == 412


@pytest.mark.asyncio
async def test_do_lock_refresh_path_mismatch_423(dav_provider: DAVProvider) -> None:
    lock_obj = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
    assert lock_obj is not None

    refresh_request = create_dav_request_object(
        method="LOCK",
        path=RES_PATH_2.raw,
        headers={"timeout": "Second-600"},
    )
    refresh_request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False,
                        DAVRequestIfConditionType.TOKEN,
                        str(lock_obj.token),
                    ),
                ],
            ],
        )
    ]

    response = await dav_provider.do_lock(refresh_request)

    assert response.status == 423


@pytest.mark.asyncio
async def test_do_unlock_gates(dav_provider: DAVProvider) -> None:
    # miss token header -> 400
    request = create_dav_request_object(method="UNLOCK", path=RES_PATH_1.raw)
    response = await dav_provider.do_unlock(request)
    assert response.status == 400

    # token not found -> 403
    request = create_dav_request_object(
        method="UNLOCK",
        path=RES_PATH_1.raw,
        headers={
            "lock-token": "<opaquelocktoken:00000000-0000-4000-8000-000000000000>"
        },
    )
    response = await dav_provider.do_unlock(request)
    assert response.status == 409
    content = response.content
    assert isinstance(content, bytes)
    assert b"lock-token-matches-request-uri" in content

    # token path mismatch -> 409
    lock_obj = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
    assert lock_obj is not None
    request = create_dav_request_object(
        method="UNLOCK",
        path=RES_PATH_2.raw,
        headers={"lock-token": f"<opaquelocktoken:{lock_obj.token}>"},
    )
    response = await dav_provider.do_unlock(request)
    assert response.status == 409

    # release -> 204
    request = create_dav_request_object(
        method="UNLOCK",
        path=RES_PATH_1.raw,
        headers={"lock-token": f"<opaquelocktoken:{lock_obj.token}>"},
    )
    response = await dav_provider.do_unlock(request)
    assert response.status == 204


@pytest.mark.asyncio
async def test_do_unlock_release_failure_409(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    lock_obj = dav_provider.lock_keeper.new(RES_OWNER_1, RES_PATH_1)
    assert lock_obj is not None

    mocker.patch.object(dav_provider.lock_keeper, "release", return_value=False)
    request = create_dav_request_object(
        method="UNLOCK",
        path=RES_PATH_1.raw,
        headers={"lock-token": f"<opaquelocktoken:{lock_obj.token}>"},
    )

    response = await dav_provider.do_unlock(request)

    assert response.status == 409


def _make_lock_request(
    path: DAVPath,
    *,
    headers: dict[str, str] | None = None,
    with_body: bool = True,
) -> DAVRequest:
    request = create_dav_request_object(method="LOCK", path=path.raw, headers=headers)
    request.lock_ifs = (
        [] if headers is None or "if" not in headers else request.lock_ifs
    )
    if with_body:
        request.body_lock = DAVRequestBodyLock(
            scope=DAVLockScope.EXCLUSIVE, owner=RES_OWNER_1
        )
    else:
        request.body_lock = None
    return request


def _lock_token_from_response(response: DAVResponse) -> UUID:
    return UUID(response.headers[b"Lock-Token"].decode().split(":", 1)[1])


@pytest.mark.asyncio
async def test_do_lock_timeout_normalization(
    dav_provider: DAVProvider,
) -> None:
    dav_provider.config.dav_lock.timeout_max = CONFIGURED_LOCK_TIMEOUT_MAX

    for headers, expected_timeout in [
        (None, CONFIGURED_LOCK_TIMEOUT_MAX),
        ({"timeout": "Second-invalid"}, CONFIGURED_LOCK_TIMEOUT_MAX),
        ({"timeout": "Second-0"}, CONFIGURED_LOCK_TIMEOUT_MAX),
        ({"timeout": "Second-Infinite"}, CONFIGURED_LOCK_TIMEOUT_MAX),
        (
            {"timeout": f"Second-{OVER_LIMIT_LOCK_TIMEOUT}"},
            CONFIGURED_LOCK_TIMEOUT_MAX,
        ),
        ({"timeout": f"Second-{REQUESTED_LOCK_TIMEOUT}"}, REQUESTED_LOCK_TIMEOUT),
    ]:
        request = _make_lock_request(
            DAVPath(f"/new-{expected_timeout}"), headers=headers
        )
        response = await dav_provider.do_lock(request)
        assert response.status == 201
        token = _lock_token_from_response(response)
        lock_obj = dav_provider.lock_keeper.get(token)
        assert lock_obj is not None
        assert lock_obj.timeout == expected_timeout
        dav_provider.lock_keeper.release(token)

    lock_obj = dav_provider.lock_keeper.create(
        owner=RES_OWNER_1,
        path=RES_PATH_1,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=EXISTING_LOCK_TIMEOUT,
    ).lock_obj
    assert lock_obj is not None
    refresh_headers = {
        "if": f"(<opaquelocktoken:{lock_obj.token}>)",
    }
    request = _make_lock_request(RES_PATH_1, headers=refresh_headers, with_body=False)
    response = await dav_provider.do_lock(request)
    assert response.status == 200
    refreshed = dav_provider.lock_keeper.get(lock_obj.token)
    assert refreshed is not None
    assert refreshed.timeout == EXISTING_LOCK_TIMEOUT

    request = _make_lock_request(
        RES_PATH_1,
        headers={
            "if": f"(<opaquelocktoken:{lock_obj.token}>)",
            "timeout": f"Second-{OVER_LIMIT_LOCK_TIMEOUT}",
        },
        with_body=False,
    )
    response = await dav_provider.do_lock(request)
    assert response.status == 200
    refreshed = dav_provider.lock_keeper.get(lock_obj.token)
    assert refreshed is not None
    assert refreshed.timeout == CONFIGURED_LOCK_TIMEOUT_MAX


@pytest.mark.asyncio
async def test_do_lock_parent_missing_409(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    mocker.patch.object(
        dav_provider, "_parent_collection_exists", AsyncMock(return_value=False)
    )
    request = _make_lock_request(DAVPath("/missing/child"))
    response = await dav_provider.do_lock(request)
    assert response.status == 409


@pytest.mark.asyncio
async def test_do_lock_target_exists_200(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    mocker.patch.object(
        dav_provider, "_lock_target_exists", AsyncMock(return_value=True)
    )
    request = _make_lock_request(DAVPath("/existing"))
    response = await dav_provider.do_lock(request)
    assert response.status == 200


@pytest.mark.asyncio
async def test_do_lock_depth_infinity_descendant_conflict_207(
    dav_provider: DAVProvider,
) -> None:
    await _new_provider_lock(dav_provider, MEMBER_PATH)
    request = _make_lock_request(
        COLLECTION_PATH,
        headers={"depth": "infinity"},
    )
    response = await dav_provider.do_lock(request)

    assert response.status == 207
    content = response.content
    assert isinstance(content, bytes)
    assert b"D:multistatus" in content
    assert b"/collection/member" in content
    assert b"423 Locked" in content
    assert b"/collection" in content
    assert b"424 Failed Dependency" in content


@pytest.mark.asyncio
async def test_do_lock_shared_depth_infinity_reports_exclusive_blocker_207(
    dav_provider: DAVProvider,
) -> None:
    await _new_provider_lock(
        dav_provider,
        MEMBER_PATH,
        scope=DAVLockScope.SHARED,
    )
    exclusive_path = COLLECTION_PATH.add_child("exclusive")
    await _new_provider_lock(
        dav_provider,
        exclusive_path,
        scope=DAVLockScope.EXCLUSIVE,
    )
    request = _make_lock_request(
        COLLECTION_PATH,
        headers={"depth": "infinity"},
    )
    request.body_lock = DAVRequestBodyLock(scope=DAVLockScope.SHARED, owner=RES_OWNER_1)
    response = await dav_provider.do_lock(request)

    assert response.status == 207
    content = response.content
    assert isinstance(content, bytes)
    assert exclusive_path.raw.encode() in content
    assert MEMBER_PATH.raw.encode() not in content
    assert b"423 Locked" in content
    assert b"424 Failed Dependency" in content


@pytest.mark.asyncio
async def test_do_lock_complex_if_refresh_and_failures(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value='"etag"',
    )
    lock_obj = await _new_provider_lock(dav_provider)

    request = _make_lock_request(
        RES_PATH_1,
        headers={
            "if": f'(<opaquelocktoken:{lock_obj.token}> ["etag"])',
        },
        with_body=False,
    )
    response = await dav_provider.do_lock(request)
    assert response.status == 200

    request = _make_lock_request(
        RES_PATH_1,
        headers={
            "if": f'(<opaquelocktoken:{lock_obj.token}> ["wrong"])',
        },
        with_body=False,
    )
    response = await dav_provider.do_lock(request)
    assert response.status == 412

    request = _make_lock_request(
        RES_PATH_1,
        headers={
            "if": (
                f"(<opaquelocktoken:{lock_obj.token}> "
                f"<opaquelocktoken:{lock_obj.token}>)"
            )
        },
        with_body=False,
    )
    response = await dav_provider.do_lock(request)
    assert response.status == 412


@pytest.mark.asyncio
async def test_do_lock_complex_if_without_token_creates(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value='"etag"',
    )
    request = _make_lock_request(
        DAVPath("/new-complex"),
        headers={"if": '(["etag"])'},
    )
    response = await dav_provider.do_lock(request)
    assert response.status == 201


@pytest.mark.asyncio
async def test_do_lock_refresh_returns_none_412(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    lock_obj = await _new_provider_lock(dav_provider)
    mocker.patch.object(dav_provider.lock_keeper, "refresh", return_value=None)
    request = _make_lock_request(
        RES_PATH_1,
        headers={"if": f"(<opaquelocktoken:{lock_obj.token}>)"},
        with_body=False,
    )
    response = await dav_provider.do_lock(request)
    assert response.status == 412


@pytest.mark.asyncio
async def test_do_lock_strict_out_of_scope_412(
    dav_provider: DAVProvider,
) -> None:
    dav_provider.config.dav_lock.request_ifs_strict = True
    lock_obj = await _new_provider_lock(dav_provider)
    request = _make_lock_request(
        RES_PATH_2,
        headers={"if": f"(<opaquelocktoken:{lock_obj.token}>)"},
        with_body=False,
    )
    response = await dav_provider.do_lock(request)
    assert response.status == 412


@pytest.mark.asyncio
async def test_do_lock_complex_if_locked_without_token_423(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value='"etag"',
    )
    await _new_provider_lock(dav_provider)
    request = _make_lock_request(
        RES_PATH_1,
        headers={"if": '(["etag"])'},
    )
    response = await dav_provider.do_lock(request)
    assert response.status == 423


@pytest.mark.asyncio
async def test_do_lock_complex_if_invalid_token_with_true_condition(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value='"etag"',
    )
    request = _make_lock_request(
        DAVPath("/new-invalid-token"),
        headers={"if": '(<opaquelocktoken:not-a-uuid>) (["etag"])'},
    )
    response = await dav_provider.do_lock(request)
    assert response.status == 201


@pytest.mark.asyncio
async def test_do_lock_complex_refresh_one_shared_lock(
    dav_provider: DAVProvider,
) -> None:
    lock_obj1 = await _new_provider_lock(
        dav_provider,
        RES_PATH_1,
        scope=DAVLockScope.SHARED,
    )
    await _new_provider_lock(
        dav_provider,
        RES_PATH_1,
        scope=DAVLockScope.SHARED,
    )
    request = _make_lock_request(
        RES_PATH_1,
        headers={"if": f"(<opaquelocktoken:{lock_obj1.token}>)"},
        with_body=False,
    )
    # two lists/conditions make it non-simple for the fast path
    request.lock_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False, DAVRequestIfConditionType.TOKEN, str(lock_obj1.token)
                    )
                ],
                [DAVRequestIfCondition(True, DAVRequestIfConditionType.NO_LOCK, "")],
            ],
        )
    ]
    response = await dav_provider.do_lock(request)
    assert response.status == 200


def test_check_lock_tokens_submitted(dav_provider: DAVProvider) -> None:
    token = uuid4()
    other_token = uuid4()
    request_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [
                [
                    DAVRequestIfCondition(
                        False, DAVRequestIfConditionType.TOKEN, str(token)
                    )
                ]
            ],
        )
    ]

    assert dav_provider._check_lock_tokens_submitted(request_ifs, [token]) is True
    assert (
        dav_provider._check_lock_tokens_submitted(request_ifs, [token, other_token])
        is False
    )
    assert dav_provider._check_lock_tokens_submitted([], []) is True


@pytest.mark.asyncio
async def test_check_request_ifs_strict_rules(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    dav_provider.config.dav_lock.request_ifs_strict = True
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        side_effect=lambda path: ('"etag"' if path == RES_PATH_2 else '"other"'),
    )

    async def check(
        groups: list[list[DAVRequestIfCondition]],
        res_path: DAVPath = RES_PATH_1,
        res_paths: list[DAVPath] | None = None,
    ) -> tuple[bool, bool]:
        return await dav_provider._check_request_ifs_with_res_paths(
            request_ifs=[
                DAVRequestIf(res_path, groups),
            ],
            res_paths=[res_path] if res_paths is None else res_paths,
        )

    # RFC 4918 10.4.8: Not DAV:no-lock is always true, positive no-lock false.
    assert await check(
        [[DAVRequestIfCondition(True, DAVRequestIfConditionType.NO_LOCK, "")]]
    ) == (False, False)
    assert await check(
        [[DAVRequestIfCondition(False, DAVRequestIfConditionType.NO_LOCK, "")]]
    ) == (False, True)

    lock_obj = await _new_provider_lock(dav_provider)
    # Condition true, but no lock token submitted -> 423.
    assert await check(
        [[DAVRequestIfCondition(True, DAVRequestIfConditionType.NO_LOCK, "")]]
    ) == (True, False)

    # Token submission is independent of the list that evaluates true.
    assert await check(
        [
            [
                DAVRequestIfCondition(
                    False, DAVRequestIfConditionType.TOKEN, str(lock_obj.token)
                ),
                DAVRequestIfCondition(False, DAVRequestIfConditionType.ETAG, '"wrong"'),
            ],
            [DAVRequestIfCondition(False, DAVRequestIfConditionType.ETAG, '"other"')],
        ],
        res_path=RES_PATH_1,
    ) == (False, False)

    # Invalid tokens in a successful header do not crash evaluation/submission.
    assert await check(
        [
            [DAVRequestIfCondition(False, DAVRequestIfConditionType.TOKEN, "not-uuid")],
            [DAVRequestIfCondition(False, DAVRequestIfConditionType.ETAG, '"etag"')],
        ],
        res_path=RES_PATH_2,
    ) == (False, False)

    # Any tagged/no-tag list production can satisfy the header.
    request_ifs = [
        DAVRequestIf(
            RES_PATH_1,
            [[DAVRequestIfCondition(False, DAVRequestIfConditionType.ETAG, '"wrong"')]],
        ),
        DAVRequestIf(
            RES_PATH_2,
            [[DAVRequestIfCondition(False, DAVRequestIfConditionType.ETAG, '"etag"')]],
        ),
    ]
    assert await dav_provider._check_request_ifs_with_res_paths(
        request_ifs=request_ifs, res_paths=[]
    ) == (False, False)

    # Locked resource without submitted token but true ETag condition -> 423.
    assert await dav_provider._check_request_ifs_with_res_paths(
        request_ifs=[
            DAVRequestIf(
                RES_PATH_1,
                [
                    [
                        DAVRequestIfCondition(
                            False, DAVRequestIfConditionType.ETAG, '"other"'
                        )
                    ]
                ],
            )
        ],
        res_paths=[RES_PATH_1],
    ) == (True, False)

    # Legacy condition-only Not no-lock requires the resource to be locked.
    strict_snapshot = dav_provider.lock_keeper.snapshot()
    not_no_lock_if = DAVRequestIf(
        RES_PATH_2,
        [[DAVRequestIfCondition(True, DAVRequestIfConditionType.NO_LOCK, "")]],
    )
    assert (
        await dav_provider._evaluate_if_conditions(
            [not_no_lock_if], strict_snapshot, strict=False
        )
        is False
    )
    assert (
        await dav_provider._evaluate_if_conditions(
            [
                DAVRequestIf(
                    RES_PATH_1,
                    [
                        [
                            DAVRequestIfCondition(
                                True, DAVRequestIfConditionType.NO_LOCK, ""
                            )
                        ]
                    ],
                )
            ],
            strict_snapshot,
            strict=False,
        )
        is True
    )


@pytest.mark.asyncio
async def test_copy_and_move_strict_precondition_412(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    dav_provider.config.dav_lock.request_ifs_strict = True
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value='"etag"',
    )
    await _new_provider_lock(dav_provider)
    if_conditions = [
        [DAVRequestIfCondition(False, DAVRequestIfConditionType.ETAG, '"wrong"')]
    ]

    copy_request = create_dav_request_object(method="COPY", path=RES_PATH_1.raw)
    copy_request.dst_path = DEFAULT_PREFIX.add_child("copy-dst")
    copy_request.lock_ifs = [DAVRequestIf(RES_PATH_1, if_conditions)]
    assert (await dav_provider.do_copy(copy_request)).status == 412

    move_request = create_dav_request_object(method="MOVE", path=RES_PATH_1.raw)
    move_request.dst_path = DEFAULT_PREFIX.add_child("move-dst")
    move_request.lock_ifs = [DAVRequestIf(RES_PATH_1, if_conditions)]
    assert (await dav_provider.do_move(move_request)).status == 412


@pytest.mark.asyncio
async def test_do_unlock_scope_child_and_if_conditions(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    lock_obj = await _new_provider_lock(
        dav_provider,
        COLLECTION_PATH,
        depth=DAVDepth.INFINITY,
    )
    request = create_dav_request_object(
        method="UNLOCK",
        path=MEMBER_PATH.raw,
        headers={"lock-token": f"<opaquelocktoken:{lock_obj.token}>"},
    )
    assert (await dav_provider.do_unlock(request)).status == 204
    assert dav_provider.lock_keeper.get(lock_obj.token) is None

    lock_obj = await _new_provider_lock(dav_provider, RES_PATH_1)
    mocker.patch(
        "asgi_webdav.provider.common.DAVProvider._get_res_etag_from_res_path",
        return_value='"etag"',
    )
    request = create_dav_request_object(
        method="UNLOCK",
        path=RES_PATH_1.raw,
        headers={
            "lock-token": f"<opaquelocktoken:{lock_obj.token}>",
            "if": '(["wrong"])',
        },
    )
    assert (await dav_provider.do_unlock(request)).status == 412
    assert dav_provider.lock_keeper.get(lock_obj.token) is not None

    request = create_dav_request_object(
        method="UNLOCK",
        path=RES_PATH_1.raw,
        headers={
            "lock-token": f"<opaquelocktoken:{lock_obj.token}>",
            "if": '(["etag"])',
        },
    )
    assert (await dav_provider.do_unlock(request)).status == 204


@pytest.mark.asyncio
async def test_do_unlock_expired_token_409(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    lock_obj = await _new_provider_lock(dav_provider)
    mocker.patch("asgi_webdav.constants.DAVLockObj.is_expired", return_value=True)
    request = create_dav_request_object(
        method="UNLOCK",
        path=RES_PATH_1.raw,
        headers={"lock-token": f"<opaquelocktoken:{lock_obj.token}>"},
    )
    response = await dav_provider.do_unlock(request)
    assert response.status == 409
    content = response.content
    assert isinstance(content, bytes)
    assert b"lock-token-matches-request-uri" in content


@pytest.mark.asyncio
async def test_check_request_ifs_empty_fast_path(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    spy = mocker.spy(dav_provider.lock_keeper, "snapshot")
    result = await dav_provider._check_request_ifs_with_res_paths(
        request_ifs=[], res_paths=[RES_PATH_1]
    )
    assert result == (False, False)
    assert spy.call_count == 1
    assert (
        await dav_provider._evaluate_if_conditions(
            [], dav_provider.lock_keeper.snapshot(), strict=True
        )
        is True
    )
    assert await dav_provider._check_request_if_with_res_paths(
        DAVRequestIf(
            RES_PATH_1,
            [[DAVRequestIfCondition(False, DAVRequestIfConditionType.NO_LOCK, "")]],
        )
    ) == (False, True, set())


@pytest.mark.asyncio
async def test_create_propfind_response_snapshot_once_and_multi_lock(
    dav_provider: DAVProvider, mocker: MockerFixture
) -> None:
    locked_file = DEFAULT_PREFIX.add_child("multi-locked-file")
    await _new_provider_lock(
        dav_provider,
        DEFAULT_PREFIX,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    await _new_provider_lock(
        dav_provider,
        locked_file,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    spy = mocker.spy(dav_provider.lock_keeper, "snapshot")
    request = create_dav_request_object(method="PROPFIND", path=locked_file.raw)
    result = await dav_provider.create_propfind_response(
        request, {locked_file: make_dav_property(locked_file, False)}
    )
    assert spy.call_count == 1
    assert result.count(b"<D:activelock>") == 2


@pytest.mark.asyncio
async def test_create_propfind_response_render_offload_and_fallback(
    dav_provider: DAVProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    from asgi_webdav.helpers import PROPFIND_RENDER_OFFLOAD_THRESHOLD
    from asgi_webdav.helpers import run_bounded_executor as original_run

    paths = [
        DEFAULT_PREFIX.add_child(f"offload-{index:04d}")
        for index in range(PROPFIND_RENDER_OFFLOAD_THRESHOLD)
    ]
    properties = {path: make_dav_property(path, False) for path in paths}
    request = create_dav_request_object(method="PROPFIND", path=paths[0].raw)

    calls: list[int] = []

    async def counting(function: Any) -> Any:
        calls.append(1)
        return await original_run(function)

    monkeypatch.setattr("asgi_webdav.provider.common.run_bounded_executor", counting)
    result = await dav_provider.create_propfind_response(request, properties)
    assert len(calls) == 1
    assert result.count(b"<D:response>") == PROPFIND_RENDER_OFFLOAD_THRESHOLD

    async def failing(function: Any) -> Any:
        raise RuntimeError("executor unavailable")

    monkeypatch.setattr("asgi_webdav.provider.common.run_bounded_executor", failing)
    fallback = await dav_provider.create_propfind_response(request, properties)
    assert fallback == result
