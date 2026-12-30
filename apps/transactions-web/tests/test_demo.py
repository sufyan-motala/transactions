"""Demo mode: a sandbox with sample data per visitor, without signing in."""

import asyncio
import html
import itertools
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from transactions_web import demo
from transactions_web.app import create_app
from transactions_web.config import ConfigError, Settings
from transactions_web.db import utcnow
from transactions_web.models import Account, Connection, Link, Transaction, User
from transactions_web.network import parse_trusted_proxies

HTMX = {"HX-Request": "true"}
NOTICE = "Demo with sample data. Resets after 24 hours."


@pytest.fixture
def demo_settings(settings) -> Settings:
    return replace(settings, demo_mode=True)


@pytest.fixture
def demo_app(demo_settings) -> FastAPI:
    return create_app(demo_settings)


@pytest.fixture
def demo_client(demo_app) -> Iterator[TestClient]:
    with TestClient(demo_app) as client:
        yield client


@pytest.fixture
def db(demo_app) -> Engine:
    return demo_app.state.engine


def visitor(app: FastAPI, ip: str = "203.0.113.10") -> TestClient:
    """Another browser, from ``ip``. Use inside the ``demo_client`` fixture, which runs the app."""
    return TestClient(app, client=(ip, 50000))


def csrf_token(client: TestClient) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/settings").text)
    assert match, "page has no CSRF token"
    return match.group(1)


def count(engine: Engine, model: type) -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def usernames(engine: Engine) -> list[str]:
    with Session(engine) as session:
        return list(session.scalars(select(User.username).order_by(User.id)))


def assert_no_data(engine: Engine) -> None:
    for model in (User, Link, Connection, Account, Transaction):
        assert count(engine, model) == 0, model.__name__


def test_first_visit_lands_on_a_populated_dashboard(demo_client, db):
    response = demo_client.get("/")

    assert response.status_code == 200
    assert [r.status_code for r in response.history] == [303]
    [username] = usernames(db)
    assert username.startswith("demo-")
    assert count(db, Link) == 1
    assert count(db, Account) == 3
    assert count(db, Transaction) > 150

    with Session(db) as session:
        newest = session.scalars(select(Transaction).order_by(Transaction.occurred_at.desc())).first()
        assert newest is not None
        assert html.escape(newest.display_name) in response.text
    assert NOTICE in response.text
    assert "https://github.com/sufyan-motala/transactions" in response.text


def test_the_same_visitor_keeps_their_sandbox(demo_client, db):
    demo_client.get("/")
    demo_client.get("/")
    demo_client.get("/settings")

    assert len(usernames(db)) == 1


def test_the_requested_page_is_shown_after_the_sandbox_is_made(demo_client):
    response = demo_client.get("/settings", follow_redirects=False)

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/settings?sandbox=")
    page = demo_client.get(location).text
    assert "Maple Leaf Bank" in page
    assert "Rewards Visa" in page


def test_each_visitor_gets_their_own_sandbox(demo_client, demo_app, db):
    demo_client.get("/")
    with visitor(demo_app) as other:
        other.get("/")
        # Hiding a link in one sandbox doesn't hide anything in the other.
        [other_link_id] = [link.id for link in _links(db) if link.user_id == _user_id(db, 1)]
        other.post(f"/links/{other_link_id}/visibility", data={"hidden": "true", "csrf_token": csrf_token(other)})
        assert other.get("/").text.count("data-month-row") == 0

    assert len(set(usernames(db))) == 2
    assert demo_client.get("/").text.count("data-month-row") > 0
    first_user_link = next(link for link in _links(db) if link.user_id == _user_id(db, 0))
    assert not first_user_link.hidden


@pytest.mark.parametrize("path", ["/login", "/register"])
def test_login_and_registration_go_to_the_dashboard(demo_client, db, path):
    assert demo_client.get(path, follow_redirects=False).headers["location"] == "/"
    response = demo_client.post(path, data={"username": "eve", "password": "password1"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert usernames(db) == []


def test_only_sample_data_can_be_connected(demo_client, db):
    demo_client.get("/")
    token = csrf_token(demo_client)

    settings_page = demo_client.get("/settings").text
    assert 'hx-get="/connect/demo"' in settings_page
    assert "Demo Bank" in settings_page
    assert "/connect/simplefin" not in settings_page
    assert "/connect/simplefin" not in demo_client.get("/connect", headers=HTMX).text
    assert demo_client.get("/connect/simplefin").status_code == 404
    response = demo_client.post(
        "/connect/simplefin", data={"token": "aHR0cHM6Ly9leGFtcGxlLmNvbQ==", "csrf_token": token}
    )
    assert response.status_code == 404
    assert {link.provider for link in _links(db)} == {"demo"}


def test_adding_sample_accounts_up_to_the_limit(demo_client, db):
    demo_client.get("/")
    token = csrf_token(demo_client)
    form = demo_client.get("/connect/demo", headers=HTMX).text
    assert 'name="token"' in form

    for _ in range(demo.MAX_LINKS_PER_SANDBOX - 1):
        demo_client.post("/connect/demo", data={"token": "random", "csrf_token": token})
    assert count(db, Link) == demo.MAX_LINKS_PER_SANDBOX

    response = demo_client.post("/connect/demo", data={"token": "random", "csrf_token": token})
    assert "at most 3 connections" in response.text
    assert count(db, Link) == demo.MAX_LINKS_PER_SANDBOX
    # Each link gets its own seed, so its own data.
    with Session(db) as session:
        amounts = [
            sorted(
                session.scalars(
                    select(Transaction.amount).join(Account).join(Connection).where(Connection.link_id == link.id)
                )
            )
            for link in _links(db)
        ]
    assert all(amounts)
    assert amounts[0] != amounts[1]


def test_sync_button_works_for_sample_data(demo_client):
    demo_client.get("/")

    response = demo_client.post("/sync", headers={"X-CSRF-Token": csrf_token(demo_client), **HTMX})

    assert response.status_code == 200
    assert "data-month-row" in response.text


def test_reset_deletes_the_sandbox_and_starts_a_new_one(demo_client, db):
    demo_client.get("/")
    [first] = usernames(db)
    assert "Reset demo" in demo_client.get("/settings").text
    assert "Sign Out" not in demo_client.get("/settings").text

    response = demo_client.post("/logout", data={"csrf_token": csrf_token(demo_client)}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert_no_data(db)
    demo_client.get("/")
    [second] = usernames(db)
    assert second != first


@pytest.mark.parametrize(
    ("method", "path", "headers"),
    [
        ("GET", "/healthz", {}),
        ("GET", "/static/app.js", {}),
        ("GET", "/static/manifest.json", {}),
        ("GET", "/sw.js", {}),
        ("GET", "/favicon.ico", {}),
        ("GET", "/nope", {}),
        ("HEAD", "/", {}),
        ("POST", "/sync", {}),
        ("POST", "/logout", {}),
        ("GET", "/", HTMX),
        ("GET", "/transactions?before=1", HTMX),
    ],
)
def test_no_sandbox_without_a_page_view(demo_client, db, method, path, headers):
    response = demo_client.request(method, path, headers=headers, follow_redirects=False)

    assert response.status_code != 500
    assert usernames(db) == []


def test_htmx_requests_without_a_sandbox_are_sent_to_the_dashboard(demo_client):
    assert demo_client.get("/transactions?before=1", headers=HTMX).headers["HX-Redirect"] == "/"


def test_new_sandboxes_per_ip_are_limited(demo_client, demo_app, db):
    for _ in range(demo.SANDBOXES_PER_IP):
        with visitor(demo_app, "198.51.100.7") as client:
            assert client.get("/").status_code == 200

    with visitor(demo_app, "198.51.100.7") as client:
        response = client.get("/")
    assert response.status_code == 429
    assert "Retry-After" in response.headers
    assert len(usernames(db)) == demo.SANDBOXES_PER_IP

    # Others are unaffected, including the visitors who already have a sandbox.
    with visitor(demo_app, "198.51.100.8") as client:
        assert client.get("/").status_code == 200


def test_per_ip_limit_uses_the_trusted_proxy_header(settings):
    app = create_app(replace(settings, demo_mode=True, trusted_proxies=parse_trusted_proxies("192.0.2.1")))
    app_state_limit = 2
    with TestClient(app, client=("192.0.2.1", 1)) as proxy:
        app.state.demo.rate_limit.limit = app_state_limit
        for client_number in range(app_state_limit + 1):
            proxy.cookies.clear()
            assert proxy.get("/", headers={"X-Forwarded-For": f"203.0.113.{client_number}"}).status_code == 200
        proxy.cookies.clear()
        assert proxy.get("/", headers={"X-Forwarded-For": "203.0.113.0"}).status_code == 200
        proxy.cookies.clear()
        assert proxy.get("/", headers={"X-Forwarded-For": "203.0.113.0"}).status_code == 429


def test_a_client_without_cookies_starts_one_sandbox_and_is_told_to_enable_them(demo_client, demo_app, db):
    with visitor(demo_app) as client:
        first = client.get("/", follow_redirects=False)
        assert first.status_code == 303
        location = first.headers["location"]
        client.cookies.clear()

        response = client.get(location)
        # Again, as a link preview bot might.
        again = client.get(location)

    assert response.status_code == again.status_code == 200
    assert "Enable cookies" in response.text
    assert response.headers["content-type"].startswith("text/plain")
    assert len(usernames(db)) == 1


def test_the_cookies_page_is_only_for_a_fresh_genuine_marker(demo_client, demo_app, db, monkeypatch):
    secret = demo_app.state.settings.secret_key
    forged = f"{int(demo.time.time())}.{'0' * 32}"
    stale = demo._marker(secret, now=demo.time.time() - demo.MARKER_LIFETIME.total_seconds() - 5)
    other_key = demo._marker("another-secret-key-that-is-long-enough")

    for marker in (forged, stale, other_key, "", "nonsense"):
        with visitor(demo_app) as client:
            response = client.get("/", params={"sandbox": marker})
        assert response.status_code == 200
        assert "Enable cookies" not in response.text
    assert len(usernames(db)) == 5


def test_the_marked_redirect_keeps_the_query_and_stays_on_this_site(demo_client, demo_app):
    with visitor(demo_app) as client:
        response = client.get("/transactions?before=1&sandbox=old", follow_redirects=False)
    location = response.headers["location"]
    assert location.startswith("/transactions?before=1&sandbox=")
    assert "old" not in location

    # Whatever the query holds, the redirect is to a path on this site.
    with visitor(demo_app, "203.0.113.11") as client:
        response = client.get(
            "/", params={"next": "https://evil.example", "sandbox": "//evil.example"}, follow_redirects=False
        )
    location = response.headers["location"]
    assert location.startswith("/?next=https%3A%2F%2Fevil.example&sandbox=")
    assert "//evil.example" not in location


def test_robots_are_asked_to_stay_away(demo_client, db):
    response = demo_client.get("/robots.txt")

    assert response.status_code == 200
    assert response.text == "User-agent: *\nDisallow: /\n"
    assert usernames(db) == []


def test_large_request_bodies_are_refused(demo_client, db):
    demo_client.get("/")
    token = csrf_token(demo_client)
    links = count(db, Link)

    response = demo_client.post("/connect/demo", data={"token": "x" * 1_000_000, "csrf_token": token})
    assert response.status_code == 413

    def chunks():
        yield f"csrf_token={token}&token=".encode()
        for _ in range(100):
            yield b"x" * 1024

    response = demo_client.post(
        "/connect/demo", content=chunks(), headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    assert response.status_code == 413
    assert count(db, Link) == links

    # A normal form still works.
    demo_client.post("/connect/demo", data={"token": "random", "csrf_token": token})
    assert count(db, Link) == links + 1


def test_the_posted_token_is_ignored_and_credentials_stay_small(demo_client, db):
    demo_client.get("/")
    token = csrf_token(demo_client)

    demo_client.post("/connect/demo", data={"token": "x" * 15_000, "csrf_token": token})
    demo_client.post("/connect/demo", data={"token": "x" * 15_000, "csrf_token": token})

    links = _links(db)
    assert len(links) == 3
    assert all(len(link.encrypted_credentials) < 500 for link in links)
    # Each connection still gets its own data, whatever the token.
    assert links[1].encrypted_credentials != links[2].encrypted_credentials


def test_connects_per_sandbox_are_rate_limited(demo_client, demo_app, db):
    demo_app.state.demo.connects.limit = 2
    demo_client.get("/")
    token = csrf_token(demo_client)

    for _ in range(2):
        demo_client.post("/connect/demo", data={"token": "random", "csrf_token": token})
        [_, added] = _links(db)
        demo_client.post(f"/links/{added.id}/delete", data={"csrf_token": token})

    response = demo_client.post("/connect/demo", data={"token": "random", "csrf_token": token})
    assert "Too many connections were added recently" in response.text
    assert count(db, Link) == 1


def test_new_sandboxes_are_limited_globally(demo_client, demo_app, db):
    sandboxes: demo.Sandboxes = demo_app.state.demo
    sandboxes.global_rate_limit.limit = 2
    for number in range(2):
        with visitor(demo_app, f"203.0.113.{40 + number}") as client:
            assert client.get("/").status_code == 200

    with visitor(demo_app, "203.0.113.50") as client:
        response = client.get("/")
    assert response.status_code == 503
    assert "busy" in response.text
    assert 0 < int(response.headers["Retry-After"]) <= 600
    assert len(usernames(db)) == 2

    # The refused visitor's own quota wasn't used up, and the limit lifts as the window slides.
    sandboxes.global_rate_limit.clock = lambda: utcnow() + demo.NEW_SANDBOXES_WINDOW
    with visitor(demo_app, "203.0.113.50") as client:
        assert client.get("/").status_code == 200
    assert sandboxes.rate_limit._created[auth_key("203.0.113.50")].__len__() == 1


def test_demo_mode_refuses_to_start_over_a_real_database(demo_settings, demo_app):
    with TestClient(demo_app):
        pass
    with Session(demo_app.state.engine) as session:
        session.add(User(username="alice", password_hash="unused"))
        session.commit()

    with pytest.raises(ConfigError, match="not demo sandboxes"), TestClient(create_app(demo_settings)):
        pass
    # Normal mode is unaffected.
    with TestClient(create_app(replace(demo_settings, demo_mode=False))) as client:
        assert client.get("/healthz").status_code == 200


def auth_key(ip: str) -> str:
    return demo.auth.client_key(ip)


def test_rate_limit_window_slides():
    now = [utcnow()]
    limit = demo.SandboxRateLimit(2, timedelta(hours=1), lambda: now[0])

    assert limit.allow("203.0.113.1") and limit.allow("203.0.113.1")
    assert not limit.allow("203.0.113.1")
    # IPv6 addresses are counted per /64.
    assert limit.allow("2001:db8::1") and limit.allow("2001:db8::2")
    assert not limit.allow("2001:db8::3")
    now[0] += timedelta(hours=1, seconds=1)
    assert limit.allow("203.0.113.1")


def test_the_oldest_sandboxes_make_way_at_the_cap(demo_client, demo_app, db):
    demo_app.state.demo.max_sandboxes = 2
    demo_client.get("/")
    [first] = usernames(db)
    with visitor(demo_app, "203.0.113.20") as second, visitor(demo_app, "203.0.113.21") as third:
        second.get("/")
        third.get("/")

        remaining = usernames(db)
        assert len(remaining) == 2
        assert first not in remaining
        # The evicted sandbox's data went with it.
        assert count(db, Link) == 2

    # Its visitor just gets a new one.
    assert demo_client.get("/").status_code == 200
    assert len(usernames(db)) == 2


def test_cleanup_deletes_sandboxes_older_than_a_day_with_their_data(demo_client, demo_app, db):
    demo_client.get("/")
    with Session(db) as session:
        session.add(User(username="alice", password_hash="unused", created_at=utcnow() - timedelta(days=30)))
        session.commit()
    sandboxes: demo.Sandboxes = demo_app.state.demo

    assert sandboxes.delete_expired() == 0
    sandboxes.clock = lambda: utcnow() + timedelta(hours=24, minutes=1)
    assert sandboxes.delete_expired() == 1

    assert usernames(db) == ["alice"]
    for model in (Link, Connection, Account, Transaction):
        assert count(db, model) == 0, model.__name__
    # The visitor gets a fresh sandbox.
    sandboxes.clock = utcnow
    assert demo_client.get("/").status_code == 200
    assert len(usernames(db)) == 2


def test_an_old_cookie_does_not_open_a_new_sandbox_with_a_reused_id(demo_client, demo_app, db, monkeypatch):
    versions = itertools.count(1111, 1111)
    monkeypatch.setattr(demo.secrets, "randbelow", lambda _: next(versions))
    demo_client.get("/")
    old_cookies = dict(demo_client.cookies)
    old_id = _user_id(db, 0)
    with Session(db) as session:
        demo_app.state.demo.delete(session, [old_id])
        session.commit()

    with visitor(demo_app) as other:
        other.get("/")
    [new_user] = usernames(db)
    assert _user_id(db, 0) == old_id, "SQLite reused the id, which is what this guards against"

    with visitor(demo_app, "203.0.113.30") as stale:
        stale.cookies.update(old_cookies)
        stale.get("/")
    assert len(usernames(db)) == 2
    assert usernames(db)[0] == new_user


def test_demo_never_makes_outbound_requests(demo_app):
    async def request() -> None:
        async with httpx.AsyncClient(transport=demo.NoNetworkTransport()) as client:
            await client.get("https://example.com")

    with pytest.raises(httpx.ConnectError):
        asyncio.run(request())


def test_normal_mode_hides_and_refuses_the_demo_provider(client, register, csrf):
    register()

    page = client.get("/settings").text
    assert "/connect/demo" not in page
    assert NOTICE not in page
    assert "Sign Out" in page
    assert "/connect/demo" not in client.get("/connect", headers=HTMX).text
    assert client.get("/connect/demo").status_code == 404
    assert client.post("/connect/demo", data={"token": "random", "csrf_token": csrf()}).status_code == 404


def test_normal_mode_still_requires_login(client):
    response = client.get("/", follow_redirects=False)

    assert response.headers["location"] == "/login"


def test_secret_key_is_optional_only_in_demo_mode(monkeypatch, caplog):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("DEMO_MODE", raising=False)
    with pytest.raises(ConfigError, match="SECRET_KEY"):
        Settings.from_env()

    monkeypatch.setenv("DEMO_MODE", "true")
    with caplog.at_level("WARNING", logger="transactions_web.config"):
        settings = Settings.from_env()
    assert settings.demo_mode
    assert len(settings.secret_key) >= 32
    assert "sessions reset" in caplog.text or "resets" in caplog.text

    # A key that is set must still be long enough.
    monkeypatch.setenv("SECRET_KEY", "short")
    with pytest.raises(ConfigError, match="SECRET_KEY"):
        Settings.from_env()

    monkeypatch.setenv("SECRET_KEY", "x" * 32)
    monkeypatch.setenv("DEMO_MODE", "false")
    settings = Settings.from_env()
    assert not settings.demo_mode
    assert settings.secret_key == "x" * 32


def _links(engine: Engine) -> list[Link]:
    with Session(engine) as session:
        return list(session.scalars(select(Link).order_by(Link.id)))


def _user_id(engine: Engine, index: int) -> int:
    with Session(engine) as session:
        return list(session.scalars(select(User.id).order_by(User.id)))[index]


@pytest.mark.parametrize("path", ["/logout", "/links/1/delete"])
def test_plain_post_after_the_session_is_gone_goes_to_the_app_root(demo_client, db, path):
    demo_client.get("/")
    stale_token = csrf_token(demo_client)
    demo_client.cookies.clear()

    response = demo_client.post(path, data={"csrf_token": stale_token}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert len(usernames(db)) == 1
    assert count(db, Link) == 1
