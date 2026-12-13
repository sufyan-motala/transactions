"""Checks that a provider URL points to the public internet before it is requested.

Setup tokens come from users, and registration is open, so a URL decoded from
one (or returned by a server it points to) could otherwise make the server
request its own loopback interface, the local network or a cloud metadata
endpoint such as ``169.254.169.254``. Providers call ``ensure_public_url``
before requesting any URL that came from a user or a third party.

The host is resolved here and again by the HTTP client when it connects, so a
DNS server that answers differently the second time (DNS rebinding) can still
get past this check. It stops direct use of private addresses and hostnames
that plainly resolve to them.
"""

import asyncio
import ipaddress
import socket

import httpx

from .errors import BlockedAddressError, ProviderUnavailableError

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

_NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")
"""Deprecated IPv4-compatible addresses (``::a.b.c.d``), which some stacks still route over IPv4."""


async def ensure_public_url(url: str | httpx.URL) -> None:
    """Raises ``BlockedAddressError`` unless ``url`` is HTTPS and its host resolves only to public addresses.

    Every address the host resolves to is checked, since the client may connect
    to any of them. Raises ``ProviderUnavailableError`` if the host can't be
    resolved. Error messages name the host at most, never the URL, which may
    contain credentials.
    """
    try:
        url = httpx.URL(url)
    except httpx.InvalidURL:
        raise BlockedAddressError("The server address is not a valid URL.") from None
    if url.scheme != "https":
        raise BlockedAddressError("The server address must use HTTPS.")
    host = url.host
    if not host:
        raise BlockedAddressError("The server address has no host name.")

    addresses = await _resolve(host, url.port or 443)
    if not addresses or not all(is_public_address(address) for address in addresses):
        raise BlockedAddressError(
            f"The server {host} is on a private, local or reserved network address, which is not allowed."
        )


def is_public_address(address: IPAddress) -> bool:
    """Whether ``address`` is a globally routable unicast address.

    Rejects loopback, private (RFC 1918, unique local), shared (CGNAT),
    link-local (including cloud metadata endpoints), multicast, unspecified,
    documentation and reserved addresses. IPv4 addresses embedded in IPv6 ones
    are checked too: IPv4-mapped and NAT64 addresses are checked as IPv4, and
    6to4 and Teredo addresses must be public both as IPv6 and in the IPv4
    addresses they carry. Deprecated IPv4-compatible addresses (``::/96``) are
    always refused.
    """
    candidates: list[IPAddress] = [address]
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            candidates = [address.ipv4_mapped]
        elif address in _NAT64_PREFIX:
            candidates = [ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)]
        elif address in _IPV4_COMPATIBLE:
            return False
        elif address.sixtofour is not None:
            candidates.append(address.sixtofour)
        elif address.teredo is not None:
            candidates.extend(address.teredo)
    return all(candidate.is_global and not candidate.is_multicast for candidate in candidates)


async def _resolve(host: str, port: int) -> list[IPAddress]:
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ProviderUnavailableError(f"Could not resolve the server {host}.") from None
    # The address may carry an IPv6 scope such as "%eth0"; it doesn't change the address's range.
    return [ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]) for info in infos]
