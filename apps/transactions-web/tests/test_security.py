"""Session cookie flags and security headers."""

from dataclasses import replace

from fastapi.testclient import TestClient

from transactions_web.app import create_app
from transactions_web.headers import SECURITY_HEADERS


def test_session_cookie_is_http_only_and_same_site(client):
    cookie = client.get("/login").headers["set-cookie"].lower()

    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "secure" not in cookie


def test_session_cookie_is_secure_with_secure_cookies(settings, fake_provider):
    with TestClient(create_app(replace(settings, secure_cookies=True))) as client:
        response = client.get("/login")

    assert "secure" in response.headers["set-cookie"].lower()
    assert response.headers["Strict-Transport-Security"] == "max-age=31536000"


def test_no_hsts_without_secure_cookies(client):
    assert "Strict-Transport-Security" not in client.get("/login").headers


def test_security_headers_on_pages_redirects_and_static_files(client):
    for response in (client.get("/login"), client.get("/", follow_redirects=False), client.get("/sw.js")):
        for name, value in SECURITY_HEADERS.items():
            assert response.headers[name] == value
    assert "frame-ancestors 'none'" in SECURITY_HEADERS["Content-Security-Policy"]


def test_pages_are_not_stored_but_static_files_may_be(client, register):
    register()
    assert client.get("/").headers["Cache-Control"] == "no-store"
    assert client.get("/settings").headers["Cache-Control"] == "no-store"
    assert "Cache-Control" not in client.get("/static/manifest.json").headers
