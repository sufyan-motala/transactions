"""Browser tests: a real uvicorn server per session, driven by Playwright.

Run with ``uv run pytest -m e2e`` after ``uv run playwright install chromium``.
Every test registers its own user (or, in demo mode, gets its own sandbox), so tests
share one server per mode without sharing data. All requests come from 127.0.0.1, so
the per-IP registration, login and sandbox limits are reset before each test.
"""

import base64
import hashlib
import re
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import pytest
import uvicorn
from fastapi import FastAPI
from playwright.sync_api import Browser, BrowserContext, ConsoleMessage, Page, Route
from playwright.sync_api import Error as PlaywrightError

import transactions_web
from transactions_web.app import create_app
from transactions_web.auth import LoginThrottle, RegisterThrottle
from transactions_web.config import Settings
from transactions_web.demo import GlobalRateLimit, Sandboxes, SandboxRateLimit
from transactions_web.headers import CDN_SCRIPTS

SECRET_KEY = "e2e-secret-key-that-is-long-enough-for-tests"
PASSWORD = "correct horse battery staple"
CDN_ATTEMPTS = 3
CDN_MAX_REDIRECTS = 5
CDN_TIMEOUT_MS = 15_000
CDN_ORIGIN = "http://127.0.0.1"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if Path(__file__).parent in Path(str(item.path)).parents:
            item.add_marker(pytest.mark.e2e)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class LiveServer:
    url: str
    settings: Settings
    app: FastAPI


def _serve(settings: Settings) -> Iterator[LiveServer]:
    port = _free_port()
    app = create_app(settings)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("e2e server did not start")
        time.sleep(0.05)
    try:
        yield LiveServer(url=f"http://127.0.0.1:{port}", settings=settings, app=app)
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _settings(path: Path, *, demo_mode: bool = False) -> Settings:
    return Settings(
        secret_key=SECRET_KEY,
        database_url=f"sqlite:///{path / 'e2e.db'}",
        timezone=ZoneInfo("America/Toronto"),
        sync_interval=None,
        sync_cooldown=timedelta(0),
        secure_cookies=False,
        demo_mode=demo_mode,
    )


@pytest.fixture(scope="session")
def live_server(tmp_path_factory) -> Iterator[LiveServer]:
    """The normal (multi-user) app. Only SimpleFIN is connectable here; Demo Bank needs ``demo_server``."""
    yield from _serve(_settings(tmp_path_factory.mktemp("live")))


@pytest.fixture(scope="session")
def demo_server(tmp_path_factory) -> Iterator[LiveServer]:
    """The app with ``DEMO_MODE`` on: visitors get a sandbox without signing in."""
    yield from _serve(_settings(tmp_path_factory.mktemp("demo"), demo_mode=True))


@pytest.fixture(autouse=True)
def _fresh_rate_limits(request: pytest.FixtureRequest) -> None:
    """Resets the per-IP limits of whichever servers the test uses (without starting the others)."""
    for name in ("live_server", "demo_server"):
        if name not in request.fixturenames:
            continue
        app = request.getfixturevalue(name).app
        app.state.register_throttle = RegisterThrottle()
        app.state.login_throttle = LoginThrottle()
        sandboxes: Sandboxes | None = getattr(app.state, "demo", None)
        if sandboxes is not None:
            old, old_global = sandboxes.rate_limit, sandboxes.global_rate_limit
            sandboxes.rate_limit = SandboxRateLimit(old.limit, old.window, old.clock)
            sandboxes.global_rate_limit = GlobalRateLimit(old_global.limit, old_global.window, old_global.clock)


def _integrity(url: str) -> str | None:
    """The hash base.html pins for this script; None for Tailwind, whose CDN can't be pinned."""
    html = (Path(transactions_web.__file__).parent / "templates" / "base.html").read_text()
    tag = next(tag for tag in re.findall(r"<script\b[^>]*>", html) if f'src="{url}"' in tag)
    match = re.search(r'integrity="([^"]+)"', tag)
    return match and match[1]


class CdnError(Exception):
    """A CDN response the browser would not run."""


def _get_cdn_script(context: BrowserContext, url: str, integrity: str | None) -> tuple[dict[str, str], bytes]:
    target = url
    for _ in range(CDN_MAX_REDIRECTS + 1):
        response = context.request.get(target, headers={"Origin": CDN_ORIGIN}, timeout=CDN_TIMEOUT_MS, max_redirects=0)
        # Checked here because Playwright adds this header to fulfilled responses that lack it.
        allowed = response.headers.get("access-control-allow-origin")
        if integrity is not None and allowed not in ("*", CDN_ORIGIN):
            raise CdnError(f"status {response.status}, Access-Control-Allow-Origin: {allowed}")
        location = response.headers.get("location")
        if response.status not in (301, 302, 303, 307, 308) or location is None:
            break
        target = urljoin(target, location)
        # The CSP allows a redirect within the CDN's host; one to another host is refused.
        if urlsplit(target)[:2] != urlsplit(url)[:2]:
            raise CdnError(f"status {response.status}, redirect to {target}")
    else:
        raise CdnError(f"more than {CDN_MAX_REDIRECTS} redirects")
    if response.status != 200:
        raise CdnError(f"status {response.status}")

    # A bad body must not be kept for the whole run.
    content_type = response.headers.get("content-type", "")
    if "javascript" not in content_type.lower():
        raise CdnError(f"content type {content_type!r}")
    body = response.body()
    if integrity is not None:
        actual = "sha384-" + base64.b64encode(hashlib.sha384(body).digest()).decode()
        if actual != integrity:
            raise CdnError(f"integrity {actual}, expected {integrity}")
    elif not _defines_tailwind(context, body):
        raise CdnError("the body is not the Tailwind script")
    # The body is already decoded, so the headers describing its encoding no longer apply.
    dropped = ("content-encoding", "content-length")
    return {k: v for k, v in response.headers.items() if k not in dropped}, body


def _defines_tailwind(context: BrowserContext, body: bytes) -> bool:
    """Runs the script in a blank page: without a hash, that is the only way to tell it is whole."""
    page = context.new_page()
    try:
        page.add_script_tag(content=body.decode(errors="replace"))
        return page.evaluate("typeof window.tailwind !== 'undefined'")
    finally:
        page.close()


def _fetch_cdn_script(context: BrowserContext, url: str) -> tuple[dict[str, str], bytes]:
    integrity = _integrity(url)
    failure = ""
    for attempt in range(CDN_ATTEMPTS):
        time.sleep(attempt)
        try:
            return _get_cdn_script(context, url, integrity)
        except (CdnError, PlaywrightError) as error:
            failure = str(error)
    pytest.fail(f"CDN script {url} failed {CDN_ATTEMPTS} times, last: {failure}", pytrace=False)


@pytest.fixture(scope="session")
def cdn_scripts(browser: Browser, browser_context_args: dict) -> dict[str, tuple[dict[str, str], bytes]]:
    """The CDN scripts (headers, body) by URL, fetched once per run.

    Fetched before any page opens, so slow responses and retries don't use up a page's timeout.
    """
    context = browser.new_context(**browser_context_args)
    try:
        return {url: _fetch_cdn_script(context, url) for url in CDN_SCRIPTS}
    finally:
        context.close()


@pytest.fixture
def new_context(
    new_context: Callable[..., BrowserContext], cdn_scripts: dict[str, tuple[dict[str, str], bytes]]
) -> Callable[..., BrowserContext]:
    """Keeps a passing CDN hiccup from failing tests; also applies to ``context`` and ``page``.

    The CDN scripts are replayed with the CDN's own headers, so the browser still checks integrity.
    """

    def serve(route: Route) -> None:
        headers, body = cdn_scripts[route.request.url]
        route.fulfill(status=200, headers=headers, body=body)

    def create(**kwargs) -> BrowserContext:
        context = new_context(**kwargs)
        for url in CDN_SCRIPTS:
            context.route(url, serve)
        return context

    return create


@pytest.fixture(autouse=True)
def browser_errors(page: Page) -> Iterator[list[str]]:
    """Fails the test on any console error or uncaught page error (CSP violations included).

    A test that expects an error can clear the returned list before it finishes.
    """
    errors: list[str] = []

    def on_console(message: ConsoleMessage) -> None:
        if message.type == "error":
            errors.append(f"console: {message.text}")

    page.on("console", on_console)
    page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))
    page.set_default_timeout(10_000)
    yield errors
    assert not errors, "browser reported errors:\n" + "\n".join(errors)


@pytest.fixture
def register(page: Page, live_server: LiveServer) -> Callable[..., str]:
    """Registers a fresh user through the UI (which also signs them in); returns the username."""

    def register(username: str | None = None) -> str:
        username = username or f"user-{uuid.uuid4().hex[:8]}"
        page.goto(f"{live_server.url}/register")
        page.get_by_label("Username").fill(username)
        page.get_by_label("Password").fill(PASSWORD)
        page.get_by_role("button", name="Create Account").click()
        page.wait_for_load_state("networkidle")
        assert "/register" not in page.url, f"registration failed for {username}"
        return username

    return register
