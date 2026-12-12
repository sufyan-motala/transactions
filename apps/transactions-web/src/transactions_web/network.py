"""Working out which client a request came from."""

import ipaddress
import logging
import time
from collections.abc import Sequence

from starlette.requests import Request

type IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

logger = logging.getLogger(__name__)

PROXY_WARNING_INTERVAL = 3600.0
"""Seconds between repeats of the untrusted-proxy warning."""
_last_proxy_warning: float | None = None


def parse_trusted_proxies(value: str) -> tuple[IPNetwork, ...]:
    """Parses comma-separated IP addresses and CIDR ranges; raises ``ValueError``."""
    return tuple(ipaddress.ip_network(item.strip(), strict=False) for item in value.split(",") if item.strip())


def client_ip(request: Request, trusted_proxies: Sequence[IPNetwork]) -> str:
    """The client's IP address.

    ``X-Forwarded-For`` is only believed when the connection comes from a trusted
    proxy. It is read from the right, skipping trusted proxies, because each proxy
    appends the address it received the request from, while anything further left
    may have been made up by the client.
    """
    peer = request.client.host if request.client else "unknown"
    address = _parse_ip(peer)
    if address is None or not _is_trusted(address, trusted_proxies):
        _warn_if_forwarded(request, peer)
        return str(address or peer)

    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    for entry in reversed([item.strip() for item in forwarded.split(",") if item.strip()]):
        hop = _parse_ip(entry)
        if hop is None:
            # Can't tell who sent it; blame the trusted proxy that passed it on.
            break
        address = hop
        if not _is_trusted(hop, trusted_proxies):
            break
    return str(address)


def _warn_if_forwarded(request: Request, peer: str) -> None:
    """Warns (at most once per interval) about proxy headers from an untrusted peer.

    That usually means the app is behind a reverse proxy but ``TRUSTED_PROXIES``
    isn't set, so every client is counted as the proxy's IP and the per-IP login
    limit applies to all users together.
    """
    global _last_proxy_warning
    if "x-forwarded-for" not in request.headers and "forwarded" not in request.headers:
        return
    now = time.monotonic()
    if _last_proxy_warning is not None and now - _last_proxy_warning < PROXY_WARNING_INTERVAL:
        return
    _last_proxy_warning = now
    logger.warning(
        "Received an X-Forwarded-For/Forwarded header from %s, which is not in TRUSTED_PROXIES, so it is ignored. "
        "If the app is behind a reverse proxy, set TRUSTED_PROXIES to the proxy's address; otherwise all clients "
        "share the proxy's IP and enough failed logins from anyone would block logins for everyone.",
        peer,
    )


def _parse_ip(value: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_trusted(address: IPAddress, trusted_proxies: Sequence[IPNetwork]) -> bool:
    return any(address in network for network in trusted_proxies)
