from pathlib import Path

import pytest
from dataclass_wizard.errors import ParseError

from asgi_webdav.config import (
    Compatibility,
    Config,
    DAVLockConfig,
    EnvConfig,
    Provider,
    generate_config_from_dict,
    generate_config_from_file,
    generate_config_from_file_with_multi_suffix,
    get_global_config,
    reinit_global_config,
)
from asgi_webdav.constants import (
    DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH,
    DEFAULT_PASSWORD_ANONYMOUS,
    DEFAULT_PERMISSIONS,
    DEFAULT_PROVIDER_MAX_DEPTH,
    DEFAULT_USERNAME_ANONYMOUS,
    AppEntryParameters,
    DAVCreationDatePrecision,
    DAVLockTimeoutMaxValue,
    LoggingLevel,
)

from .kits.common import PROJECT_ROOT_PATH

EXAMPLE_CONFIG_ROOT_PATH = PROJECT_ROOT_PATH.joinpath("examples/config")

TEST_USERNAME = "test_user"
TEST_PASSWORD = "test_password"
TEST_PERMISSIONS = ["+^/$"]

TEST_ROOT_PATH_1 = "/root_path_1"
TEST_ROOT_PATH_2 = "/root_path_2"


def get_default_env_config() -> EnvConfig:
    env_config = EnvConfig()
    env_config.username = None
    env_config.password = None
    env_config.logging_level = None
    env_config.sentry_dsn = None
    env_config.template_dir = None
    env_config.template_failure_policy = None

    return env_config


def test_defalut_config() -> None:
    config = Config()
    assert config.anonymous.enable is False
    assert config.anonymous.user.username == DEFAULT_USERNAME_ANONYMOUS
    assert config.anonymous.user.password == DEFAULT_PASSWORD_ANONYMOUS
    assert config.anonymous.user.permissions == DEFAULT_PERMISSIONS

    assert config.logging.enable is True
    assert config.logging.level == LoggingLevel.INFO
    assert config.logging.access_log is True
    assert config.logging.admin_log is False
    assert config.compression.content_minimum_length == (
        DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH
    )
    assert config.template_dir is None
    assert config.template_failure_policy == "fallback"
    assert (
        config.compatibility.creationdate_precision
        == DAVCreationDatePrecision.MICROSECOND
    )
    assert config.dav_lock.timeout_max == DAVLockTimeoutMaxValue
    assert config.dav_lock.request_ifs_strict is False


def test_logging_config_flags_from_dict() -> None:
    config = generate_config_from_dict(
        {"logging": {"access_log": False, "admin_log": True}}
    )

    assert config.logging.access_log is False
    assert config.logging.admin_log is True


def test_generate_config_from_dict() -> None:
    config = generate_config_from_dict(
        {
            "anonymous": {
                "enable": True,
                "user": {
                    "username": "test_user",
                    "password": "test_password",
                    "permissions": TEST_PERMISSIONS,
                },
            },
            "logging": {
                "enable": False,
                "level": "DEBUG",
            },
        }
    )

    assert config.anonymous.enable is True
    assert config.anonymous.user.username == "test_user"
    assert config.anonymous.user.password == "test_password"
    assert config.anonymous.user.permissions == TEST_PERMISSIONS


def test_generate_config_from_dict_with_template_options() -> None:
    config = generate_config_from_dict(
        {
            "template_dir": "/custom/templates",
            "template_failure_policy": "stop",
        }
    )

    assert config.template_dir == "/custom/templates"
    assert config.template_failure_policy == "stop"


def test_generate_config_from_dict_compression_minimum_length() -> None:
    config = generate_config_from_dict(
        {"compression": {"content_minimum_length": 4096}}
    )
    assert config.compression.content_minimum_length == 4096


def test_generate_config_from_dict_compression_legacy_default() -> None:
    config = generate_config_from_dict({"compression": {"level": "fast"}})
    assert config.compression.level.value == "fast"
    assert config.compression.content_minimum_length == (
        DEFAULT_COMPRESSION_CONTENT_MINIMUM_LENGTH
    )


def test_generate_config_from_dict_compatibility() -> None:
    for precision in DAVCreationDatePrecision:
        config = generate_config_from_dict(
            {"compatibility": {"creationdate_precision": precision.value}}
        )
        assert config.compatibility.creationdate_precision is precision


def test_generate_config_from_dict_compatibility_invalid() -> None:
    with pytest.raises(ParseError):
        generate_config_from_dict(
            {"compatibility": {"creationdate_precision": "invalid"}}
        )


def test_generate_config_from_dict_dav_lock() -> None:
    config = generate_config_from_dict(
        {"dav_lock": {"timeout_max": 30, "request_ifs_strict": True}}
    )
    assert config.dav_lock == DAVLockConfig(timeout_max=30, request_ifs_strict=True)


@pytest.mark.parametrize("timeout_max", [0, -1, DAVLockTimeoutMaxValue + 1, True])
def test_generate_config_from_dict_dav_lock_invalid(timeout_max: object) -> None:
    with pytest.raises((ValueError, ParseError)):
        generate_config_from_dict({"dav_lock": {"timeout_max": timeout_max}})


def test_generate_config_from_file_compatibility(tmp_path: Path) -> None:
    path = tmp_path / "compatibility.toml"
    path.write_text(
        "[compatibility]\n"
        f'creationdate_precision = "{DAVCreationDatePrecision.SECOND.value}"\n',
        encoding="utf-8",
    )

    config = generate_config_from_file(path)
    assert config is not None
    assert (
        config.compatibility.creationdate_precision is DAVCreationDatePrecision.SECOND
    )


def test_config_positional_compatibility() -> None:
    defaults = Config()
    positional_defaults = (
        defaults.account_mapping,
        defaults.anonymous,
        defaults.http_basic_auth,
        defaults.http_digest_auth,
        defaults.provider_mapping,
        defaults.hide_file_in_dir,
        defaults.guess_type_extension,
        defaults.text_file_charset_detect,
        defaults.compression,
        defaults.cors,
        defaults.enable_dir_browser,
        defaults.template_dir,
        defaults.template_failure_policy,
        defaults.logging,
        defaults.sentry_dsn,
    )

    config = Config(*positional_defaults)
    assert (
        config.compatibility.creationdate_precision
        is DAVCreationDatePrecision.MICROSECOND
    )

    config = Config(
        *positional_defaults,
        Compatibility(creationdate_precision=DAVCreationDatePrecision.SECOND),
    )
    assert (
        config.compatibility.creationdate_precision is DAVCreationDatePrecision.SECOND
    )
    assert config.dav_lock.timeout_max == DAVLockTimeoutMaxValue

    config = Config(
        *positional_defaults,
        Compatibility(creationdate_precision=DAVCreationDatePrecision.SECOND),
        DAVLockConfig(timeout_max=10),
    )
    assert config.dav_lock.timeout_max == 10


def test_generate_config_from_file() -> None:

    config = generate_config_from_file(
        EXAMPLE_CONFIG_ROOT_PATH.joinpath("anonymous-limited-permission.toml")
    )
    assert config is not None

    assert config.anonymous.enable is True
    assert config.anonymous.user.permissions == TEST_PERMISSIONS

    # no file
    assert generate_config_from_file("no-file.toml") is None
    assert generate_config_from_file("no-file.json") is None

    # not support file
    assert (
        generate_config_from_file(EXAMPLE_CONFIG_ROOT_PATH.joinpath("no-support.ext"))
        is None
    )

    # decode failed
    assert (
        generate_config_from_file(
            EXAMPLE_CONFIG_ROOT_PATH.joinpath("decode-failed.json")
        )
        is None
    )


def test_generate_config_from_file_with_multi_suffix() -> None:
    config = generate_config_from_file_with_multi_suffix(
        EXAMPLE_CONFIG_ROOT_PATH.joinpath("anonymous-enable.toml")
    )
    assert config is not None
    assert config.anonymous.enable is True

    config = generate_config_from_file_with_multi_suffix(
        EXAMPLE_CONFIG_ROOT_PATH.joinpath("anonymous-enable.toml").as_posix()
    )
    assert config is not None
    assert config.anonymous.enable is True

    config = generate_config_from_file_with_multi_suffix(
        EXAMPLE_CONFIG_ROOT_PATH.joinpath("anonymous-enable.json")
    )
    assert config is not None
    assert config.anonymous.enable is True

    assert (
        generate_config_from_file_with_multi_suffix(
            EXAMPLE_CONFIG_ROOT_PATH.joinpath("no-support.ext")
        )
        is None
    )


def test_global_config() -> None:
    # reset
    reinit_global_config()

    config = get_global_config()
    assert config.anonymous.enable is False

    # set
    reinit_global_config(
        generate_config_from_file_with_multi_suffix(
            EXAMPLE_CONFIG_ROOT_PATH.joinpath("anonymous-enable.toml")
        )
    )

    # check
    config = get_global_config()
    assert config.anonymous.enable is True


def test_update_from_env_config() -> None:
    config = Config()

    # keep empty
    env_config = get_default_env_config()
    config._update_from_env_config(env_config)
    assert len(config.account_mapping) == 0
    assert config.logging.level == LoggingLevel.INFO
    assert config.sentry_dsn is None

    # update
    env_config.username = TEST_USERNAME
    env_config.password = TEST_PASSWORD
    env_config.logging_level = "DEBUG"
    env_config.sentry_dsn = "https://example.com"
    env_config.template_dir = "/custom/templates"
    env_config.template_failure_policy = "stop"

    config._update_from_env_config(env_config)

    assert len(config.account_mapping) == 1
    assert config.account_mapping[0].username == TEST_USERNAME
    assert config.account_mapping[0].password == TEST_PASSWORD
    # compare by value: mypy narrows .level to its default literal after
    # the internal assignment, so a direct enum comparison looks disjoint
    assert config.logging.level == LoggingLevel("DEBUG")
    assert config.sentry_dsn is not None
    assert config.template_dir == "/custom/templates"
    assert config.template_failure_policy == "stop"

    # something wrong
    config = Config()
    env_config.logging_level = "something wrong"
    assert config.logging.level == LoggingLevel.INFO

    config._update_from_env_config(env_config)
    assert config.logging.level == LoggingLevel.INFO


def test_update_from_app_args() -> None:
    config = Config()

    # user
    assert config.account_mapping == []

    config._update_from_app_args(
        AppEntryParameters(
            admin_user=(TEST_USERNAME, TEST_PASSWORD),
            template_dir="/custom/templates",
            template_failure_policy="stop",
        )
    )
    assert len(config.account_mapping) == 1
    assert config.account_mapping[0].username == TEST_USERNAME
    assert config.account_mapping[0].password == TEST_PASSWORD
    assert config.template_dir == "/custom/templates"
    assert config.template_failure_policy == "stop"

    # provider ---
    assert config.provider_mapping == []

    config._update_from_app_args(AppEntryParameters(root_path=TEST_ROOT_PATH_1))
    assert len(config.provider_mapping) == 1
    assert config.provider_mapping[0].prefix == "/"
    assert config.provider_mapping[0].uri == f"file://{TEST_ROOT_PATH_1}"

    # --- override config.provider_mapping[0]
    config._update_from_app_args(AppEntryParameters(root_path=TEST_ROOT_PATH_2))
    assert len(config.provider_mapping) == 1
    assert config.provider_mapping[0].uri == f"file://{TEST_ROOT_PATH_2}"

    # --- append provider(prefix == "/")
    config = Config()
    config.provider_mapping.append(
        Provider(prefix="/other", uri="file://other", type="memory")
    )
    assert len(config.provider_mapping) == 1

    config._update_from_app_args(AppEntryParameters(root_path=TEST_ROOT_PATH_1))
    assert len(config.provider_mapping) == 2
    assert config.provider_mapping[1].prefix == "/"
    assert config.provider_mapping[1].uri == f"file://{TEST_ROOT_PATH_1}"


def test_provider_put_buffer_max_size_key_ignored() -> None:
    # the PUT body buffering mechanism was removed; configs still
    # carrying the old key parse fine (dataclass-wizard ignores unknown
    # keys)
    config = generate_config_from_dict(
        {
            "provider_mapping": [
                {"prefix": "/fs", "uri": "file:///tmp/fs", "put_buffer_max_size": 4096},
            ],
        }
    )
    assert config.provider_mapping[0].prefix == "/fs"
    assert config.provider_mapping[0].uri == "file:///tmp/fs"


def test_provider_max_depth_default_and_validation() -> None:
    assert (
        Provider(prefix="/", uri="file:///tmp").max_depth == DEFAULT_PROVIDER_MAX_DEPTH
    )

    config = generate_config_from_dict(
        {
            "provider_mapping": [
                {"prefix": "/fs", "uri": "file:///tmp/fs", "max_depth": 5},
            ],
        }
    )
    assert config.provider_mapping[0].max_depth == 5

    for invalid in (0, -1, True, "5"):
        with pytest.raises((ValueError, TypeError)):
            Provider(
                prefix="/", uri="file:///tmp", max_depth=invalid  # type: ignore[arg-type]
            )
