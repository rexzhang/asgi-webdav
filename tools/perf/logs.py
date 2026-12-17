"""Log compression, archiving, and transparent reading helpers for perf runs."""

from __future__ import annotations

import errno
import gzip
import os
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from typing import Literal, TextIO

LOG_SUFFIX = ".log"
ARCHIVE_SUFFIX = ".log.gz"
LOG_SUFFIXES = (LOG_SUFFIX, ARCHIVE_SUFFIX)
DEFAULT_COMPRESSION_LEVEL = 6
CHUNK_SIZE = 1024 * 1024
RECENT_LOG_SECONDS = 60.0
_MISSING_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})

LogStatus = Literal["compressed", "skipped", "failed"]


@dataclass(frozen=True, slots=True)
class LogArchiveResult:
    path: Path
    status: LogStatus
    raw_bytes: int = 0
    compressed_bytes: int = 0
    error: str | None = None


@dataclass(frozen=True, slots=True)
class LogBatchResult:
    dry_run: bool
    compressed: int
    skipped: int
    failed: int
    raw_bytes: int
    compressed_bytes: int
    failures: tuple[LogArchiveResult, ...]


def is_log_artifact(path: Path) -> bool:
    """Return True when path names a .log or .log.gz file."""
    return path.name.endswith(LOG_SUFFIXES)


def _archive_path(path: Path) -> Path:
    """Return the sibling .log.gz path for a raw .log path."""
    return path.with_name(f"{path.name}.gz")


def find_log_path(path: Path) -> Path | None:
    """Return the existing .log or matching .log.gz path, if any."""
    if path.name.endswith(ARCHIVE_SUFFIX):
        return path if path.exists() else None
    for candidate in (path, _archive_path(path)):
        if candidate.exists():
            return candidate
    return None


def _too_small(size: int, min_size: int) -> bool:
    return size == 0 or size < min_size


def _stat_path(path: Path) -> os.stat_result | None:
    """Return path metadata, or None when the path is absent."""
    try:
        return path.stat()
    except OSError as exc:
        if exc.errno in _MISSING_ERRNOS:
            return None
        raise


def compress_log(
    path: Path,
    *,
    min_size: int = 0,
    level: int = DEFAULT_COMPRESSION_LEVEL,
) -> LogArchiveResult:
    """Compress one .log file into .log.gz atomically and remove the source."""
    if not path.name.endswith(LOG_SUFFIX):
        return LogArchiveResult(
            path=path,
            status="failed",
            error="source log must have a .log suffix",
        )
    try:
        before = _stat_path(path)
    except OSError as exc:
        return LogArchiveResult(path=path, status="failed", error=str(exc))
    if before is None:
        return LogArchiveResult(path=path, status="skipped")
    if _too_small(before.st_size, min_size):
        return LogArchiveResult(path=path, status="skipped")

    archive_path = _archive_path(path)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f"{path.name}.gz.tmp-", delete=False
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            written = 0
            with gzip.GzipFile(
                filename="",
                mode="wb",
                fileobj=tmp_file,
                compresslevel=level,
                mtime=0,
            ) as gz_file:
                with path.open("rb") as source:
                    while chunk := source.read(CHUNK_SIZE):
                        gz_file.write(chunk)
                        written += len(chunk)
        after = path.stat()
        if (
            written != before.st_size
            or after.st_size != before.st_size
            or after.st_mtime_ns != before.st_mtime_ns
        ):
            raise OSError("source log changed during compression")
        compressed_size = tmp_path.stat().st_size
        tmp_path.replace(archive_path)
        tmp_path = None
        path.unlink()
        return LogArchiveResult(
            path=path,
            status="compressed",
            raw_bytes=before.st_size,
            compressed_bytes=compressed_size,
        )
    except OSError as exc:
        return LogArchiveResult(path=path, status="failed", error=str(exc))
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _open_log_text(path: Path) -> TextIO | None:
    target = find_log_path(path)
    if target is None:
        return None
    if target.name.endswith(ARCHIVE_SUFFIX):
        return gzip.open(target, "rt", encoding="utf-8", errors="replace")
    return target.open("r", encoding="utf-8", errors="replace")


def read_log_text(path: Path) -> str:
    """Read the full text of a .log or its matching .log.gz archive."""
    handle = _open_log_text(path)
    if handle is None:
        return ""
    with handle:
        return handle.read()


def iter_log_text(path: Path) -> Iterator[str]:
    """Yield lines from a .log or its matching .log.gz archive."""
    handle = _open_log_text(path)
    if handle is None:
        return
    with handle:
        for line in handle:
            yield line.rstrip("\r\n")


def warn_on_failure(result: LogArchiveResult) -> None:
    """Emit a stderr warning when a log archive operation failed."""
    if result.status == "failed":
        print(
            f"warning: failed to archive {result.path}: {result.error}",
            file=sys.stderr,
        )


def archive_logs(
    root: Path,
    *,
    recursive: bool = True,
    min_size: int = 0,
    skip_recent_seconds: float = RECENT_LOG_SECONDS,
    dry_run: bool = False,
) -> LogBatchResult:
    """Archive .log files under root, skipping recently modified files."""
    if not root.is_dir():
        return LogBatchResult(
            dry_run=dry_run,
            compressed=0,
            skipped=0,
            failed=0,
            raw_bytes=0,
            compressed_bytes=0,
            failures=(),
        )

    now = time.time()
    compressed = 0
    skipped = 0
    failed = 0
    raw_bytes = 0
    compressed_bytes = 0
    failures: list[LogArchiveResult] = []
    pattern = f"**/*{LOG_SUFFIX}" if recursive else f"*{LOG_SUFFIX}"
    for path in sorted(root.glob(pattern)):
        try:
            stat_result = _stat_path(path)
        except OSError as exc:
            failed += 1
            if not dry_run:
                failures.append(
                    LogArchiveResult(path=path, status="failed", error=str(exc))
                )
            continue
        if stat_result is None or not S_ISREG(stat_result.st_mode):
            continue
        if skip_recent_seconds > 0 and now - stat_result.st_mtime < skip_recent_seconds:
            skipped += 1
            continue
        if dry_run:
            if _too_small(stat_result.st_size, min_size):
                skipped += 1
            else:
                compressed += 1
                raw_bytes += stat_result.st_size
            continue
        result = compress_log(path, min_size=min_size)
        if result.status == "compressed":
            compressed += 1
            raw_bytes += result.raw_bytes
            compressed_bytes += result.compressed_bytes
        elif result.status == "skipped":
            skipped += 1
        else:
            failed += 1
            failures.append(result)
    return LogBatchResult(
        dry_run=dry_run,
        compressed=compressed,
        skipped=skipped,
        failed=failed,
        raw_bytes=raw_bytes,
        compressed_bytes=compressed_bytes,
        failures=tuple(failures),
    )
