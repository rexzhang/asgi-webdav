"""Benchmark fixture tree generation and manifest validation."""

from __future__ import annotations

import hashlib
import random
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_FOUR_K_BLOCK = bytes(range(256)) * 16


def _four_k_text() -> bytes:
    return (b"the quick brown fox jumps over the lazy dog\n" * 100)[:4096]


def _sixty_four_m_text() -> bytes:
    return _four_k_text() * (64 * 1024 * 1024 // 4096)


def _four_k_html() -> bytes:
    return (
        b"<html><body>" + b"<p>asgi-webdav benchmark</p>" * 200 + b"</body></html>"
    )[:4096]


def _incompressible_text() -> bytes:
    return random.Random(0x5A17).randbytes(1 << 20)


def _constant(value: bytes) -> Callable[[], bytes]:
    return lambda: value


@dataclass(frozen=True, slots=True)
class _FixtureSpec:
    relative_path: str
    size: int
    sha256: str
    content_factory: Callable[[], bytes]


def _managed_files() -> list[_FixtureSpec]:
    specs = [
        _FixtureSpec(
            "4k.bin",
            4096,
            "c8f5d0341d54d951a71b136e6e2afcb14d11ed8489a7ae126a8fee0df6ecf193",
            lambda: _FOUR_K_BLOCK,
        ),
        _FixtureSpec(
            "64m.bin",
            64 * 1024 * 1024,
            "281e519df3077b557c6b03f5da83c4e8d397219259615dd7c3308f89cae8f2a6",
            lambda: _FOUR_K_BLOCK * 16 * 1024,
        ),
        _FixtureSpec(
            "put-4k.bin",
            4096,
            "c93eee2d0db02f10acc7460d9576e122dcf8cd53c4bf8dfcae1b3e74ebcfff5a",
            lambda: b"a" * 4096,
        ),
        _FixtureSpec(
            "4k.txt",
            4096,
            "a0c8cc27c14399998a7d2cd64b7c5b2942c34e31240f3f543046a9415d98f2ef",
            _four_k_text,
        ),
        _FixtureSpec(
            "64m.txt",
            64 * 1024 * 1024,
            "465cb54681c5428f819cae7c493e583e6218a6ebbdb18864dccaf3691ca03ee1",
            _sixty_four_m_text,
        ),
        _FixtureSpec(
            "4k.html",
            4096,
            "5795029267e4adcd15885af5925449e8deb421abe9792e293ddb11f1ac3f9fbb",
            _four_k_html,
        ),
        _FixtureSpec(
            "1m-incompressible.txt",
            1 << 20,
            "c3f8ccf9a8a109860abb65e0a235e767731509fd87ecd3c59ff73a814002bdaa",
            _incompressible_text,
        ),
    ]
    for count in (10, 100, 1000):
        for i in range(count):
            content = f"entry-{i:04d}\n".encode() * 4
            specs.append(
                _FixtureSpec(
                    f"dir-{count}/entry-{i:04d}.txt",
                    len(content),
                    hashlib.sha256(content).hexdigest(),
                    _constant(content),
                )
            )
    return specs


def _file_matches(path: Path, spec: _FixtureSpec) -> bool:
    try:
        if not path.is_file() or path.stat().st_size != spec.size:
            return False
        digest = hashlib.sha256()
        with path.open("rb") as fp:
            for block in iter(lambda: fp.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return False
    return digest.hexdigest() == spec.sha256


def ensure_fixtures(fixtures_dir: Path, *, recreate: bool = False) -> Path:
    fs_dir = fixtures_dir / "fs"
    fs_dir.mkdir(parents=True, exist_ok=True)
    for spec in _managed_files():
        path = fs_dir / spec.relative_path
        if recreate or not _file_matches(path, spec):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(spec.content_factory())
    return fs_dir
