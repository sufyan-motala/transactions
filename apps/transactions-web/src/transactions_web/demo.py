"""Public demo mode (``DEMO_MODE=true``): everything it changes lives here.

Visitors never sign in. Where a signed-out visitor would be sent to the login
page, a sandbox is created instead: a throwaway user with a connection to a
sample-data provider, synced straight away, and the visitor is signed in to it.
Each visitor has their own sandbox, so nothing they change affects anyone else.

- Login and registration redirect to the dashboard. Signing out ("Reset demo")
  deletes the sandbox, so the next page view starts a fresh one.
- Only sample-data providers can be connected (see ``routes/connect.py``), and
  the shared HTTP client refuses every request, so the demo never contacts a
  provider or any other server.
- Abuse limits: a few new sandboxes per client IP per hour and a global cap on
  new sandboxes per ten minutes (which also bounds how fast the per-IP table
  churns), a cap on live sandboxes (the oldest are deleted to make room), on
  connections per sandbox and on connects per sandbox per hour, and a small
  limit on request bodies. Sandboxes are deleted 24 hours after they were
  created.
- A client that doesn't keep cookies (``curl -L``, link-preview bots) would
  start a sandbox on every redirect. The redirect after creating one carries a
  short-lived signed marker, and a request with that marker but no session gets
  a page asking for cookies instead of another sandbox.
- Crawlers are asked to stay away (``/robots.txt``), and the app refuses to
  start over a database holding anything but sandboxes.

``install`` is the only entry point, and ``app.py`` calls it only in demo mode.
"""

import asyncio
import hashlib
import hmac
import logging
import math
import secrets
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode

import bcrypt
import httpx
from fastapi import APIRouter, FastAPI, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from transactions_core import PROVIDERS, Provider

from . import auth
from .auth import CsrfProtected, FailureWindow, LoginRequired
from .config import ConfigError
from .db import utcnow
from .dependencies import DbSession
from .models import Link, User
from .network import client_ip
from .sync import SyncService
from .templating import is_htmx

logger = logging.getLogger(__name__)

SANDBOX_PREFIX = "demo-"
"""Usernames of sandboxes start with this; nothing else is ever deleted by the demo."""
SANDBOX_LIFETIME = timedelta(hours=24)
CLEANUP_PERIOD = timedelta(minutes=10)
"""How often expired sandboxes are looked for."""
SANDBOXES_PER_IP = 10
SANDBOX_RATE_WINDOW = timedelta(hours=1)
NEW_SANDBOXES = 120
NEW_SANDBOXES_WINDOW = timedelta(minutes=10)
"""At most ``NEW_SANDBOXES`` are created per window across all clients."""
MAX_SANDBOXES = 500
MAX_LINKS_PER_SANDBOX = 3
CONNECTS_PER_SANDBOX = 10
CONNECT_RATE_WINDOW = timedelta(hours=1)
MAX_TRACKED_IPS = 10_000
"""Client IPs remembered by the rate limit at once, so a flood can't exhaust memory.
Least recently seen ones are forgotten first; the global cap on new sandboxes
bounds how fast a flood of IPs can push others out."""
MAX_BODY_BYTES = 16 * 1024
"""Largest request body accepted. The demo's forms are tiny."""
MARKER_PARAM = "sandbox"
MARKER_LIFETIME = timedelta(minutes=1)
"""How long the marker on the redirect after creating a sandbox counts."""
COOKIES_REQUIRED = (
    "The demo keeps your sandbox in a cookie. Enable cookies for this site and reload the page to try it."
)
ROBOTS_TXT = "User-agent: *\nDisallow: /\n"
SESSION_VERSION_RANGE = 2**31
"""Sandboxes start at a random session version. SQLite reuses the id of a deleted
newest user, so an old cookie naming that id must not sign in to the new sandbox."""

router = APIRouter()


class SandboxRateLimit:
    """Counts sandboxes created per client (IPv6 per /64) over a sliding window."""

    def __init__(self, limit: int, window: timedelta, clock: Callable[[], datetime]) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock
        self._created: dict[str, deque[datetime]] = {}

    def allow(self, ip: str) -> bool:
        """Records a sandbox for ``ip``, unless it has reached the limit."""
        key = auth.client_key(ip)
        cutoff = self.clock() - self.window
        created = self._created.pop(key, deque())
        while created and created[0] <= cutoff:
            created.popleft()
        allowed = len(created) < self.limit
        if allowed:
            created.append(self.clock())
        # Re-inserted, so the dict stays ordered by last use and the stalest key is first.
        self._created[key] = created
        while len(self._created) > MAX_TRACKED_IPS:
            del self._created[next(iter(self._created))]
        return allowed


class GlobalRateLimit:
    """Counts sandboxes created by everyone over a sliding window."""

    def __init__(self, limit: int, window: timedelta, clock: Callable[[], datetime]) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock
        self._created: deque[datetime] = deque()

    def retry_after(self) -> int | None:
        """Seconds until another sandbox may be created, or ``None`` if one may be now."""
        now = self.clock()
        while self._created and self._created[0] <= now - self.window:
            self._created.popleft()
        if len(self._created) < self.limit:
            return None
        return max(1, math.ceil((self._created[0] + self.window - now).total_seconds()))

    def record(self) -> None:
        self._created.append(self.clock())


class SandboxRefused(Exception):
    """A new sandbox can't be created now; the visitor gets ``status_code`` and ``message``."""

    def __init__(self, status_code: int, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.retry_after = retry_after


class Sandboxes:
    """Creates and deletes visitors' sandboxes."""

    def __init__(
        self,
        engine: Engine,
        per_ip: int = SANDBOXES_PER_IP,
        max_sandboxes: int = MAX_SANDBOXES,
        max_links: int = MAX_LINKS_PER_SANDBOX,
        lifetime: timedelta = SANDBOX_LIFETIME,
        clock: Callable[[], datetime] = utcnow,
        new_sandboxes: int = NEW_SANDBOXES,
        connects_per_sandbox: int = CONNECTS_PER_SANDBOX,
    ) -> None:
        self.engine = engine
        self.rate_limit = SandboxRateLimit(per_ip, SANDBOX_RATE_WINDOW, clock)
        self.global_rate_limit = GlobalRateLimit(new_sandboxes, NEW_SANDBOXES_WINDOW, clock)
        self.connects = FailureWindow[int](
            connects_per_sandbox, CONNECT_RATE_WINDOW, clock, max_sandboxes, "demo connects per sandbox"
        )
        self.max_sandboxes = max_sandboxes
        self.max_links = max_links
        self.lifetime = lifetime
        self.clock = clock
        # Serialises creation, so the cap on live sandboxes holds exactly.
        self._lock = asyncio.Lock()

    async def create(self, ip: str, sync: SyncService) -> User:
        """A new sandbox with synced sample data.

        Raises ``SandboxRefused`` if too many were made recently, by ``ip`` or by everyone.
        """
        if (retry_after := self.global_rate_limit.retry_after()) is not None:
            logger.warning("Demo is creating sandboxes at its global limit; refusing new ones for now")
            raise SandboxRefused(
                status.HTTP_503_SERVICE_UNAVAILABLE, "The demo is busy. Try again shortly.", retry_after
            )
        if not self.rate_limit.allow(ip):
            raise SandboxRefused(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Too many demo sessions were started from your network. Try again in an hour.",
                int(SANDBOX_RATE_WINDOW.total_seconds()),
            )
        self.global_rate_limit.record()
        async with self._lock:
            with Session(self.engine) as session:
                self._make_room(session)
                user = User(
                    username=f"{SANDBOX_PREFIX}{secrets.token_hex(6)}",
                    # A hash of a password nobody knows; demo mode has no login anyway.
                    password_hash=bcrypt.hashpw(secrets.token_urlsafe(32).encode(), bcrypt.gensalt(4)).decode(),
                    session_version=secrets.randbelow(SESSION_VERSION_RANGE),
                    created_at=self.clock(),
                )
                session.add(user)
                session.commit()
                session.refresh(user)
                session.expunge(user)
            # The first sync runs now, so the visitor's first page already shows data.
            await sync.connect(user.id, sample_provider().name, "")
        logger.info("Created demo sandbox %s", user.username)
        return user

    def delete(self, session: Session, user_ids: list[int]) -> None:
        """Deletes sandboxes with all their data; the caller commits."""
        # Links, connections, accounts and transactions go by ON DELETE CASCADE.
        session.execute(
            delete(User).where(User.id.in_(user_ids), User.username.startswith(SANDBOX_PREFIX, autoescape=True))
        )

    def delete_expired(self) -> int:
        """Deletes sandboxes created more than ``lifetime`` ago; returns how many."""
        cutoff = self.clock() - self.lifetime
        with Session(self.engine) as session:
            expired = list(session.scalars(select(User.id).where(_is_sandbox, User.created_at < cutoff)))
            if expired:
                self.delete(session, expired)
                session.commit()
                logger.info("Deleted %d expired demo sandboxes", len(expired))
        return len(expired)

    def at_link_limit(self, user_id: int) -> bool:
        with Session(self.engine) as session:
            count = session.scalar(select(func.count()).select_from(Link).where(Link.user_id == user_id)) or 0
        return count >= self.max_links

    def check_database(self) -> None:
        """Raises ``ConfigError`` if the database has users that aren't sandboxes.

        Demo mode deletes data and lets anyone in, so it must never run over a real database.
        """
        with Session(self.engine) as session:
            others = session.scalar(select(func.count()).select_from(User).where(~_is_sandbox)) or 0
        if others:
            raise ConfigError(
                f"DEMO_MODE is on, but the database has {others} user(s) that are not demo sandboxes. "
                "Demo mode must use a database of its own; point DATABASE_URL or XDG_DATA_HOME elsewhere."
            )

    def _make_room(self, session: Session) -> None:
        """Deletes the oldest sandboxes, so a new one keeps the total within the cap."""
        count = session.scalar(select(func.count()).select_from(User).where(_is_sandbox)) or 0
        excess = count - self.max_sandboxes + 1
        if excess <= 0:
            return
        oldest = list(
            session.scalars(select(User.id).where(_is_sandbox).order_by(User.created_at, User.id).limit(excess))
        )
        self.delete(session, oldest)
        session.commit()
        logger.warning("Demo sandbox cap (%d) reached; deleted the %d oldest", self.max_sandboxes, len(oldest))


_is_sandbox = User.username.startswith(SANDBOX_PREFIX, autoescape=True)


def sample_provider() -> type[Provider]:
    """The provider sandboxes are connected through: the first sample-data one registered."""
    return next(provider for provider in PROVIDERS.values() if provider.sample_data)


class NoNetworkTransport(httpx.AsyncBaseTransport):
    """Refuses every request, so the public demo can never contact a provider."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("The demo makes no outbound requests.", request=request)


class BodySizeLimit:
    """Answers 413 to requests whose body is larger than ``limit`` bytes, declared or streamed.

    A declared ``Content-Length`` is checked up front (the server enforces it). A
    body without one (chunked) is read here first, at most ``limit`` bytes, and
    handed on once it is known to be small enough.
    """

    def __init__(self, app: ASGIApp, limit: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        length = dict(scope["headers"]).get(b"content-length")
        if length is not None:
            if not length.isdigit() or int(length) > self.limit:
                await _too_large(scope, receive, send)
            else:
                await self.app(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return  # The client went away.
            body += message.get("body", b"")
            if len(body) > self.limit:
                await _too_large(scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


async def _too_large(scope: Scope, receive: Receive, send: Send) -> None:
    response = PlainTextResponse("Request body too large.", status_code=status.HTTP_413_CONTENT_TOO_LARGE)
    response.headers["Connection"] = "close"
    await response(scope, receive, send)


def install(app: FastAPI) -> None:
    """Turns the app into a public demo. Call before the app's own routers are added."""
    app.state.demo = Sandboxes(app.state.engine)
    app.add_middleware(BodySizeLimit)
    app.add_exception_handler(LoginRequired, _start_sandbox)
    # Added first, so these routes take precedence over the regular auth routes.
    app.include_router(router)


def link_limit_error(request: Request, user_id: int) -> str | None:
    """Why the user can't add another connection, if they can't; otherwise counts this one."""
    sandboxes: Sandboxes = request.app.state.demo
    if sandboxes.at_link_limit(user_id):
        return f"The demo allows at most {sandboxes.max_links} connections."
    if sandboxes.connects.is_blocked(user_id):
        return "Too many connections were added recently. Try again later."
    sandboxes.connects.add(user_id)
    return None


def check_database(app: FastAPI) -> None:
    """Refuses to run the demo over a database with real users; call at startup."""
    sandboxes: Sandboxes = app.state.demo
    sandboxes.check_database()


async def run_cleanup(sandboxes: Sandboxes) -> None:
    """Periodically deletes expired sandboxes. Runs until cancelled."""
    while True:
        try:
            sandboxes.delete_expired()
        except Exception:
            logger.exception("Demo sandbox cleanup failed")
        await asyncio.sleep(CLEANUP_PERIOD.total_seconds())


async def _start_sandbox(request: Request, exc: Exception) -> Response:
    """Replaces the redirect to the login page: signs the visitor in to a new sandbox.

    Only a plain page view creates one. Anything else (form posts, HTMX requests,
    HEAD) is sent to the dashboard, which creates it if the visitor loads it.
    """
    if is_htmx(request):
        return Response(headers={"HX-Redirect": "/"})
    if request.method != "GET":
        return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)

    secret = request.app.state.settings.secret_key
    if _valid_marker(request.query_params.get(MARKER_PARAM, ""), secret):
        # A sandbox was just made for this client, and it came back without the cookie.
        return PlainTextResponse(COOKIES_REQUIRED, headers={"Cache-Control": "no-store"})

    sandboxes: Sandboxes = request.app.state.demo
    ip = client_ip(request, request.app.state.settings.trusted_proxies)
    try:
        user = await sandboxes.create(ip, request.app.state.sync)
    except SandboxRefused as refused:
        return PlainTextResponse(
            refused.message, status_code=refused.status_code, headers={"Retry-After": str(refused.retry_after)}
        )
    auth.login(request, user)
    # Load the requested page again, now signed in. Only a local path, never another site.
    path = request.url.path if request.url.path.startswith("/") and not request.url.path.startswith("//") else "/"
    params = [
        (key, value) for key, value in parse_qsl(request.url.query, keep_blank_values=True) if key != MARKER_PARAM
    ]
    params.append((MARKER_PARAM, _marker(secret)))
    return RedirectResponse(f"{path}?{urlencode(params)}", status_code=status.HTTP_303_SEE_OTHER)


def _marker(secret: str, now: float | None = None) -> str:
    """Marks the redirect after creating a sandbox: a timestamp, signed so it can't be made up."""
    timestamp = str(int(time.time() if now is None else now))
    return f"{timestamp}.{_sign(secret, timestamp)}"


def _valid_marker(marker: str, secret: str) -> bool:
    timestamp, _, signature = marker.partition(".")
    # Compared as bytes: compare_digest raises TypeError for non-ASCII text, which the query can hold.
    if not timestamp.isdigit() or not hmac.compare_digest(signature.encode(), _sign(secret, timestamp).encode()):
        return False
    return 0 <= time.time() - int(timestamp) <= MARKER_LIFETIME.total_seconds()


def _sign(secret: str, value: str) -> str:
    return hmac.new(secret.encode(), f"demo-sandbox-marker:{value}".encode(), hashlib.sha256).hexdigest()[:32]


def _to_dashboard() -> RedirectResponse:
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/robots.txt", include_in_schema=False)
def robots() -> PlainTextResponse:
    """Asks crawlers not to visit: each page view of theirs would start a sandbox."""
    return PlainTextResponse(ROBOTS_TXT)


@router.get("/login")
@router.post("/login")
@router.get("/register")
@router.post("/register")
def no_accounts() -> RedirectResponse:
    """The demo has no accounts to sign in to or create."""
    return _to_dashboard()


@router.post("/logout", dependencies=[CsrfProtected])
def reset(request: Request, session: DbSession) -> RedirectResponse:
    """Resets the demo: deletes the visitor's sandbox, and the dashboard then starts a new one."""
    try:
        user = auth.get_current_user(request, session)
    except LoginRequired:
        user = None
    if user is not None:
        request.app.state.demo.delete(session, [user.id])
        session.commit()
    request.session.clear()
    return _to_dashboard()
