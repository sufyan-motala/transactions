import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient

from transactions_web import auth
from transactions_web.app import create_app
from transactions_web.auth import LoginThrottle
from transactions_web.network import parse_trusted_proxies

START = datetime(2026, 1, 1, tzinfo=UTC)
IP = "203.0.113.10"
OTHER_IP = "198.51.100.20"


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


def make_throttle(clock: Clock | None = None, per_pair: int = 3) -> LoginThrottle:
    return LoginThrottle(
        per_pair=per_pair, per_ip=6, per_username=9, window=timedelta(minutes=15), clock=clock or Clock()
    )


def test_blocks_a_username_from_one_ip_and_unblocks_after_the_window():
    clock = Clock()
    throttle = make_throttle(clock)

    for _ in range(2):
        throttle.record_failure("alice", IP)
    assert not throttle.is_blocked("alice", IP)
    throttle.record_failure("alice", IP)
    assert throttle.is_blocked("alice", IP)
    assert not throttle.is_blocked("bob", IP)

    clock.now = START + timedelta(minutes=15)
    assert not throttle.is_blocked("alice", IP)


def test_one_ip_cannot_lock_a_username_out_for_other_ips():
    throttle = make_throttle()
    for _ in range(3):
        throttle.record_failure("alice", IP)
    assert throttle.is_blocked("alice", IP)
    assert not throttle.is_blocked("alice", OTHER_IP)


def test_an_ip_guessing_many_usernames_is_blocked_for_all_of_them():
    throttle = make_throttle()
    for name in ("a", "b", "c", "d", "e", "f"):
        throttle.record_failure(name, IP)
    assert throttle.is_blocked("someone-else", IP)
    assert not throttle.is_blocked("someone-else", OTHER_IP)


def test_a_username_is_blocked_everywhere_after_failures_from_many_ips():
    throttle = make_throttle()
    for i in range(9):
        throttle.record_failure("alice", f"192.0.2.{i}")
    assert throttle.is_blocked("alice", OTHER_IP)
    assert not throttle.is_blocked("bob", OTHER_IP)


def test_ipv6_clients_are_grouped_by_their_64_prefix():
    throttle = make_throttle()
    for i in range(3):
        throttle.record_failure("alice", f"2001:db8:1:1::{i + 1}")
    assert throttle.is_blocked("alice", "2001:db8:1:1:ffff::9")
    assert not throttle.is_blocked("alice", "2001:db8:1:2::1")


def test_reset_clears_only_that_ips_failures_for_the_username():
    throttle = make_throttle()
    for _ in range(3):
        throttle.record_failure("alice", IP)
    for i in range(5):
        throttle.record_failure("alice", f"192.0.2.{i}")
    throttle.reset("alice", IP)
    assert not throttle.is_blocked("alice", IP)

    # The username-wide count is kept, so logging in can't wipe out an attack's progress.
    throttle.record_failure("alice", OTHER_IP)
    assert throttle.is_blocked("alice", "192.0.2.200")


def test_begin_attempt_counts_the_attempt_until_it_succeeds():
    throttle = make_throttle()
    attempts = [throttle.begin_attempt("alice", IP) for _ in range(4)]
    # The fourth is refused: the three before it count as failures while they are checked.
    assert [a is not None for a in attempts] == [True, True, True, False]

    first = attempts[0]
    assert first is not None
    throttle.succeeded(first)
    assert not throttle.is_blocked("alice", IP)
    # A success isn't a failure for the IP or the username either.
    assert throttle.ips.count(IP) == 2
    assert throttle.usernames.count("alice") == 2


def test_concurrent_attempts_cannot_exceed_the_limit():
    throttle = make_throttle(per_pair=3)
    barrier = threading.Barrier(20)

    def attempt() -> bool:
        barrier.wait()
        return throttle.begin_attempt("alice", IP) is not None

    with ThreadPoolExecutor(20) as pool:
        allowed = list(pool.map(lambda _: attempt(), range(20)))
    assert allowed.count(True) == 3


def test_tracked_keys_are_capped(monkeypatch):
    monkeypatch.setattr(LoginThrottle, "max_tracked", 3)
    throttle = make_throttle(per_pair=1)
    for name in ("a", "b", "c", "d"):
        throttle.record_failure(name, IP)
    assert len(throttle.pairs._failures) == 3
    assert len(throttle.usernames._failures) == 3
    assert throttle.pairs.count(("a", IP)) == 0
    assert throttle.is_blocked("d", IP)


def test_eviction_of_live_entries_warns_once(monkeypatch, caplog):
    monkeypatch.setattr(LoginThrottle, "max_tracked", 3)
    throttle = make_throttle(per_pair=1)
    with caplog.at_level("WARNING", logger="transactions_web.auth"):
        for name in ("a", "b", "c", "d", "e", "f"):
            throttle.record_failure(name, IP)
    messages = [r.getMessage() for r in caplog.records]
    # One warning per kind of key that overflowed (username+IP and username); rate limited after that.
    assert len(messages) == 2
    assert all("flood" in m for m in messages)


# Through the login route


def _csrf(client: TestClient) -> Callable[[], str]:
    def token() -> str:
        match = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text)
        assert match, "page has no CSRF token"
        return match.group(1)

    return token


def _login(client, csrf, password: str, headers: dict[str, str] | None = None):
    return client.post(
        "/login",
        data={"username": "alice", "password": password, "csrf_token": csrf()},
        headers=headers,
        follow_redirects=False,
    )


def _set_pair_limit(app: FastAPI, limit: int) -> None:
    app.state.login_throttle.pairs.limit = limit


def _register_alice(app: FastAPI) -> None:
    with TestClient(app, client=("192.0.2.250", 50000)) as client:
        csrf = _csrf(client)
        response = client.post("/register", data={"username": "alice", "password": "password", "csrf_token": csrf()})
        assert response.status_code == 200, response.text


def test_login_is_throttled_after_repeated_failures(client, csrf, register):
    register("alice")
    client.post("/logout", data={"csrf_token": csrf()})
    _set_pair_limit(client.app, 3)  # type: ignore[arg-type]

    for _ in range(3):
        assert _login(client, csrf, "wrong-password").status_code == 400

    # Even the right password is refused while blocked.
    response = _login(client, csrf, "password")
    assert response.status_code == 429
    assert "Too many failed attempts" in response.text


def test_successful_login_resets_the_failure_count(client, csrf, register):
    register("alice")
    client.post("/logout", data={"csrf_token": csrf()})
    _set_pair_limit(client.app, 3)  # type: ignore[arg-type]

    for _ in range(2):
        _login(client, csrf, "wrong-password")
    assert _login(client, csrf, "password").status_code == 303
    client.post("/logout", data={"csrf_token": csrf()})

    for _ in range(2):
        assert _login(client, csrf, "wrong-password").status_code == 400
    assert _login(client, csrf, "password").status_code == 303


def test_failures_from_one_client_do_not_lock_out_another(settings, fake_provider):
    app = create_app(settings)
    with TestClient(app, client=(IP, 50000)) as attacker, TestClient(app, client=(OTHER_IP, 50000)) as owner:
        _register_alice(app)
        _set_pair_limit(app, 3)
        attacker_csrf = _csrf(attacker)
        for _ in range(3):
            assert _login(attacker, attacker_csrf, "wrong-password").status_code == 400
        assert _login(attacker, attacker_csrf, "password").status_code == 429

        assert _login(owner, _csrf(owner), "password").status_code == 303


def test_refused_attempts_do_not_count_towards_the_username(settings, fake_provider):
    # Otherwise one blocked client could keep pushing the username to its ceiling.
    app = create_app(settings)
    with TestClient(app, client=(IP, 50000)) as attacker:
        _register_alice(app)
        _set_pair_limit(app, 3)
        csrf = _csrf(attacker)
        for _ in range(3):
            assert _login(attacker, csrf, "wrong-password").status_code == 400
        for _ in range(3):
            assert _login(attacker, csrf, "wrong-password").status_code == 429
        assert app.state.login_throttle.usernames.count("alice") == 3


def test_forwarded_for_is_ignored_by_default(settings, fake_provider):
    app = create_app(settings)
    with TestClient(app, client=(IP, 50000)) as client:
        _register_alice(app)
        _set_pair_limit(app, 3)
        csrf = _csrf(client)
        # Rotating a spoofed header must not dodge the throttle.
        for i in range(3):
            assert _login(client, csrf, "wrong-password", {"X-Forwarded-For": f"192.0.2.{i}"}).status_code == 400
        assert _login(client, csrf, "password", {"X-Forwarded-For": "192.0.2.99"}).status_code == 429


def test_forwarded_for_identifies_clients_behind_a_trusted_proxy(settings, fake_provider):
    app = create_app(replace(settings, trusted_proxies=parse_trusted_proxies("192.0.2.1")))
    with TestClient(app, client=("192.0.2.1", 50000)) as client:
        _register_alice(app)
        _set_pair_limit(app, 3)
        csrf = _csrf(client)
        attacker = {"X-Forwarded-For": IP}
        for _ in range(3):
            assert _login(client, csrf, "wrong-password", attacker).status_code == 400
        assert _login(client, csrf, "password", attacker).status_code == 429

        assert _login(client, csrf, "password", {"X-Forwarded-For": OTHER_IP}).status_code == 303


def test_overlong_usernames_are_refused_without_being_tracked(settings, fake_provider):
    app = create_app(settings)
    with TestClient(app, client=(IP, 50000)) as client:
        csrf = _csrf(client)
        response = client.post(
            "/login",
            data={"username": "a" * (auth.MAX_USERNAME_LENGTH + 1), "password": "password", "csrf_token": csrf()},
        )
        assert response.status_code == 400
        assert "Invalid username or password" in response.text
        throttle = app.state.login_throttle
        assert not throttle.pairs._failures
        assert not throttle.usernames._failures
        assert not throttle.ips._failures


def test_concurrent_wrong_passwords_are_checked_at_most_the_limit(settings, fake_provider, monkeypatch):
    # Logins run in a thread pool; checking the throttle and recording a failure must not race.
    app = create_app(settings)
    checks = 0
    checks_lock = threading.Lock()
    release = threading.Event()

    def slow_verify(password: str, password_hash: str | None) -> bool:
        nonlocal checks
        with checks_lock:
            checks += 1
        release.wait(timeout=10)
        return False

    with TestClient(app, client=(IP, 50000)) as client:
        _register_alice(app)
        _set_pair_limit(app, 3)
        csrf = _csrf(client)
        tokens = [csrf() for _ in range(20)]
        monkeypatch.setattr(auth, "verify_password", slow_verify)
        with ThreadPoolExecutor(20) as pool:
            futures = [
                pool.submit(
                    client.post,
                    "/login",
                    data={"username": "alice", "password": "wrong-password", "csrf_token": token},
                    follow_redirects=False,
                )
                for token in tokens
            ]
            # Everything beyond the limit is refused without waiting for the checks in progress.
            deadline = time.monotonic() + 10
            while sum(f.done() for f in futures) < 17 and time.monotonic() < deadline:
                time.sleep(0.01)
            release.set()
            statuses = sorted(f.result().status_code for f in futures)
    assert checks == 3
    assert statuses == [400] * 3 + [429] * 17
