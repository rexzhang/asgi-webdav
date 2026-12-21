import json
import logging
import sys
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from asgi_middleware_static_file import ASGIMiddlewareStaticFile
from asgiref.typing import ASGIReceiveEvent, HTTPScope
from pytest_mock import MockerFixture

import asgi_webdav
from asgi_webdav.config import Config, generate_config_from_dict
from asgi_webdav.constants import AppEntryParameters, DevMode
from asgi_webdav.exceptions import DAVExceptionProviderInitFailed
from asgi_webdav.logging import configure_logging
from asgi_webdav.middleware.cors import ASGIMiddlewareCORS
from asgi_webdav.response import CompressionLifespanWrapper, DAVResponse
from asgi_webdav.runtime import RUNTIME_LOG_PREFIX
from asgi_webdav.server import DAVApp, convert_aep_to_uvicorn_kwargs, get_asgi_app
from asgi_webdav.template import _BUNDLED_TEMPLATES_DIR

from .kits.asgi import ASGIFakeSend, create_asgiref_http_scope_object, fake_send
from .kits.common import CLIENT_UA_FIREFOX, MANAGED_LOGGER_NAMES

USERNAME = "username"
PASSWORD = "password"

CONFIG_OBJECT: dict[str, Any] = {
    "account_mapping": [
        {"username": USERNAME, "password": PASSWORD, "permissions": ["+"]},
    ],
    "provider_mapping": [
        {"prefix": "/", "uri": "memory:///"},
    ],
}

AUTHORIZATION_HEADERS = {
    "authorization": "Basic dXNlcm5hbWU6cGFzc3dvcmQ=",
    "user-agent": "pytest",
}

ADMIN_LOGGING_PATH = "/_/admin/logging"
ADMIN_ROOT_PATH = "/_"
ADMIN_LOG_MESSAGE = "admin-page-log-message"
XSS_PAYLOAD = "<img src=x onerror=window.__logxss=1>"
XSS_ESCAPED_PAYLOAD = "&lt;img src=x onerror=window.__logxss=1&gt;"
CONTENT_TYPE_HEADER = b"content-type"
HTML_CONTENT_TYPE = b"text/html"
CSP_HEADER = b"content-security-policy"
CSP_VALUE = b"default-src 'none'; sandbox"
NOSNIFF_HEADER = b"x-content-type-options"
NOSNIFF_VALUE = b"nosniff"

ADMIN_CONFIG_OBJECT: dict[str, Any] = {
    "account_mapping": [
        {
            "username": USERNAME,
            "password": PASSWORD,
            "permissions": ["+"],
            "admin": True,
        },
    ],
    "provider_mapping": [
        {"prefix": "/", "uri": "memory:///"},
    ],
}


@pytest.fixture()
def clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # keep get_asgi_app away from the repo .env file (WEBDAV_SENTRY_DSN is
    # loaded relative to the current working directory) and the shell env
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WEBDAV_SENTRY_DSN", raising=False)
    monkeypatch.delenv("SENTRY_DSN", raising=False)


@pytest.fixture()
def dav_app() -> DAVApp:
    return DAVApp(generate_config_from_dict(CONFIG_OBJECT))


@pytest.fixture()
def admin_dav_app() -> DAVApp:
    return DAVApp(generate_config_from_dict(ADMIN_CONFIG_OBJECT))


class BodyReceive:
    """ASGI receive callable: the body in one event, http.disconnect after."""

    def __init__(self, body: bytes) -> None:
        self._body: bytes | None = body

    async def __call__(self) -> ASGIReceiveEvent:
        if self._body is not None:
            body, self._body = self._body, None
            event: ASGIReceiveEvent = {
                "type": "http.request",
                "body": body,
                "more_body": False,
            }
            return event

        # keep the disconnect watcher from spinning on immediate events
        return {"type": "http.disconnect"}


def get_scope(
    method: str, path: str, headers: dict[str, str] | None = None
) -> HTTPScope:
    data = AUTHORIZATION_HEADERS.copy()
    if headers is not None:
        data.update(headers)

    return create_asgiref_http_scope_object(method=method, path=path, headers=data)


async def get_response_content(response: DAVResponse) -> bytes:
    content = b""
    async for data, _more_data in response.content_body_generator:
        content += data

    return content


# --- DAVApp


def test_dav_app_init_provider_failed_system_exit(mocker: MockerFixture) -> None:
    # WebDAV.__init__ swallows every provider failure itself, so the abort
    # path in DAVApp.__init__ is only reachable when the ctor itself raises
    mocker.patch(
        "asgi_webdav.server.WebDAV",
        side_effect=DAVExceptionProviderInitFailed("mock init failed"),
    )

    with pytest.raises(SystemExit):
        DAVApp(Config())


async def test_dav_app_call_get_and_copy(dav_app: DAVApp) -> None:
    scope = get_scope("PUT", "/file.txt")
    _, response = await dav_app.handle(scope, BodyReceive(b"12345"), fake_send)
    assert response.status == 201

    # COPY goes through the full ASGI entry: __call__ picks the COPY/MOVE
    # log branch (which includes the destination) and sends via the sender
    scope = get_scope("COPY", "/file.txt", {"destination": "/file2.txt"})
    fake_send_channel = ASGIFakeSend()
    await dav_app(scope, BodyReceive(b""), fake_send_channel)

    # RFC 4918 9.8.4: 201 when the destination is new
    assert fake_send_channel.status == 201

    # a regular method picks the standard request log branch
    scope = get_scope("GET", "/file.txt")
    fake_send_channel = ASGIFakeSend()
    await dav_app(scope, BodyReceive(b""), fake_send_channel)

    assert fake_send_channel.status == 200
    assert fake_send_channel.bodys == [b"12345"]
    headers = dict(fake_send_channel.headers)
    assert CSP_HEADER not in headers
    assert NOSNIFF_HEADER not in headers


async def test_handle_wrong_credentials_401(dav_app: DAVApp) -> None:
    # auth failure short-circuits the request before routing
    scope = get_scope(
        "GET", "/", {"authorization": "Basic d3Jvbmc6d3Jvbmc="}  # wrong:wrong
    )
    _, response = await dav_app.handle(scope, BodyReceive(b""), fake_send)

    assert response.status == 401
    assert b"WWW-Authenticate" in response.headers


async def test_handle_admin_root_page(dav_app: DAVApp) -> None:
    scope = get_scope("GET", "/_")
    _, response = await dav_app.handle(scope, BodyReceive(b""), fake_send)

    assert response.status == 200
    content = await get_response_content(response)
    assert b"/_/admin/logging" in content


@pytest.mark.parametrize("path", [ADMIN_ROOT_PATH, ADMIN_LOGGING_PATH])
async def test_admin_pages_emit_security_headers(
    admin_dav_app: DAVApp, path: str
) -> None:
    scope = get_scope("GET", path)
    send_channel = ASGIFakeSend()

    await admin_dav_app(scope, BodyReceive(b""), send_channel)

    headers = dict(send_channel.headers)
    assert send_channel.status == 200
    assert headers[CONTENT_TYPE_HEADER] == HTML_CONTENT_TYPE
    assert headers[CSP_HEADER] == CSP_VALUE
    assert headers[NOSNIFF_HEADER] == NOSNIFF_VALUE


async def test_admin_logging_page_escapes_log_messages(admin_dav_app: DAVApp) -> None:
    scope = get_scope("GET", ADMIN_LOGGING_PATH)
    send_channel = ASGIFakeSend()

    with patch(
        "asgi_webdav.web_page.get_recent_log_messages", return_value=[XSS_PAYLOAD]
    ):
        await admin_dav_app(scope, BodyReceive(b""), send_channel)

    body = b"".join(send_channel.bodys).decode("utf-8")
    assert XSS_ESCAPED_PAYLOAD in body
    assert XSS_PAYLOAD not in body


async def test_admin_logging_page_requires_admin(dav_app: DAVApp) -> None:
    scope = get_scope("GET", ADMIN_LOGGING_PATH)
    send_channel = ASGIFakeSend()

    await dav_app(scope, BodyReceive(b""), send_channel)

    headers = dict(send_channel.headers)
    assert send_channel.status == 403
    assert headers[CSP_HEADER] == CSP_VALUE
    assert headers[NOSNIFF_HEADER] == NOSNIFF_VALUE


async def test_admin_logging_page_empty_when_admin_log_disabled(
    restore_managed_logging: None,
) -> None:
    config = generate_config_from_dict(ADMIN_CONFIG_OBJECT)
    configure_logging(config)
    app = DAVApp(config)
    logging.getLogger("asgi_webdav").info(ADMIN_LOG_MESSAGE)
    scope = get_scope("GET", ADMIN_LOGGING_PATH)
    send_channel = ASGIFakeSend()

    await app(scope, BodyReceive(b""), send_channel)

    body = b"".join(send_channel.bodys).decode("utf-8")
    assert send_channel.status == 200
    assert ADMIN_LOG_MESSAGE not in body


async def test_admin_logging_page_shows_captured_logs_when_admin_log_enabled(
    restore_managed_logging: None,
) -> None:
    config = generate_config_from_dict(
        ADMIN_CONFIG_OBJECT | {"logging": {"admin_log": True}}
    )
    configure_logging(config)
    app = DAVApp(config)
    logging.getLogger("asgi_webdav").info(ADMIN_LOG_MESSAGE)
    scope = get_scope("GET", ADMIN_LOGGING_PATH)
    send_channel = ASGIFakeSend()

    await app(scope, BodyReceive(b""), send_channel)

    body = b"".join(send_channel.bodys).decode("utf-8")
    assert send_channel.status == 200
    assert ADMIN_LOG_MESSAGE in body


async def test_access_log_enabled_by_default() -> None:
    app = DAVApp(generate_config_from_dict(CONFIG_OBJECT))
    scope = get_scope("OPTIONS", "/")

    with patch("asgi_webdav.server.logger.info") as log_info:
        await app(scope, BodyReceive(b""), ASGIFakeSend())

    assert log_info.called


@pytest.mark.parametrize(
    "logging_config",
    [
        {"access_log": False},
        {"enable": False, "access_log": True},
    ],
)
async def test_access_log_disabled(logging_config: dict[str, Any]) -> None:
    app = DAVApp(generate_config_from_dict(CONFIG_OBJECT | {"logging": logging_config}))
    scope = get_scope("OPTIONS", "/")

    with patch("asgi_webdav.server.logger.info") as log_info:
        await app(scope, BodyReceive(b""), ASGIFakeSend())

    assert not log_info.called


def test_get_asgi_app_logging_enable_false(
    clean_env: None, restore_managed_logging: None
) -> None:
    app = get_asgi_app(
        AppEntryParameters(),
        config_obj=CONFIG_OBJECT | {"logging": {"enable": False}},
    )

    assert isinstance(app, CompressionLifespanWrapper)
    for name in MANAGED_LOGGER_NAMES:
        logger = logging.getLogger(name)
        assert logger.level == logging.CRITICAL + 1
        assert logger.handlers == []


def test_get_asgi_app_logging_debug(
    clean_env: None, restore_managed_logging: None
) -> None:
    with patch("asgi_webdav.server.logger.debug") as debug:
        get_asgi_app(
            AppEntryParameters(),
            config_obj=CONFIG_OBJECT | {"logging": {"level": "DEBUG"}},
        )

    assert logging.getLogger("asgi_webdav").level == logging.DEBUG
    assert debug.called


async def test_missing_credentials_401_has_no_admin_security_headers(
    dav_app: DAVApp,
) -> None:
    scope = create_asgiref_http_scope_object(
        method="GET",
        path=ADMIN_LOGGING_PATH,
        headers={"user-agent": CLIENT_UA_FIREFOX},
    )
    send_channel = ASGIFakeSend()

    await dav_app(scope, BodyReceive(b""), send_channel)

    headers = dict(send_channel.headers)
    assert send_channel.status == 401
    assert b"www-authenticate" in headers
    assert CSP_HEADER not in headers
    assert NOSNIFF_HEADER not in headers


async def test_handle_distribute_provider_init_failed_system_exit(
    dav_app: DAVApp, mocker: MockerFixture
) -> None:
    mocker.patch.object(
        dav_app.web_dav,
        "distribute",
        side_effect=DAVExceptionProviderInitFailed("mock init failed"),
    )

    scope = get_scope("GET", "/")
    with pytest.raises(SystemExit):
        await dav_app.handle(scope, BodyReceive(b""), fake_send)


async def test_handle_browser_401_returns_login_form() -> None:
    config = generate_config_from_dict(
        {
            "account_mapping": [
                {"username": USERNAME, "password": PASSWORD, "permissions": ["+"]},
                {
                    "username": "anonymous",
                    "password": "",
                    "permissions": ["+^/pub/"],
                },
            ],
            "anonymous": {"enable": True},
            "provider_mapping": [
                {"prefix": "/", "uri": "memory:///"},
            ],
        }
    )
    dav_app = DAVApp(config)

    # no authorization header + restricted anonymous user + browser UA:
    # distribute answers 401, handle() converts it to the login form page
    scope = create_asgiref_http_scope_object(
        method="GET",
        path="/pub",
        headers={"user-agent": CLIENT_UA_FIREFOX},
    )
    _, response = await dav_app.handle(scope, BodyReceive(b""), fake_send)

    assert response.status == 401
    assert b"WWW-Authenticate" in response.headers
    content = await get_response_content(response)
    assert b"401" in content


# --- get_asgi_app


def test_get_asgi_app_from_config_file(clean_env: None, tmp_path: Path) -> None:
    config_file = tmp_path / "server.json"
    config_file.write_text(json.dumps(CONFIG_OBJECT), encoding="utf-8")

    aep = AppEntryParameters(config_file=str(config_file))
    app: Any = get_asgi_app(aep=aep)

    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, ASGIMiddlewareStaticFile)
    assert isinstance(app.app, DAVApp)
    assert app.app.config.provider_mapping[0].prefix == "/"


def test_get_asgi_app_from_missing_config_file(clean_env: None, tmp_path: Path) -> None:
    aep = AppEntryParameters(config_file=str(tmp_path / "missing.json"))
    app: Any = get_asgi_app(aep=aep)

    # the config file can not be loaded => fall back to the default config
    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, ASGIMiddlewareStaticFile)
    assert isinstance(app.app, DAVApp)


def test_get_asgi_app_default_config(clean_env: None) -> None:
    app: Any = get_asgi_app(aep=AppEntryParameters())

    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, ASGIMiddlewareStaticFile)
    assert isinstance(app.app, DAVApp)


def get_static_root_paths(app: ASGIMiddlewareStaticFile) -> list[Path]:
    return [path.path for path in app.static_root_paths]


def test_get_asgi_app_with_template_dir(clean_env: None, tmp_path: Path) -> None:
    app: Any = get_asgi_app(
        aep=AppEntryParameters(),
        config_obj={
            "template_dir": str(tmp_path),
            "provider_mapping": [],
        },
    )

    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, ASGIMiddlewareStaticFile)
    assert isinstance(app.app, DAVApp)
    assert app.app.template_loader.static_root_paths == [
        tmp_path,
        _BUNDLED_TEMPLATES_DIR,
    ]
    assert get_static_root_paths(app) == [
        tmp_path.resolve(),
        _BUNDLED_TEMPLATES_DIR.resolve(),
    ]


def test_get_asgi_app_empty_template_dir_never_exposes_cwd(
    clean_env: None, tmp_path: Path
) -> None:
    app: Any = get_asgi_app(
        aep=AppEntryParameters(),
        config_obj={
            "template_dir": "   ",
            "provider_mapping": [],
        },
    )

    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, ASGIMiddlewareStaticFile)
    assert isinstance(app.app, DAVApp)
    assert app.app.template_loader.static_root_paths == [_BUNDLED_TEMPLATES_DIR]
    assert get_static_root_paths(app) == [_BUNDLED_TEMPLATES_DIR.resolve()]
    assert tmp_path.resolve() not in get_static_root_paths(app)


def test_get_asgi_app_invalid_template_fallback_uses_bundled(
    clean_env: None, tmp_path: Path
) -> None:
    custom_template = tmp_path / "dir_browser" / "index.html"
    custom_template.parent.mkdir()
    custom_template.write_text("{% if", encoding="utf-8")

    app: Any = get_asgi_app(
        aep=AppEntryParameters(),
        config_obj={
            "template_dir": str(tmp_path),
            "template_failure_policy": "fallback",
            "provider_mapping": [],
        },
    )

    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, ASGIMiddlewareStaticFile)
    assert isinstance(app.app, DAVApp)
    assert app.app.template_loader.static_root_paths == [_BUNDLED_TEMPLATES_DIR]
    assert get_static_root_paths(app) == [_BUNDLED_TEMPLATES_DIR.resolve()]


def test_get_asgi_app_invalid_template_stop_policy_exits(
    clean_env: None, tmp_path: Path
) -> None:
    custom_template = tmp_path / "dir_browser" / "index.html"
    custom_template.parent.mkdir()
    custom_template.write_text("{% if", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        get_asgi_app(
            aep=AppEntryParameters(),
            config_obj={
                "template_dir": str(tmp_path),
                "template_failure_policy": "stop",
                "provider_mapping": [],
            },
        )

    assert exc_info.value.code == 1


def test_get_asgi_app_invalid_failure_policy_from_config_obj_exits(
    clean_env: None,
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        get_asgi_app(
            aep=AppEntryParameters(),
            config_obj={
                "template_failure_policy": "stpo",
                "provider_mapping": [],
            },
        )

    assert exc_info.value.code == 1


def test_get_asgi_app_invalid_failure_policy_from_config_file_exits(
    clean_env: None, tmp_path: Path
) -> None:
    config_file = tmp_path / "webdav.json"
    config_file.write_text(
        json.dumps({"template_failure_policy": "stpo", "provider_mapping": []}),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_info:
        get_asgi_app(aep=AppEntryParameters(config_file=str(config_file)))

    assert exc_info.value.code == 1


def test_get_asgi_app_invalid_failure_policy_from_env_exits(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEBDAV_TEMPLATE_FAILURE_POLICY", "stpo")

    with pytest.raises(SystemExit) as exc_info:
        get_asgi_app(aep=AppEntryParameters(), config_obj={"provider_mapping": []})

    assert exc_info.value.code == 1


def test_get_asgi_app_with_config_obj(clean_env: None) -> None:
    app: Any = get_asgi_app(aep=AppEntryParameters(), config_obj=CONFIG_OBJECT)

    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, ASGIMiddlewareStaticFile)
    assert isinstance(app.app, DAVApp)
    assert app.app.config.provider_mapping[0].prefix == "/"


def test_get_asgi_app_with_cors(clean_env: None) -> None:
    config_obj = CONFIG_OBJECT | {"cors": {"enable": True}}
    app: Any = get_asgi_app(aep=AppEntryParameters(), config_obj=config_obj)

    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, ASGIMiddlewareCORS)
    assert isinstance(app.app, ASGIMiddlewareStaticFile)
    assert isinstance(app.app.app, DAVApp)


def test_get_asgi_app_with_sentry(clean_env: None, mocker: MockerFixture) -> None:
    pytest.importorskip("sentry_sdk")
    from sentry_sdk.integrations.asgi import SentryAsgiMiddleware

    init_mock = mocker.patch("sentry_sdk.init")

    config_obj = CONFIG_OBJECT | {"sentry_dsn": "https://public@example.com/1"}
    app: Any = get_asgi_app(aep=AppEntryParameters(), config_obj=config_obj)

    init_mock.assert_called_once()
    assert init_mock.call_args.kwargs["dsn"] == "https://public@example.com/1"
    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, SentryAsgiMiddleware)


def test_get_asgi_app_sentry_import_error(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # simulate: sentry_sdk is not installed
    monkeypatch.setitem(sys.modules, "sentry_sdk", None)

    config_obj = CONFIG_OBJECT | {"sentry_dsn": "https://public@example.com/1"}
    app: Any = get_asgi_app(aep=AppEntryParameters(), config_obj=config_obj)

    # the import failure is swallowed, the app keeps working without sentry
    assert isinstance(app, CompressionLifespanWrapper)
    app = app.app
    assert isinstance(app, ASGIMiddlewareStaticFile)
    assert isinstance(app.app, DAVApp)


async def test_compression_lifespan_wrapper_logs_runtime_on_startup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = generate_config_from_dict({"compression": {"enable": False}})
    forwarded: list[str] = []

    async def fake_app(scope: Any, receive: Any, send: Any) -> None:
        forwarded.append(scope["type"])

    wrapper = CompressionLifespanWrapper(fake_app, config)
    caplog.set_level(logging.INFO, logger="asgi_webdav.runtime")
    messages = iter(
        [
            {"type": "lifespan.startup"},
            {"type": "lifespan.shutdown"},
        ]
    )

    async def receive() -> Any:
        return next(messages)

    async def send(message: Any) -> None:
        pass

    await wrapper(cast(Any, {"type": "lifespan"}), receive, send)
    runtime_logs = [
        record.getMessage()
        for record in caplog.records
        if RUNTIME_LOG_PREFIX in record.getMessage()
    ]
    assert len(runtime_logs) == 1
    assert forwarded == []


async def test_compression_lifespan_wrapper_logs_runtime_once_on_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = generate_config_from_dict({"compression": {"enable": False}})
    forwarded: list[str] = []

    async def fake_app(scope: Any, receive: Any, send: Any) -> None:
        forwarded.append(scope["type"])

    async def receive() -> Any:
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        pass

    wrapper = CompressionLifespanWrapper(fake_app, config)
    caplog.set_level(logging.INFO, logger="asgi_webdav.runtime")
    await wrapper(cast(Any, {"type": "http"}), receive, send)
    await wrapper(cast(Any, {"type": "http"}), receive, send)
    runtime_logs = [
        record.getMessage()
        for record in caplog.records
        if RUNTIME_LOG_PREFIX in record.getMessage()
    ]
    assert len(runtime_logs) == 1
    assert forwarded == ["http", "http"]


# --- convert_aep_to_uvicorn_kwargs


def test_convert_aep_to_uvicorn_kwargs_dev_mode() -> None:
    aep = AppEntryParameters(
        bind_host="127.0.0.1",
        bind_port=8888,
        dev_mode=DevMode.DEV,
    )
    kwargs = convert_aep_to_uvicorn_kwargs(aep)

    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8888
    assert kwargs["use_colors"] is True
    assert kwargs["lifespan"] == "auto"
    assert kwargs["log_level"] == "warning"
    assert kwargs["access_log"] is False
    assert kwargs["forwarded_allow_ips"] == "*"
    assert kwargs["app"] == "asgi_webdav.dev.dev:app"
    assert kwargs["reload"] is True
    package_path = Path(asgi_webdav.__file__)
    assert kwargs["reload_dirs"] == [package_path.parent.as_posix()]


def test_convert_aep_to_uvicorn_kwargs_production(clean_env: None) -> None:
    aep = AppEntryParameters(bind_host="0.0.0.0", bind_port=8000)
    kwargs = convert_aep_to_uvicorn_kwargs(aep)

    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 8000
    assert kwargs["use_colors"] is True
    assert kwargs["lifespan"] == "auto"
    assert kwargs["log_level"] == "warning"
    assert kwargs["access_log"] is False
    assert kwargs["forwarded_allow_ips"] == "*"
    assert isinstance(kwargs["app"], CompressionLifespanWrapper)
    assert isinstance(kwargs["app"].app, ASGIMiddlewareStaticFile)
