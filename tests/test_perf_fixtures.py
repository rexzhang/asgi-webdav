from __future__ import annotations

import gzip
from pathlib import Path

from tools.perf import fixtures as fixtures_module


def test_ensure_fixtures_manifest_repairs_missing_and_preserves_extra(
    tmp_path: Path,
) -> None:
    fs_dir = fixtures_module.ensure_fixtures(tmp_path)
    specs = fixtures_module._managed_files()
    assert all(
        fixtures_module._file_matches(fs_dir / spec.relative_path, spec)
        for spec in specs
    )
    extra = fs_dir / "copy-dst.bin"
    extra.write_bytes(b"runtime extra")
    (fs_dir / "4k.txt").write_bytes(b"broken")
    (fs_dir / "dir-10" / "entry-0000.txt").unlink()

    fixtures_module.ensure_fixtures(tmp_path)
    assert extra.read_bytes() == b"runtime extra"
    assert (fs_dir / "4k.txt").read_bytes() == fixtures_module._four_k_text()
    assert (fs_dir / "dir-10" / "entry-0000.txt").exists()


def test_ensure_fixtures_recreate_overwrites_expected_without_deleting_unknown(
    tmp_path: Path,
) -> None:
    fs_dir = fixtures_module.ensure_fixtures(tmp_path)
    broken = fs_dir / "4k.bin"
    broken.write_bytes(b"broken")
    extra = fs_dir / "copy-dst.bin"
    extra.write_bytes(b"keep me")

    fixtures_module.ensure_fixtures(tmp_path, recreate=True)
    assert broken.read_bytes() == fixtures_module._FOUR_K_BLOCK
    assert extra.read_bytes() == b"keep me"


def test_incompressible_fixture_stays_incompressible(tmp_path: Path) -> None:
    fs_dir = fixtures_module.ensure_fixtures(tmp_path)
    data = (fs_dir / "1m-incompressible.txt").read_bytes()
    assert len(data) == 1 << 20
    assert len(gzip.compress(data)) >= int(len(data) * 0.99)
