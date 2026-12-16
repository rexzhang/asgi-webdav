from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future as ConcurrentFuture
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from logging import getLogger
from typing import Any, TypeVar

from asgiref.typing import (
    ASGI3Application,
    ASGIReceiveCallable,
    ASGISendCallable,
    LifespanScope,
    Scope,
)

from asgi_webdav.config import Config

logger = getLogger(__name__)

_T = TypeVar("_T")

COMPRESSION_STATE_KEY = "asgi_webdav.compression_service"


class CompressionPoolClosed(RuntimeError):
    """The compression worker pool has entered shutdown."""


class CompressionPoolUnavailable(RuntimeError):
    """The compression worker pool could not accept a task."""


class CompressionService:
    """Per-event-loop compression pool with bounded admission.

    Slots are returned only after the underlying worker task has finished.
    A cancelled caller therefore cannot make the pool over-commit while a
    submitted batch is still executing.
    """

    def __init__(self, worker_count: int) -> None:
        if worker_count <= 0:
            raise ValueError("worker_count must be positive")

        self._worker_count = worker_count
        self._loop = asyncio.get_running_loop()
        self._executor = ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="asgi-webdav-compress"
        )
        self._active = 0
        self._waiters: deque[asyncio.Future[None]] = deque()
        self._submitted: set[ConcurrentFuture[Any]] = set()
        self._close_task: asyncio.Task[None] | None = None
        self._closed = False
        self._unavailable = False
        self._idle = asyncio.Event()
        self._idle.set()

    async def run(self, function: Callable[[], _T]) -> _T:
        await self._acquire()
        try:
            concurrent_future = self._executor.submit(function)
        except Exception as exc:
            self._mark_unavailable(exc)
            self._release()
            raise CompressionPoolUnavailable(
                "compression worker pool could not start a worker"
            ) from exc

        self._submitted.add(concurrent_future)
        concurrent_future.add_done_callback(self._on_worker_done)
        asyncio_future = asyncio.wrap_future(concurrent_future, loop=self._loop)
        asyncio_future.add_done_callback(self._consume_future_exception)
        try:
            return await asyncio.shield(asyncio_future)
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if (
                (current_task is None or current_task.cancelling() == 0)
                and self._closed
                and concurrent_future.cancelled()
            ):
                raise CompressionPoolClosed(
                    "compression worker pool is closed"
                ) from None
            # Only a queued task can be cancelled here. A running task keeps
            # its slot until its completion callback runs.
            concurrent_future.cancel()
            raise

    async def close(self) -> None:
        if self._close_task is None:
            self._close_task = self._loop.create_task(self._close_impl())
        await asyncio.shield(self._close_task)

    async def _close_impl(self) -> None:
        self._closed = True
        self._reject_waiters(CompressionPoolClosed)
        for concurrent_future in tuple(self._submitted):
            concurrent_future.cancel()
        try:
            await self._idle.wait()
        finally:
            self._executor.shutdown(wait=False, cancel_futures=True)

    async def _acquire(self) -> None:
        if self._closed:
            raise CompressionPoolClosed("compression worker pool is closed")
        if self._unavailable:
            raise CompressionPoolUnavailable("compression worker pool is unavailable")

        if self._active < self._worker_count and not self._waiters:
            self._active += 1
            self._idle.clear()
            return

        waiter = self._loop.create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                # The slot was granted just before cancellation landed.
                self._release()
            else:
                with suppress(ValueError):
                    self._waiters.remove(waiter)
            raise
        except BaseException:
            with suppress(ValueError):
                self._waiters.remove(waiter)
            raise

        if self._closed:
            self._release()
            raise CompressionPoolClosed("compression worker pool is closed")
        if self._unavailable:
            self._release()
            raise CompressionPoolUnavailable("compression worker pool is unavailable")

    def _on_worker_done(self, future: ConcurrentFuture[Any]) -> None:
        with suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._finish_worker, future)

    def _finish_worker(self, future: ConcurrentFuture[Any]) -> None:
        self._submitted.discard(future)
        self._release()

    def _release(self) -> None:
        while self._waiters and not (self._closed or self._unavailable):
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return

        self._active -= 1
        if self._active == 0:
            self._idle.set()

    def _consume_future_exception(self, future: asyncio.Future[Any]) -> None:
        with suppress(BaseException):
            future.exception()

    def _mark_unavailable(self, error: BaseException) -> None:
        if self._unavailable:
            return
        self._unavailable = True
        logger.warning(f"compression worker pool unavailable, using sync mode: {error}")
        self._reject_waiters(CompressionPoolUnavailable)

    def _reject_waiters(self, error_type: type[RuntimeError]) -> None:
        message = (
            "compression worker pool is closed"
            if error_type is CompressionPoolClosed
            else "compression worker pool is unavailable"
        )
        while self._waiters:
            waiter = self._waiters.popleft()
            if waiter.done():
                continue
            waiter.set_exception(error_type(message))
            waiter.add_done_callback(self._consume_future_exception)


class CompressionLifespanWrapper:
    """Handle ASGI lifespan for the default HTTP application stack."""

    def __init__(
        self,
        app: ASGI3Application,
        config: Config,
    ) -> None:
        self.app = app
        self._config = config

    async def __call__(
        self,
        scope: Scope,
        receive: ASGIReceiveCallable,
        send: ASGISendCallable,
    ) -> None:
        if scope["type"] != "lifespan":
            await self.app(scope, receive, send)
            return

        await self._handle_lifespan(scope, receive, send)

    async def _handle_lifespan(
        self, scope: LifespanScope, receive: ASGIReceiveCallable, send: ASGISendCallable
    ) -> None:
        service: CompressionService | None = None
        compression = self._config.compression
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                state = scope.get("state")
                try:
                    if compression.enable and compression.worker_count > 0:
                        service = CompressionService(compression.worker_count)
                        if state is None:
                            state = {}
                            scope["state"] = state
                        state[COMPRESSION_STATE_KEY] = service
                    await send({"type": "lifespan.startup.complete"})
                except Exception as exc:
                    if service is not None:
                        await service.close()
                        service = None
                        if state is not None:
                            state.pop(COMPRESSION_STATE_KEY, None)
                    await send(
                        {
                            "type": "lifespan.startup.failed",
                            "message": str(exc),
                        }
                    )
            elif message["type"] == "lifespan.shutdown":
                try:
                    if service is not None:
                        state = scope.get("state")
                        if state is not None:
                            state.pop(COMPRESSION_STATE_KEY, None)
                        await service.close()
                        service = None
                    await send({"type": "lifespan.shutdown.complete"})
                except Exception as exc:
                    await send(
                        {
                            "type": "lifespan.shutdown.failed",
                            "message": str(exc),
                        }
                    )
                return
