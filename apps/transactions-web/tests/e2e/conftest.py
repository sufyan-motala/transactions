"""Browser tests: a real uvicorn server per session, driven by Playwright.

Run with ``uv run pytest -m e2e`` after ``uv run playwright install chromium``.
Every test registers its own user, so tests share one server without sharing data.
"""

import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import uvicorn
from playwright.sync_api import ConsoleMessage, Page

from transactions_web.app import create_app
from transactions_web.config import Settings

SECRET_KEY = "e2e-secret-key-that-is-long-enough-for-tests"
PASSWORD = "correct horse battery staple"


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


def _serve(settings: Settings) -> Iterator[LiveServer]:
    port = _free_port()
    config = uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning", proxy_headers=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("e2e server did not start")
        time.sleep(0.05)
    try:
        yield LiveServer(url=f"http://127.0.0.1:{port}", settings=settings)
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
    """The normal (multi-user) app. Demo Bank is connectable here and never touches the network."""
    yield from _serve(_settings(tmp_path_factory.mktemp("live")))


@pytest.fixture(scope="session")
def demo_server(tmp_path_factory) -> Iterator[LiveServer]:
    """The app with ``DEMO_MODE`` on: visitors get a sandbox without signing in."""
    yield from _serve(_settings(tmp_path_factory.mktemp("demo"), demo_mode=True))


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
