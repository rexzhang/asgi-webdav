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


def _sized_text(size: int) -> bytes:
    phrase = b"the quick brown fox jumps over the lazy dog\n"
    return (phrase * (size // len(phrase) + 1))[:size]


def _sized_json(size: int) -> bytes:
    prefix = b'{"data":"'
    suffix = b'"}\n'
    payload_length = size - len(prefix) - len(suffix)
    phrase = b"asgi-webdav benchmark json fixture "
    payload = (phrase * (payload_length // len(phrase) + 1))[:payload_length]
    return prefix + payload + suffix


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
            "512b.txt",
            512,
            "3b6a3fe34bdd42322cd8d5ef9caac6259e0c2ef134c2f0d91f94ed5644e6db56",
            _constant(_sized_text(512)),
        ),
        _FixtureSpec(
            "1k.txt",
            1024,
            "26b8bd25f3443272c3e7eecc6fecf03e0c13c6416646ff563037558a6be25945",
            _constant(_sized_text(1024)),
        ),
        _FixtureSpec(
            "2k.txt",
            2048,
            "26d874167aa31651a515b62445981bdb377f411eda2ca5ae40453f0ab7a03989",
            _constant(_sized_text(2048)),
        ),
        _FixtureSpec(
            "16k.txt",
            16 * 1024,
            "34645ae7b70b76b5240e672d998103923e9e989b5ce830b6f3e7253088eb4e57",
            _constant(_sized_text(16 * 1024)),
        ),
        _FixtureSpec(
            "64k.txt",
            64 * 1024,
            "adc1c9892fbff47c33a7f9c8979cd0dec85aedaea176cc40499b1ecd4c69daf0",
            _constant(_sized_text(64 * 1024)),
        ),
        _FixtureSpec(
            "4k.json",
            4096,
            "bf8da48970c161e08928aa9ddb8f8fbeb02855e99606d22a52745e47e3906a49",
            _constant(_sized_json(4096)),
        ),
        _FixtureSpec(
            "64k.json",
            64 * 1024,
            "efc39d23179f3fb9a58e3420c2d21f96cde6cb094b6cc26ec062a7e8bb4755d5",
            _constant(_sized_json(64 * 1024)),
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
