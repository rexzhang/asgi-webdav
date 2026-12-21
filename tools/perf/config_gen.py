"""Shared configuration generation for the perf tools.

Single source of truth for the benchmark server config: ``build_config_dict``
returns the plain dict consumed by ``generate_config_from_dict`` (in-process
runs) and ``config_to_toml`` renders the same dict as TOML for the server
subprocess. Keeping both here guarantees the bench / profile / inproc layers
measure identical configurations.

This module must stay importable under every target interpreter (3.14/3.15,
free-threaded builds, inside the lima VM): stdlib + the project only.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from asgi_webdav.config import (
    validate_compression_content_minimum_length,
)
from asgi_webdav.config import (
    validate_compression_worker_count as _validate_compression_worker_count,
)
from asgi_webdav.constants import (
    DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH,
    DAVCompressLevel,
)

BASIC_USERNAME = "username"
BASIC_PASSWORD = "password"
DIGEST_USERNAME = "username-digest"
DIGEST_PASSWORD = "password"

VARIANTS: tuple[str, ...] = ("base", "quiet", "noaccess", "nocompress")
PERF_COMPRESSION_WORKER_COUNT_CAP = 4


@dataclass(frozen=True)
class CompressionOptions:
    level: DAVCompressLevel = DAVCompressLevel.RECOMMEND
    content_minimum_length: int = DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH

    def __post_init__(self) -> None:
        level: object = self.level
        if isinstance(level, str):
            try:
                parsed = DAVCompressLevel(level)
            except ValueError as exc:
                raise ValueError(
                    f"compression level must be one of "
                    f"{', '.join(item.value for item in DAVCompressLevel)}"
                ) from exc
            object.__setattr__(self, "level", parsed)
        elif not isinstance(level, DAVCompressLevel):
            raise ValueError(
                "compression level must be one of "
                f"{', '.join(item.value for item in DAVCompressLevel)}"
            )
        validate_compression_content_minimum_length(self.content_minimum_length)


def resolve_compression_options(
    *,
    level: DAVCompressLevel | str | None = None,
    content_minimum_length: int | None = None,
) -> CompressionOptions:
    parsed_level = DAVCompressLevel(level) if isinstance(level, str) else level
    if parsed_level is None:
        parsed_level = DAVCompressLevel.RECOMMEND
    effective_minimum_length = (
        DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH
        if content_minimum_length is None
        else content_minimum_length
    )
    return CompressionOptions(
        level=parsed_level,
        content_minimum_length=effective_minimum_length,
    )


def validate_compression_worker_count(value: int | None) -> None:
    _validate_compression_worker_count(value, field_name="compression worker_count")


def available_cpu_count() -> int:
    process_cpu_count = getattr(os, "process_cpu_count", None)
    if callable(process_cpu_count):
        value = process_cpu_count()
        if isinstance(value, int) and value > 0:
            return value
    return os.cpu_count() or 1


def perf_compression_worker_count(cpu_count: int | None = None) -> int:
    cpus = available_cpu_count() if cpu_count is None else cpu_count
    if cpus < 1:
        cpus = 1
    return min(PERF_COMPRESSION_WORKER_COUNT_CAP, max(0, cpus - 1))


def resolve_compression_worker_count(
    value: int | None, *, cpu_count: int | None = None
) -> int:
    if value is not None:
        validate_compression_worker_count(value)
        return value
    return perf_compression_worker_count(cpu_count)


def digest_ha1(username: str, password: str) -> str:
    """HA1 stored in the config for Digest auth (same format as litmus.toml)."""
    raw = hashlib.md5(f"{username}:ASGI-WebDAV:{password}".encode()).hexdigest()
    return f"<digest>:ASGI-WebDAV:{raw}"


def build_config_dict(
    variant: str = "base",
    *,
    fixtures_fs_uri: str = "memory:///",
    digest: bool = False,
    compression_worker_count: int | None = None,
    compression_options: CompressionOptions | None = None,
    cpu_count: int | None = None,
) -> dict[str, Any]:
    """Build the benchmark server config dict (base/quiet/noaccess/nocompress).

    The fs provider is writable (put/copy workloads need it) — unlike
    examples/config/litmus.toml which is read_only.
    """
    if variant not in VARIANTS:
        msg = f"unknown variant {variant!r}, expected one of {VARIANTS}"
        raise ValueError(msg)
    effective_worker_count = resolve_compression_worker_count(
        compression_worker_count, cpu_count=cpu_count
    )
    effective_compression = compression_options or CompressionOptions()

    accounts: list[dict[str, Any]] = [
        {
            "username": BASIC_USERNAME,
            "password": BASIC_PASSWORD,
            "permissions": ["+"],
            "admin": True,
        }
    ]
    if digest:
        accounts.append(
            {
                "username": DIGEST_USERNAME,
                "password": digest_ha1(DIGEST_USERNAME, DIGEST_PASSWORD),
                "permissions": ["+"],
                "admin": False,
            }
        )

    config: dict[str, Any] = {
        "account_mapping": accounts,
        "provider_mapping": [
            # catch-all for OPTIONS / and any unmapped path (read-only)
            {"prefix": "/", "uri": "memory:///", "read_only": True},
            {"prefix": "/fs", "uri": fixtures_fs_uri, "ignore_property_extra": False},
            {"prefix": "/memory", "uri": "memory:///", "ignore_property_extra": False},
        ],
        "logging": {
            "enable": True,
            "level": "CRITICAL" if variant == "quiet" else "INFO",
            "access_log": variant != "noaccess",
        },
        "compression": {
            "enable": variant != "nocompress",
            "level": effective_compression.level.value,
            "content_minimum_length": effective_compression.content_minimum_length,
            "worker_count": effective_worker_count,
        },
    }
    if digest:
        config["http_digest_auth"] = {"enable": True}
    return config


def config_to_toml(config: dict[str, Any]) -> str:
    """Render the subset of config used by the benchmark as TOML.

    Hand-rolled emitter: the shapes are fixed (see build_config_dict), the
    stdlib has no toml writer, and dataclass-wizard's TOML support is not
    guaranteed identical across versions.
    """
    lines: list[str] = []
    for account in config["account_mapping"]:
        lines += [
            "[[account_mapping]]",
            f'username = "{account["username"]}"',
            f'password = "{account["password"]}"',
            f'permissions = [{", ".join(json.dumps(p) for p in account["permissions"])}]',
        ]
        if account.get("admin"):
            lines.append("admin = true")
        lines.append("")

    for provider in config["provider_mapping"]:
        lines += [
            "[[provider_mapping]]",
            f'prefix = "{provider["prefix"]}"',
            f'uri = "{provider["uri"]}"',
            "ignore_property_extra = "
            f'{str(provider.get("ignore_property_extra", True)).lower()}',
            "",
        ]
        if provider.get("read_only"):
            lines.insert(-1, "read_only = true")

    if "http_digest_auth" in config:
        lines += ["[http_digest_auth]", "enable = true", ""]

    logging_section = config.get("logging", {})
    if logging_section:
        lines += [
            "[logging]",
            f'level = "{logging_section["level"]}"',
            f'access_log = {str(logging_section["access_log"]).lower()}',
            "",
        ]

    compression = config.get("compression", {})
    if compression:
        lines.append("[compression]")
        lines.append(f"enable = {str(compression['enable']).lower()}")
        if compression.get("level") is not None:
            lines.append(f'level = "{compression["level"]}"')
        if compression.get("content_minimum_length") is not None:
            lines.append(
                "content_minimum_length = " f"{compression['content_minimum_length']}"
            )
        if compression.get("worker_count") is not None:
            lines.append(f"worker_count = {compression['worker_count']}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def fs_uri_for(fixtures_dir: Path) -> str:
    return f"file://{fixtures_dir / 'fs'}"
