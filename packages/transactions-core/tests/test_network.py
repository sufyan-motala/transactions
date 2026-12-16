import ipaddress
import socket

import httpcore
import httpx
import pytest

from transactions_core import BlockedAddressError, ProviderUnavailableError
from transactions_core.network import (
    PublicOnlyBackend,
    create_provider_transport,
    ensure_public_url,
    is_public_address,
)

pytestmark = pytest.mark.anyio

BLOCKED_ADDRESSES = [
    "127.0.0.1",  # loopback
    "::1",
    "10.0.0.5",  # RFC 1918
    "172.16.0.1",
    "192.168.1.1",
    "fd00::1",  # unique local
    "100.64.0.1",  # shared (CGNAT)
    "169.254.169.254",  # link-local: cloud metadata
    "fe80::1",
    "fd00:ec2::254",
    "224.0.0.1",  # multicast
    "239.1.2.3",
    "ff02::1",
    "0.0.0.0",  # unspecified
    "::",
    "240.0.0.1",  # reserved
    "255.255.255.255",
    "192.0.2.10",  # documentation
    "::ffff:127.0.0.1",  # IPv4-mapped loopback
    "::ffff:169.254.169.254",
    "64:ff9b::a00:5",  # NAT64 of 10.0.0.5
    "64:ff9b::7f00:1",  # NAT64 of 127.0.0.1
    "::7f00:1",  # IPv4-compatible (deprecated) 127.0.0.1
    "::a9fe:a9fe",  # IPv4-compatible 169.254.169.254
    "::101:101",  # IPv4-compatible addresses are refused even with a public IPv4 inside
    "2002:7f00:1::1",  # 6to4 of 127.0.0.1
    "2002:a00:5::1",  # 6to4 of 10.0.0.5
    "2002:a9fe:a9fe::1",  # 6to4 of 169.254.169.254
]


@pytest.mark.parametrize("address", BLOCKED_ADDRESSES)
def test_non_public_addresses_are_blocked(address):
    assert not is_public_address(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", ["1.1.1.1", "2606:4700:4700::1111", "::ffff:1.1.1.1", "64:ff9b::101:101"])
def test_public_addresses_are_allowed(address):
    assert is_public_address(ipaddress.ip_address(address))


async def test_allows_https_url_resolving_to_public_addresses(dns):
    dns["bridge.example"] = ["1.1.1.1", "2606:4700:4700::1111"]

    await ensure_public_url("https://bridge.example/simplefin/claim/abc")


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "fd00::1", "::1"])
async def test_rejects_host_resolving_to_non_public_address(dns, address):
    dns["internal.example"] = [address]

    with pytest.raises(BlockedAddressError, match="internal.example"):
        await ensure_public_url("https://internal.example/claim")


async def test_rejects_host_when_any_resolved_address_is_not_public(dns):
    dns["mixed.example"] = ["1.1.1.1", "192.168.1.1"]

    with pytest.raises(BlockedAddressError):
        await ensure_public_url("https://mixed.example/claim")


@pytest.mark.parametrize(
    "url",
    ["https://127.0.0.1/claim", "https://[::1]:8443/claim", "https://169.254.169.254/latest/meta-data/"],
)
async def test_rejects_ip_literals_without_resolving(url):
    with pytest.raises(BlockedAddressError):
        await ensure_public_url(url)


@pytest.mark.parametrize("url", ["http://bridge.example/claim", "ftp://bridge.example/claim", "not a url"])
async def test_rejects_urls_that_are_not_https(url):
    with pytest.raises(BlockedAddressError):
        await ensure_public_url(url)


async def test_unresolvable_host_is_reported_as_unavailable():
    with pytest.raises(ProviderUnavailableError, match="nowhere.example"):
        await ensure_public_url("https://nowhere.example/claim")


async def test_errors_never_expose_credentials(dns):
    dns["internal.example"] = ["10.0.0.5"]

    with pytest.raises(BlockedAddressError) as exc_info:
        await ensure_public_url("https://user:s3cret@internal.example/simplefin")

    assert "s3cret" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


class RecordingBackend(httpcore.AsyncNetworkBackend):
    """Stands in for the real network: records where connections would go, then fails them."""

    def __init__(self):
        self.connects: list[tuple[str, int]] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connects.append((host, port))
        raise httpcore.ConnectError("no network in tests")


async def test_backend_connects_to_the_address_it_checked(dns):
    dns["bridge.example"] = ["1.1.1.1", "2606:4700:4700::1111"]
    inner = RecordingBackend()

    with pytest.raises(httpcore.ConnectError):
        await PublicOnlyBackend(inner).connect_tcp("bridge.example", 443)

    # Never the host name: the client can't resolve it a second time. Each checked address is tried.
    assert inner.connects == [("1.1.1.1", 443), ("2606:4700:4700::1111", 443)]


async def test_backend_resolves_once_so_rebinding_cannot_swap_the_address(dns, monkeypatch):
    """A DNS server answering public, then private, never gets the second answer used."""
    answers = iter([["1.1.1.1"], ["169.254.169.254"]])
    real_getaddrinfo = socket.getaddrinfo
    calls = 0

    def rebinding(host, port, *args, **kwargs):
        nonlocal calls
        calls += 1
        dns["bridge.example"] = next(answers)
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    inner = RecordingBackend()

    with pytest.raises(httpcore.ConnectError):
        await PublicOnlyBackend(inner).connect_tcp("bridge.example", 443)

    assert calls == 1
    assert inner.connects == [("1.1.1.1", 443)]


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "::ffff:10.0.0.5"])
async def test_backend_refuses_private_addresses(dns, address):
    dns["bridge.example"] = [address]
    inner = RecordingBackend()

    with pytest.raises(BlockedAddressError):
        await PublicOnlyBackend(inner).connect_tcp("bridge.example", 443)

    assert inner.connects == []


async def test_backend_refuses_a_name_with_any_private_address(dns):
    dns["bridge.example"] = ["1.1.1.1", "10.0.0.5"]
    inner = RecordingBackend()

    with pytest.raises(BlockedAddressError):
        await PublicOnlyBackend(inner).connect_tcp("bridge.example", 443)

    assert inner.connects == []


async def test_backend_refuses_ip_literals_and_unix_sockets():
    inner = RecordingBackend()
    backend = PublicOnlyBackend(inner)

    with pytest.raises(BlockedAddressError):
        await backend.connect_tcp("127.0.0.1", 443)
    with pytest.raises(BlockedAddressError):
        await backend.connect_unix_socket("/var/run/docker.sock")

    assert inner.connects == []


async def test_provider_transport_blocks_rebinding_after_the_url_check(dns):
    """ensure_public_url sees a public answer; the connection then finds a private one and is refused."""
    inner = RecordingBackend()
    async with httpx.AsyncClient(transport=create_provider_transport(inner)) as client:
        await ensure_public_url("https://bridge.example/x")
        dns["bridge.example"] = ["10.0.0.5"]

        with pytest.raises(BlockedAddressError):
            await client.get("https://bridge.example/x")

    assert inner.connects == []


async def test_provider_transport_connects_to_the_resolved_address(dns):
    inner = RecordingBackend()
    async with httpx.AsyncClient(transport=create_provider_transport(inner)) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://bridge.example:8443/x")

    assert inner.connects == [("1.1.1.1", 8443)]


def test_default_transport_installs_the_public_only_backend():
    transport = create_provider_transport()

    assert isinstance(transport._pool._network_backend, PublicOnlyBackend)  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
