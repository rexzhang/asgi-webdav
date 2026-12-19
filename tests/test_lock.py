from uuid import uuid4

import pytest
from icecream import ic
from pytest_mock import MockerFixture

from asgi_webdav.constants import (
    DAVDepth,
    DAVLockObj,
    DAVLockScope,
    DAVLockTimeoutMaxValue,
    DAVPath,
)
from asgi_webdav.exceptions import DAVCodingError
from asgi_webdav.lock import DAVLockKeeper
from tests.kits.lock import LOCK_RES_PATH1, LOCK_RES_PATH2, RES_OWNER_1

PARENT_PATH = DAVPath("/parent")
TARGET_PATH = PARENT_PATH.add_child("target")
CHILD_PATH = TARGET_PATH.add_child("child")
SIBLING_PATH = PARENT_PATH.add_child("sibling")
OTHER_PATH = DAVPath("/other")


async def test_DAVLockKeeper_new_from_empty() -> None:
    lock_keeper = DAVLockKeeper()
    assert len(lock_keeper._token2lock_obj) == 0
    assert len(lock_keeper._path2lock_obj_set) == 0

    lock_obj1 = await lock_keeper.new(
        owner=RES_OWNER_1,
        path=LOCK_RES_PATH1,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=DAVLockTimeoutMaxValue,
    )
    assert lock_obj1 is not None
    assert len(lock_keeper._token2lock_obj) == 1
    assert len(lock_keeper._path2lock_obj_set) == 1


@pytest.mark.parametrize(
    "owner,path,depth,scope,timeout,expected",
    [
        (
            RES_OWNER_1,
            DAVPath("/parent_ZERO_EXCLUSIVE/test"),
            DAVDepth.ZERO,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            True,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_ZERO_SHARED/test"),
            DAVDepth.ZERO,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            True,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_INFINITY_EXCLUSIVE/test"),
            DAVDepth.ZERO,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            False,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_INFINITY_EXCLUSIVE/test"),
            DAVDepth.ZERO,
            DAVLockScope.SHARED,
            DAVLockTimeoutMaxValue,
            False,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_INFINITY_SHARED/test"),
            DAVDepth.ZERO,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            False,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_INFINITY_SHARED/test"),
            DAVDepth.ZERO,
            DAVLockScope.SHARED,
            DAVLockTimeoutMaxValue,
            True,
        ),
        # ---
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_EXCLUSIVE"),
            DAVDepth.ZERO,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            False,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_EXCLUSIVE"),
            DAVDepth.ZERO,
            DAVLockScope.SHARED,
            DAVLockTimeoutMaxValue,
            False,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_SHARED"),
            DAVDepth.ZERO,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            False,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_SHARED"),
            DAVDepth.ZERO,
            DAVLockScope.SHARED,
            DAVLockTimeoutMaxValue,
            True,
        ),
        # ---
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_EXCLUSIVE"),
            DAVDepth.ZERO,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            True,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_EXCLUSIVE"),
            DAVDepth.ZERO,
            DAVLockScope.SHARED,
            DAVLockTimeoutMaxValue,
            True,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_EXCLUSIVE"),
            DAVDepth.INFINITY,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            False,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_EXCLUSIVE"),
            DAVDepth.INFINITY,
            DAVLockScope.SHARED,
            DAVLockTimeoutMaxValue,
            False,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_SHARED"),
            DAVDepth.ZERO,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            True,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_SHARED"),
            DAVDepth.ZERO,
            DAVLockScope.SHARED,
            DAVLockTimeoutMaxValue,
            True,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_SHARED"),
            DAVDepth.INFINITY,
            DAVLockScope.EXCLUSIVE,
            DAVLockTimeoutMaxValue,
            False,
        ),
        (
            RES_OWNER_1,
            DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_SHARED"),
            DAVDepth.INFINITY,
            DAVLockScope.SHARED,
            DAVLockTimeoutMaxValue,
            True,
        ),
    ],
)
async def test_DAVLockKeeper_new(
    owner: str,
    path: DAVPath,
    depth: DAVDepth,
    scope: DAVLockScope,
    timeout: int,
    expected: bool,
) -> None:
    # init
    lock_keeper = DAVLockKeeper()
    await lock_keeper.new(
        owner=RES_OWNER_1,
        path=DAVPath("/parent_ZERO_EXCLUSIVE"),
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=DAVLockTimeoutMaxValue,
    )
    await lock_keeper.new(
        owner=RES_OWNER_1,
        path=DAVPath("/parent_ZERO_SHARED"),
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
        timeout=DAVLockTimeoutMaxValue,
    )
    await lock_keeper.new(
        owner=RES_OWNER_1,
        path=DAVPath("/parent_INFINITY_EXCLUSIVE"),
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=DAVLockTimeoutMaxValue,
    )
    await lock_keeper.new(
        owner=RES_OWNER_1,
        path=DAVPath("/parent_INFINITY_SHARED"),
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
        timeout=DAVLockTimeoutMaxValue,
    )
    # ---
    await lock_keeper.new(
        owner=RES_OWNER_1,
        path=DAVPath("/parent_UNLOCKED/res_EXCLUSIVE"),
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=DAVLockTimeoutMaxValue,
    )
    await lock_keeper.new(
        owner=RES_OWNER_1,
        path=DAVPath("/parent_UNLOCKED/res_SHARED"),
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
        timeout=DAVLockTimeoutMaxValue,
    )
    # ---
    await lock_keeper.new(
        owner=RES_OWNER_1,
        path=DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_EXCLUSIVE/child"),
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=DAVLockTimeoutMaxValue,
    )
    await lock_keeper.new(
        owner=RES_OWNER_1,
        path=DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_SHARED/child"),
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
        timeout=DAVLockTimeoutMaxValue,
    )

    # test
    lock_obj = DAVLockObj(
        owner=owner, path=path, depth=depth, token=uuid4(), scope=scope, timeout=timeout
    )
    ic(lock_obj)

    assert (
        lock_keeper._new(
            lock_obj,
            lock_objs_of_path=None,
        )
        is expected
    )


class TestLockExclusiveZero:
    lock_scope: DAVLockScope = DAVLockScope.EXCLUSIVE
    lock_depth: DAVDepth = DAVDepth.ZERO

    lock_keeper: DAVLockKeeper
    lock_obj1: DAVLockObj

    @pytest.fixture(autouse=True)
    async def init_per_test(self) -> None:
        self.lock_keeper = DAVLockKeeper()
        lock_obj1 = await self.lock_keeper.new(
            owner=RES_OWNER_1,
            path=LOCK_RES_PATH1,
            depth=self.lock_depth,
            scope=self.lock_scope,
            timeout=DAVLockTimeoutMaxValue,
        )
        assert lock_obj1 is not None
        self.lock_obj1 = lock_obj1

    async def test_get(self, mocker: MockerFixture) -> None:
        ic(self.lock_keeper._token2lock_obj)
        ic(self.lock_keeper._path2lock_obj_set)
        assert await self.lock_keeper.get(self.lock_obj1.token) is self.lock_obj1
        assert await self.lock_keeper.get(uuid4()) is None

        # expired
        mocker.patch("asgi_webdav.constants.DAVLockObj.is_expired", return_value=True)
        mocker.patch("asgi_webdav.lock.DAVLockKeeper._release", return_value=None)
        assert await self.lock_keeper.get(self.lock_obj1.token) is None
        mocker.stopall()

        # for DAVLockObj
        assert await self.lock_keeper.get(self.lock_obj1.token) == self.lock_obj1

        self.lock_obj1 != "abc"

    async def test_refresh(self) -> None:
        # refresh
        lock_obj2 = await self.lock_keeper.refresh(self.lock_obj1)
        ic(lock_obj2)
        assert isinstance(lock_obj2, DAVLockObj)

        assert await self.lock_keeper.has_lock(LOCK_RES_PATH1) is True
        assert await self.lock_keeper.is_valid_lock_token(
            lock_obj2.token, LOCK_RES_PATH1
        )

        # with new timeout value
        lock_obj3 = await self.lock_keeper.refresh(lock_obj2, timeout=99999)
        ic(lock_obj3)
        assert isinstance(lock_obj3, DAVLockObj)

    async def test_release(self) -> None:
        assert await self.lock_keeper.release(self.lock_obj1.token) is True
        assert len(self.lock_keeper._token2lock_obj) == 0
        assert len(self.lock_keeper._path2lock_obj_set) == 0

        assert await self.lock_keeper.release(self.lock_obj1.token) is False

        # can not release a lock that does not exist
        lock_obj2 = DAVLockObj(
            owner=RES_OWNER_1,
            path=LOCK_RES_PATH2,
            token=uuid4(),
            depth=DAVDepth.ZERO,
            scope=DAVLockScope.EXCLUSIVE,
            timeout=DAVLockTimeoutMaxValue,
        )
        assert self.lock_keeper._release(lock_obj2) is False

    async def test_is_valid_lock_token(self, mocker: MockerFixture) -> None:
        assert (
            await self.lock_keeper.is_valid_lock_token(
                self.lock_obj1.token, LOCK_RES_PATH1
            )
            is True
        )
        assert (
            await self.lock_keeper.is_valid_lock_token(uuid4(), LOCK_RES_PATH1) is False
        )
        assert (
            await self.lock_keeper.is_valid_lock_token(
                self.lock_obj1.token, LOCK_RES_PATH2
            )
            is False
        )
        assert (
            await self.lock_keeper.is_valid_lock_token(uuid4(), LOCK_RES_PATH2) is False
        )

        # expired
        mocker.patch("asgi_webdav.constants.DAVLockObj.is_expired", return_value=True)
        assert (
            await self.lock_keeper.is_valid_lock_token(
                self.lock_obj1.token, LOCK_RES_PATH1
            )
            is False
        )

    async def test_get_lock_objs_from_path(self, mocker: MockerFixture) -> None:
        assert await self.lock_keeper.get_lock_objs_from_path(LOCK_RES_PATH1) == [
            self.lock_obj1
        ]
        assert await self.lock_keeper.get_lock_objs_from_path(LOCK_RES_PATH2) == []

    async def test_get_lock_objs_from_path_extra_expired(
        self, mocker: MockerFixture
    ) -> None:
        mocker.patch("asgi_webdav.constants.DAVLockObj.is_expired", return_value=True)
        assert await self.lock_keeper.get_lock_objs_from_path(LOCK_RES_PATH1) == []

    async def test_get_lock_objs_from_path_extra_is_locking_path_failed(
        self, mocker: MockerFixture
    ) -> None:
        mocker.patch(
            "asgi_webdav.constants.DAVLockObj.is_locking_path", return_value=False
        )
        assert await self.lock_keeper.get_lock_objs_from_path(LOCK_RES_PATH1) == []

    async def test_is_locking(self) -> None:
        assert await self.lock_keeper.has_lock(LOCK_RES_PATH1) is True
        assert await self.lock_keeper.has_lock(LOCK_RES_PATH2) is False

        _ = await self.lock_keeper.new(
            owner=RES_OWNER_1,
            path=LOCK_RES_PATH2,
            depth=self.lock_depth,
            scope=self.lock_scope,
            timeout=DAVLockTimeoutMaxValue,
        )
        assert await self.lock_keeper.has_lock(LOCK_RES_PATH2) is True


class TestLockSharedZero(TestLockExclusiveZero):
    lock_scope: DAVLockScope = DAVLockScope.SHARED
    lock_depth: DAVDepth = DAVDepth.ZERO

    @pytest.fixture(autouse=True)
    async def init_per_test(self) -> None:
        self.lock_keeper = DAVLockKeeper()
        lock_obj1 = await self.lock_keeper.new(
            owner=RES_OWNER_1,
            path=LOCK_RES_PATH1,
            depth=self.lock_depth,
            scope=self.lock_scope,
            timeout=DAVLockTimeoutMaxValue,
        )
        assert lock_obj1 is not None
        self.lock_obj1 = lock_obj1

    async def test_release_extra_for_shared(self) -> None:
        # new a shared lock in some path
        assert len(self.lock_keeper._token2lock_obj) == 1
        assert len(self.lock_keeper._path2lock_obj_set) == 1
        lock_obj2 = await self.lock_keeper.new(
            owner=RES_OWNER_1,
            path=LOCK_RES_PATH1,
            depth=self.lock_depth,
            scope=self.lock_scope,
            timeout=DAVLockTimeoutMaxValue,
        )
        assert lock_obj2 is not None
        assert len(self.lock_keeper._token2lock_obj) == 2
        assert len(self.lock_keeper._path2lock_obj_set) == 1

        # release a shared lock in some path
        assert await self.lock_keeper.release(lock_obj2.token) is True
        assert len(self.lock_keeper._token2lock_obj) == 1
        assert len(self.lock_keeper._path2lock_obj_set) == 1

        # can not release a shared lock in some path again
        assert self.lock_keeper._release(lock_obj2) is False


class TestLockSharedInfinity(TestLockSharedZero):
    lock_depth: DAVDepth = DAVDepth.INFINITY


async def _new_lock(
    lock_keeper: DAVLockKeeper,
    path: DAVPath,
    *,
    depth: DAVDepth = DAVDepth.ZERO,
    scope: DAVLockScope = DAVLockScope.EXCLUSIVE,
) -> DAVLockObj:
    lock_obj = await lock_keeper.new(
        owner=RES_OWNER_1,
        path=path,
        depth=depth,
        scope=scope,
        timeout=DAVLockTimeoutMaxValue,
    )
    assert lock_obj is not None
    return lock_obj


async def test_DAVLockKeeper_get_lock_objs_from_path_tree() -> None:
    lock_keeper = DAVLockKeeper()

    ancestor_infinity = await _new_lock(
        lock_keeper,
        PARENT_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    ancestor_zero = await _new_lock(
        lock_keeper,
        PARENT_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    target_zero = await _new_lock(
        lock_keeper, TARGET_PATH, depth=DAVDepth.ZERO, scope=DAVLockScope.SHARED
    )
    target_infinity = await _new_lock(
        lock_keeper,
        TARGET_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    descendant_zero = await _new_lock(
        lock_keeper,
        CHILD_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    sibling_infinity = await _new_lock(
        lock_keeper,
        SIBLING_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )

    result = await lock_keeper.get_lock_objs_from_path_tree(TARGET_PATH)
    result_tokens = [lock_obj.token for lock_obj in result]

    assert set(result_tokens) == {
        ancestor_infinity.token,
        target_zero.token,
        target_infinity.token,
        descendant_zero.token,
    }
    assert len(result_tokens) == len(set(result_tokens))
    assert ancestor_zero.token not in result_tokens
    assert sibling_infinity.token not in result_tokens
    assert await lock_keeper.get_lock_objs_from_path_tree(OTHER_PATH) == []


async def test_DAVLockKeeper_get_lock_objs_from_path_tree_cleans_expired(
    mocker: MockerFixture,
) -> None:
    lock_keeper = DAVLockKeeper()
    expired = await _new_lock(lock_keeper, CHILD_PATH)
    mocker.patch.object(expired, "is_expired", return_value=True)

    assert await lock_keeper.get_lock_objs_from_path_tree(PARENT_PATH) == []
    assert expired.token not in lock_keeper._token2lock_obj
    assert CHILD_PATH not in lock_keeper._path2lock_obj_set


async def test_DAVLockKeeper_get_lock_objs_from_path_tree_release_failed(
    mocker: MockerFixture,
) -> None:
    lock_keeper = DAVLockKeeper()
    lock_obj = await _new_lock(lock_keeper, TARGET_PATH)
    mocker.patch.object(lock_obj, "is_expired", return_value=True)
    mocker.patch.object(lock_keeper, "_release", return_value=False)

    with pytest.raises(DAVCodingError):
        await lock_keeper.get_lock_objs_from_path_tree(PARENT_PATH)


async def test_DAVLockKeeper_release_locks_rooted_under() -> None:
    lock_keeper = DAVLockKeeper()

    ancestor = await _new_lock(
        lock_keeper,
        PARENT_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    target = await _new_lock(
        lock_keeper, TARGET_PATH, depth=DAVDepth.ZERO, scope=DAVLockScope.SHARED
    )
    child = await _new_lock(
        lock_keeper, CHILD_PATH, depth=DAVDepth.ZERO, scope=DAVLockScope.SHARED
    )
    sibling = await _new_lock(
        lock_keeper,
        SIBLING_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )

    released = await lock_keeper.release_locks_rooted_under(TARGET_PATH)

    assert released == 2
    assert target.token not in lock_keeper._token2lock_obj
    assert child.token not in lock_keeper._token2lock_obj
    assert TARGET_PATH not in lock_keeper._path2lock_obj_set
    assert CHILD_PATH not in lock_keeper._path2lock_obj_set
    assert ancestor.token in lock_keeper._token2lock_obj
    assert sibling.token in lock_keeper._token2lock_obj
    assert ancestor in lock_keeper._path2lock_obj_set[PARENT_PATH]
    assert sibling in lock_keeper._path2lock_obj_set[SIBLING_PATH]
    assert await lock_keeper.release_locks_rooted_under(TARGET_PATH) == 0
    assert ancestor.token in lock_keeper._token2lock_obj
    assert sibling.token in lock_keeper._token2lock_obj
    assert ancestor in lock_keeper._path2lock_obj_set[PARENT_PATH]
    assert sibling in lock_keeper._path2lock_obj_set[SIBLING_PATH]
