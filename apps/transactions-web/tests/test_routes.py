import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from transactions_core import FetchIssue, ProviderError
from transactions_web import auth
from transactions_web.app import create_app
from transactions_web.db import utcnow
from transactions_web.models import Link, User
from transactions_web.queries import PAGE_SIZE
from transactions_web.sync import SyncService

NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)
"""Mid-month, so a page of transactions minutes apart never spans two months."""


def _find(pattern: str, text: str) -> str:
    """The first group of ``pattern`` in ``text``, failing the test if absent."""
    match = re.search(pattern, text)
    assert match, f"{pattern!r} not found"
    return match.group(1)


def _connect(client, csrf, token="token"):
    return client.post("/connect/fake", data={"token": token, "csrf_token": csrf()})


def test_pages_require_login(client):
    response = client.get("/", follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/login")


def test_htmx_requests_are_redirected_by_header(client):
    response = client.get("/transactions?before=1", headers={"HX-Request": "true"}, follow_redirects=False)
    assert response.headers["HX-Redirect"] == "/login"


def test_registering_a_name_taken_concurrently_is_refused(client, csrf, monkeypatch):
    # Another request registers the same name after this one checked it was free.
    hash_password = auth.hash_password

    def hash_and_register_elsewhere(password: str) -> str:
        with Session(client.app.state.engine) as other:  # type: ignore[attr-defined]
            other.add(User(username="alice", password_hash=hash_password("other-password")))
            other.commit()
        return hash_password(password)

    monkeypatch.setattr(auth, "hash_password", hash_and_register_elsewhere)
    response = client.post(
        "/register", data={"username": "alice", "password": "password", "csrf_token": csrf()}, follow_redirects=False
    )
    assert response.status_code == 400
    assert "Username is taken" in response.text


def test_register_login_and_logout(client, csrf, register):
    register("alice")
    assert "Transactions" in client.get("/").text

    client.post("/logout", data={"csrf_token": csrf()})
    assert client.get("/", follow_redirects=False).status_code == 303

    response = client.post("/login", data={"username": "alice", "password": "password", "csrf_token": csrf()})
    assert response.url.path == "/"


def _replay(client, cookie: str):
    """Swaps the client's session cookie for ``cookie``, as if it had been copied."""
    client.cookies.clear()
    client.cookies.set("session", cookie)


def test_session_cookie_replayed_after_logout_is_rejected(client, csrf, register):
    register("alice")
    copied = client.cookies["session"]
    client.post("/logout", data={"csrf_token": csrf()})

    _replay(client, copied)
    response = client.get("/", follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/login")


def test_logout_signs_out_every_session_of_the_user(client, csrf, register):
    register("alice")
    other_device = client.cookies["session"]
    response = client.post("/login", data={"username": "alice", "password": "password", "csrf_token": csrf()})
    assert response.url.path == "/"

    client.post("/logout", data={"csrf_token": csrf()})

    _replay(client, other_device)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_logging_in_again_after_logout_works(client, csrf, register):
    register("alice")
    client.post("/logout", data={"csrf_token": csrf()})

    response = client.post(
        "/login", data={"username": "alice", "password": "password", "csrf_token": csrf()}, follow_redirects=False
    )
    assert (response.status_code, response.headers["location"]) == (303, "/")
    assert client.get("/", follow_redirects=False).status_code == 200


def test_revoked_session_cannot_sign_out_newer_sessions(client, csrf, register):
    register("alice")
    revoked = client.cookies["session"]
    revoked_csrf = csrf()
    client.post("/logout", data={"csrf_token": revoked_csrf})
    client.post("/login", data={"username": "alice", "password": "password", "csrf_token": csrf()})
    current = client.cookies["session"]

    _replay(client, revoked)
    client.post("/logout", data={"csrf_token": revoked_csrf})

    _replay(client, current)
    assert client.get("/", follow_redirects=False).status_code == 200


def test_login_rejects_bad_credentials(client, csrf, register):
    register("alice")
    client.cookies.clear()

    for username, password in [("alice", "wrong"), ("nobody", "password")]:
        response = client.post("/login", data={"username": username, "password": password, "csrf_token": csrf()})
        assert response.status_code == 400
        assert "Invalid username or password" in response.text


def test_register_rejects_taken_username(client, csrf, register):
    register("alice")
    client.cookies.clear()

    response = client.post("/register", data={"username": "alice", "password": "password", "csrf_token": csrf()})
    assert response.status_code == 400
    assert "Username is taken" in response.text


@pytest.mark.parametrize(
    ("username", "password", "error"),
    [
        ("  ", "password", "Username is required"),
        ("a" * 65, "password", "Username must be at most 64 characters"),
        ("al\nice", "password", "Username can&#39;t contain control characters"),
        ("alice", "short", "Password must be at least 8 characters"),
        ("alice", "é" * 37, "Password must be at most 72 bytes"),
    ],
)
def test_register_validates_input(client, csrf, username, password, error):
    response = client.post("/register", data={"username": username, "password": password, "csrf_token": csrf()})

    assert response.status_code == 400
    assert error in response.text
    assert client.get("/", follow_redirects=False).status_code == 303


def test_rejects_posts_without_csrf_token(client, register):
    register()
    assert client.post("/connect/fake", data={"token": "t"}).status_code == 403
    assert client.post("/sync", headers={"X-CSRF-Token": "wrong"}).status_code == 403


def test_connect_shows_accounts_and_transactions(client, csrf, register, fake_provider, make_result, make_transaction):
    register()
    fake_provider.result = make_result(
        [
            make_transaction("T1", datetime(2026, 10, 15, 14, tzinfo=UTC), amount="-33.29", payee="Coffee Shop"),
            make_transaction("T2", None, amount="-5.00"),
            make_transaction("T3", datetime(2026, 9, 30, 12, tzinfo=UTC), amount="2500.00"),
        ]
    )

    settings_page = _connect(client, csrf).text
    assert "Fake Bank" in settings_page
    assert "Chequing" in settings_page
    assert "$1,500.25" in settings_page

    dashboard = client.get("/").text
    assert "Coffee Shop" in dashboard
    assert "$33.29" in dashboard
    assert "$2,500.00" in dashboard
    assert "Pending" in dashboard
    assert "October 2026" in dashboard
    assert "September 2026" in dashboard
    assert "Thu, Oct 15" in dashboard


def test_connect_with_invalid_token_returns_to_the_form_with_an_error(client, csrf, register):
    register()

    response = client.post("/connect/fake", data={"token": "bad", "csrf_token": csrf()}, follow_redirects=False)

    assert response.headers["location"] == "/connect/fake"
    assert "Could not connect: That setup token is not valid." in client.get("/settings").text


def test_manual_sync_returns_fresh_transactions(client, csrf, register, fake_provider, make_result, make_transaction):
    register()
    _connect(client, csrf)
    fake_provider.result = make_result([make_transaction("NEW", NOW, payee="Fresh Payee")])

    response = client.post("/sync", headers={"X-CSRF-Token": csrf(), "HX-Request": "true"})

    assert "Fresh Payee" in response.text
    assert 'id="sync-status"' in response.text
    assert 'hx-swap-oob="true"' in response.text


def test_infinite_scroll_pages_through_transactions(
    client, csrf, register, fake_provider, make_result, make_transaction
):
    register()
    count = PAGE_SIZE + 5
    fake_provider.result = make_result(
        [make_transaction(f"T{i}", NOW - timedelta(minutes=i), payee=f"Payee {i:03}") for i in range(count)]
    )
    _connect(client, csrf)

    first_page = client.get("/").text
    next_page_url = _find(r'hx-get="(/transactions\?[^"]+)"', first_page).replace("&amp;", "&")
    second_page = client.get(next_page_url).text

    payees = re.findall(r"Payee \d{3}", first_page + second_page)
    assert payees == [f"Payee {i:03}" for i in range(count)]
    assert "/transactions?before=" not in second_page
    # The second page continues the same month without repeating its header.
    assert "<h2" not in second_page


def test_infinite_scroll_accepts_links_without_the_cursor_time(
    client, csrf, register, fake_provider, make_result, make_transaction
):
    # Pages rendered before the cursor carried its time link with only ``before``.
    register()
    count = PAGE_SIZE + 5
    fake_provider.result = make_result(
        [make_transaction(f"T{i}", NOW - timedelta(minutes=i), payee=f"Payee {i:03}") for i in range(count)]
    )
    _connect(client, csrf)

    next_page_url = _find(r'hx-get="(/transactions\?[^"&]+)', client.get("/").text)
    second_page = client.get(next_page_url).text

    assert re.findall(r"Payee \d{3}", second_page) == [f"Payee {i:03}" for i in range(PAGE_SIZE, count)]
    assert "<h2" not in second_page


def test_infinite_scroll_continues_after_sync_removes_the_last_loaded_row(
    client, csrf, register, fake_provider, make_result, make_transaction
):
    # The last row of the first page is pending; a sync before the next page loads
    # drops it, as happens when a pending transaction posts under a new id.
    register()
    count = PAGE_SIZE + 5
    boundary = PAGE_SIZE - 1
    transactions = [
        make_transaction(f"T{i}", None, transacted_at=NOW - timedelta(minutes=i), payee=f"Payee {i:03}")
        if i == boundary
        else make_transaction(f"T{i}", NOW - timedelta(minutes=i), payee=f"Payee {i:03}")
        for i in range(count)
    ]
    fake_provider.result = make_result(transactions)
    _connect(client, csrf)

    next_page_url = _find(r'hx-get="(/transactions\?[^"]+)"', client.get("/").text).replace("&amp;", "&")
    fake_provider.result = make_result(transactions[:boundary] + transactions[boundary + 1 :])
    client.post("/sync", headers={"X-CSRF-Token": csrf(), "HX-Request": "true"})
    second_page = client.get(next_page_url).text

    assert re.findall(r"Payee \d{3}", second_page) == [f"Payee {i:03}" for i in range(PAGE_SIZE, count)]
    assert "<h2" not in second_page


def test_users_only_see_their_own_data(client, csrf, register, fake_provider, make_result, make_transaction):
    register("alice")
    fake_provider.result = make_result([make_transaction("T1", NOW, payee="Alice Payee")])
    _connect(client, csrf)
    alice_link_id = _find(r"/links/(\d+)/delete", client.get("/settings").text)

    register("bob")
    assert "Alice Payee" not in client.get("/").text
    assert "Chequing" not in client.get("/settings").text
    assert client.post(f"/links/{alice_link_id}/delete", data={"csrf_token": csrf()}).status_code == 404


def test_disconnect_removes_link(client, csrf, register):
    register()
    link_id = _find(r"/links/(\d+)/delete", _connect(client, csrf).text)

    response = client.post(f"/links/{link_id}/delete", data={"csrf_token": csrf()})

    assert "No connections yet" in response.text


def test_service_worker_is_served_from_root(client):
    response = client.get("/sw.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]


def test_service_worker_never_caches_pages(client):
    # Pages hold financial data and must not outlive a logout on the device, so
    # the worker may only cache /static/ assets and must not precache anything.
    script = client.get("/sw.js").text
    assert 'STATIC_PREFIX = "/static/"' in script
    assert "!url.pathname.startsWith(STATIC_PREFIX)" in script
    assert "addAll" not in script


def test_app_runs_background_sync_on_startup(settings, fake_provider, monkeypatch):
    calls = []

    async def record_sync_due(self, interval):
        calls.append(interval)

    monkeypatch.setattr(SyncService, "sync_due", record_sync_due)
    with TestClient(create_app(replace(settings, sync_interval=timedelta(hours=6)))) as client:
        assert client.get("/login").status_code == 200

    assert calls == [timedelta(hours=6)]


def test_manual_sync_during_cooldown_says_so_instead_of_repeating_problems(settings, fake_provider, make_result):
    fake_provider.result = make_result([], issues=[FetchIssue(code="gen.", message="Old warning")])
    with TestClient(create_app(replace(settings, sync_cooldown=timedelta(minutes=15)))) as client:
        csrf_pattern = r'name="csrf_token" value="([^"]+)"'
        csrf = _find(csrf_pattern, client.get("/register").text)
        client.post("/register", data={"username": "alice", "password": "password", "csrf_token": csrf})
        # Logging in issues a new token.
        csrf = _find(csrf_pattern, client.get("/settings").text)
        client.post("/connect/fake", data={"token": "token", "csrf_token": csrf})

        response = client.post("/sync", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})

    assert "Already synced in the last 15 minutes." in response.text
    assert "Old warning" not in response.text
    assert len(fake_provider.fetch_starts) == 1


def test_manual_sync_during_cooldown_after_a_failure_says_why_and_when_to_retry(settings, fake_provider, make_result):
    """One connection failed and another synced later; the failed one decides when to try again."""
    with TestClient(create_app(replace(settings, sync_cooldown=timedelta(minutes=15)))) as client:
        csrf_pattern = r'name="csrf_token" value="([^"]+)"'
        csrf = _find(csrf_pattern, client.get("/register").text)
        client.post("/register", data={"username": "alice", "password": "password", "csrf_token": csrf})
        csrf = _find(csrf_pattern, client.get("/settings").text)
        fake_provider.result = ProviderError("The bank is unavailable.")
        client.post("/connect/fake", data={"token": "one", "csrf_token": csrf})
        fake_provider.result = make_result([], issues=[FetchIssue(code="gen.", message="Old warning")])
        client.post("/connect/fake", data={"token": "two", "csrf_token": csrf})
        engine = create_engine(settings.database_url)
        with Session(engine) as session:
            failed = session.scalars(select(Link).where(Link.last_sync_error.is_not(None))).one()
            failed.last_sync_attempt_at = utcnow() - timedelta(minutes=10, seconds=30)
            session.commit()
        engine.dispose()
        fetches = len(fake_provider.fetch_starts)

        response = client.post("/sync", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})

    assert "The bank is unavailable." in response.text
    assert "You can try again in 5 minutes." in response.text
    assert "Already synced" not in response.text
    assert "Old warning" not in response.text
    assert len(fake_provider.fetch_starts) == fetches


@pytest.mark.parametrize("sign_in_again", [False, True], ids=["signed-out", "signed-in-again"])
def test_htmx_action_from_a_stale_page_reloads_it(client, csrf, register, sign_in_again):
    """A page left open while the user signed out (or back in) holds a dead token. HTMX drops
    a 403, so without a reload the sync button and switches silently do nothing."""
    register()
    stale_token = csrf()
    client.post("/logout", data={"csrf_token": stale_token})
    if sign_in_again:
        client.post("/login", data={"username": "alice", "password": "password", "csrf_token": csrf()})

    response = client.post("/sync", headers={"HX-Request": "true", "X-CSRF-Token": stale_token})

    assert response.status_code == 403
    assert response.headers.get("HX-Refresh") == "true"


def test_plain_post_with_a_bad_csrf_token_does_not_ask_for_a_reload(client, register):
    register()

    response = client.post("/sync", headers={"X-CSRF-Token": "wrong"})

    assert response.status_code == 403
    assert "HX-Refresh" not in response.headers


@pytest.mark.parametrize("signed_out", ["cookies-cleared", "signed-out-elsewhere"])
@pytest.mark.parametrize("path", ["/logout", "/links/{link}/delete"])
def test_plain_post_after_the_session_is_gone_goes_to_login(client, csrf, register, engine, path, signed_out):
    register()
    _connect(client, csrf)
    stale_token = csrf()
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()
    if signed_out == "cookies-cleared":
        client.cookies.clear()
    else:
        client.post("/logout", data={"csrf_token": stale_token})
        csrf()  # The login page it lands on starts an anonymous session with a token of its own.

    response = client.post(path.format(link=link_id), data={"csrf_token": stale_token}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    with Session(engine) as session:
        assert session.scalars(select(Link.id)).all() == [link_id]


def test_sync_from_a_stale_page_with_no_connections_left_says_so(settings, fake_provider):
    with TestClient(create_app(replace(settings, sync_cooldown=timedelta(minutes=15)))) as client:
        csrf_pattern = r'name="csrf_token" value="([^"]+)"'
        csrf = _find(csrf_pattern, client.get("/register").text)
        client.post("/register", data={"username": "alice", "password": "password", "csrf_token": csrf})
        csrf = _find(csrf_pattern, client.get("/settings").text)
        client.post("/connect/fake", data={"token": "token", "csrf_token": csrf})
        link_id = _find(r'action="/links/(\d+)/delete"', client.get("/settings").text)
        client.post(f"/links/{link_id}/delete", data={"csrf_token": csrf})

        response = client.post("/sync", headers={"X-CSRF-Token": csrf, "HX-Request": "true"})

    assert "There are no connections to sync." in response.text
    assert "Already synced" not in response.text


@pytest.mark.parametrize("path", ["/login", "/register"])
def test_login_and_register_with_a_lost_session_show_the_error(client, path):
    response = client.post(
        path, data={"username": "alice", "password": "password", "csrf_token": "stale"}, follow_redirects=False
    )

    assert response.status_code == 403
