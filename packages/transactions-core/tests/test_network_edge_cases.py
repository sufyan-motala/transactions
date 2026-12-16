import ipaddress

import pytest

from transactions_core import BlockedAddressError
from transactions_core.network import ensure_public_url, is_public_address

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "url",
    ["https://[::1", "https:///path", "https://", "http://bridge.example/", "ftp://bridge.example/", "bridge.example"],
)
async def test_malformed_or_non_https_urls_are_refused_before_resolving(url, dns):
    dns.clear()  # a lookup would raise ProviderUnavailableError instead
    with pytest.raises(BlockedAddressError):
        await ensure_public_url(url)


async def test_invalid_url_error_does_not_echo_the_url():
    with pytest.raises(BlockedAddressError) as excinfo:
        await ensure_public_url("https://user:hunter2@[::1")
    assert "hunter2" not in str(excinfo.value)


async def test_host_with_no_addresses_is_refused(dns):
    dns["empty.example"] = []
    with pytest.raises(BlockedAddressError):
        await ensure_public_url("https://empty.example/")


async def test_ipv6_scope_id_is_ignored(dns):
    dns["scoped.example"] = ["fe80::1%eth0"]
    with pytest.raises(BlockedAddressError):
        await ensure_public_url("https://scoped.example/")


async def test_explicit_port_is_allowed_for_public_host():
    await ensure_public_url("https://bridge.example:8443/path")


def test_teredo_address_embedding_private_ipv4_is_refused():
    # Teredo layout: server = 4 bytes after the 2001:0::/32 prefix, client = last 4 bytes, inverted.
    # Client 10.0.0.5 -> inverted f5ff:fffa.
    address = ipaddress.IPv6Address("2001:0:4136:e378:8000:63bf:f5ff:fffa")
    assert address.teredo is not None
    assert not is_public_address(address)


def test_ordinary_public_addresses_are_allowed():
    assert is_public_address(ipaddress.ip_address("8.8.8.8"))
    assert is_public_address(ipaddress.ip_address("2606:4700:4700::1111"))
    assert is_public_address(ipaddress.ip_address("::ffff:8.8.8.8"))
