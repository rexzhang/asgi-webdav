from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from uuid import uuid4

import pytest
from pytest_mock import MockerFixture

from asgi_webdav.constants import (
    DAVDepth,
    DAVLockObj,
    DAVLockScope,
    DAVLockTimeoutMaxValue,
    DAVPath,
)
from asgi_webdav.lock import DAVLockCreateResult, DAVLockKeeper
from tests.kits.lock import LOCK_RES_PATH1, LOCK_RES_PATH2, RES_OWNER_1

PARENT_PATH = DAVPath("/parent")
TARGET_PATH = PARENT_PATH.add_child("target")
CHILD_PATH = TARGET_PATH.add_child("child")
SIBLING_PATH = PARENT_PATH.add_child("sibling")
OTHER_PATH = DAVPath("/other")

FAKE_CLOCK_INITIAL = 1000.0
FAKE_CLOCK_ADVANCE = 20.0
FAKE_CLOCK_EXPIRE_ADVANCE = 100_000.0
SHORT_LOCK_TIMEOUT = 10
LONG_LOCK_TIMEOUT = 100
REFRESHED_LOCK_TIMEOUT = 99_999
CONCURRENT_LOCK_TIMEOUT = 10_000
CONCURRENT_REFRESH_TIMEOUT = 20_000


def _new_lock(
    lock_keeper: DAVLockKeeper,
    path: DAVPath,
    *,
    owner: str = RES_OWNER_1,
    depth: DAVDepth = DAVDepth.ZERO,
    scope: DAVLockScope = DAVLockScope.EXCLUSIVE,
    timeout: int = DAVLockTimeoutMaxValue,
) -> DAVLockObj:
    result = lock_keeper.create(
        owner=owner,
        path=path,
        depth=depth,
        scope=scope,
        timeout=timeout,
    )
    assert result.lock_obj is not None
    return result.lock_obj


def _set_clock(
    mocker: MockerFixture, initial: float = FAKE_CLOCK_INITIAL
) -> list[float]:
    now = [initial]
    mocker.patch("asgi_webdav.constants.monotonic", side_effect=lambda: now[0])
    mocker.patch("asgi_webdav.lock.monotonic", side_effect=lambda: now[0])
    return now


def test_DAVLockKeeper_new_from_empty() -> None:
    lock_keeper = DAVLockKeeper()
    snapshot = lock_keeper.snapshot()
    assert snapshot.is_empty is True
    assert snapshot.locks_for_path(LOCK_RES_PATH1) == ()
    assert snapshot.locks_rooted_at_or_under(DAVPath("/")) == ()

    lock_obj1 = lock_keeper.new(
        owner=RES_OWNER_1,
        path=LOCK_RES_PATH1,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=DAVLockTimeoutMaxValue,
    )
    assert lock_obj1 is not None
    snapshot = lock_keeper.snapshot()
    assert snapshot.is_empty is False
    assert snapshot.locks_for_path(LOCK_RES_PATH1) == (lock_obj1,)
    assert snapshot.locks_rooted_at_or_under(DAVPath("/")) == (lock_obj1,)
    with pytest.raises(TypeError):
        snapshot._by_token[lock_obj1.token] = lock_obj1  # type: ignore[index]
    with pytest.raises(TypeError):
        snapshot._by_path["/x"] = ()  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        lock_obj1.timeout = 1  # type: ignore[misc]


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
def test_DAVLockKeeper_new(
    owner: str,
    path: DAVPath,
    depth: DAVDepth,
    scope: DAVLockScope,
    timeout: int,
    expected: bool,
) -> None:
    lock_keeper = DAVLockKeeper()
    _new_lock(
        lock_keeper,
        DAVPath("/parent_ZERO_EXCLUSIVE"),
        depth=DAVDepth.ZERO,
    )
    _new_lock(
        lock_keeper,
        DAVPath("/parent_ZERO_SHARED"),
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    _new_lock(
        lock_keeper,
        DAVPath("/parent_INFINITY_EXCLUSIVE"),
        depth=DAVDepth.INFINITY,
    )
    _new_lock(
        lock_keeper,
        DAVPath("/parent_INFINITY_SHARED"),
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    _new_lock(lock_keeper, DAVPath("/parent_UNLOCKED/res_EXCLUSIVE"))
    _new_lock(
        lock_keeper,
        DAVPath("/parent_UNLOCKED/res_SHARED"),
        scope=DAVLockScope.SHARED,
    )
    _new_lock(
        lock_keeper,
        DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_EXCLUSIVE/child"),
        depth=DAVDepth.ZERO,
    )
    _new_lock(
        lock_keeper,
        DAVPath("/parent_UNLOCKED/res_UNLOCKED_child_SHARED/child"),
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )

    result = lock_keeper.create(
        owner=owner,
        path=path,
        depth=depth,
        scope=scope,
        timeout=timeout,
    )
    assert (result.lock_obj is not None) is expected
    if not expected:
        if depth == DAVDepth.INFINITY:
            assert result.blocked_by is not None
        else:
            assert result.blocked_by is None


def test_DAVLockKeeper_create_reports_descendant_blocker() -> None:
    lock_keeper = DAVLockKeeper()
    blocker = _new_lock(
        lock_keeper,
        CHILD_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.EXCLUSIVE,
    )

    result = lock_keeper.create(
        owner=RES_OWNER_1,
        path=TARGET_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
        timeout=DAVLockTimeoutMaxValue,
    )
    assert result.lock_obj is None
    assert result.blocked_by == CHILD_PATH
    assert blocker.path == CHILD_PATH

    # target/ancestor conflicts do not report a descendant blocker
    _new_lock(lock_keeper, TARGET_PATH, depth=DAVDepth.ZERO, scope=DAVLockScope.SHARED)
    result2 = lock_keeper.create(
        owner=RES_OWNER_1,
        path=TARGET_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=DAVLockTimeoutMaxValue,
    )
    assert result2.lock_obj is None
    assert result2.blocked_by is None


def test_DAVLockKeeper_create_reports_first_blocking_descendant() -> None:
    lock_keeper = DAVLockKeeper()
    shared_child = _new_lock(
        lock_keeper,
        CHILD_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    exclusive_sibling = _new_lock(
        lock_keeper,
        SIBLING_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.EXCLUSIVE,
    )

    result = lock_keeper.create(
        owner=RES_OWNER_1,
        path=PARENT_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
        timeout=DAVLockTimeoutMaxValue,
    )
    assert result.lock_obj is None
    assert result.blocked_by == SIBLING_PATH
    assert exclusive_sibling.path == SIBLING_PATH
    assert shared_child.path == CHILD_PATH

    exclusive_result = lock_keeper.create(
        owner=RES_OWNER_1,
        path=PARENT_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=DAVLockTimeoutMaxValue,
    )
    assert exclusive_result.lock_obj is None
    assert exclusive_result.blocked_by == CHILD_PATH

    shared_only_keeper = DAVLockKeeper()
    _new_lock(
        shared_only_keeper,
        CHILD_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    shared_result = shared_only_keeper.create(
        owner=RES_OWNER_1,
        path=PARENT_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
        timeout=DAVLockTimeoutMaxValue,
    )
    assert shared_result.lock_obj is not None
    assert shared_result.blocked_by is None


def test_DAVLockKeeper_get_filters_expired_without_cleanup(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    lock_obj = _new_lock(lock_keeper, LOCK_RES_PATH1, timeout=SHORT_LOCK_TIMEOUT)

    assert lock_keeper.get(lock_obj.token) is lock_obj
    assert lock_keeper.get(uuid4()) is None

    now[0] += FAKE_CLOCK_ADVANCE
    assert lock_keeper.get(lock_obj.token) is None
    assert lock_keeper.snapshot().contains_token(lock_obj.token) is True


def test_DAVLockKeeper_refresh_and_old_snapshot(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    lock_obj1 = _new_lock(lock_keeper, LOCK_RES_PATH1, timeout=SHORT_LOCK_TIMEOUT)
    old_snapshot = lock_keeper.snapshot()

    lock_obj2 = lock_keeper.refresh(lock_obj1.token)
    assert isinstance(lock_obj2, DAVLockObj)
    assert lock_obj2 is not lock_obj1
    assert lock_obj2.token == lock_obj1.token
    assert lock_obj2._expire >= now[0] + lock_obj1.timeout
    assert old_snapshot.get(lock_obj1.token) is lock_obj1
    assert lock_keeper.get(lock_obj1.token) is lock_obj2
    snapshot = lock_keeper.snapshot()
    assert snapshot.has_lock(LOCK_RES_PATH1) is True
    assert snapshot.is_valid_lock_token(lock_obj2.token, LOCK_RES_PATH1) is True

    lock_obj3 = lock_keeper.refresh(lock_obj2.token, timeout=REFRESHED_LOCK_TIMEOUT)
    assert lock_obj3 is not None
    assert lock_obj3.timeout == REFRESHED_LOCK_TIMEOUT

    # positive timeout changes the value; non-positive keeps the old timeout
    lock_obj4 = lock_keeper.refresh(lock_obj3.token, timeout=0)
    assert lock_obj4 is not None
    assert lock_obj4.timeout == REFRESHED_LOCK_TIMEOUT

    # expired target returns None and is cleaned up by the write path
    now[0] += FAKE_CLOCK_EXPIRE_ADVANCE
    assert lock_keeper.refresh(lock_obj1.token) is None
    assert lock_keeper.snapshot().is_empty is True
    assert lock_keeper.refresh(uuid4()) is None


def test_DAVLockKeeper_release_and_expired_release(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    lock_obj = _new_lock(lock_keeper, LOCK_RES_PATH1, timeout=SHORT_LOCK_TIMEOUT)

    assert lock_keeper.release(lock_obj.token) is True
    assert lock_keeper.snapshot().is_empty is True
    assert lock_keeper.release(lock_obj.token) is False

    lock_obj2 = _new_lock(lock_keeper, LOCK_RES_PATH2, timeout=SHORT_LOCK_TIMEOUT)
    now[0] += FAKE_CLOCK_ADVANCE
    assert lock_keeper.release(lock_obj2.token) is True
    assert lock_keeper.snapshot().is_empty is True


def test_DAVLockKeeper_write_methods_sample_clock_inside_write_lock(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    lock_obj = _new_lock(lock_keeper, LOCK_RES_PATH1, timeout=SHORT_LOCK_TIMEOUT)

    def run_while_clock_advances(
        keeper: DAVLockKeeper, operation: Callable[[], object]
    ) -> object:
        entered = threading.Event()
        release = threading.Event()
        original_lock = keeper._write_lock

        class BlockingLock:
            def __enter__(self) -> BlockingLock:
                entered.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("write lock was not released")
                original_lock.acquire()
                return self

            def __exit__(self, *args: object) -> None:
                original_lock.release()

        keeper._write_lock = BlockingLock()  # type: ignore[assignment]
        result: list[object] = []

        def target() -> None:
            result.append(operation())

        thread = threading.Thread(target=target)
        thread.start()
        assert entered.wait(timeout=5)
        now[0] += FAKE_CLOCK_ADVANCE
        release.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
        return result[0]

    assert (
        run_while_clock_advances(
            lock_keeper, lambda: lock_keeper.refresh(lock_obj.token)
        )
        is None
    )
    assert lock_keeper.snapshot().is_empty is True

    now[0] = FAKE_CLOCK_INITIAL
    create_keeper = DAVLockKeeper()
    _new_lock(create_keeper, LOCK_RES_PATH1, timeout=SHORT_LOCK_TIMEOUT)
    result = run_while_clock_advances(
        create_keeper,
        lambda: create_keeper.create(
            owner=RES_OWNER_1,
            path=LOCK_RES_PATH1,
            depth=DAVDepth.ZERO,
            scope=DAVLockScope.EXCLUSIVE,
            timeout=DAVLockTimeoutMaxValue,
        ),
    )
    assert isinstance(result, DAVLockCreateResult)
    assert result.lock_obj is not None
    assert result.path_had_locks is False


def test_DAVLockKeeper_is_valid_lock_token(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    lock_obj = _new_lock(lock_keeper, LOCK_RES_PATH1, timeout=SHORT_LOCK_TIMEOUT)
    snapshot = lock_keeper.snapshot()

    assert snapshot.is_valid_lock_token(lock_obj.token, LOCK_RES_PATH1) is True
    assert snapshot.is_valid_lock_token(lock_obj.token, LOCK_RES_PATH2) is False
    assert snapshot.is_valid_lock_token(uuid4(), LOCK_RES_PATH1) is False

    now[0] += FAKE_CLOCK_ADVANCE
    assert snapshot.is_valid_lock_token(lock_obj.token, LOCK_RES_PATH1) is False
    assert snapshot.contains_token(lock_obj.token) is True


def test_DAVLockKeeper_get_lock_objs_from_path(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    lock_obj = _new_lock(lock_keeper, LOCK_RES_PATH1, timeout=SHORT_LOCK_TIMEOUT)
    snapshot = lock_keeper.snapshot()

    assert snapshot.locks_for_path(LOCK_RES_PATH1) == (lock_obj,)
    assert snapshot.locks_for_path(LOCK_RES_PATH2) == ()

    now[0] += FAKE_CLOCK_ADVANCE
    assert snapshot.locks_for_path(LOCK_RES_PATH1) == ()
    assert snapshot.contains_token(lock_obj.token) is True


def test_DAVLockKeeper_get_lock_objs_from_path_is_locking_path_false(
    mocker: MockerFixture,
) -> None:
    lock_keeper = DAVLockKeeper()
    _new_lock(lock_keeper, LOCK_RES_PATH1)
    mocker.patch("asgi_webdav.constants.DAVLockObj.is_locking_path", return_value=False)
    assert lock_keeper.snapshot().locks_for_path(LOCK_RES_PATH1) == ()


def test_DAVLockKeeper_get_lock_objs_from_path_root_and_ancestors() -> None:
    lock_keeper = DAVLockKeeper()
    root_infinity = _new_lock(
        lock_keeper,
        DAVPath("/"),
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    root_zero = _new_lock(
        lock_keeper,
        DAVPath("/"),
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    parent_zero = _new_lock(
        lock_keeper,
        PARENT_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    parent_infinity = _new_lock(
        lock_keeper,
        PARENT_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    target_zero = _new_lock(
        lock_keeper,
        TARGET_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )

    snapshot = lock_keeper.snapshot()
    target_locks = snapshot.locks_for_path(TARGET_PATH)
    assert set(target_locks) == {root_infinity, parent_infinity, target_zero}
    assert root_zero not in target_locks
    assert parent_zero not in target_locks
    assert set(snapshot.locks_for_path(DAVPath("/"))) == {
        root_infinity,
        root_zero,
    }


def test_DAVLockKeeper_get_lock_objs_from_path_tree() -> None:
    lock_keeper = DAVLockKeeper()

    ancestor_infinity = _new_lock(
        lock_keeper,
        PARENT_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    ancestor_zero = _new_lock(
        lock_keeper,
        PARENT_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    target_zero = _new_lock(
        lock_keeper,
        TARGET_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    target_infinity = _new_lock(
        lock_keeper,
        TARGET_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    descendant_zero = _new_lock(
        lock_keeper,
        CHILD_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    sibling_infinity = _new_lock(
        lock_keeper,
        SIBLING_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )

    snapshot = lock_keeper.snapshot()
    result = snapshot.locks_for_path_tree(TARGET_PATH)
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
    assert snapshot.locks_for_path_tree(OTHER_PATH) == ()

    all_locks = snapshot.locks_for_path_tree(DAVPath("/"))
    assert len(all_locks) == 6
    assert [lock_obj.token for lock_obj in all_locks] == [
        ancestor_infinity.token,
        ancestor_zero.token,
        target_zero.token,
        target_infinity.token,
        descendant_zero.token,
        sibling_infinity.token,
    ]


def test_DAVLockKeeper_tree_query_filters_expired_without_cleanup(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    expired = _new_lock(lock_keeper, CHILD_PATH, timeout=SHORT_LOCK_TIMEOUT)

    now[0] += FAKE_CLOCK_ADVANCE
    assert lock_keeper.snapshot().locks_for_path_tree(PARENT_PATH) == ()
    assert lock_keeper.snapshot().contains_token(expired.token) is True

    # the next write path sweeps expired entries
    lock_keeper.release(uuid4())
    assert lock_keeper.snapshot().is_empty is True


def test_DAVLockKeeper_expired_descendant_does_not_block_create(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    expired = _new_lock(lock_keeper, CHILD_PATH, timeout=SHORT_LOCK_TIMEOUT)

    now[0] += FAKE_CLOCK_ADVANCE
    result = lock_keeper.create(
        owner=RES_OWNER_1,
        path=PARENT_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.EXCLUSIVE,
        timeout=DAVLockTimeoutMaxValue,
    )
    assert result.lock_obj is not None
    assert lock_keeper.snapshot().contains_token(expired.token) is False


def test_DAVLockKeeper_release_locks_rooted_under() -> None:
    lock_keeper = DAVLockKeeper()

    ancestor = _new_lock(
        lock_keeper,
        PARENT_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )
    target = _new_lock(
        lock_keeper,
        TARGET_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    child = _new_lock(
        lock_keeper,
        CHILD_PATH,
        depth=DAVDepth.ZERO,
        scope=DAVLockScope.SHARED,
    )
    sibling = _new_lock(
        lock_keeper,
        SIBLING_PATH,
        depth=DAVDepth.INFINITY,
        scope=DAVLockScope.SHARED,
    )

    released = lock_keeper.release_locks_rooted_under(TARGET_PATH)

    assert released == 2
    snapshot = lock_keeper.snapshot()
    assert snapshot.contains_token(target.token) is False
    assert snapshot.contains_token(child.token) is False
    assert snapshot.locks_rooted_at_or_under(TARGET_PATH) == ()
    assert snapshot.contains_token(ancestor.token) is True
    assert snapshot.contains_token(sibling.token) is True
    assert ancestor in snapshot.locks_for_path(PARENT_PATH)
    assert sibling in snapshot.locks_for_path(SIBLING_PATH)
    assert lock_keeper.release_locks_rooted_under(TARGET_PATH) == 0
    assert snapshot.contains_token(ancestor.token) is True

    assert lock_keeper.release_locks_rooted_under(DAVPath("/")) == 2
    assert lock_keeper.snapshot().is_empty is True


def test_DAVLockKeeper_prune_keeps_other_locks_on_same_path(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    short_lock = _new_lock(
        lock_keeper,
        TARGET_PATH,
        scope=DAVLockScope.SHARED,
        timeout=SHORT_LOCK_TIMEOUT,
    )
    long_lock = _new_lock(
        lock_keeper,
        TARGET_PATH,
        scope=DAVLockScope.SHARED,
        timeout=LONG_LOCK_TIMEOUT,
    )
    now[0] += FAKE_CLOCK_ADVANCE
    assert lock_keeper.release(uuid4()) is False
    snapshot = lock_keeper.snapshot()
    assert snapshot.contains_token(short_lock.token) is False
    assert snapshot.contains_token(long_lock.token) is True
    assert snapshot.locks_for_path(TARGET_PATH) == (long_lock,)
    assert snapshot.blocking_descendant_locks(PARENT_PATH) == (long_lock,)


def test_DAVLockKeeper_release_rooted_counts_expired(
    mocker: MockerFixture,
) -> None:
    now = _set_clock(mocker)
    lock_keeper = DAVLockKeeper()
    expired = _new_lock(lock_keeper, CHILD_PATH, timeout=SHORT_LOCK_TIMEOUT)
    now[0] += FAKE_CLOCK_ADVANCE
    assert lock_keeper.release_locks_rooted_under(PARENT_PATH) == 1
    assert lock_keeper.snapshot().is_empty is True
    assert lock_keeper.snapshot().contains_token(expired.token) is False


def test_DAVLockKeeper_path_copy_and_new_compat_wrapper() -> None:
    lock_keeper = DAVLockKeeper()
    path = DAVPath("/copy/a")
    lock_obj = lock_keeper.new(
        owner=RES_OWNER_1,
        path=path,
        lock_objs_of_path=[],
    )
    assert lock_obj is not None
    path.parts.append("mutated")
    assert lock_obj.path.raw == "/copy/a"
    assert lock_obj.path.parts == ["copy", "a"]


def test_DAVLockKeeper_concurrent_snapshot_reads_and_writes() -> None:
    lock_keeper = DAVLockKeeper()
    worker_count = 4
    per_worker = 40
    barrier = threading.Barrier(worker_count + 1)

    def writer(worker_index: int) -> int:
        barrier.wait()
        active = 0
        for index in range(per_worker):
            path = DAVPath(f"/w{worker_index}/p{index}")
            result = lock_keeper.create(
                owner=RES_OWNER_1,
                path=path,
                depth=DAVDepth.ZERO,
                scope=DAVLockScope.EXCLUSIVE,
                timeout=CONCURRENT_LOCK_TIMEOUT,
            )
            assert result.lock_obj is not None
            token = result.lock_obj.token
            refreshed = lock_keeper.refresh(token, timeout=CONCURRENT_REFRESH_TIMEOUT)
            assert refreshed is not None
            assert refreshed.token == token
            if index % 2 == 0:
                assert lock_keeper.release(token) is True
            else:
                active += 1
        return active

    def reader() -> None:
        barrier.wait()
        for _ in range(200):
            snapshot = lock_keeper.snapshot()
            snapshot.locks_for_path(DAVPath("/w0/p1"))
            snapshot.locks_for_path_tree(DAVPath("/w0"))
            snapshot.locks_for_path(DAVPath("/"))
            tokens = [
                lock_obj.token
                for lock_obj in snapshot.locks_rooted_at_or_under(DAVPath("/"))
            ]
            assert len(tokens) == len(set(tokens))

    with ThreadPoolExecutor(max_workers=worker_count + 1) as executor:
        writer_futures = [
            executor.submit(writer, index) for index in range(worker_count)
        ]
        reader_future = executor.submit(reader)
        active_total = sum(future.result() for future in writer_futures)
        reader_future.result()

    assert active_total == worker_count * (per_worker // 2)
    snapshot = lock_keeper.snapshot()
    all_locks = snapshot.locks_rooted_at_or_under(DAVPath("/"))
    assert len(all_locks) == active_total
    assert len(all_locks) == len({lock_obj.token for lock_obj in all_locks})


def test_DAVLockKeeper_concurrent_create_same_path_serializes() -> None:
    lock_keeper = DAVLockKeeper()
    barrier = threading.Barrier(2)

    def create_exclusive() -> bool:
        barrier.wait()
        result = lock_keeper.create(
            owner=RES_OWNER_1,
            path=LOCK_RES_PATH1,
            depth=DAVDepth.ZERO,
            scope=DAVLockScope.EXCLUSIVE,
            timeout=DAVLockTimeoutMaxValue,
        )
        return result.lock_obj is not None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: create_exclusive(), range(2)))

    assert sorted(results) == [False, True]
    assert len(lock_keeper.snapshot().locks_rooted_at_or_under(DAVPath("/"))) == 1
