"""Checks that a provider URL points to the public internet before it is requested.

Setup tokens come from users, and registration is open, so a URL decoded from
one (or returned by a server it points to) could otherwise make the server
request its own loopback interface, the local network or a cloud metadata
endpoint such as ``169.254.169.254``. Providers call ``ensure_public_url``
before requesting any URL that came from a user or a third party.

``ensure_public_url`` alone resolves the host separately from the HTTP client's
own lookup, so a DNS server that answers differently the second time (DNS
rebinding) could get past it. ``create_provider_transport`` closes that gap:
its connections are made by a backend that resolves the host, checks every
address and connects to one of those same checked addresses. TLS still uses
the original host name for SNI and certificate verification. Clients that
make provider requests must be built on that transport.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Iterable
from typing import cast

import httpcore
import httpx

from .errors import BlockedAddressError, ProviderUnavailableError

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type SocketOption = tuple[int, int, int] | tuple[int, int, bytes | bytearray] | tuple[int, int, None, int]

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


class PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Connects only to public addresses, using the very addresses it checked.

    The host is resolved once, here; the socket is opened to a validated IP
    literal. Nothing is resolved again between the check and the connection, so
    DNS rebinding can't swap in a private address. The URL's host name is still
    what httpcore passes to ``start_tls``, so SNI and certificate verification
    are unchanged.
    """

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None):
        self._inner: httpcore.AsyncNetworkBackend = inner or cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await _resolve(host, port)
        if not addresses or not all(is_public_address(address) for address in addresses):
            raise BlockedAddressError(
                f"The server {host} is on a private, local or reserved network address, which is not allowed."
            )
        error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    str(address), port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                error = e
        raise error or httpcore.ConnectError(f"Could not connect to {host}.")

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[SocketOption] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedAddressError("Unix sockets are not allowed.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def create_provider_transport(inner: httpcore.AsyncNetworkBackend | None = None) -> httpx.AsyncHTTPTransport:
    """An HTTP transport whose connections go only to public addresses, immune to DNS rebinding.

    Use it for every ``httpx.AsyncClient`` that providers make requests with.
    Giving a client a transport also stops httpx reading proxy settings from the
    environment, which is required: a proxy would resolve the host itself.
    """
    transport = httpx.AsyncHTTPTransport()
    pool = getattr(transport, "_pool", None)
    if not isinstance(pool, httpcore.AsyncConnectionPool) or not hasattr(pool, "_network_backend"):
        # Fail closed: an httpx/httpcore upgrade that moves this must not silently drop the pin.
        raise RuntimeError("Cannot install the public-only network backend: unsupported httpx/httpcore version.")
    # httpcore hands this backend to each connection it opens; httpx offers no public way to set it.
    transport._pool._network_backend = PublicOnlyBackend(inner)  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    return transport


IDENTITY_ENCODING = {"Accept-Encoding": "identity"}
"""Headers asking for an uncompressed body; pass them on requests whose body goes through ``read_limited``."""


async def read_limited(response: httpx.Response, limit: int) -> bytes:
    """The body of a streamed ``response``, refusing more than ``limit`` bytes.

    Provider servers can be chosen by users, so a body may be endless or a
    decompression bomb. Only uncompressed bodies are accepted (request them
    with ``IDENTITY_ENCODING``): a compressed one could decode to a huge chunk
    before any size check ran. Reading stops as soon as the body passes
    ``limit``, and ``ProviderUnavailableError`` is raised instead of filling memory.
    """
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in ("", "identity"):
        raise ProviderUnavailableError("The server sent a compressed response, which is not accepted.")
    body = bytearray()
    async for chunk in response.aiter_raw():
        body += chunk
        if len(body) > limit:
            raise ProviderUnavailableError(f"The server's response was too large (over {_format_size(limit)}).")
    return bytes(body)


def _format_size(size: int) -> str:
    if size >= 1024 * 1024 and size % (1024 * 1024) == 0:
        return f"{size // (1024 * 1024)} MiB"
    return f"{size // 1024} KiB"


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
