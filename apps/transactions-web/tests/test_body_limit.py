"""Request bodies are capped in every mode, before anything reads them, without refusing real forms."""

import re
from dataclasses import replace

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from transactions_web.app import create_app
from transactions_web.headers import SECURITY_HEADERS
from transactions_web.models import Link, User

LIMIT = 64 * 1024
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def _count(client: TestClient, model: type[Link] | type[User]) -> int:
    with Session(client.app.state.engine) as session:  # type: ignore[attr-defined]
        return session.scalar(select(func.count()).select_from(model)) or 0


@pytest.mark.parametrize("path", ["/login", "/register"])
def test_large_forms_are_refused_without_signing_in(client, path):
    response = client.post(path, data={"username": "alice", "password": "x" * 1_000_000})

    assert response.status_code == 413
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value


def test_large_uploads_are_refused(client):
    response = client.post("/login", files={"file": ("big.bin", b"x" * 1_000_000)})

    assert response.status_code == 413


def test_a_large_body_is_refused_before_the_request_does_anything(client, register, csrf):
    # Its CSRF token is in a header, so nothing here would read the body before signing out.
    register()
    response = client.post("/logout", content=b"x" * (LIMIT + 1), headers={"X-CSRF-Token": csrf()})

    assert response.status_code == 413
    assert client.get("/", follow_redirects=False).status_code == 200


@pytest.mark.parametrize(
    "length_headers",
    [[], [(b"content-length", b"5"), (b"transfer-encoding", b"chunked")]],
    ids=["no length", "chunked despite a length"],
)
def test_a_streamed_body_is_read_no_further_than_the_limit(settings, fake_provider, length_headers):
    """With both headers the body is chunked and the length means nothing; uvicorn's h11 parser lets that through."""
    app = create_app(settings)
    chunk = 1024
    received = 0
    statuses = []

    async def receive():
        nonlocal received
        received += chunk
        assert received <= 100 * LIMIT, "the body is read without limit"
        return {"type": "http.request", "body": b"x" * chunk, "more_body": True}

    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/login",
        "raw_path": b"/login",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/x-www-form-urlencoded"),
            *length_headers,
        ],
        "client": ("203.0.113.1", 1234),
        "server": ("testserver", 80),
    }

    async def call():
        await app(scope, receive, send)

    anyio.run(call)
    app.state.engine.dispose()

    assert statuses == [413]
    assert received <= LIMIT + chunk


@pytest.mark.parametrize("chunked", [False, True], ids=["declared", "chunked"])
def test_a_form_of_exactly_the_limit_is_accepted_and_one_byte_more_is_not(client, register, csrf, chunked):
    register()
    prefix = f"csrf_token={csrf()}&token=".encode()

    def post(size: int):
        body = prefix + b"x" * (size - len(prefix))
        content = (body[i : i + 1000] for i in range(0, len(body), 1000)) if chunked else body
        return client.post("/connect/fake", content=content, headers=FORM, follow_redirects=False)

    assert post(LIMIT + 1).status_code == 413
    assert _count(client, Link) == 0

    response = post(LIMIT)
    assert (response.status_code, response.headers["location"]) == (303, "/settings")
    assert _count(client, Link) == 1


def test_the_largest_valid_registration_is_accepted(client, csrf):
    """The longest name and password, in characters that take the most bytes once encoded."""
    account = {"username": "𠮷" * 64, "password": "\N{EURO SIGN}" * 24}

    for path in ("/register", "/login"):
        response = client.post(path, data={**account, "csrf_token": csrf()}, follow_redirects=False)
        assert (response.status_code, response.headers["location"]) == (303, "/")
        client.cookies.clear()
    assert _count(client, User) == 1


def test_the_demo_keeps_its_smaller_limit(settings):
    with TestClient(create_app(replace(settings, demo_mode=True))) as client:
        page = client.get("/settings").text
        match = re.search(r'name="csrf_token" value="([^"]+)"', page)
        assert match
        data = {"token": "x" * 20_000, "csrf_token": match.group(1)}

        assert client.post("/connect/demo", data=data).status_code == 413
