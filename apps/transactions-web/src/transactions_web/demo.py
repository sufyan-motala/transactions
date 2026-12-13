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
- Abuse limits: a few new sandboxes per client IP per hour, a cap on live
  sandboxes (the oldest are deleted to make room) and on connections per
  sandbox. Sandboxes are deleted 24 hours after they were created.

``install`` is the only entry point, and ``app.py`` calls it only in demo mode.
"""

import asyncio
import logging
import secrets
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta

import bcrypt
import httpx
from fastapi import APIRouter, FastAPI, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session

from transactions_core import PROVIDERS, Provider

from . import auth
from .auth import CsrfProtected, LoginRequired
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
MAX_SANDBOXES = 500
MAX_LINKS_PER_SANDBOX = 3
MAX_TRACKED_IPS = 10_000
"""Client IPs remembered by the rate limit at once, so a flood can't exhaust memory."""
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
    ) -> None:
        self.engine = engine
        self.rate_limit = SandboxRateLimit(per_ip, SANDBOX_RATE_WINDOW, clock)
        self.max_sandboxes = max_sandboxes
        self.max_links = max_links
        self.lifetime = lifetime
        self.clock = clock
        # Serialises creation, so the cap on live sandboxes holds exactly.
        self._lock = asyncio.Lock()

    async def create(self, ip: str, sync: SyncService) -> User | None:
        """A new sandbox with synced sample data; ``None`` if ``ip`` made too many recently."""
        if not self.rate_limit.allow(ip):
            return None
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


def install(app: FastAPI) -> None:
    """Turns the app into a public demo. Call before the app's own routers are added."""
    app.state.demo = Sandboxes(app.state.engine)
    app.add_exception_handler(LoginRequired, _start_sandbox)
    # Added first, so these routes take precedence over the regular auth routes.
    app.include_router(router)


def link_limit_error(request: Request, user_id: int) -> str | None:
    """Why the user can't add another connection, if they can't."""
    sandboxes: Sandboxes = request.app.state.demo
    if sandboxes.at_link_limit(user_id):
        return f"The demo allows at most {sandboxes.max_links} connections."
    return None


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

    sandboxes: Sandboxes = request.app.state.demo
    ip = client_ip(request, request.app.state.settings.trusted_proxies)
    user = await sandboxes.create(ip, request.app.state.sync)
    if user is None:
        return PlainTextResponse(
            "Too many demo sessions were started from your network. Try again in an hour.",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(int(SANDBOX_RATE_WINDOW.total_seconds()))},
        )
    auth.login(request, user)
    # Load the requested page again, now signed in. Only a local path, never another site.
    path = request.url.path if request.url.path.startswith("/") and not request.url.path.startswith("//") else "/"
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(path + query, status_code=status.HTTP_303_SEE_OTHER)


def _to_dashboard() -> RedirectResponse:
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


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
