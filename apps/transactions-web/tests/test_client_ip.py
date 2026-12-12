import pytest
from starlette.requests import Request

from transactions_web.config import ConfigError, Settings
from transactions_web.network import client_ip, parse_trusted_proxies


def make_request(peer: str | None, forwarded_for: list[str] | None = None) -> Request:
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded_for or []]
    return Request({"type": "http", "headers": headers, "client": (peer, 1234) if peer else None})


def test_parse_trusted_proxies():
    assert parse_trusted_proxies("") == ()
    assert parse_trusted_proxies(" , ") == ()
    proxies = parse_trusted_proxies(" 192.0.2.1 , 198.51.100.0/24,2001:db8::/32 ")
    assert [str(p) for p in proxies] == ["192.0.2.1/32", "198.51.100.0/24", "2001:db8::/32"]
    with pytest.raises(ValueError):
        parse_trusted_proxies("192.0.2.1,not-an-ip")


def test_forwarded_for_is_ignored_without_trusted_proxies():
    assert client_ip(make_request("192.0.2.1", ["203.0.113.10"]), ()) == "192.0.2.1"


def test_forwarded_for_is_ignored_from_an_untrusted_peer():
    request = make_request("192.0.2.99", ["203.0.113.10"])
    assert client_ip(request, parse_trusted_proxies("192.0.2.1")) == "192.0.2.99"


def test_forwarded_for_is_used_from_a_trusted_peer():
    request = make_request("192.0.2.1", ["203.0.113.10"])
    assert client_ip(request, parse_trusted_proxies("192.0.2.0/24")) == "203.0.113.10"


def test_spoofed_leftmost_entries_are_ignored():
    # The client sent its own X-Forwarded-For; the proxy appended the real address.
    request = make_request("192.0.2.1", ["198.51.100.66, 203.0.113.10"])
    assert client_ip(request, parse_trusted_proxies("192.0.2.1")) == "203.0.113.10"


def test_chained_proxies_and_repeated_headers_are_walked_from_the_right():
    request = make_request("192.0.2.1", ["198.51.100.66", "203.0.113.10, 192.0.2.2"])
    assert client_ip(request, parse_trusted_proxies("192.0.2.0/24")) == "203.0.113.10"


def test_invalid_entry_falls_back_to_the_nearest_trusted_hop():
    request = make_request("192.0.2.1", ["203.0.113.10, garbage, 192.0.2.2"])
    assert client_ip(request, parse_trusted_proxies("192.0.2.0/24")) == "192.0.2.2"


def test_only_trusted_hops_resolves_to_the_leftmost():
    request = make_request("192.0.2.1", ["192.0.2.3, 192.0.2.2"])
    assert client_ip(request, parse_trusted_proxies("192.0.2.0/24")) == "192.0.2.3"


def test_missing_forwarded_for_uses_the_peer():
    assert client_ip(make_request("192.0.2.1"), parse_trusted_proxies("192.0.2.1")) == "192.0.2.1"


def test_addresses_are_normalised():
    request = make_request("2001:db8::1", ["2001:DB8:0:0::0:5"])
    assert client_ip(request, parse_trusted_proxies("2001:db8::1")) == "2001:db8::5"


def test_non_ip_peer_is_returned_as_is():
    request = make_request("testclient", ["203.0.113.10"])
    assert client_ip(request, parse_trusted_proxies("192.0.2.1")) == "testclient"
    assert client_ip(make_request(None), ()) == "unknown"


def test_trusted_proxies_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "x" * 32)
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
    assert Settings.from_env().trusted_proxies == ()

    monkeypatch.setenv("TRUSTED_PROXIES", "192.0.2.1,198.51.100.0/24")
    assert [str(p) for p in Settings.from_env().trusted_proxies] == ["192.0.2.1/32", "198.51.100.0/24"]

    monkeypatch.setenv("TRUSTED_PROXIES", "192.0.2.300")
    with pytest.raises(ConfigError, match="TRUSTED_PROXIES"):
        Settings.from_env()


def test_warns_once_when_forwarded_header_comes_from_an_untrusted_peer(caplog: pytest.LogCaptureFixture):
    from transactions_web import network

    network._last_proxy_warning = None
    request = make_request("172.18.0.2", ["203.0.113.10"])
    with caplog.at_level("WARNING", logger="transactions_web.network"):
        client_ip(request, ())
        client_ip(request, ())
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert "TRUSTED_PROXIES" in messages[0] and "172.18.0.2" in messages[0]


def test_warns_again_after_the_interval(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch):
    from transactions_web import network

    network._last_proxy_warning = None
    now = [1000.0]
    monkeypatch.setattr(network.time, "monotonic", lambda: now[0])
    request = make_request("172.18.0.2", ["203.0.113.10"])
    with caplog.at_level("WARNING", logger="transactions_web.network"):
        client_ip(request, ())
        now[0] += network.PROXY_WARNING_INTERVAL + 1
        client_ip(request, ())
    assert len(caplog.records) == 2


def test_forwarded_header_variant_warns(caplog: pytest.LogCaptureFixture):
    from transactions_web import network

    network._last_proxy_warning = None
    request = Request({"type": "http", "headers": [(b"forwarded", b"for=203.0.113.10")], "client": ("10.0.0.2", 1)})
    with caplog.at_level("WARNING", logger="transactions_web.network"):
        client_ip(request, ())
    assert len(caplog.records) == 1


def test_no_warning_without_header_or_from_trusted_peer(caplog: pytest.LogCaptureFixture):
    from transactions_web import network

    network._last_proxy_warning = None
    with caplog.at_level("WARNING", logger="transactions_web.network"):
        client_ip(make_request("192.0.2.1"), ())
        client_ip(make_request("192.0.2.1", ["203.0.113.10"]), parse_trusted_proxies("192.0.2.1"))
    assert caplog.records == []
