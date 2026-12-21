import builtins
import hashlib
import logging
import re
import subprocess
import sys
import time
from base64 import b64encode
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from icecream import ic

import asgi_webdav.auth as auth_module
from asgi_webdav.auth import (
    DIGEST_NONCE_TTL_SECONDS,
    DAVAuth,
    DAVPassword,
    DAVPasswordType,
    DigestNonceStatus,
    HTTPBasicAuth,
    HTTPDigestAuth,
)
from asgi_webdav.cache import DAVCacheType
from asgi_webdav.config import Config, generate_config_from_dict
from asgi_webdav.constants import DAVPath, DAVUser
from asgi_webdav.request import DAVRequest
from asgi_webdav.template import TemplateLoader

from .kits.asgi import (
    ASGITestClient,
    create_dav_request_object,
    get_webdav_app,
    parse_digest_challenge,
)

USERNAME = "username"
PASSWORD = "password"
REALM = "ASGI-WebDAV"
USERNAME_HASHLIB = "user-hashlib"
PASSWORD_HASHLIB = "<hashlib>:sha256:salt:291e247d155354e48fec2b579637782446821935fc96a5a08a0b7885179c408b"
USERNAME_DIGEST = "user-digest"
PASSWORD_DIGEST = "<digest>:ASGI-WebDAV:c1d34f1e0f457c4de05b7468d5165567"
USERNAME_LDAP = "user-ldap"
PASSWORD_LDAP = "<ldap>#1#ldaps://example.com#SIMPLE#uid=user,dc=example,dc=com"
USERNAME_ANONYMOUS_USER = "anonymous"
PASSWORD_ANONYMOUS_USER = ""
PASSWORD_NON_ASCII = "pässwörd-password"
TEST_SECRET = "test-secret"
UNKNOWN_PASSWORD_SECRET = "s3cr3t-value"
UNKNOWN_USERNAME = "unknown-user"
WRONG_PASSWORD = "wrong"
WRONG_REALM = "OtherRealm"
WRONG_OPAQUE = "BADOPAQUE"
ATTACKER_NONCE = "attacker-chosen-nonce"
NON_ASCII_RESPONSE = "é"
USER_HA1 = hashlib.md5(f"{USERNAME}:{REALM}:{PASSWORD}".encode()).hexdigest()

INVALID_PASSWORD_FORMAT_USER_1 = "invalid-user-1"
INVALID_PASSWORD_FORMAT_USER_2 = "invalid-user-2"
INVALID_PASSWORD_FORMAT_1 = "<invalid>:sha256:salt:291e247d155354e48fec2b579637782446821935fc96a5a08a0b7885179c408b"
INVALID_PASSWORD_FORMAT_2 = "<hashlib>::sha256:salt:291e247d155354e48fec2b579637782446821935fc96a5a08a0b7885179c408b"

BASIC_AUTHORIZATION = "Basic " + b64encode(f"{USERNAME}:{PASSWORD}".encode()).decode()
BASIC_AUTHORIZATION_ANONYMOUS = (
    "Basic "
    + b64encode(
        f"{USERNAME_ANONYMOUS_USER}:{PASSWORD_ANONYMOUS_USER}".encode()
    ).decode()
)
BASIC_AUTHORIZATION_BAD_1 = "Basic bad basic_authorization"
BASIC_AUTHORIZATION_BAD_2 = "Basic " + b64encode(b"username-password").decode()
BASIC_AUTHORIZATION_BAD_3 = "BasicAAAAA"
BASIC_AUTHORIZATION_CONFIG_DATA = {
    "account_mapping": [
        {"username": USERNAME, "password": PASSWORD, "permissions": ["+^/$"]},
        {
            "username": INVALID_PASSWORD_FORMAT_USER_1,
            "password": INVALID_PASSWORD_FORMAT_1,
            "permissions": ["+^/$"],
        },
        {
            "username": INVALID_PASSWORD_FORMAT_USER_2,
            "password": INVALID_PASSWORD_FORMAT_2,
            "permissions": ["+^/$"],
        },
        {
            "username": USERNAME_HASHLIB,
            "password": PASSWORD_HASHLIB,
            "permissions": ["+^/$"],
        },
        {
            "username": USERNAME_DIGEST,
            "password": PASSWORD_DIGEST,
            "permissions": ["+^/$"],
        },
        {
            "username": USERNAME_LDAP,
            "password": PASSWORD_LDAP,
            "permissions": ["+^/$"],
        },
    ],
    "provider_mapping": [
        {
            "prefix": "/",
            "uri": "memory:///",
        },
    ],
}


BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER = {
    "anonymous": {
        "enable": True,
        "user": {
            "username": USERNAME_ANONYMOUS_USER,
            "password": PASSWORD_ANONYMOUS_USER,
            "permissions": ["+^/$"],
        },
    },
    "provider_mapping": [
        {
            "prefix": "/",
            "uri": "memory:///",
        },
    ],
}
BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER_DEFAULT = {
    "anonymous": {
        "enable": True,
    },
    "provider_mapping": [
        {
            "prefix": "/",
            "uri": "memory:///",
        },
    ],
}
BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER_DISABLE = {
    "anonymous": {
        "enable": False,
    },
    "provider_mapping": [
        {
            "prefix": "/",
            "uri": "memory:///",
        },
    ],
}
BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER_ALLOW_MISSING_AUTH_HEADER_FALSE = {
    "anonymous": {
        "enable": True,
        "allow_missing_auth_header": False,
    },
    "provider_mapping": [
        {
            "prefix": "/",
            "uri": "memory:///",
        },
    ],
}


def test_dev_password_class() -> None:
    pw_obj = DAVPassword("password")
    assert pw_obj.type == DAVPasswordType.RAW

    # invalid format in Config
    pw_obj = DAVPassword(INVALID_PASSWORD_FORMAT_1)
    assert pw_obj.type == DAVPasswordType.INVALID

    pw_obj = DAVPassword(INVALID_PASSWORD_FORMAT_2)
    assert pw_obj.type == DAVPasswordType.INVALID

    # hashlib
    pw_obj = DAVPassword(
        "<hashlib>:sha256:salt:291e247d155354e48fec2b579637782446821935fc96a5a08a0b7885179c408b"
    )
    assert pw_obj.type == DAVPasswordType.HASHLIB

    valid, message = pw_obj.check_hashlib_password("password")
    assert valid

    valid, message = pw_obj.check_hashlib_password("bad-password")
    assert not valid

    pw_obj = DAVPassword(
        "<hashlib>:sha256-bad:salt:291e247d155354e48fec2b579637782446821935fc96a5a08a0b7885179c408b"
    )
    valid, message = pw_obj.check_hashlib_password("password")
    assert not valid

    # digest
    pw_obj = DAVPassword("<digest>:ASGI-WebDAV:f73de4cba3dd4ea2acb0228b90f3f4f9")
    assert pw_obj.type == DAVPasswordType.DIGEST

    valid, message = pw_obj.check_digest_password("username", "password")
    assert valid

    valid, message = pw_obj.check_digest_password("username", "bad-password")
    assert not valid

    # ldap
    pw_obj = DAVPassword(
        "<ldap>#1#ldaps://rexzhang.myds.me#SIMPLE#"
        "uid=user-ldap,cn=users,dc=rexzhang,dc=myds,dc=me"
    )
    assert pw_obj.type == DAVPasswordType.LDAP

    # ldap fallback
    pw_obj = DAVPassword(
        "<ldap>#2#ldaps://your.domain.com#cert_policy=try#uid={username},cn=users,dc=domain,dc=tld"
    )
    assert pw_obj.type == DAVPasswordType.LDAP


def test_auth_import_does_not_load_bonsai() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    code = (
        "import sys; import asgi_webdav.auth as auth; "
        "print('bonsai' in sys.modules, "
        "'LDAPClient' in auth.__dict__, "
        "'__all__' in auth.__dict__, "
        "callable(auth.__dict__.get('__getattr__')))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "False False False True"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ldap_password",
    [
        "<ldap>#1#ldaps://example.com#SIMPLE#uid=user,dc=example,dc=com",
        "<ldap>#2#ldaps://example.com#cert_policy=try#uid={username},dc=example,dc=com",
    ],
)
async def test_ldap_authentication_reports_missing_bonsai(
    monkeypatch: pytest.MonkeyPatch, ldap_password: str
) -> None:
    class _MissingBonsai:
        def __getattr__(self, name: str) -> Any:
            raise ImportError(name)

    monkeypatch.setattr(auth_module, "_bonsai", _MissingBonsai())
    pw_obj = DAVPassword(ldap_password)
    valid, message = await pw_obj.check_ldap_password("user", PASSWORD)
    assert not valid
    assert message == "Please install LDAP module: pip install -U ASGIWebDAV[ldap]"


async def _test_basic_authentication_basic(config_object: dict[str, Any]) -> None:
    client = ASGITestClient(get_webdav_app(config_object=config_object))

    headers: dict[bytes, bytes] = {}
    response = await client.get("/", headers=headers)
    assert response.status_code == 401

    headers = {b"authorization": BASIC_AUTHORIZATION_BAD_1.encode("utf-8")}
    response = await client.get("/", headers=headers)
    assert response.status_code == 401

    headers = {b"authorization": BASIC_AUTHORIZATION_BAD_2.encode("utf-8")}
    response = await client.get("/", headers=headers)
    assert response.status_code == 401

    headers = {b"authorization": BASIC_AUTHORIZATION_BAD_3.encode("utf-8")}
    response = await client.get("/", headers=headers)
    assert response.status_code == 401

    response = await client.get(
        "/",
        headers=client.create_basic_authorization_headers(
            INVALID_PASSWORD_FORMAT_USER_1, PASSWORD
        ),
    )
    assert response.status_code == 401

    response = await client.get(
        "/",
        headers=client.create_basic_authorization_headers(
            INVALID_PASSWORD_FORMAT_USER_2, PASSWORD
        ),
    )
    assert response.status_code == 401

    response = await client.get(
        "/", headers=client.create_basic_authorization_headers("missed-user", PASSWORD)
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_basic_authentication_basic() -> None:
    config_obj_cache_memory = BASIC_AUTHORIZATION_CONFIG_DATA
    config_obj_cache_bypass = deepcopy(BASIC_AUTHORIZATION_CONFIG_DATA)
    config_obj_cache_bypass.update({"http_basic_auth": {"cache_type": "bypass"}})

    cases: list[tuple[dict[str, Any], DAVCacheType]] = [
        (config_obj_cache_bypass, DAVCacheType.BYPASS),
        (config_obj_cache_memory, DAVCacheType.MEMORY),
    ]
    for config_object, cache_type in cases:
        print(cache_type)
        await _test_basic_authentication_basic(config_object)


@pytest.mark.asyncio
async def test_basic_authentication_raw() -> None:
    client = ASGITestClient(
        get_webdav_app(config_object=BASIC_AUTHORIZATION_CONFIG_DATA)
    )

    response = await client.get(
        "/", headers=client.create_basic_authorization_headers(USERNAME, PASSWORD)
    )
    assert response.status_code == 200

    response = await client.get(
        "/", headers=client.create_basic_authorization_headers(USERNAME, "bad-password")
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_basic_authentication_hashlib() -> None:
    client = ASGITestClient(
        get_webdav_app(config_object=BASIC_AUTHORIZATION_CONFIG_DATA)
    )

    response = await client.get(
        "/",
        headers=client.create_basic_authorization_headers(USERNAME_HASHLIB, PASSWORD),
    )
    assert response.status_code == 200

    response = await client.get(
        "/",
        headers=client.create_basic_authorization_headers(
            USERNAME_HASHLIB, "bad-password"
        ),
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_basic_authentication_digest() -> None:
    client = ASGITestClient(
        get_webdav_app(config_object=BASIC_AUTHORIZATION_CONFIG_DATA)
    )

    response = await client.get(
        "/",
        headers=client.create_basic_authorization_headers(USERNAME_DIGEST, PASSWORD),
    )
    assert response.status_code == 200

    response = await client.get(
        "/",
        headers=client.create_basic_authorization_headers(
            USERNAME_DIGEST, "bad-password"
        ),
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_basic_authentication_anonymous_user() -> None:
    # anonymous user, default enable
    client = ASGITestClient(
        get_webdav_app(config_object=BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER)
    )

    response = await client.get(
        "/", headers={b"authorization": BASIC_AUTHORIZATION_ANONYMOUS.encode("utf-8")}
    )
    assert response.status_code == 200

    response = await client.get(
        "/",
    )
    assert response.status_code == 200

    response = await client.get(
        "/no_permission",
        headers={b"authorization": BASIC_AUTHORIZATION_ANONYMOUS.encode("utf-8")},
    )
    assert response.status_code == 401

    response = await client.get(
        "/no_permission",
    )
    assert response.status_code == 401

    # anonymous user, disable allow_missing_auth_header
    client = ASGITestClient(
        get_webdav_app(
            config_object=BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER_ALLOW_MISSING_AUTH_HEADER_FALSE
        )
    )
    response = await client.get(
        "/", headers={b"authorization": BASIC_AUTHORIZATION_ANONYMOUS.encode("utf-8")}
    )
    assert response.status_code == 200

    response = await client.get(
        "/",
    )
    assert response.status_code == 401

    # anonymous user disable
    client = ASGITestClient(
        get_webdav_app(
            config_object=BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER_DISABLE
        )
    )

    response = await client.get(
        "/", headers={b"authorization": BASIC_AUTHORIZATION_ANONYMOUS.encode("utf-8")}
    )
    assert response.status_code == 401

    response = await client.get(
        "/",
    )
    assert response.status_code == 401


def test_dav_user_check_paths_permission() -> None:
    username = USERNAME
    password = PASSWORD
    admin = False

    # "+"
    permissions = ["+^/aa"]
    dav_user = DAVUser(username, password, permissions, admin)
    assert not dav_user.check_paths_permission([DAVPath("/a")])
    assert dav_user.check_paths_permission([DAVPath("/aa")])
    assert dav_user.check_paths_permission([DAVPath("/aaa")])

    permissions = ["+^/bbb"]
    dav_user = DAVUser(username, password, permissions, admin)
    assert not dav_user.check_paths_permission(
        [DAVPath("/aaa")],
    )

    # "-"
    permissions = ["-^/aaa"]
    dav_user = DAVUser(username, password, permissions, admin)
    assert not dav_user.check_paths_permission(
        [DAVPath("/aaa")],
    )

    # "$"
    permissions = ["+^/a$"]
    dav_user = DAVUser(username, password, permissions, admin)
    assert dav_user.check_paths_permission(
        [DAVPath("/a")],
    )
    assert not dav_user.check_paths_permission(
        [DAVPath("/ab")],
    )
    assert not dav_user.check_paths_permission(
        [DAVPath("/a/b")],
    )

    # multi-rules
    permissions = ["+^/a$", "+^/a/b"]
    dav_user = DAVUser(username, password, permissions, admin)
    assert dav_user.check_paths_permission(
        [DAVPath("/a")],
    )
    assert dav_user.check_paths_permission(
        [DAVPath("/a/b")],
    )

    permissions = ["+^/a$", "+^/a/b", "-^/a/b/c"]
    dav_user = DAVUser(username, password, permissions, admin)
    assert dav_user.check_paths_permission(
        [DAVPath("/a")],
    )
    assert dav_user.check_paths_permission(
        [DAVPath("/a/b")],
    )
    assert not dav_user.check_paths_permission(
        [DAVPath("/a/b/c")],
    )

    permissions = ["+^/a$", "+^/a/b1", "-^/a/b2"]
    dav_user = DAVUser(username, password, permissions, admin)
    assert dav_user.check_paths_permission(
        [DAVPath("/a")],
    )
    assert dav_user.check_paths_permission(
        [DAVPath("/a/b1")],
    )
    assert not dav_user.check_paths_permission(
        [DAVPath("/a/b2")],
    )


def get_dav_request(
    extra_headers: dict[str, str] | dict[bytes, bytes],
    *,
    method: str = "GET",
    path: str = "/",
    raw_path: bytes = b"",
    query_string: bytes = b"",
) -> DAVRequest:
    # normalize to bytes: the scope layer expects byte header pairs
    normalized: dict[bytes, bytes] = {
        (k.encode() if isinstance(k, str) else k): (
            v.encode() if isinstance(v, str) else v
        )
        for k, v in extra_headers.items()
    }
    headers: dict[bytes, bytes] = {
        b"user-agent": b"litmus/0.13 neon/0.31.2",
        **normalized,
    }
    return create_dav_request_object(
        method=method,
        path=path,
        headers=headers,
        raw_path=raw_path,
        query_string=query_string,
    )


def build_ha2(method: str, uri: str) -> str:
    return hashlib.md5(f"{method}:{uri}".encode()).hexdigest()


def build_digest_header(
    *,
    username: str,
    ha1: str,
    nonce: str,
    realm: str = REALM,
    uri: str = "/",
    method: str = "GET",
    nc: str = "00000001",
    cnonce: str = "0a4f113b",
    qop: str = "auth",
    opaque: str | None = None,
    algorithm: str | None = "MD5",
    response_override: str | None = None,
) -> dict[bytes, bytes]:
    ha2 = build_ha2(method, uri)
    if response_override is not None:
        response = response_override
    elif qop == "auth":
        response = hashlib.md5(
            f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}".encode()
        ).hexdigest()
    else:
        response = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()

    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
        f'response="{response}"',
    ]
    if algorithm is not None:
        parts.append(f"algorithm={algorithm}")
    if opaque is not None:
        parts.append(f'opaque="{opaque}"')
    if qop == "auth":
        parts.extend([f'cnonce="{cnonce}"', f"nc={nc}", "qop=auth"])
    return {b"authorization": f"Digest {', '.join(parts)}".encode()}


def get_digest_nonce(dav_auth: DAVAuth) -> str:
    challenge = get_digest_challenge(dav_auth)
    return parse_digest_challenge(challenge)["nonce"]


async def get_response_digest_challenge(client: ASGITestClient) -> str:
    response = await client.get("/")
    assert response.status_code == 401
    challenge = response.headers[b"www-authenticate"].decode("utf-8")
    assert challenge.startswith("Digest")
    return challenge


@pytest.mark.asyncio
async def test_dav_auth_pick_out_user_anonymous_user() -> None:
    # anonymous user : ok
    config = generate_config_from_dict(
        BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER_DEFAULT, complete_config=True
    )
    dav_auth = DAVAuth(config, TemplateLoader())
    ic(config)
    ic(dav_auth.user_mapping)

    # --- anonymous user in auth header
    request = get_dav_request({"authorization": BASIC_AUTHORIZATION_ANONYMOUS})
    message = await dav_auth.pick_out_user(request)
    assert message is None
    assert request.user.username == USERNAME_ANONYMOUS_USER

    # --- no auth header
    request = get_dav_request({})
    message = await dav_auth.pick_out_user(request)
    assert message is None
    assert request.user.username == USERNAME_ANONYMOUS_USER

    # --- anonymous user not in auth header
    request = get_dav_request({"authorization": BASIC_AUTHORIZATION})
    message = await dav_auth.pick_out_user(request)
    assert message is not None

    # anonymous user : disable
    config = generate_config_from_dict(
        BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER_DISABLE, complete_config=True
    )
    dav_auth = DAVAuth(config, TemplateLoader())
    ic(config)
    ic(dav_auth.user_mapping)

    # --- anonymous user in auth header
    request = get_dav_request({"authorization": BASIC_AUTHORIZATION_ANONYMOUS})
    message = await dav_auth.pick_out_user(request)
    assert message is not None

    # --- no auth header
    request = get_dav_request({})
    message = await dav_auth.pick_out_user(request)
    assert message is not None

    # anonymous user: allow_missing_auth_header is False
    config = generate_config_from_dict(
        BASIC_AUTHORIZATION_CONFIG_DATA_FOR_ANONYMOUS_USER_ALLOW_MISSING_AUTH_HEADER_FALSE,
        complete_config=True,
    )
    dav_auth = DAVAuth(config, TemplateLoader())
    ic(config)
    ic(dav_auth.user_mapping)

    # --- anonymous user in auth header
    request = get_dav_request({"authorization": BASIC_AUTHORIZATION_ANONYMOUS})
    message = await dav_auth.pick_out_user(request)
    assert message is None
    assert request.user.username == USERNAME_ANONYMOUS_USER

    # --- no auth header
    request = get_dav_request({})
    message = await dav_auth.pick_out_user(request)
    assert message is not None


def test_dav_auth_create_response_401() -> None:
    request = get_dav_request({})
    test_response_message = "test response message"
    config = Config()

    # http_digest_auth.enable is True
    config.http_digest_auth.enable = True
    config.http_digest_auth.disable_rule = ""
    dav_auth = DAVAuth(config, TemplateLoader())
    response = dav_auth.create_response_401(request, test_response_message)
    ic(response)
    www_authenticate = response.headers.get(b"WWW-Authenticate")
    assert www_authenticate is not None
    assert www_authenticate.startswith(b"Digest")

    config.http_digest_auth.enable = True
    config.http_digest_auth.disable_rule = "no-match"
    dav_auth = DAVAuth(config, TemplateLoader())
    response = dav_auth.create_response_401(request, test_response_message)
    ic(response)
    www_authenticate = response.headers.get(b"WWW-Authenticate")
    assert www_authenticate is not None
    assert www_authenticate.startswith(b"Digest")

    config.http_digest_auth.enable = True
    config.http_digest_auth.disable_rule = "neon"
    dav_auth = DAVAuth(config, TemplateLoader())
    response = dav_auth.create_response_401(request, test_response_message)
    ic(response)
    www_authenticate = response.headers.get(b"WWW-Authenticate")
    assert www_authenticate is not None
    assert www_authenticate.startswith(b"Basic")

    # http_digest_auth.enable is False
    config.http_digest_auth.enable = False
    config.http_digest_auth.enable_rule = "neon"
    dav_auth = DAVAuth(config, TemplateLoader())
    response = dav_auth.create_response_401(request, test_response_message)
    ic(response)
    www_authenticate = response.headers.get(b"WWW-Authenticate")
    assert www_authenticate is not None
    assert www_authenticate.startswith(b"Digest")

    config.http_digest_auth.enable = False
    config.http_digest_auth.enable_rule = "no-match"
    dav_auth = DAVAuth(config, TemplateLoader())
    response = dav_auth.create_response_401(request, test_response_message)
    ic(response)
    www_authenticate = response.headers.get(b"WWW-Authenticate")
    assert www_authenticate is not None
    assert www_authenticate.startswith(b"Basic")

    config.http_digest_auth.enable = False
    config.http_digest_auth.enable_rule = ""
    dav_auth = DAVAuth(config, TemplateLoader())
    response = dav_auth.create_response_401(request, test_response_message)
    ic(response)
    www_authenticate = response.headers.get(b"WWW-Authenticate")
    assert www_authenticate is not None
    assert www_authenticate.startswith(b"Basic")


DIGEST_AUTHORIZATION_CONFIG_DATA = BASIC_AUTHORIZATION_CONFIG_DATA | {
    "http_digest_auth": {"enable": True}
}
# md5("user-digest:ASGI-WebDAV:password")
DIGEST_HA1_USER_DIGEST = "c1d34f1e0f457c4de05b7468d5165567"


def get_dav_auth_digest() -> DAVAuth:
    config = generate_config_from_dict(
        DIGEST_AUTHORIZATION_CONFIG_DATA, complete_config=True
    )
    return DAVAuth(config)


def get_digest_challenge(dav_auth: DAVAuth) -> str:
    return dav_auth.http_digest_auth.make_auth_challenge_string().decode("utf-8")


def test_http_digest_auth_challenge_format() -> None:
    challenge = HTTPDigestAuth(realm=REALM).make_auth_challenge_string().decode("utf-8")
    assert challenge.startswith("Digest ")

    params = parse_digest_challenge(challenge)
    assert params["realm"] == REALM
    assert params["qop"] == "auth"
    assert params["algorithm"] == "MD5"
    assert params["stale"] == "false"
    assert re.fullmatch(r"[0-9]+:[0-9a-f]{32}:[0-9a-f]{64}", params["nonce"])
    assert re.fullmatch(r"[0-9A-F]{32}", params["opaque"])

    # RFC 7616 3.3: algorithm and stale MUST be unquoted tokens
    assert "algorithm=MD5" in challenge
    assert 'algorithm="MD5"' not in challenge
    assert "stale=false" in challenge
    assert 'stale="false"' not in challenge

    stale_challenge = (
        HTTPDigestAuth(realm=REALM)
        .make_auth_challenge_string(stale=True)
        .decode("utf-8")
    )
    assert "stale=true" in stale_challenge
    assert 'stale="true"' not in stale_challenge


def test_http_digest_auth_authorization_parser() -> None:
    parser = HTTPDigestAuth.authorization_str_parser_to_data

    # neon 0.31.x style: algorithm/qop quoted, nc unquoted,
    # comma inside a quoted value
    data = parser(
        'username="u", realm="r", nonce="n", uri="/a,b.txt", '
        'algorithm="MD5", response="abc", opaque="o", '
        'cnonce="c", nc=00000001, qop="auth"'
    )
    assert data["uri"] == "/a,b.txt"
    assert data["algorithm"] == "MD5"
    assert data["qop"] == "auth"
    assert data["nc"] == "00000001"

    # backslash escaped characters inside quoted values
    data = parser('username="a\\"b\\\\c", response="x"')
    assert data["username"] == 'a"b\\c'
    assert data["response"] == "x"

    # RFC strict style: unquoted tokens
    data = parser('username="u", algorithm=MD5, qop=auth, nc=00000002')
    assert data["algorithm"] == "MD5"
    assert data["qop"] == "auth"
    assert data["nc"] == "00000002"

    # malformed segments are skipped without raising
    data = parser(',,,=x,username="u",response="r"')
    assert data == {"username": "u", "response": "r"}


@pytest.mark.asyncio
async def test_dav_auth_pick_out_user_digest_params() -> None:
    dav_auth = get_dav_auth_digest()
    challenge = get_digest_challenge(dav_auth)
    nonce = parse_digest_challenge(challenge)["nonce"]

    nc = "00000001"
    cnonce = "0a4f113b"
    ha1 = USER_HA1
    ha2 = build_ha2("GET", "/")
    response = hashlib.md5(
        f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}".encode()
    ).hexdigest()

    # --- minimal params: no algorithm/opaque (RFC 7616 3.4 optional)
    minimal = (
        f'Digest username="{USERNAME}", realm="ASGI-WebDAV", nonce="{nonce}", '
        f'uri="/", response="{response}", cnonce="{cnonce}", nc={nc}, qop=auth'
    )
    request = get_dav_request({"authorization": minimal})
    message = await dav_auth.pick_out_user(request)
    assert message is None
    assert request.user.username == USERNAME
    assert request.authorization_info

    # --- RFC 2069 legacy style: no qop/nc/cnonce
    response_2069 = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
    legacy = (
        f'Digest username="{USERNAME}", realm="ASGI-WebDAV", nonce="{nonce}", '
        f'uri="/", response="{response_2069}"'
    )
    request = get_dav_request({"authorization": legacy})
    message = await dav_auth.pick_out_user(request)
    assert message is None
    assert request.user.username == USERNAME

    # --- qop=auth but cnonce missing -> rejected
    missing_cnonce = (
        f'Digest username="{USERNAME}", realm="ASGI-WebDAV", nonce="{nonce}", '
        f'uri="/", response="{response}", nc={nc}, qop=auth'
    )
    request = get_dav_request({"authorization": missing_cnonce})
    message = await dav_auth.pick_out_user(request)
    assert message is not None

    # --- unsupported qop value -> rejected
    auth_int = (
        f'Digest username="{USERNAME}", realm="ASGI-WebDAV", nonce="{nonce}", '
        f'uri="/", response="{response}", cnonce="{cnonce}", nc={nc}, qop=auth-int'
    )
    request = get_dav_request({"authorization": auth_int})
    message = await dav_auth.pick_out_user(request)
    assert message is not None

    # --- wrong response -> rejected
    wrong_response = (
        f'Digest username="{USERNAME}", realm="ASGI-WebDAV", nonce="{nonce}", '
        f'uri="/", response="wrong", cnonce="{cnonce}", nc={nc}, qop=auth'
    )
    request = get_dav_request({"authorization": wrong_response})
    message = await dav_auth.pick_out_user(request)
    assert message is not None

    # --- neon-style header against a <digest> stored password account
    headers = ASGITestClient.create_digest_authorization_headers(
        "GET", "/", challenge, USERNAME_DIGEST, ha1=DIGEST_HA1_USER_DIGEST
    )
    request = get_dav_request(headers)
    message = await dav_auth.pick_out_user(request)
    assert message is None
    assert request.user.username == USERNAME_DIGEST


@pytest.mark.asyncio
async def test_dav_auth_digest_authentication_info_rspauth() -> None:
    # Regression test for the neon (WinSCP) incompatibility root cause:
    # rspauth MUST be computed from an empty-method HA2 (RFC 7616 3.5.2),
    # exactly as neon's verify_digest_response() verifies it.
    dav_auth = get_dav_auth_digest()
    challenge = get_digest_challenge(dav_auth)
    nonce = parse_digest_challenge(challenge)["nonce"]

    uri = "/file.txt"
    nc = "00000001"
    cnonce = "0a4f113b"
    headers = ASGITestClient.create_digest_authorization_headers(
        "GET", uri, challenge, USERNAME, password=PASSWORD, nc=nc, cnonce=cnonce
    )
    request = get_dav_request(headers, path=uri)
    message = await dav_auth.pick_out_user(request)
    assert message is None

    # RFC 7616 3.5: qop/nc unquoted, rspauth/cnonce quoted
    auth_info = request.authorization_info.decode("utf-8")
    assert "qop=auth" in auth_info
    assert 'qop="auth"' not in auth_info
    assert f"nc={nc}" in auth_info
    assert f'nc="{nc}"' not in auth_info

    data = HTTPDigestAuth.authorization_str_parser_to_data(auth_info)
    assert data["cnonce"] == cnonce

    ha1 = USER_HA1
    ha2_prime = build_ha2("", uri)
    expected_rspauth = hashlib.md5(
        f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2_prime}".encode()
    ).hexdigest()
    assert data["rspauth"] == expected_rspauth


@pytest.mark.asyncio
async def test_digest_authentication_end_to_end() -> None:
    client = ASGITestClient(
        get_webdav_app(config_object=DIGEST_AUTHORIZATION_CONFIG_DATA)
    )

    # no auth -> 401 with a Digest challenge
    challenge = await get_response_digest_challenge(client)

    # neon-style digest auth against a <digest> stored password account
    headers = ASGITestClient.create_digest_authorization_headers(
        "GET", "/", challenge, USERNAME_DIGEST, ha1=DIGEST_HA1_USER_DIGEST
    )
    response = await client.get("/", headers=headers)
    assert response.status_code == 200
    auth_info = response.headers[b"authentication-info"].decode("utf-8")
    assert "rspauth=" in auth_info

    # RAW password account
    challenge = await get_response_digest_challenge(client)
    headers = ASGITestClient.create_digest_authorization_headers(
        "GET", "/", challenge, USERNAME, password=PASSWORD
    )
    response = await client.get("/", headers=headers)
    assert response.status_code == 200

    # wrong password -> 401
    challenge = await get_response_digest_challenge(client)
    headers = ASGITestClient.create_digest_authorization_headers(
        "GET", "/", challenge, USERNAME, password=WRONG_PASSWORD
    )
    response = await client.get("/", headers=headers)
    assert response.status_code == 401

    # hashlib account with empty HA1 must not authenticate
    challenge = await get_response_digest_challenge(client)
    headers = ASGITestClient.create_digest_authorization_headers(
        "GET", "/", challenge, USERNAME_HASHLIB, ha1=""
    )
    response = await client.get("/", headers=headers)
    assert response.status_code == 401

    # LDAP account with empty HA1 must not authenticate
    challenge = await get_response_digest_challenge(client)
    headers = ASGITestClient.create_digest_authorization_headers(
        "GET", "/", challenge, USERNAME_LDAP, ha1=""
    )
    response = await client.get("/", headers=headers)
    assert response.status_code == 401

    # replaying a captured header for another path must fail
    challenge = await get_response_digest_challenge(client)
    headers = ASGITestClient.create_digest_authorization_headers(
        "GET", "/", challenge, USERNAME, password=PASSWORD
    )
    response = await client.get("/", headers=headers)
    assert response.status_code == 200
    response = await client.get("/other", headers=headers)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_digest_disabled_by_default_rejects_digest_and_keeps_basic() -> None:
    client = ASGITestClient(
        get_webdav_app(config_object=BASIC_AUTHORIZATION_CONFIG_DATA)
    )

    response = await client.get("/")
    assert response.status_code == 401
    challenge = response.headers[b"www-authenticate"].decode("utf-8")
    assert challenge.startswith("Basic")

    digest_challenge = (
        HTTPDigestAuth(realm=REALM).make_auth_challenge_string().decode("utf-8")
    )
    headers = ASGITestClient.create_digest_authorization_headers(
        "GET", "/", digest_challenge, USERNAME, password=PASSWORD
    )
    response = await client.get("/", headers=headers)
    assert response.status_code == 401

    basic_headers = {b"authorization": BASIC_AUTHORIZATION.encode("utf-8")}
    response = await client.get("/", headers=basic_headers)
    assert response.status_code == 200


def test_dav_password_unknown_type_and_log_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR, logger=auth_module.__name__):
        pw_obj = DAVPassword(f"<unknown>:{UNKNOWN_PASSWORD_SECRET}")
        invalid_pw_obj = DAVPassword(
            f"<hashlib>::sha256:salt:{UNKNOWN_PASSWORD_SECRET}"
        )

    assert pw_obj.type == DAVPasswordType.INVALID
    assert pw_obj.message
    assert invalid_pw_obj.type == DAVPasswordType.INVALID
    assert UNKNOWN_PASSWORD_SECRET not in caplog.text


def test_http_digest_auth_build_ha1_digest_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    digest_auth = HTTPDigestAuth(realm=REALM)
    raw_user = DAVUser(
        username=USERNAME,
        password=PASSWORD,
        permissions=["+^/$"],
        admin=False,
    )
    assert digest_auth.build_ha1_digest(raw_user) == USER_HA1

    digest_user = DAVUser(
        username=USERNAME_DIGEST,
        password=PASSWORD_DIGEST,
        permissions=["+^/$"],
        admin=False,
    )
    assert digest_auth.build_ha1_digest(digest_user) == DIGEST_HA1_USER_DIGEST

    unsupported_users = [
        DAVUser(
            username=USERNAME_HASHLIB,
            password=PASSWORD_HASHLIB,
            permissions=["+^/$"],
            admin=False,
        ),
        DAVUser(
            username=USERNAME_LDAP,
            password=PASSWORD_LDAP,
            permissions=["+^/$"],
            admin=False,
        ),
        DAVUser(
            username=INVALID_PASSWORD_FORMAT_USER_1,
            password=INVALID_PASSWORD_FORMAT_1,
            permissions=["+^/$"],
            admin=False,
        ),
    ]
    with caplog.at_level(logging.ERROR, logger=auth_module.__name__):
        for user in unsupported_users:
            assert digest_auth.build_ha1_digest(user) is None
            assert user.username in caplog.text

    assert "None, , username" not in caplog.text


def test_http_digest_auth_parser_debug_log_redacts_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger=auth_module.__name__):
        data = HTTPDigestAuth.authorization_str_parser_to_data(
            'username="u", nonce="secret-nonce", response="secret-response", '
            'cnonce="secret-cnonce"'
        )

    assert data["response"] == "secret-response"
    assert f"Digest string param names:{sorted(data)}" in caplog.text
    assert "secret-response" not in caplog.text
    assert "secret-nonce" not in caplog.text
    assert "secret-cnonce" not in caplog.text


def test_http_digest_auth_parser_debug_log_skips_sort_when_disabled(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[object, ...]] = []

    def fail_sorted(*args: object, **kwargs: object) -> list[object]:
        calls.append(args)
        raise AssertionError("sorted() should not be called when DEBUG is disabled")

    monkeypatch.setattr(builtins, "sorted", fail_sorted)
    with caplog.at_level(logging.INFO, logger=auth_module.__name__):
        data = HTTPDigestAuth.authorization_str_parser_to_data(
            'username="u", nonce="secret-nonce", response="secret-response"'
        )

    assert data["response"] == "secret-response"
    assert calls == []
    assert "Digest string param names" not in caplog.text


def test_http_digest_nonce_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_800_000_000
    digest_auth = HTTPDigestAuth(realm=REALM, secret=TEST_SECRET)

    def build_nonce_at(timestamp: int) -> str:
        monkeypatch.setattr(auth_module, "_now", lambda: timestamp)
        nonce_text = digest_auth._build_nonce()
        monkeypatch.setattr(auth_module, "_now", lambda: now)
        return nonce_text

    valid_nonce = build_nonce_at(now)
    assert digest_auth.validate_nonce(valid_nonce) == (
        DigestNonceStatus.VALID,
        now + DIGEST_NONCE_TTL_SECONDS,
    )

    at_expiry_nonce = build_nonce_at(now - DIGEST_NONCE_TTL_SECONDS)
    assert digest_auth.validate_nonce(at_expiry_nonce)[0] == DigestNonceStatus.VALID

    timestamp_text, random_text, signature = valid_nonce.split(":")
    malformed_nonces = [
        "",
        "a:b",
        f"x:{random_text}:{signature}",
        f"{timestamp_text}:xyz:{signature}",
        f"{timestamp_text}:{random_text}:xyz",
        f"{timestamp_text}:{random_text}:{'0' * 64}",
    ]
    for malformed in malformed_nonces:
        assert digest_auth.validate_nonce(malformed)[0] == DigestNonceStatus.INVALID

    future_nonce = build_nonce_at(now + 1)
    assert digest_auth.validate_nonce(future_nonce)[0] == DigestNonceStatus.INVALID

    expired_nonce = build_nonce_at(now - DIGEST_NONCE_TTL_SECONDS - 1)
    status, expiry = digest_auth.validate_nonce(expired_nonce)
    assert status == DigestNonceStatus.STALE
    assert expiry == now - 1


def test_dav_request_request_target_uri() -> None:
    request = get_dav_request({}, path="/a b", raw_path=b"", query_string=b"x=1")
    assert request.request_target_uri == "/a%20b?x=1"

    request = get_dav_request({}, path="/a b", raw_path=b"")
    assert request.request_target_uri == "/a%20b"

    request = get_dav_request(
        {}, path="/ignored", raw_path=b"/raw%20path", query_string=b"x=1"
    )
    assert request.request_target_uri == "/raw%20path?x=1"

    request = get_dav_request(
        {}, path="/ignored", raw_path=b"/\xff", query_string=b"x=1"
    )
    assert request.request_target_uri == "/ÿ?x=1"


@pytest.mark.asyncio
async def test_dav_auth_digest_policy_rules() -> None:
    config = generate_config_from_dict(
        BASIC_AUTHORIZATION_CONFIG_DATA
        | {"http_digest_auth": {"enable": False, "enable_rule": "litmus"}},
        complete_config=True,
    )
    dav_auth = DAVAuth(config, TemplateLoader())
    nonce = get_digest_nonce(dav_auth)
    headers = build_digest_header(
        username=USERNAME,
        ha1=USER_HA1,
        nonce=nonce,
    )
    request = get_dav_request(headers)
    assert await dav_auth.pick_out_user(request) is None
    assert request.user.username == USERNAME

    config = generate_config_from_dict(
        BASIC_AUTHORIZATION_CONFIG_DATA
        | {"http_digest_auth": {"enable": True, "disable_rule": "litmus"}},
        complete_config=True,
    )
    dav_auth = DAVAuth(config, TemplateLoader())
    nonce = get_digest_nonce(dav_auth)
    headers = build_digest_header(
        username=USERNAME,
        ha1=USER_HA1,
        nonce=nonce,
    )
    request = get_dav_request(headers)
    assert await dav_auth.pick_out_user(request) == "no permission"
    assert getattr(request, "user", None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("username", "password_value"),
    [
        (USERNAME_HASHLIB, PASSWORD_HASHLIB),
        (USERNAME_LDAP, PASSWORD_LDAP),
        (INVALID_PASSWORD_FORMAT_USER_1, INVALID_PASSWORD_FORMAT_1),
        (INVALID_PASSWORD_FORMAT_USER_2, INVALID_PASSWORD_FORMAT_2),
    ],
)
async def test_digest_rejects_unsupported_password_types(
    username: str, password_value: str
) -> None:
    dav_auth = get_dav_auth_digest()
    nonce = get_digest_nonce(dav_auth)
    headers = build_digest_header(username=username, ha1="", nonce=nonce)
    request = get_dav_request(headers)
    assert await dav_auth.pick_out_user(request) == "no permission"
    assert getattr(request, "user", None) is None
    assert request.authorization_info == b""


@pytest.mark.asyncio
async def test_digest_mixed_accounts_allow_raw_and_digest() -> None:
    dav_auth = get_dav_auth_digest()
    ha1_raw = USER_HA1
    for username, ha1 in [
        (USERNAME, ha1_raw),
        (USERNAME_DIGEST, DIGEST_HA1_USER_DIGEST),
    ]:
        nonce = get_digest_nonce(dav_auth)
        headers = build_digest_header(username=username, ha1=ha1, nonce=nonce)
        request = get_dav_request(headers)
        assert await dav_auth.pick_out_user(request) is None
        assert request.user.username == username


@pytest.mark.asyncio
async def test_digest_rejects_invalid_nonce_and_header_bindings() -> None:
    dav_auth = get_dav_auth_digest()
    ha1 = USER_HA1

    def build_request(
        *,
        nonce: str | None = None,
        **kwargs: Any,
    ) -> DAVRequest:
        return get_dav_request(
            build_digest_header(
                username=USERNAME,
                ha1=ha1,
                nonce=nonce or get_digest_nonce(dav_auth),
                **kwargs,
            )
        )

    assert (
        await dav_auth.pick_out_user(build_request(nonce=ATTACKER_NONCE))
        == "no permission"
    )
    assert (
        await dav_auth.pick_out_user(build_request(realm=WRONG_REALM))
        == "no permission"
    )
    assert (
        await dav_auth.pick_out_user(build_request(algorithm="SHA-256"))
        == "no permission"
    )
    assert (
        await dav_auth.pick_out_user(build_request(opaque=WRONG_OPAQUE))
        == "no permission"
    )

    wrong_uri_request = get_dav_request(
        build_digest_header(
            username=USERNAME,
            ha1=ha1,
            nonce=get_digest_nonce(dav_auth),
            uri="/file.txt",
        )
    )
    assert await dav_auth.pick_out_user(wrong_uri_request) == "no permission"

    non_ascii_response_request = get_dav_request(
        build_digest_header(
            username=USERNAME,
            ha1=ha1,
            nonce=get_digest_nonce(dav_auth),
            response_override=NON_ASCII_RESPONSE,
        )
    )
    assert await dav_auth.pick_out_user(non_ascii_response_request) == "no permission"

    assert (
        await dav_auth.pick_out_user(
            get_dav_request({b"authorization": b"Digest \xff"})
        )
        == "no permission"
    )

    assert await dav_auth.pick_out_user(build_request(nc="1")) == "no permission"
    assert await dav_auth.pick_out_user(build_request(nc="00000000")) == "no permission"
    assert await dav_auth.pick_out_user(build_request(nc="0000000g")) == "no permission"

    unknown_user_request = get_dav_request(
        build_digest_header(
            username=UNKNOWN_USERNAME,
            ha1=ha1,
            nonce=get_digest_nonce(dav_auth),
        )
    )
    assert await dav_auth.pick_out_user(unknown_user_request) == "no permission"

    valid_minimal_request = build_request(algorithm=None, opaque=None)
    assert await dav_auth.pick_out_user(valid_minimal_request) is None


@pytest.mark.asyncio
async def test_digest_uri_query_and_raw_path_binding() -> None:
    dav_auth = get_dav_auth_digest()
    ha1 = USER_HA1

    nonce = get_digest_nonce(dav_auth)
    query_request = get_dav_request(
        build_digest_header(
            username=USERNAME,
            ha1=ha1,
            nonce=nonce,
            uri="/?a=1",
        ),
        path="/",
        query_string=b"a=1",
    )
    assert await dav_auth.pick_out_user(query_request) is None

    wrong_query_request = get_dav_request(
        build_digest_header(
            username=USERNAME,
            ha1=ha1,
            nonce=get_digest_nonce(dav_auth),
            uri="/",
        ),
        path="/",
        query_string=b"a=1",
    )
    assert await dav_auth.pick_out_user(wrong_query_request) == "no permission"

    encoded_path_request = get_dav_request(
        build_digest_header(
            username=USERNAME,
            ha1=ha1,
            nonce=get_digest_nonce(dav_auth),
            uri="/a%20b",
        ),
        path="/a b",
    )
    assert await dav_auth.pick_out_user(encoded_path_request) is None

    raw_path_request = get_dav_request(
        build_digest_header(
            username=USERNAME,
            ha1=ha1,
            nonce=get_digest_nonce(dav_auth),
            uri="/raw%20path",
        ),
        path="/ignored",
        raw_path=b"/raw%20path",
    )
    assert await dav_auth.pick_out_user(raw_path_request) is None


@pytest.mark.asyncio
async def test_digest_rejects_replayed_nc_and_allows_increments() -> None:
    dav_auth = get_dav_auth_digest()
    ha1 = USER_HA1
    nonce = get_digest_nonce(dav_auth)

    first_headers = build_digest_header(
        username=USERNAME, ha1=ha1, nonce=nonce, nc="00000001"
    )
    assert await dav_auth.pick_out_user(get_dav_request(first_headers)) is None

    assert (
        await dav_auth.pick_out_user(get_dav_request(first_headers)) == "no permission"
    )

    second_headers = build_digest_header(
        username=USERNAME, ha1=ha1, nonce=nonce, nc="00000002"
    )
    assert await dav_auth.pick_out_user(get_dav_request(second_headers)) is None

    lower_headers = build_digest_header(
        username=USERNAME, ha1=ha1, nonce=nonce, nc="00000001"
    )
    assert (
        await dav_auth.pick_out_user(get_dav_request(lower_headers)) == "no permission"
    )

    other_user_headers = build_digest_header(
        username=USERNAME_DIGEST,
        ha1=DIGEST_HA1_USER_DIGEST,
        nonce=nonce,
        nc="00000001",
    )
    assert await dav_auth.pick_out_user(get_dav_request(other_user_headers)) is None


def test_digest_replay_cache_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    digest_auth = HTTPDigestAuth(realm=REALM, secret=TEST_SECRET)
    assert digest_auth.record_nonce_nc("u", "n1", 1, expiry=100, now=50)
    assert digest_auth.record_nonce_nc("u", "n1", 2, expiry=100, now=50)
    assert not digest_auth.record_nonce_nc("u", "n1", 2, expiry=100, now=50)
    assert not digest_auth.record_nonce_nc("u", "n1", 1, expiry=100, now=50)
    assert digest_auth.record_nonce_nc("u", "n2", 1, expiry=200, now=50)
    assert digest_auth.record_nonce_nc("u", "n3", 1, expiry=300, now=150)
    assert ("u", "n1") not in digest_auth._replay_cache

    monkeypatch.setattr(auth_module, "DIGEST_REPLAY_CACHE_MAX_ENTRIES", 2)
    assert digest_auth.record_nonce_nc("u", "n4", 1, expiry=400, now=160)
    assert len(digest_auth._replay_cache) == 2
    assert ("u", "n2") not in digest_auth._replay_cache


def test_digest_replay_cache_expiry_and_heap_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    digest_auth = HTTPDigestAuth(realm=REALM, secret=TEST_SECRET)
    assert digest_auth.record_nonce_nc("u", "n1", 1, expiry=100, now=50)
    assert digest_auth.record_nonce_nc("u", "n1", 2, expiry=100, now=50)
    # now == expiry is still VALID, so the replay cache must keep the entry
    assert not digest_auth.record_nonce_nc("u", "n1", 2, expiry=100, now=100)
    assert ("u", "n1") in digest_auth._replay_cache

    # Out-of-order expiry: later-expiring n2 must not block n1 cleanup
    assert digest_auth.record_nonce_nc("u", "n2", 1, expiry=200, now=50)
    assert digest_auth.record_nonce_nc("u", "n3", 1, expiry=300, now=150)
    assert ("u", "n1") not in digest_auth._replay_cache

    # Capacity eviction leaves stale heap entries behind; cleanup ignores them
    monkeypatch.setattr(auth_module, "DIGEST_REPLAY_CACHE_MAX_ENTRIES", 2)
    assert digest_auth.record_nonce_nc("u", "n4", 1, expiry=400, now=160)
    assert ("u", "n2") not in digest_auth._replay_cache

    assert digest_auth.record_nonce_nc("u", "n2", 1, expiry=500, now=250)
    assert digest_auth.record_nonce_nc("u", "n2", 2, expiry=500, now=250)
    assert len(digest_auth._replay_cache) == 2
    assert len(digest_auth._replay_expiry_heap) == 4
    assert digest_auth.record_nonce_nc("u", "n2", 3, expiry=500, now=250)
    assert len(digest_auth._replay_expiry_heap) == 2

    # A stale heap entry with a different expiry for the same key must not
    # delete the refreshed entry
    assert digest_auth.record_nonce_nc("u", "n5", 1, expiry=600, now=260)
    assert digest_auth.record_nonce_nc("u", "n5", 2, expiry=700, now=260)
    assert digest_auth.record_nonce_nc("u", "n6", 1, expiry=800, now=650)
    assert ("u", "n2") not in digest_auth._replay_cache
    assert ("u", "n5") in digest_auth._replay_cache


@pytest.mark.asyncio
async def test_digest_expired_nonce_returns_stale_only_for_valid_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = int(time.time())
    monkeypatch.setattr(auth_module, "_now", lambda: now - DIGEST_NONCE_TTL_SECONDS - 1)
    dav_auth = get_dav_auth_digest()
    expired_nonce = dav_auth.http_digest_auth._build_nonce()
    monkeypatch.setattr(auth_module, "_now", lambda: now)
    ha1 = USER_HA1

    valid_request = get_dav_request(
        build_digest_header(
            username=USERNAME,
            ha1=ha1,
            nonce=expired_nonce,
        )
    )
    message = await dav_auth.pick_out_user(valid_request)
    assert message is not None
    assert valid_request.authorization_stale is True
    response = dav_auth.create_response_401(valid_request, message)
    challenge = response.headers[b"WWW-Authenticate"].decode("utf-8")
    assert "stale=true" in challenge

    invalid_response_request = get_dav_request(
        build_digest_header(
            username=USERNAME,
            ha1=ha1,
            nonce=expired_nonce,
            response_override="0" * 32,
        )
    )
    message = await dav_auth.pick_out_user(invalid_response_request)
    assert message is not None
    assert invalid_response_request.authorization_stale is False
    response = dav_auth.create_response_401(invalid_response_request, message)
    challenge = response.headers[b"WWW-Authenticate"].decode("utf-8")
    assert "stale=false" in challenge


@pytest.mark.asyncio
async def test_http_basic_auth_non_ascii_and_unknown_type() -> None:
    raw_user = DAVUser(
        username=USERNAME,
        password=PASSWORD_NON_ASCII,
        permissions=["+^/$"],
        admin=False,
    )
    assert await HTTPBasicAuth.check_password(raw_user, PASSWORD_NON_ASCII)
    assert not await HTTPBasicAuth.check_password(raw_user, WRONG_PASSWORD)

    invalid_user = DAVUser(
        username=INVALID_PASSWORD_FORMAT_USER_1,
        password=f"<unknown>:{UNKNOWN_PASSWORD_SECRET}",
        permissions=["+^/$"],
        admin=False,
    )
    assert not await HTTPBasicAuth.check_password(invalid_user, PASSWORD)
