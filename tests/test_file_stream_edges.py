import asyncio
from pathlib import Path
from typing import Any

import pytest

from asgi_webdav.provider import file_system as file_system_module

from .kits.compression import make_delayed_read

DATA = b"data"


def make_probe(
    tmp_path: Path, name: str = "file.txt", data: bytes = DATA
) -> tuple[Any, Any]:
    target = tmp_path / name
    target.write_bytes(data)
    fp = target.open("rb")
    return file_system_module._FileProbe(None, fp, b""), fp


async def test_stream_rejects_next_after_close(tmp_path: Path) -> None:
    probe, fp = make_probe(tmp_path)
    stream = file_system_module._dav_response_body_stream(probe, len(DATA))
    await stream.aclose()
    with pytest.raises(StopAsyncIteration):
        await stream.__anext__()
    assert fp.closed


async def test_short_read_closes_before_next_stop(tmp_path: Path) -> None:
    probe, fp = make_probe(tmp_path, data=b"abcd")
    stream = file_system_module._dav_response_body_stream(probe, 10, block_size=3)
    assert await stream.__anext__() == (b"", True)
    assert await stream.__anext__() == (b"abc", True)
    assert await stream.__anext__() == (b"d", False)
    assert not fp.closed
    with pytest.raises(StopAsyncIteration):
        await stream.__anext__()
    assert fp.closed


async def test_read_failure_marks_finished_and_aclose_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, fp = make_probe(tmp_path)
    stream = file_system_module._dav_response_body_stream(probe, len(DATA))
    assert await stream.__anext__() == (b"", True)

    async def failing_read(*args: Any, **kwargs: Any) -> bytes:
        raise RuntimeError("read failed")

    monkeypatch.setattr(file_system_module, "_read_block_async", failing_read)
    with pytest.raises(RuntimeError, match="read failed"):
        await stream.__anext__()
    await stream.aclose()
    assert fp.closed


async def test_close_drains_pending_read_that_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, fp = make_probe(tmp_path)
    stream = file_system_module._dav_response_body_stream(probe, len(DATA))
    assert await stream.__anext__() == (b"", True)
    started = asyncio.Event()
    release = asyncio.Event()
    monkeypatch.setattr(
        file_system_module,
        "_read_block_async",
        make_delayed_read(started, release, fail=True),
    )

    async def next_item() -> tuple[bytes, bool]:
        return await stream.__anext__()

    async def close_stream() -> None:
        await stream.aclose()

    next_task = asyncio.create_task(next_item())
    await started.wait()
    next_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await next_task
    close_task = asyncio.create_task(close_stream())
    await asyncio.sleep(0)
    release.set()
    await close_task
    assert fp.closed


async def test_aclose_logs_close_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, fp = make_probe(tmp_path)
    stream = file_system_module._dav_response_body_stream(probe, len(DATA))

    async def failing_close(actual_fp: Any) -> None:
        raise RuntimeError("close failed")

    monkeypatch.setattr(file_system_module, "_close_fp", failing_close)
    await stream.aclose()
    assert not fp.closed
    fp.close()


async def test_aclose_survives_cancellation_until_drain_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe, fp = make_probe(tmp_path)
    stream = file_system_module._dav_response_body_stream(probe, len(DATA))
    assert await stream.__anext__() == (b"", True)
    started = asyncio.Event()
    release = asyncio.Event()
    monkeypatch.setattr(
        file_system_module,
        "_read_block_async",
        make_delayed_read(started, release),
    )

    async def next_item() -> tuple[bytes, bool]:
        return await stream.__anext__()

    async def close_stream() -> None:
        await stream.aclose()

    next_task = asyncio.create_task(next_item())
    await started.wait()
    next_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await next_task
    close_task = asyncio.create_task(close_stream())
    await asyncio.sleep(0)
    close_task.cancel()
    await asyncio.sleep(0)
    assert not close_task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await close_task
    assert fp.closed
