from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import TypeAlias

from asgi_webdav.constants import DEFAULT_PROVIDER_MAX_DEPTH

DAV_NAMESPACE = "DAV:"

DAV_PROPERTY_BASIC_KEYS: set[str] = {
    # Identify
    "displayname",
    "getetag",
    # Date Time
    "creationdate",
    "getlastmodified",
    # File Properties
    "getcontenttype",
    "getcontentlength",
    # 'getcontentlanguage',
    # is dir
    "resourcetype",
    # 'supportedlock'
}

DAV_PROPERTY_LIVE_KEYS: frozenset[str] = frozenset({"lockdiscovery"})

# (ns, key)
DAVPropertyIdentity: TypeAlias = tuple[str, str]
# (DAVPropertyIdentity, value, set<True>/remove<False>)
DAVPropertyPatchEntry: TypeAlias = tuple[DAVPropertyIdentity, str, bool]

_EMPTY_MAPPING: Mapping[str, str] = MappingProxyType({})


class PropfindMode(Enum):
    ALLPROP = "allprop"
    PROPNAME = "propname"
    NAMED = "named"


@dataclass(frozen=True, slots=True)
class GuessTypePolicy:
    enable: bool = True
    filename_mapping: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAPPING)
    suffix_mapping: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAPPING)


def classify_propfind_identities(
    identities: Iterable[DAVPropertyIdentity],
) -> tuple[set[str], set[str], list[DAVPropertyIdentity]]:
    basic_keys: set[str] = set()
    live_keys: set[str] = set()
    extra_keys: list[DAVPropertyIdentity] = []
    seen_extra: set[DAVPropertyIdentity] = set()

    for ns, key in identities:
        if ns == DAV_NAMESPACE and key in DAV_PROPERTY_BASIC_KEYS:
            basic_keys.add(key)
        elif ns == DAV_NAMESPACE and key in DAV_PROPERTY_LIVE_KEYS:
            live_keys.add(key)
        elif (ns, key) not in seen_extra:
            seen_extra.add((ns, key))
            extra_keys.append((ns, key))

    return basic_keys, live_keys, extra_keys


@dataclass(frozen=True, slots=True)
class PropfindSelection:
    mode: PropfindMode = PropfindMode.ALLPROP
    basic_keys: frozenset[str] = frozenset()
    live_keys: frozenset[str] = frozenset()
    extra_keys: tuple[DAVPropertyIdentity, ...] = ()
    include_basic_keys: frozenset[str] = frozenset()
    include_live_keys: frozenset[str] = frozenset()
    include_extra_keys: tuple[DAVPropertyIdentity, ...] = ()


@dataclass(frozen=True, slots=True)
class PropfindExtraResult:
    data: dict[DAVPropertyIdentity, str]
    not_found: list[DAVPropertyIdentity]


@dataclass(frozen=True, slots=True)
class PropfindPolicy(PropfindSelection):
    ignore_property_extra: bool = True
    fetch_extra: bool = False
    charset_detect_enabled: bool = False
    charset_detect_default: str = "utf-8"
    max_depth: int = DEFAULT_PROVIDER_MAX_DEPTH
    guess_type: GuessTypePolicy = field(default_factory=GuessTypePolicy)

    @property
    def needs_content_type(self) -> bool:
        return self.mode == PropfindMode.ALLPROP or (
            self.mode == PropfindMode.NAMED and "getcontenttype" in self.basic_keys
        )


def select_propfind_extra(
    policy: PropfindPolicy,
    source: Mapping[DAVPropertyIdentity, str] | None,
) -> PropfindExtraResult:
    if policy.mode == PropfindMode.PROPNAME:
        if source is None:
            return PropfindExtraResult({}, [])
        return PropfindExtraResult(dict(source), [])

    if source is None:
        missing = (
            list(policy.include_extra_keys)
            if policy.mode == PropfindMode.ALLPROP
            else list(policy.extra_keys)
        )
        return PropfindExtraResult({}, missing)

    if policy.mode == PropfindMode.ALLPROP:
        missing = [
            identity for identity in policy.include_extra_keys if identity not in source
        ]
        return PropfindExtraResult(dict(source), missing)

    data = {
        identity: source[identity]
        for identity in policy.extra_keys
        if identity in source
    }
    missing = [identity for identity in policy.extra_keys if identity not in source]
    return PropfindExtraResult(data, missing)
