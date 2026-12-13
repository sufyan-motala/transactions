import ipaddress

import pytest

from transactions_core import BlockedAddressError, ProviderUnavailableError
from transactions_core.network import ensure_public_url, is_public_address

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
