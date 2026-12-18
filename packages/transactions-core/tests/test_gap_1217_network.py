"""Pins address checks that mutation testing on 2026-12-17 showed were untested."""

import ipaddress

import pytest

from transactions_core.network import is_public_address


@pytest.mark.skipif(
    not ipaddress.IPv4Address("192.0.0.9").is_global, reason="this Python predates the 192.0.0.9 exception"
)
def test_nat64_addresses_are_judged_by_every_bit_of_the_embedded_ipv4_address():
    # 192.0.0.9 is globally reachable, while its neighbour 192.0.0.8 is IETF-reserved,
    # so dropping even the lowest bit of the embedded address flips the verdict.
    assert is_public_address(ipaddress.ip_address("64:ff9b::c000:9"))
    assert not is_public_address(ipaddress.ip_address("64:ff9b::c000:8"))
