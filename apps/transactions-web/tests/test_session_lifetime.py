"""Sessions last 30 days from the last visit, as the README says, not from signing in."""

import time

DAY = 24 * 60 * 60


def test_each_visit_extends_the_session(client, register, monkeypatch):
    register()
    signed_in = time.time()

    for day in (20, 40, 60):
        monkeypatch.setattr(time, "time", lambda day=day: signed_in + day * DAY)
        assert client.get("/", follow_redirects=False).status_code == 200, f"signed out on day {day}"


def test_a_session_ends_30_days_after_the_last_visit(client, register, monkeypatch):
    register()
    signed_in = time.time()
    monkeypatch.setattr(time, "time", lambda: signed_in + 20 * DAY)
    client.get("/")
    # Sent by hand: the client would drop the expired cookie itself.
    cookie = f"session={client.cookies['session']}"

    monkeypatch.setattr(time, "time", lambda: signed_in + 51 * DAY)
    client.cookies.clear()
    response = client.get("/", headers={"Cookie": cookie}, follow_redirects=False)

    assert response.headers["location"] == "/login"


def test_the_cookie_is_not_sent_again_within_a_day(client, register):
    """Otherwise a slow response could overwrite the cookie of a newer sign-in."""
    register()

    assert "set-cookie" not in client.get("/").headers
