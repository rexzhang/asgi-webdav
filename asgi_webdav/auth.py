from __future__ import annotations

import binascii
import copy
import hashlib
import heapq
import hmac
import logging
import re
import threading
import time
from base64 import b64decode
from collections import OrderedDict
from dataclasses import dataclass
from enum import Enum
from logging import getLogger
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import parse_qs
from uuid import uuid4

from lazy_imports import LazyModule as _LazyModule

from asgi_webdav.cache import (
    DAVCacheBypass,
    DAVCacheExpiring,
    DAVCacheMemory,
    DAVCacheType,
)
from asgi_webdav.config import Config
from asgi_webdav.constants import DAVMethod, DAVUpperEnumAbc, DAVUser
from asgi_webdav.exceptions import DAVExceptionAuthFailed, DAVExceptionConfig
from asgi_webdav.request import DAVRequest
from asgi_webdav.response import DAVResponse
from asgi_webdav.template import TemplateLoader

logger = getLogger(__name__)

_bonsai = _LazyModule(
    "from bonsai import LDAPClient, AuthenticationError, AuthMethodNotSupported",
    name=__name__,
)

if TYPE_CHECKING:
    from bonsai import (  # noqa: F401
        AuthenticationError,
        AuthMethodNotSupported,
        LDAPClient,
    )
else:
    __getattr__ = _bonsai.__getattr__


"""
Ref:
- https://en.wikipedia.org/wiki/Basic_access_authentication
- https://en.wikipedia.org/wiki/Digest_access_authentication
- https://datatracker.ietf.org/doc/html/rfc2617
    - HTTP Authentication: Basic and Digest Access Authentication
- https://datatracker.ietf.org/doc/html/rfc7616
    - HTTP Digest Access Authentication
- https://datatracker.ietf.org/doc/html/rfc7617
    - The 'Basic' HTTP Authentication Scheme
- https://developer.mozilla.org/zh-CN/docs/Web/HTTP/Authentication
- https://developer.mozilla.org/zh-CN/docs/Web/HTTP/Headers/Digest

- https://github.com/dimagi/python-digest/blob/master/python_digest/__init__.py
- https://github.com/psf/requests/blob/master/requests/auth.py
- https://gist.github.com/dayflower/5828503

LDAP
- https://www.openldap.org/doc/admin24/security.html
"""


def _md5(data: str) -> str:
    return hashlib.new("md5", data.encode("utf-8")).hexdigest()


def _quote_param(value: str) -> str:
    """Quote a parameter value using RFC 7616 quoted-string syntax."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


# RFC 7616 3.4-style parameter: name = ( quoted-string | token )
_DIGEST_PARAM_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9_-]*)" r"\s*=\s*" r"(?:\"((?:[^\"\\]|\\.)*)\"" r"|([^\s,]*))"
)


class DAVPasswordType(DAVUpperEnumAbc):
    # value must be the first field: it is both the member's str content
    # and .value; the extra fields configure password parsing
    INVALID = "INVALID", "X", -1

    RAW = "RAW", ":", 0
    HASHLIB = "HASHLIB", ":", 4
    DIGEST = "DIGEST", ":", 3
    LDAP = "LDAP", "#", 5

    # *args signature: by-value lookups like DAVPasswordType("raw") go through
    # the enum machinery without touching __new__/__init__, while class creation
    # passes the declared (name, split_char, split_count) tuple
    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        member = str.__new__(cls, args[0])
        member._value_ = args[0]
        return member

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

        _, self.split_char, self.split_count = args

    @classmethod
    def default_value(cls, value: Any) -> str:
        return "INVALID"


class DAVPassword:
    password: str

    type: DAVPasswordType
    data: list[str]
    message: str | None = None

    def _parser_password_string(self) -> None:
        m = re.match(r"^<(?P<type>[a-zA-Z]+)>", self.password)
        if m is None:
            self.type = DAVPasswordType.RAW
            return

        # check password type
        self.type = DAVPasswordType(m.group("type").upper())
        if self.type == DAVPasswordType.INVALID:
            self.message = "Invalid password, cannot match password type"
            return

        # check password format
        self.data = self.password.split(self.type.split_char)
        if len(self.data) != self.type.split_count:
            self.type = DAVPasswordType.INVALID
            self.message = "Invalid password, cannot match password type"
            return

        return

    def __init__(self, password: str):
        self.password = password

        self._parser_password_string()

    def check_hashlib_password(self, password: str) -> tuple[bool, str | None]:
        """
        password string format: "<hashlib>:algorithm:salt:hex-digest-string"
        hex-digest-string: hashlib.new(algorithm, b"{salt}:{password}").hexdigest()
        """
        try:
            hash_str = hashlib.new(
                self.data[1],
                f"{self.data[2]}:{password}".encode(),
            ).hexdigest()
        except ValueError as e:
            return False, str(e)

        if _constant_time_equal(hash_str, self.data[3]):
            return True, None

        return False, None

    async def check_ldap_password_v1(
        self, username: str, password: str
    ) -> tuple[bool, str | None]:
        """
        <ldap>#1#{ldap-uri}#{ldap-mechanism}#{ldap-user}
        <ldap>#1#ldaps:/your.domain.com#SIMPLE#uid=user-ldap,cn=users,dc=rexzhang,dc=myds,dc=me
        """
        try:
            client = _bonsai.LDAPClient(self.data[2])
        except ImportError:
            return False, "Please install LDAP module: pip install -U ASGIWebDAV[ldap]"
        client.set_credentials(self.data[3], user=self.data[4], password=password)
        try:
            conn = await client.connect(is_async=True)
            # result = await conn.search(
            #     base=ldap_username,
            #     scope=2,
            #     attrlist=["uid", "memberOf", "userPassword"],
            # )
            # if len(result) != 1:
            #     logger.warning("LDAP search failed")
            #     return False
            conn.close()

        except _bonsai.AuthenticationError:
            return False, "LDAP Authentication Error"
        except _bonsai.AuthMethodNotSupported:
            return False, "LDAP auth method not supported"

        return True, None

    async def check_ldap_password_v2(
        self, username: str, password: str
    ) -> tuple[bool, str | None]:
        """
        <ldap>#2#{ldap-uri}#{ldap-params}#{ldap-user}
        <ldap>#2#ldaps:/your.domain.com#cert_policy=try#uid={username},cn=users,cn=accounts,dc=domain,dc=tld
        """
        try:
            client = _bonsai.LDAPClient(self.data[2])
        except ImportError:
            return False, "Please install LDAP module: pip install -U ASGIWebDAV[ldap]"

        cert_policy = parse_qs(self.data[3]).get("cert_policy", ["try"])[0]
        bind_dn = self.data[4].format(username=username)

        client.set_credentials("SIMPLE", user=bind_dn, password=password)
        client.set_cert_policy(cert_policy)

        try:
            conn = await client.connect(is_async=True)
            conn.close()

        except _bonsai.AuthenticationError:
            return False, "LDAP Authentication Error"
        except _bonsai.AuthMethodNotSupported:
            return False, "LDAP auth method not supported"

        return True, None

    async def check_ldap_password(
        self, username: str, password: str
    ) -> tuple[bool, str | None]:
        """
        <ldap>#{version}#{ldap-uri}#{ldap-extra-info}#{ldap-user}
        """
        # match ldap password format version code
        match self.data[1]:
            case "1":
                return await self.check_ldap_password_v1(
                    username=self.data[4], password=password
                )
            case "2":
                return await self.check_ldap_password_v2(
                    username=username, password=password
                )

            case _:
                return False, "Wrong password format in Config"

    def check_digest_password(
        self, username: str, password: str
    ) -> tuple[bool, str | None]:
        """
        password string format: "<digest>:{realm}:{HA1}"
        HA1: hashlib.new("md5", b"{username}:{realm}:{password}").hexdigest()
        """
        expected = _md5(":".join([username, self.data[1], password]))
        if _constant_time_equal(self.data[2], expected):
            return True, None

        return False, None

    def __repr__(self) -> str:
        return f"{self.type}|{self.data}"


class HTTPAuthAbc:
    realm: str

    def __init__(self, realm: str):
        self.realm = realm

    @staticmethod
    def is_credential(auth_header_type: bytes) -> bool:  # pragma: no cover
        raise NotImplementedError

    def make_auth_challenge_string(self) -> bytes:  # pragma: no cover
        raise NotImplementedError


class HTTPBasicAuth(HTTPAuthAbc):
    _cache: DAVCacheBypass | DAVCacheMemory | DAVCacheExpiring

    def __init__(self, realm: str, cache_type: DAVCacheType, cache_timeout: int):
        super().__init__(realm=realm)

        match cache_type:
            case DAVCacheType.BYPASS:
                self._cache = DAVCacheBypass()
            case DAVCacheType.MEMORY:
                self._cache = DAVCacheMemory()
            case DAVCacheType.EXPIRING:
                self._cache = DAVCacheExpiring(cache_timeout)

    @staticmethod
    def is_credential(auth_header_type: bytes) -> bool:
        return auth_header_type.lower() == b"basic"

    def make_auth_challenge_string(self) -> bytes:
        return f'Basic realm="{self.realm}"'.encode()

    async def get_user_from_cache(self, auth_header_data: bytes) -> DAVUser | None:
        return await self._cache.get(auth_header_data)  # type: ignore

    async def update_user_to_cache(
        self, auth_header_data: bytes, user: DAVUser
    ) -> None:
        await self._cache.set(auth_header_data, user)

    @staticmethod
    def parser_auth_header_data(auth_header_data: bytes) -> tuple[str, str]:
        try:
            data = b64decode(auth_header_data).decode("utf-8")
        except binascii.Error:
            raise DAVExceptionAuthFailed()

        index = data.find(":")
        if index == -1:
            raise DAVExceptionAuthFailed()

        return data[:index], data[index + 1 :]

    @staticmethod
    async def check_password(user: DAVUser, password: str) -> bool:
        pw_obj = DAVPassword(user.password)

        match pw_obj.type:
            case DAVPasswordType.RAW:
                if _constant_time_equal(password, user.password):
                    return True

                valid, message = False, None

            case DAVPasswordType.HASHLIB:
                valid, message = pw_obj.check_hashlib_password(password)

            case DAVPasswordType.DIGEST:
                valid, message = pw_obj.check_digest_password(user.username, password)

            case DAVPasswordType.LDAP:
                valid, message = await pw_obj.check_ldap_password(
                    user.username, password
                )

            case _:
                valid, message = False, pw_obj.message

        if valid:
            return True

        if message is None:
            message = f"Password verification failed, username:{user.username}"
            logger.debug(message)  # TODO debug?info? config in file?

        else:
            logger.error(f"{message}, , username:{user.username}")

        return False


# RFC 7616 3.4: algorithm and opaque are optional in the Authorization
# header. qop/nc/cnonce are additionally required when qop is used (3.4.1);
# requests without qop are handled as RFC 2617 legacy style.
DIGEST_AUTHORIZATION_REQUIRED_PARAMS = {
    "username",
    "realm",
    "nonce",
    "uri",
    "response",
}

DIGEST_NONCE_TTL_SECONDS = 300
DIGEST_REPLAY_CACHE_MAX_ENTRIES = 10_000


class DigestNonceStatus(Enum):
    VALID = "valid"
    STALE = "stale"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class _ReplayCacheEntry:
    expiry: int
    nc: int


def _constant_time_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _now() -> int:
    return int(time.time())


class HTTPDigestAuth(HTTPAuthAbc):
    # https://datatracker.ietf.org/doc/html/rfc7616#section-3.5
    # The Authentication-Info header field is allowed in the trailer of an
    # HTTP message transferred via chunked transfer coding.
    #
    # For historical reasons, a sender MUST only generate the quoted string
    # syntax for the following parameters: nextnonce, rspauth, and cnonce.
    #
    # For historical reasons, a sender MUST NOT generate the quoted string
    # syntax for the following parameters: qop and nc.
    #
    # For historical reasons, the nc value MUST be exactly 8 hexadecimal
    # digits.

    # http://www.webdav.org/neon/doc/html/compliance.html#idm140606748304208
    # neon is not strictly compliant with the quoting rules given in the grammar for
    # the Authorization header. The grammar requires that the qop and algorithm
    # parameters are not quoted, however one widely deployed server implementation
    # (Microsoft® IIS 5) rejects the request if these parameters are not quoted. neon
    # sends these parameters with quotes—this is not known to cause any problems with
    # other server implementations.

    def __init__(self, realm: str, secret: str | None = None) -> None:
        super().__init__(realm=realm)

        if secret is None:
            self.secret = uuid4().hex
        else:
            self.secret = secret

        self.opaque = uuid4().hex.upper()
        self._replay_cache: OrderedDict[tuple[str, str], _ReplayCacheEntry] = (
            OrderedDict()
        )
        self._replay_expiry_heap: list[tuple[int, tuple[str, str]]] = []
        self._replay_lock = threading.Lock()

    @staticmethod
    def is_credential(auth_header_type: bytes) -> bool:
        return auth_header_type.lower() == b"digest"

    def make_auth_challenge_string(self, stale: bool = False) -> bytes:
        # RFC 7616 3.3: realm/qop/nonce/opaque are quoted-string;
        # algorithm and stale are unquoted tokens
        stale_value = "true" if stale else "false"
        return (
            f"Digest realm={_quote_param(self.realm)}, "
            f'qop="auth", '
            f"nonce={_quote_param(self.nonce)}, "
            f"opaque={_quote_param(self.opaque)}, "
            f"algorithm=MD5, "
            f"stale={stale_value}"
        ).encode()

    def make_response_authentication_info_string(
        self,
        ha1: str,
        digest_auth_data: dict[str, str],
        request_uri: str,
    ) -> bytes:
        # RFC 7616 3.5: rspauth/cnonce MUST be quoted; qop/nc MUST NOT be quoted
        # response-auth HA2 uses an empty method (RFC 7616 3.5.2)
        ha2 = self.build_ha2_digest(method=None, uri=request_uri)

        nonce = digest_auth_data.get("nonce", "")
        qop = digest_auth_data.get("qop", "")
        if qop == "auth":
            nc = digest_auth_data.get("nc", "")
            cnonce = digest_auth_data.get("cnonce", "")
            rspauth = self.build_md5_digest([ha1, nonce, nc, cnonce, qop, ha2])
            return (
                f"rspauth={_quote_param(rspauth)}, "
                f"qop={qop}, "
                f"cnonce={_quote_param(cnonce)}, "
                f"nc={nc}"
            ).encode()

        # RFC 2617 legacy (no qop): rspauth = MD5(HA1:nonce:HA2')
        rspauth = self.build_md5_digest([ha1, nonce, ha2])
        return f"rspauth={_quote_param(rspauth)}".encode()

    def _sign_nonce_payload(self, payload: str) -> str:
        return hmac.new(
            self.secret.encode("utf-8"),
            f"{self.realm}:{payload}".encode(),
            hashlib.sha256,
        ).hexdigest()

    def _build_nonce(self) -> str:
        payload = f"{_now()}:{uuid4().hex}"
        return f"{payload}:{self._sign_nonce_payload(payload)}"

    @property
    def nonce(self) -> str:
        return self._build_nonce()

    def validate_nonce(self, nonce: str) -> tuple[DigestNonceStatus, int]:
        parts = nonce.split(":")
        if len(parts) != 3:
            return DigestNonceStatus.INVALID, 0

        timestamp_text, random_text, signature = parts
        if (
            re.fullmatch(r"[0-9]{1,20}", timestamp_text) is None
            or re.fullmatch(r"[0-9a-f]{32}", random_text) is None
            or re.fullmatch(r"[0-9a-f]{64}", signature) is None
        ):
            return DigestNonceStatus.INVALID, 0

        payload = f"{timestamp_text}:{random_text}"
        if not _constant_time_equal(signature, self._sign_nonce_payload(payload)):
            return DigestNonceStatus.INVALID, 0

        timestamp = int(timestamp_text)
        now = _now()
        if timestamp > now:
            return DigestNonceStatus.INVALID, 0

        expiry = timestamp + DIGEST_NONCE_TTL_SECONDS
        if now > expiry:
            return DigestNonceStatus.STALE, expiry
        return DigestNonceStatus.VALID, expiry

    def record_nonce_nc(
        self,
        username: str,
        nonce: str,
        nc: int,
        expiry: int,
        now: int,
    ) -> bool:
        with self._replay_lock:
            cache = self._replay_cache
            expiry_heap = self._replay_expiry_heap
            while expiry_heap and expiry_heap[0][0] < now:
                entry_expiry, entry_key = heapq.heappop(expiry_heap)
                entry = cache.get(entry_key)
                if entry is not None and entry.expiry == entry_expiry:
                    del cache[entry_key]

            key = (username, nonce)
            existing = cache.get(key)
            if existing is not None and nc <= existing.nc:
                return False

            cache[key] = _ReplayCacheEntry(expiry=expiry, nc=nc)
            heapq.heappush(expiry_heap, (expiry, key))

            max_entries = DIGEST_REPLAY_CACHE_MAX_ENTRIES
            while len(cache) > max_entries:
                cache.popitem(last=False)
            if len(expiry_heap) > max_entries * 2:
                expiry_heap[:] = [
                    (entry.expiry, existing_key)
                    for existing_key, entry in cache.items()
                ]
                heapq.heapify(expiry_heap)
            return True

    @staticmethod
    def authorization_str_parser_to_data(authorization: str) -> dict[str, str]:
        """Parse RFC 7616 3.4-style parameter list.

        Handles quoted-string values (including commas and backslash
        escaped characters inside quotes) and unquoted token values.
        Malformed segments are skipped.
        """
        data: dict[str, str] = dict()
        for m in _DIGEST_PARAM_RE.finditer(authorization):
            name, quoted, token = m.group(1), m.group(2), m.group(3)
            if quoted is not None:  # "" is a legal value
                data[name] = re.sub(r"\\(.)", r"\1", quoted)
            else:
                data[name] = token

        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(f"Digest string param names:{sorted(data)}")
        return data

    @staticmethod
    def build_md5_digest(data: list[str]) -> str:
        return _md5(":".join(data))

    def build_ha1_digest(self, user: DAVUser) -> str | None:
        """
        HA1 = MD5(username:realm:password)
        """
        pw_obj = DAVPassword(user.password)
        match pw_obj.type:
            case DAVPasswordType.RAW:
                return self.build_md5_digest([user.username, self.realm, user.password])

            case DAVPasswordType.DIGEST:
                return pw_obj.data[2]

            case _:
                pass

        reason = pw_obj.message or (
            f"password type {pw_obj.type} does not support HTTP Digest"
        )
        logger.error(f"{reason}, username:{user.username}")
        return None

    def build_ha2_digest(self, method: DAVMethod | None, uri: str) -> str:
        """
        HA2 = MD5(method:digestURI); method=None means the empty method
        used for response-auth (RFC 7616 3.5.2)
        """
        method_name = method.name if method is not None else ""
        return self.build_md5_digest([method_name, uri])

    def build_request_digest(
        self,
        request: DAVRequest,
        ha1: str,
        digest_auth_data: dict[str, str],
        request_uri: str,
    ) -> str:
        ha2 = self.build_ha2_digest(method=request.method, uri=request_uri)

        if digest_auth_data.get("qop") == "auth":
            # MD5(HA1:nonce:nonceCount:cnonce:qop:HA2)
            return self.build_md5_digest(
                [
                    ha1,
                    digest_auth_data.get("nonce", ""),
                    digest_auth_data.get("nc", ""),
                    digest_auth_data.get("cnonce", ""),
                    digest_auth_data.get("qop", ""),
                    ha2,
                ]
            )

        # MD5(HA1:nonce:HA2)
        return self.build_md5_digest(
            [
                ha1,
                digest_auth_data.get("nonce", ""),
                ha2,
            ]
        )


class DAVAuth:
    realm = "ASGI-WebDAV"
    user_mapping: dict[str, DAVUser]
    anonymous_auto_match_user: DAVUser | None = None

    def __init__(
        self, config: Config, template_loader: TemplateLoader | None = None
    ) -> None:
        self.config = config
        self._template_loader = template_loader or TemplateLoader(
            config.template_dir, config.template_failure_policy
        )

        self.user_mapping = dict()
        for config_account in config.account_mapping:
            user = DAVUser(
                username=config_account.username,
                password=config_account.password,
                permissions=config_account.permissions,
                admin=config_account.admin,
            )

            self.user_mapping[config_account.username] = user
            logger.info(f"Register User: {user}")

        if (
            self.config.anonymous.enable
            and self.config.anonymous.allow_missing_auth_header
        ):
            self.anonymous_auto_match_user = self.user_mapping.get(
                self.config.anonymous.user.username
            )
            if self.anonymous_auto_match_user is None:
                message = f"Anonymous auto match user: {self.config.anonymous.user.username} not found, please check config"
                logger.error(message)
                raise DAVExceptionConfig(message)

            self.anonymous_auto_match_user.anonymous = True
            logger.info(
                f"Enable anonymous auto match, user: {self.config.anonymous.user.username}"
            )

        self.http_basic_auth = HTTPBasicAuth(
            realm=self.realm,
            cache_type=self.config.http_basic_auth.cache_type,
            cache_timeout=self.config.http_basic_auth.cache_timeout,
        )
        self.http_digest_auth = HTTPDigestAuth(realm=self.realm, secret=uuid4().hex)

    def is_digest_auth_enabled(self, request: DAVRequest) -> bool:
        config = self.config.http_digest_auth
        if config.enable:
            return not self._match_user_agent(
                rule=config.disable_rule,
                user_agent=request.client_user_agent,
            )

        return self._match_user_agent(
            rule=config.enable_rule,
            user_agent=request.client_user_agent,
        )

    # async def pick_out_user(self, request: DAVRequest) -> tuple[DAVUser | None, str]:
    async def pick_out_user(self, request: DAVRequest) -> None | str:
        authorization_header = request.headers.get(b"authorization")
        if authorization_header is None:
            if self.anonymous_auto_match_user is None:
                return "miss header: authorization"
            else:
                request.user = self.anonymous_auto_match_user
                return None

        index = authorization_header.find(b" ")
        if index == -1:
            return "wrong header: authorization"

        auth_header_type = authorization_header[:index]
        auth_header_data = authorization_header[index + 1 :]

        # HTTP Basic Auth
        if self.http_basic_auth.is_credential(auth_header_type):
            request.authorization_method = "Basic"

            user = await self.http_basic_auth.get_user_from_cache(auth_header_data)
            if user is not None:
                request.user = user
                return None

            try:
                (
                    username,
                    request_password,
                ) = self.http_basic_auth.parser_auth_header_data(auth_header_data)
            except DAVExceptionAuthFailed:
                return "no permission"  # TODO

            user = self.user_mapping.get(username)
            if user is None:
                # The user does not exist in the data file, but may be in the LDAP fallback.
                # Copy the data to avoid overwriting the template for future sessions.
                fallback = self.user_mapping.get("*ldap")
                # All future third-party authentication backends will begin with "*"
                # - use "*ldap" for ldap.
                if fallback is None:
                    # A fallback is not configured.
                    return "no permission"

                user = copy.copy(fallback)
                user.username = username

            if not await self.http_basic_auth.check_password(user, request_password):
                return "no permission"  # TODO

            await self.http_basic_auth.update_user_to_cache(auth_header_data, user)

            request.user = user
            return None

        # HTTP Digest Auth
        if self.http_digest_auth.is_credential(auth_header_type):
            if not self.is_digest_auth_enabled(request):
                return "no permission"

            request.authorization_method = "Digest"

            try:
                authorization_text = auth_header_data.decode("utf-8")
            except UnicodeDecodeError:
                return "no permission"

            digest_auth_data = self.http_digest_auth.authorization_str_parser_to_data(
                authorization_text
            )

            qop = digest_auth_data.get("qop", "")
            required_params = set(DIGEST_AUTHORIZATION_REQUIRED_PARAMS)
            if qop == "":
                # RFC 2617 legacy style, no qop
                pass
            elif qop == "auth":
                required_params |= {"qop", "nc", "cnonce"}
            else:
                # unsupported qop value (auth-int/auth-conf),
                # never offered by the challenge
                return "no permission"

            if not required_params <= set(digest_auth_data.keys()):
                return "no permission"

            if digest_auth_data.get("realm", "") != self.http_digest_auth.realm:
                return "no permission"

            algorithm = digest_auth_data.get("algorithm")
            if algorithm is not None and algorithm.upper() != "MD5":
                return "no permission"

            opaque = digest_auth_data.get("opaque")
            if opaque is not None and opaque != self.http_digest_auth.opaque:
                return "no permission"

            request_uri = request.request_target_uri
            if digest_auth_data.get("uri", "") != request_uri:
                return "no permission"

            nonce = digest_auth_data.get("nonce", "")
            nonce_status, nonce_expiry = self.http_digest_auth.validate_nonce(nonce)
            if nonce_status == DigestNonceStatus.INVALID:
                return "no permission"

            nc: int | None = None
            if qop == "auth":
                nc_text = digest_auth_data.get("nc", "")
                if re.fullmatch(r"[0-9a-fA-F]{8}", nc_text) is None:
                    return "no permission"

                nc = int(nc_text, 16)
                if nc <= 0:
                    return "no permission"

            user = self.user_mapping.get(digest_auth_data.get("username", ""))
            if user is None:
                return "no permission"

            ha1 = self.http_digest_auth.build_ha1_digest(user)
            if ha1 is None:
                return "no permission"

            expected_request_digest = self.http_digest_auth.build_request_digest(
                request=request,
                ha1=ha1,
                digest_auth_data=digest_auth_data,
                request_uri=request_uri,
            )
            request_digest = digest_auth_data.get("response", "")
            if not _constant_time_equal(expected_request_digest, request_digest):
                logger.debug("Digest response digest mismatch")
                return "no permission"

            if nonce_status == DigestNonceStatus.STALE:
                request.authorization_stale = True
                return "no permission"

            if nc is not None:
                if not self.http_digest_auth.record_nonce_nc(
                    username=user.username,
                    nonce=nonce,
                    nc=nc,
                    expiry=nonce_expiry,
                    now=_now(),
                ):
                    return "no permission"

            # https://datatracker.ietf.org/doc/html/rfc2617#page-15
            # macOS 11.4 finder supported
            #   WebDAVFS/3.0.0 (03008000) Darwin/20.5.0 (x86_64)
            request.authorization_info = (
                self.http_digest_auth.make_response_authentication_info_string(
                    ha1=ha1,
                    digest_auth_data=digest_auth_data,
                    request_uri=request_uri,
                )
            )

            request.user = user
            return None

        return "Unknown authentication method"

    def create_response_401(self, request: DAVRequest, message: str) -> DAVResponse:
        if self.is_digest_auth_enabled(request):
            challenge_string = self.http_digest_auth.make_auth_challenge_string(
                stale=request.authorization_stale
            )
            logger.debug("response Digest auth challenge")
        else:
            challenge_string = self.http_basic_auth.make_auth_challenge_string()
            logger.debug("response Basic auth challenge")

        error_template = self._template_loader.get_template("error", "401.html")
        return DAVResponse(
            status=401,
            content=error_template.render(message=message).encode("utf-8"),
            headers={b"WWW-Authenticate": challenge_string},
        )

    @staticmethod
    def _match_user_agent(rule: str, user_agent: str) -> bool:
        if rule == "":
            return False

        if re.search(rule, user_agent) is None:
            return False

        return True
