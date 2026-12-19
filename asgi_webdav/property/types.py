from __future__ import annotations

from typing import TypeAlias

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
    # 'supportedlock', 'lockdiscovery'
    # 'executable'
}

# (ns, key)
DAVPropertyIdentity: TypeAlias = tuple[str, str]
# (DAVPropertyIdentity, value, set<True>/remove<False>)
DAVPropertyPatchEntry: TypeAlias = tuple[DAVPropertyIdentity, str, bool]
