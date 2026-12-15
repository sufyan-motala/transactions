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
