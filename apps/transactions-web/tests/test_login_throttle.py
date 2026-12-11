from datetime import UTC, datetime, timedelta

from transactions_web.auth import LoginThrottle

START = datetime(2026, 1, 1, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


def test_blocks_after_max_failures_and_unblocks_after_the_window():
    clock = Clock()
    throttle = LoginThrottle(max_failures=3, window=timedelta(minutes=15), clock=clock)

    for _ in range(2):
        throttle.record_failure("alice")
    assert not throttle.is_blocked("alice")
    throttle.record_failure("alice")
    assert throttle.is_blocked("alice")
    assert not throttle.is_blocked("bob")

    clock.now = START + timedelta(minutes=15)
    assert not throttle.is_blocked("alice")


def test_reset_clears_failures():
    throttle = LoginThrottle(max_failures=2)
    throttle.record_failure("alice")
    throttle.record_failure("alice")
    throttle.reset("alice")
    assert not throttle.is_blocked("alice")


def test_tracked_usernames_are_capped(monkeypatch):
    monkeypatch.setattr(LoginThrottle, "max_tracked", 3)
    throttle = LoginThrottle(max_failures=1)
    for name in ("a", "b", "c", "d"):
        throttle.record_failure(name)
    assert len(throttle._failures) == 3
    assert not throttle.is_blocked("a")
    assert throttle.is_blocked("d")


def _login(client, csrf, password: str):
    return client.post(
        "/login", data={"username": "alice", "password": password, "csrf_token": csrf()}, follow_redirects=False
    )


def test_login_is_throttled_after_repeated_failures(client, csrf, register):
    register("alice")
    client.post("/logout", data={"csrf_token": csrf()})
    client.app.state.login_throttle.max_failures = 3  # type: ignore[attr-defined]

    for _ in range(3):
        assert _login(client, csrf, "wrong-password").status_code == 400

    # Even the right password is refused while blocked.
    response = _login(client, csrf, "password")
    assert response.status_code == 429
    assert "Too many failed attempts" in response.text


def test_successful_login_resets_the_failure_count(client, csrf, register):
    register("alice")
    client.post("/logout", data={"csrf_token": csrf()})
    client.app.state.login_throttle.max_failures = 3  # type: ignore[attr-defined]

    for _ in range(2):
        _login(client, csrf, "wrong-password")
    assert _login(client, csrf, "password").status_code == 303
    client.post("/logout", data={"csrf_token": csrf()})

    for _ in range(2):
        assert _login(client, csrf, "wrong-password").status_code == 400
    assert _login(client, csrf, "password").status_code == 303
