from dataclasses import FrozenInstanceError
from time import monotonic
from uuid import UUID

import pytest
from pytest_mock import MockerFixture

from asgi_webdav.constants import (
    DAVDepth,
    DAVLockObj,
    DAVLockObjSet,
    DAVLockScope,
    DAVLockTimeoutMaxValue,
)
from tests.kits.lock import LOCK_RES_PATH1, LOCK_RES_PATH2, LOCK_UUID_1, RES_OWNER_1


class TestDAVLockObj:
    lock_scope: DAVLockScope = DAVLockScope.EXCLUSIVE
    lock_depth: DAVDepth = DAVDepth.ZERO

    @pytest.fixture(autouse=True)
    def init_per_test(self) -> None:
        self.lock_obj1 = DAVLockObj(
            owner=RES_OWNER_1,
            path=LOCK_RES_PATH1,
            depth=self.lock_depth,
            token=UUID(LOCK_UUID_1),
            scope=self.lock_scope,
            timeout=DAVLockTimeoutMaxValue,
        )

    def test_hash(self) -> None:
        assert self.lock_obj1.hash_value == hash(UUID(LOCK_UUID_1))

    def test_frozen(self) -> None:
        with pytest.raises(FrozenInstanceError):
            self.lock_obj1.timeout = 1  # type: ignore[misc]

    def test_with_timeout(self, mocker: MockerFixture) -> None:
        now = monotonic()
        mocker.patch("asgi_webdav.constants.monotonic", return_value=now)
        lock_obj2 = self.lock_obj1.with_timeout(10)

        assert lock_obj2 is not self.lock_obj1
        assert lock_obj2.token == self.lock_obj1.token
        assert lock_obj2.path == self.lock_obj1.path
        assert lock_obj2.timeout == 10
        assert self.lock_obj1.timeout == DAVLockTimeoutMaxValue
        assert lock_obj2.is_expired(now + 5) is False
        assert lock_obj2.is_expired(now + 99) is True

    def test_expire(self, mocker: MockerFixture) -> None:
        now = monotonic()
        timeout = 10
        mocker.patch("asgi_webdav.constants.monotonic", return_value=now)

        lock_obj = self.lock_obj1.with_timeout(timeout)
        assert lock_obj.is_expired() is False
        assert lock_obj.is_expired(now + 5) is False
        assert lock_obj.is_expired(now + 99) is True

    def test_check_path(self) -> None:
        # DAVDepth.ZERO
        assert self.lock_obj1.is_locking_path(LOCK_RES_PATH1) is True
        assert self.lock_obj1.is_locking_path(LOCK_RES_PATH1.parent) is False
        assert self.lock_obj1.is_locking_path(LOCK_RES_PATH2) is False

        # DAVDepth.INFINITY
        lock_obj2 = DAVLockObj(
            owner=RES_OWNER_1,
            path=LOCK_RES_PATH1,
            depth=DAVDepth.INFINITY,
            token=UUID(LOCK_UUID_1),
            scope=self.lock_scope,
            timeout=DAVLockTimeoutMaxValue,
        )
        assert lock_obj2.is_locking_path(LOCK_RES_PATH1) is True
        assert lock_obj2.is_locking_path(LOCK_RES_PATH1.add_child("test")) is True
        assert lock_obj2.is_locking_path(LOCK_RES_PATH2) is False

    def test_lock_obj_set_compat(self) -> None:
        lock_set = DAVLockObjSet(DAVLockScope.SHARED, {self.lock_obj1})

        assert self.lock_obj1 in lock_set
        assert lock_set.is_empty() is False
        lock_set.remove(self.lock_obj1)
        assert lock_set.is_empty() is True
        lock_set.add(self.lock_obj1)
        assert len(lock_set.data) == 1
        assert "SHARED" in repr(lock_set)
