"""Working out which client a request came from."""

import ipaddress
from collections.abc import Sequence

from starlette.requests import Request

type IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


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


def _parse_ip(value: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_trusted(address: IPAddress, trusted_proxies: Sequence[IPNetwork]) -> bool:
    return any(address in network for network in trusted_proxies)
