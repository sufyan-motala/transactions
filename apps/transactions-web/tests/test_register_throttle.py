import re
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from transactions_web.app import create_app
from transactions_web.auth import RegisterThrottle

START = datetime(2026, 1, 1, tzinfo=UTC)
IP = "203.0.113.10"
OTHER_IP = "198.51.100.20"


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


def make_throttle(clock: Clock | None = None, limit: int = 3) -> RegisterThrottle:
    return RegisterThrottle(limit=limit, window=timedelta(hours=1), clock=clock or Clock())


def test_allows_attempts_under_the_limit():
    throttle = make_throttle()
    assert [throttle.begin_attempt(IP) for _ in range(3)] == [True, True, True]


def test_blocks_attempts_over_the_limit():
    throttle = make_throttle()
    results = [throttle.begin_attempt(IP) for _ in range(5)]
    assert results == [True, True, True, False, False]
    # Refused attempts aren't counted, so the block still ends with the window.
    assert throttle.clients.count(IP) == 3


def test_allows_again_after_the_window():
    clock = Clock()
    throttle = make_throttle(clock)
    for _ in range(3):
        assert throttle.begin_attempt(IP)
    assert not throttle.begin_attempt(IP)
    clock.now = START + timedelta(minutes=59)
    assert not throttle.begin_attempt(IP)
    clock.now = START + timedelta(hours=1)
    assert throttle.begin_attempt(IP)


def test_clients_are_isolated():
    throttle = make_throttle()
    for _ in range(3):
        throttle.begin_attempt(IP)
    assert not throttle.begin_attempt(IP)
    assert throttle.begin_attempt(OTHER_IP)


def test_ipv6_clients_are_grouped_by_their_64_prefix():
    throttle = make_throttle()
    for i in range(3):
        assert throttle.begin_attempt(f"2001:db8:1:1::{i + 1}")
    assert not throttle.begin_attempt("2001:db8:1:1:ffff::9")
    assert throttle.begin_attempt("2001:db8:1:2::1")


# Through the register route


def _post(client: TestClient, username: str, password: str = "password", headers=None):
    page = client.get("/register").text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page)
    assert match
    return client.post(
        "/register",
        data={"username": username, "password": password, "csrf_token": match.group(1)},
        headers=headers,
        follow_redirects=False,
    )


def _app(settings, limit: int = 3):
    app = create_app(settings)
    app.state.register_throttle.clients.limit = limit
    return app


def test_register_is_throttled_after_repeated_attempts(settings, fake_provider):
    app = _app(settings)
    with TestClient(app, client=(IP, 50000)) as client:
        # Rejected attempts count, so usernames can't be probed without limit.
        assert _post(client, "alice", "short").status_code == 400
        assert _post(client, "alice").status_code == 303
        client.cookies.clear()
        assert _post(client, "alice").status_code == 400  # taken
        response = _post(client, "bob")
        assert response.status_code == 429
        assert "Too many registration attempts" in response.text


def test_successful_registrations_count_too(settings, fake_provider):
    app = _app(settings, limit=2)
    with TestClient(app, client=(IP, 50000)) as client:
        assert _post(client, "a1").status_code == 303
        client.cookies.clear()
        assert _post(client, "a2").status_code == 303
        client.cookies.clear()
        assert _post(client, "a3").status_code == 429


def test_one_client_does_not_block_another_on_register(settings, fake_provider):
    app = _app(settings, limit=1)
    with TestClient(app, client=(IP, 50000)) as a, TestClient(app, client=(OTHER_IP, 50000)) as b:
        assert _post(a, "alice").status_code == 303
        assert _post(a, "carol").status_code == 429
        assert _post(b, "bob").status_code == 303


def test_forwarded_for_is_ignored_on_register_by_default(settings, fake_provider):
    app = _app(settings, limit=2)
    with TestClient(app, client=(IP, 50000)) as client:
        for i in range(2):
            assert _post(client, f"u{i}", "short", {"X-Forwarded-For": f"192.0.2.{i}"}).status_code == 400
        assert _post(client, "u9", "short", {"X-Forwarded-For": "192.0.2.99"}).status_code == 429
