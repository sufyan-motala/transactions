"""Smoke checks against a running transactions-web server, normally the Docker image in CI.

scripts/smoke-image.sh starts the containers and calls this; it also works against
`uv run web` or any other running instance:

    python scripts/smoke_image.py register URL USERNAME  # normal mode: health, static files, sign-up
    python scripts/smoke_image.py login URL USERNAME     # normal mode: that user can still sign in
    python scripts/smoke_image.py demo URL               # DEMO_MODE: a visitor gets a sandbox with sample data
    python scripts/smoke_image.py browser URL MODE       # MODE normal or demo, in headless Chromium

Everything but `browser` uses only the standard library. `browser` needs Playwright
(`uv run playwright install --only-shell chromium`) and fails on any console error,
so it also catches static files or CDN scripts that the Content-Security-Policy blocks.
"""

import argparse
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

PASSWORD = "smoke-test password, long enough"
DEMO_BANNER = "Demo with sample data. Resets after 24 hours."
TIMEOUT = 15


class SmokeError(Exception):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeError(message)
    print(f"  ok: {message}")


class Client:
    """A cookie-keeping HTTP client that follows redirects, like a browser without JavaScript."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def request(self, path: str, form: dict[str, str] | None = None) -> tuple[int, str, str]:
        """Returns (status, final URL path, body). HTTP errors are returned, not raised."""
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        try:
            with self.opener.open(self.base_url + path, data=data, timeout=TIMEOUT) as response:
                status, url, body = response.status, response.geturl(), response.read().decode()
        except urllib.error.HTTPError as error:
            status, url, body = error.code, error.geturl(), error.read().decode()
        parsed = urllib.parse.urlsplit(url)
        return status, parsed.path + (f"?{parsed.query}" if parsed.query else ""), body


def wait_healthy(client: Client, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            status, _, body = client.request("/healthz")
            if status == 200 and body == "ok":
                break
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise SmokeError(f"/healthz did not answer 'ok' within {seconds:.0f}s")
        time.sleep(1)
    print("  ok: /healthz answers 'ok'")


def check_static(client: Client) -> None:
    status, _, body = client.request("/static/app.js")
    check(status == 200 and len(body) > 0, "static files are packaged and served (/static/app.js)")


def csrf_token(page: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', page)
    if match is None:
        raise SmokeError("no CSRF token in the form")
    return match.group(1)


def register(url: str, username: str) -> None:
    client = Client(url)
    wait_healthy(client)
    check_static(client)

    status, path, page = client.request("/")
    check(status == 200 and path == "/login", "signed-out visitors are sent to /login")

    status, _, page = client.request("/register")
    check(status == 200 and "Create Account" in page, "registration page renders (templates are packaged)")
    form = {"csrf_token": csrf_token(page), "username": username, "password": PASSWORD}
    status, path, page = client.request("/register", form)
    # Registering writes a user, so this also proves the migrations created the schema.
    check(status == 200 and path == "/", f"registered {username!r} and landed on the dashboard (got {status} {path})")
    check("No connections" in page, "the new user's dashboard is empty")


def login(url: str, username: str) -> None:
    client = Client(url)
    wait_healthy(client)

    status, _, page = client.request("/login")
    check(status == 200 and "Welcome Back" in page, "login page renders")
    form = {"csrf_token": csrf_token(page), "username": username, "password": PASSWORD}
    status, path, page = client.request("/login", form)
    check(status == 200 and path == "/", f"{username!r} signs in, so the user survived (got {status} {path})")
    check(">Transactions</h1>" in page, "dashboard renders after signing in")


def demo(url: str) -> None:
    client = Client(url)
    wait_healthy(client)
    check_static(client)

    status, path, page = client.request("/")
    check(status == 200 and path.startswith("/?sandbox="), f"a visitor is put in a new sandbox (got {status} {path})")
    check(DEMO_BANNER in page, "the demo banner is shown")
    check("data-month-row" in page, "the sandbox dashboard lists sample transactions")

    status, path, page = client.request("/register")
    check(status == 200 and path == "/" and "Create Account" not in page, "registration is off in demo mode")


def browser(url: str, mode: str) -> None:
    from playwright.sync_api import expect, sync_playwright

    url = url.rstrip("/")
    errors: list[str] = []
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        try:
            page = chromium.new_page()
            page.set_default_timeout(15_000)
            page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
            page.on("pageerror", lambda error: errors.append(str(error)))

            if mode == "demo":
                page.goto(url)
                expect(page.get_by_text(DEMO_BANNER)).to_be_visible()
                expect(page.locator("[data-month-row]").first).to_be_visible()
                print("  ok: browser: the demo dashboard shows sample transactions")
            else:
                username = f"browser-{int(time.time())}"
                page.goto(f"{url}/register")
                page.get_by_label("Username").fill(username)
                page.get_by_label("Password").fill(PASSWORD)
                page.get_by_role("button", name="Create Account").click()
                expect(page).to_have_url(f"{url}/")
                expect(page.get_by_role("heading", name="No connections")).to_be_visible()
                print("  ok: browser: signed up through the form and reached the dashboard")
            # Tailwind (from its CDN) styles the page, so the heading is not the browser's default size.
            expect(page.get_by_role("heading", name="Transactions", level=1)).to_have_css("font-size", "30px")
            print("  ok: browser: Tailwind loaded and styled the page")
            page.wait_for_load_state("networkidle")
        finally:
            chromium.close()
    check(not errors, "browser: no console or page errors" + "".join(f"\n    {e}" for e in errors))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("register", "login"):
        command = commands.add_parser(name)
        command.add_argument("url")
        command.add_argument("username")
    commands.add_parser("demo").add_argument("url")
    command = commands.add_parser("browser")
    command.add_argument("url")
    command.add_argument("mode", choices=["normal", "demo"])
    args = parser.parse_args()

    print(f"smoke: {args.command} {args.url}")
    try:
        if args.command == "register":
            register(args.url, args.username)
        elif args.command == "login":
            login(args.url, args.username)
        elif args.command == "demo":
            demo(args.url)
        else:
            browser(args.url, args.mode)
    except SmokeError as error:
        print(f"  FAILED: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
