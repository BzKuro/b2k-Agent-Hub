"""Canonical HTTP(S) origin equality; normalize only components with URL semantics.

A default port and case-insensitive DNS hostname are equivalent. Paths, query,
fragment, credentials and non-default ports are never treated as equivalent.
"""
import ipaddress
import re
from urllib.parse import urlsplit

DEFAULT_PORTS = {"http": 80, "https": 443}
_AUTHORITY = re.compile(r"(?:\[([0-9a-fA-F:.]+)\]|([A-Za-z0-9.-]+))(?::([0-9]{1,5}))?\Z", re.ASCII)


def canonical_origin(value, *, allow_trailing_slash=False):
    if not isinstance(value, str) or not value or len(value) > 2048 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    # urlsplit alone discards an empty query/fragment. An Origin is not a URL
    # with a path, query, fragment or user information, even when empty.
    if "?" in value or "#" in value or "\\" in value:
        return None
    try:
        u = urlsplit(value)
        if u.scheme not in DEFAULT_PORTS or not u.netloc or u.path not in (("", "/") if allow_trailing_slash else ("",)):
            return None
        match = _AUTHORITY.fullmatch(u.netloc)
        if not match:
            return None
        ipv6, hostname, raw_port = match.groups()
        if ipv6 is not None:
            host = "[" + str(ipaddress.IPv6Address(ipv6)) + "]"
        else:
            host = hostname.lower()
            # Preserve the installed ASCII domain/IP forms; a trailing dot
            # remains a different hostname, not an alias for the bare name.
            if not host or any(not part for part in host.rstrip(".").split(".")) or host.endswith(".."):
                return None
        port = int(raw_port) if raw_port is not None else DEFAULT_PORTS[u.scheme]
        if not 1 <= port <= 65535:
            return None
        return u.scheme + "://" + host + (":" + str(port) if port != DEFAULT_PORTS[u.scheme] else "")
    except (TypeError, ValueError):
        return None


def same_origin(value, expected):
    left = canonical_origin(value)
    return left is not None and left == canonical_origin(expected, allow_trailing_slash=True)


def same_host(value, expected_origin):
    origin = canonical_origin(expected_origin, allow_trailing_slash=True)
    if not origin or not isinstance(value, str) or not _AUTHORITY.fullmatch(value):
        return False
    return canonical_origin(urlsplit(origin).scheme + "://" + value) == origin


def origin_variants(value):
    """Exact SDK same-origin allowlist. Never use a wildcard port."""
    origin = canonical_origin(value, allow_trailing_slash=True)
    if origin is None:
        raise ValueError("Invalid HTTP(S) origin")
    u = urlsplit(origin)
    return [origin, origin + ":" + str(DEFAULT_PORTS[u.scheme])] if u.port is None else [origin]


def host_variants(value):
    return [urlsplit(origin).netloc for origin in origin_variants(value)]


def canonical_mcp_resource(value, *, allow_trailing_slash=False):
    """Only the exact /mcp resource, with same-origin default-port equivalence."""
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or "?" in value or "#" in value:
        return None
    try:
        u = urlsplit(value)
        if (u.path.rstrip("/") if allow_trailing_slash else u.path) != "/mcp":
            return None
        origin = canonical_origin(u.scheme + "://" + u.netloc)
        return origin + "/mcp" if origin else None
    except (TypeError, ValueError):
        return None
