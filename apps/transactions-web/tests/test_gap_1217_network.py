"""Pins client-IP handling that mutation testing on 2026-12-17 showed was untested."""

import pytest
from starlette.requests import Request

from transactions_web import network
from transactions_web.network import client_ip, parse_trusted_proxies


def test_trusted_proxy_ranges_may_be_written_with_host_bits_set():
    # "192.0.2.1/24" is a common way to write the proxy's subnet; it means 192.0.2.0/24.
    assert [str(p) for p in parse_trusted_proxies("192.0.2.1/24, 2001:db8::1/32")] == [
        "192.0.2.0/24",
        "2001:db8::/32",
    ]


def test_untrusted_proxy_warning_repeats_once_exactly_the_interval_has_passed(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(network, "_last_proxy_warning", None)
    now = [1000.0]
    monkeypatch.setattr(network.time, "monotonic", lambda: now[0])
    request = Request({"type": "http", "headers": [(b"x-forwarded-for", b"203.0.113.10")], "client": ("10.0.0.2", 1)})

    with caplog.at_level("WARNING", logger=network.__name__):
        client_ip(request, ())
        now[0] += network.PROXY_WARNING_INTERVAL - 1
        client_ip(request, ())
        assert len(caplog.records) == 1
        now[0] += 1
        client_ip(request, ())

    assert len(caplog.records) == 2
