"""Session cookie flags and security headers."""

import re
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import transactions_web
from transactions_web.app import create_app
from transactions_web.config import ConfigError, Settings
from transactions_web.headers import CDN_SCRIPTS, SECURITY_HEADERS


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


TEMPLATES = Path(transactions_web.__file__).parent / "templates"
# The Tailwind CDN sends no CORS headers, so an integrity check could never pass.
NO_CORS_CDN = "https://cdn.tailwindcss.com/"


def _directive(policy: str, name: str) -> list[str]:
    for directive in policy.split(";"):
        parts = directive.split()
        if parts and parts[0] == name:
            return parts[1:]
    raise AssertionError(f"{name} missing from {policy!r}")


def _script_tags(html: str) -> list[str]:
    return re.findall(r"<script\b[^>]*>", html)


def test_csp_allows_only_own_and_pinned_cdn_scripts(client):
    sources = _directive(client.get("/login").headers["Content-Security-Policy"], "script-src")

    assert sources == ["'self'", *CDN_SCRIPTS]
    assert "'unsafe-inline'" not in sources
    assert "'unsafe-eval'" not in sources


def test_base_template_cdn_scripts_are_allowed_and_carry_integrity():
    tags = _script_tags((TEMPLATES / "base.html").read_text())
    cdn_tags = [tag for tag in tags if re.search(r'src="https?://', tag)]

    assert sorted(re.findall(r'src="(https?://[^"]+)"', " ".join(cdn_tags))) == sorted(CDN_SCRIPTS)
    for tag in cdn_tags:
        if NO_CORS_CDN in tag:
            continue
        assert re.search(r'integrity="sha384-[A-Za-z0-9+/]{64}"', tag), tag
        assert 'crossorigin="anonymous"' in tag, tag


def test_templates_have_no_inline_scripts_or_handlers():
    for path in TEMPLATES.rglob("*.html"):
        html = path.read_text()
        for tag in _script_tags(html):
            assert "src=" in tag, f"inline script in {path.name}"
        assert not re.search(r"\son[a-z]+\s*=", html), f"inline event handler in {path.name}"


def test_rendered_pages_have_no_inline_scripts(client, register):
    register()
    for url in ("/", "/settings"):
        for tag in _script_tags(client.get(url).text):
            assert "src=" in tag, url


def test_permissions_policy_disables_unused_browser_features(client):
    policy = client.get("/login").headers["Permissions-Policy"]

    for feature in ("camera", "microphone", "geolocation", "payment"):
        assert f"{feature}=()" in policy


def test_documented_placeholder_secret_key_is_rejected(monkeypatch):
    # The README's example .env value must not work if copied unchanged: it is public.
    monkeypatch.setenv("SECRET_KEY", "replace_with_at_least_32_random_characters")

    with pytest.raises(ConfigError, match="SECRET_KEY"):
        Settings.from_env()


def test_csp_has_default_src_and_lets_the_cdn_pages_work(client):
    policy = client.get("/login").headers["Content-Security-Policy"]

    assert _directive(policy, "default-src") == ["'self'"]
    # Tailwind's CDN script writes <style> elements at runtime.
    assert "'unsafe-inline'" in _directive(policy, "style-src")
    assert "'unsafe-inline'" not in _directive(policy, "default-src")
    assert _directive(policy, "connect-src") == ["'self'"]


def test_templates_load_nothing_from_hosts_the_csp_does_not_allow():
    allowed = ("cdn.tailwindcss.com", "unpkg.com")
    for path in TEMPLATES.rglob("*.html"):
        html = path.read_text()
        for tag in re.findall(r"<(?:script|link|img|iframe|source)\b[^>]*>", html):
            for host in re.findall(r"""(?:src|href)=["']https?://([^/"']+)""", tag):
                if 'rel="noopener' in tag:  # plain outbound links are not loads
                    continue
                assert host in allowed, f"{host} in {path.name}"


# --- Origin / Sec-Fetch-Site checks -------------------------------------------------


def _login(client, csrf, headers):
    return client.post(
        "/login", data={"username": "x", "password": "y", "csrf_token": csrf()}, headers=headers, follow_redirects=False
    )


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Sec-Fetch-Site": "same-origin"},
        {"Sec-Fetch-Site": "none"},
        {"Origin": "http://testserver"},
        {"Origin": "http://TESTSERVER", "Sec-Fetch-Site": "same-origin"},
        # Behind a TLS-terminating proxy the scheme differs but the Host is the same.
        {"Origin": "https://testserver"},
    ],
)
def test_same_origin_and_headerless_posts_are_allowed(client, csrf, headers):
    assert _login(client, csrf, headers).status_code != 403


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://testserver.evil.example"},
        {"Origin": "http://testserver", "Sec-Fetch-Site": "cross-site"},
    ],
)
def test_cross_site_posts_are_refused_even_with_a_valid_csrf_token(client, csrf, headers):
    response = _login(client, csrf, headers)

    assert response.status_code == 403
    assert response.headers["Content-Security-Policy"] == SECURITY_HEADERS["Content-Security-Policy"]


def test_cross_site_get_is_not_blocked(client):
    assert client.get("/login", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


def test_origin_must_match_the_host_header_a_proxy_passes_on(client, csrf):
    token = csrf()
    data = {"username": "x", "password": "y", "csrf_token": token}

    ok = client.post("/login", data=data, headers={"Host": "bank.example.com", "Origin": "https://bank.example.com"})
    bad = client.post("/login", data=data, headers={"Host": "bank.example.com", "Origin": "https://testserver"})

    assert ok.status_code != 403
    assert bad.status_code == 403


# --- 500 responses -------------------------------------------------------------------


def test_security_headers_are_sent_on_500_responses(settings, fake_provider):
    app = create_app(settings)

    @app.get("/boom")
    async def boom():
        raise RuntimeError("forced")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/boom")

    assert response.status_code == 500
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
    assert "forced" not in response.text


def test_hsts_is_sent_on_500_responses_with_secure_cookies(settings, fake_provider):
    app = create_app(replace(settings, secure_cookies=True))

    @app.get("/boom")
    async def boom():
        raise RuntimeError("forced")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/boom")

    assert response.status_code == 500
    assert response.headers["Strict-Transport-Security"] == "max-age=31536000"


def test_500_still_reaches_the_server_so_it_is_logged(settings, fake_provider):
    app = create_app(settings)

    @app.get("/boom")
    async def boom():
        raise RuntimeError("forced")

    with TestClient(app) as client, pytest.raises(RuntimeError, match="forced"):
        client.get("/boom")
