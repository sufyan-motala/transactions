import ipaddress
import logging
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

import bcrypt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from .dependencies import DbSession
from .models import User

CSRF_HEADER = "X-CSRF-Token"
CSRF_FIELD = "csrf_token"
SESSION_VERSION_FIELD = "session_version"
SESSION_RENEWED_FIELD = "renewed_at"
SESSION_RENEWAL_INTERVAL = timedelta(days=1)
"""How often a visit sends the session cookie again, restarting its lifetime. Not on every request, so a slow
response rarely overwrites the cookie of a newer sign-in."""
MAX_PASSWORD_BYTES = 72
"""bcrypt only accepts passwords up to this length."""
MIN_PASSWORD_LENGTH = 8
MAX_USERNAME_LENGTH = 64

logger = logging.getLogger(__name__)

EVICTION_WARNING_INTERVAL = 3600.0
"""Seconds between repeats of the throttle-eviction warning."""

# Compared against when a username does not exist, so the response takes as long
# as a wrong password and does not reveal which usernames are registered.
_DUMMY_PASSWORD_HASH = bcrypt.hashpw(b"dummy", bcrypt.gensalt()).decode()


class FailureWindow[K: Hashable]:
    """Counts recent failures per key, forgetting those older than ``window``."""

    def __init__(
        self, limit: int, window: timedelta, clock: Callable[[], datetime], max_tracked: int, name: str = ""
    ) -> None:
        self.name = name
        self._last_eviction_warning: float | None = None
        self.limit = limit
        self.window = window
        self.clock = clock
        self.max_tracked = max_tracked
        self._failures: dict[K, deque[datetime]] = {}

    def is_blocked(self, key: K) -> bool:
        return self.count(key) >= self.limit

    def count(self, key: K) -> int:
        """Forgets failures older than the window; returns how many are left."""
        failures = self._failures.get(key)
        if failures is None:
            return 0
        cutoff = self.clock() - self.window
        while failures and failures[0] <= cutoff:
            failures.popleft()
        if not failures:
            del self._failures[key]
        return len(failures)

    def add(self, key: K, when: datetime | None = None) -> None:
        self.count(key)
        self._failures.setdefault(key, deque()).append(when or self.clock())
        if len(self._failures) > self.max_tracked:
            for tracked in list(self._failures):
                self.count(tracked)
            # Still full: forget the keys that were added first.
            if len(self._failures) > self.max_tracked:
                self._warn_evicting()
            while len(self._failures) > self.max_tracked:
                del self._failures[next(iter(self._failures))]

    def _warn_evicting(self) -> None:
        now = time.monotonic()
        last = self._last_eviction_warning
        if last is not None and now - last < EVICTION_WARNING_INTERVAL:
            return
        self._last_eviction_warning = now
        logger.warning(
            "Login throttle (%s) is tracking more than %d keys with live failures, so the oldest are being "
            "forgotten and their failures no longer count. This looks like a flood of failed logins.",
            self.name or "unnamed",
            self.max_tracked,
        )

    def reset(self, key: K) -> None:
        self._failures.pop(key, None)

    def discard(self, key: K, recorded: datetime) -> None:
        """Forgets one failure recorded at ``recorded``, if it is still tracked."""
        failures = self._failures.get(key)
        if failures is None:
            return
        try:
            failures.remove(recorded)
        except ValueError:
            return
        if not failures:
            del self._failures[key]


@dataclass(frozen=True)
class LoginAttempt:
    """An attempt allowed by ``LoginThrottle.begin_attempt``, counted as a failure until it succeeds."""

    username: str
    client: str
    recorded: datetime


class LoginThrottle:
    """Blocks logins after too many recent failures.

    Failures are counted per username and client IP, per client IP and per
    username, each with its own limit:

    - ``per_pair`` stops one client guessing one user's password, without
      locking that user out for anyone else.
    - ``per_ip`` stops one client trying passwords across many usernames.
    - ``per_username`` is a much higher ceiling that limits a guessing attack
      spread over many IPs. One IP adds at most ``per_pair`` failures to it,
      because blocked attempts aren't counted, so locking a user out everywhere
      takes ``per_username / per_pair`` different IPs.

    IPv6 clients are counted per /64, the smallest network usually given to one
    customer, so rotating addresses within it doesn't help. Kept in memory,
    which is enough for the single process the app runs as. Unknown usernames
    are throttled the same way, so it reveals nothing about which exist.

    Logins run in a thread pool, so the state is guarded by a lock, and
    ``begin_attempt`` counts an attempt as a failure before its password is
    checked. Otherwise concurrent requests could all pass the check before any
    of them recorded its failure. The (slow) password check itself runs
    outside the lock.
    """

    max_tracked = 10_000
    """Keys remembered at once per kind, so failed logins can't exhaust memory."""

    def __init__(
        self,
        per_pair: int = 10,
        per_ip: int = 50,
        per_username: int = 200,
        window: timedelta = timedelta(minutes=15),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.window = window
        self.clock = clock
        self._lock = threading.Lock()
        self.pairs = FailureWindow[tuple[str, str]](per_pair, window, clock, self.max_tracked, "username+IP")
        self.ips = FailureWindow[str](per_ip, window, clock, self.max_tracked, "IP")
        self.usernames = FailureWindow[str](per_username, window, clock, self.max_tracked, "username")

    def is_blocked(self, username: str, ip: str) -> bool:
        with self._lock:
            return self._is_blocked(username, client_key(ip))

    def _is_blocked(self, username: str, client: str) -> bool:
        return (
            self.pairs.is_blocked((username, client))
            or self.ips.is_blocked(client)
            or self.usernames.is_blocked(username)
        )

    def record_failure(self, username: str, ip: str) -> None:
        with self._lock:
            self._record_failure(username, client_key(ip))

    def _record_failure(self, username: str, client: str) -> datetime:
        recorded = self.clock()
        self.pairs.add((username, client), recorded)
        self.ips.add(client, recorded)
        self.usernames.add(username, recorded)
        return recorded

    def begin_attempt(self, username: str, ip: str) -> LoginAttempt | None:
        """Allows a login attempt and counts it as a failure, or returns None if blocked.

        Pass the result to ``succeeded`` if the password turns out to be right.
        """
        client = client_key(ip)
        with self._lock:
            if self._is_blocked(username, client):
                return None
            return LoginAttempt(username, client, self._record_failure(username, client))

    def succeeded(self, attempt: LoginAttempt) -> None:
        """Takes back an attempt's failure and clears the client's failures for that user."""
        with self._lock:
            self.ips.discard(attempt.client, attempt.recorded)
            self.usernames.discard(attempt.username, attempt.recorded)
            self.pairs.reset((attempt.username, attempt.client))

    def reset(self, username: str, ip: str) -> None:
        """Clears failures for this user from this client after a successful login.

        The per-IP and per-username counts are kept: otherwise an attacker with one
        valid account could clear their IP's count, and a user logging in would
        give an attacker spread over many IPs a fresh allowance.
        """
        with self._lock:
            self.pairs.reset((username, client_key(ip)))


class RegisterThrottle:
    """Limits how many registrations one client can attempt in a window.

    Every attempt counts, whether it creates an account or is rejected (taken
    name, weak password), so a client can neither fill the database with
    accounts nor probe which usernames exist. ``begin_attempt`` checks and
    records in one step under a lock, so concurrent requests can't exceed the
    limit. Clients are keyed with ``client_key`` like logins (IPv6 per /64).
    Kept in memory, which is enough for the single process the app runs as.
    """

    max_tracked = 10_000
    """Clients remembered at once, so a flood can't exhaust memory."""

    def __init__(
        self,
        limit: int = 10,
        window: timedelta = timedelta(hours=1),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.window = window
        self._lock = threading.Lock()
        self.clients = FailureWindow[str](limit, window, clock, self.max_tracked, "registration IP")

    def begin_attempt(self, ip: str) -> bool:
        """Counts a registration attempt and returns True, or returns False if the client is over the limit."""
        client = client_key(ip)
        with self._lock:
            if self.clients.is_blocked(client):
                return False
            self.clients.add(client)
            return True


def client_key(ip: str) -> str:
    """The IP itself, or its /64 network for IPv6."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)


class LoginRequired(Exception):
    """Raised for requests that need a signed-in user; handled by redirecting to the login page."""


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str | None) -> bool:
    encoded = password.encode()
    if len(encoded) > MAX_PASSWORD_BYTES:
        return False
    matches = bcrypt.checkpw(encoded, (password_hash or _DUMMY_PASSWORD_HASH).encode())
    return matches and password_hash is not None


def login(request: Request, user: User) -> None:
    # Start a fresh session so nothing from before login carries over.
    request.session.clear()
    request.session["user_id"] = user.id
    request.session[SESSION_VERSION_FIELD] = user.session_version
    request.session[CSRF_FIELD] = secrets.token_urlsafe(32)


def logout(request: Request, session: Session) -> None:
    """Signs out every session of the current user, not only this one.

    The session lives in a signed cookie, so clearing it can't stop a copy of
    the cookie from working. Bumping the user's ``session_version`` does.
    """
    user = _session_user(request, session)
    if user is not None:
        revoke_sessions(user)
        session.commit()
    request.session.clear()


def revoke_sessions(user: User) -> None:
    """Invalidates every existing session of ``user``; the caller commits."""
    user.session_version += 1


def csrf_token(request: Request) -> str:
    """The session's CSRF token, created on first use."""
    if CSRF_FIELD not in request.session:
        request.session[CSRF_FIELD] = secrets.token_urlsafe(32)
    return request.session[CSRF_FIELD]


async def verify_csrf(request: Request) -> None:
    """Accepts the token from a form field, or from a header for HTMX requests.

    A refused plain form post from a signed-out session raises ``LoginRequired`` instead of a 403, whose JSON
    body the browser would show as the page. The route still doesn't run.
    """
    expected = request.session.get(CSRF_FIELD)
    provided = request.headers.get(CSRF_HEADER)
    if provided is None:
        provided = (await request.form()).get(CSRF_FIELD)

    # Compared as bytes: compare_digest raises TypeError for non-ASCII text, which a client can send.
    if (
        not expected
        or not isinstance(provided, str)
        or not secrets.compare_digest(expected.encode(), provided.encode())
    ):
        # HTMX discards a 403's body, so a page left open since a sign-out or sign-in elsewhere would seem to
        # do nothing. Have it reload, which gets the current token, or the login page.
        htmx = request.headers.get("HX-Request") == "true"
        # Login and register keep the 403: a redirect there would hide a session cookie that never comes back.
        signed_out_form = request.url.path.endswith(("/login", "/register"))
        if not htmx and not signed_out_form and "user_id" not in request.session:
            raise LoginRequired
        headers = {"HX-Refresh": "true"} if htmx else None
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Invalid CSRF token. Reload the page and try again.", headers=headers
        )


def _session_user(request: Request, session: Session) -> User | None:
    """The user this session belongs to, or None if it is signed out or revoked."""
    user_id = request.session.get("user_id")
    user = session.get(User, user_id) if user_id is not None else None
    if user is None or request.session.get(SESSION_VERSION_FIELD) != user.session_version:
        return None
    return user


def get_current_user(request: Request, session: DbSession) -> User:
    user = _session_user(request, session)
    if user is None:
        raise LoginRequired
    _renew_session(request)
    return user


def _renew_session(request: Request) -> None:
    """Keeps a session in use from expiring: its cookie is only sent, with a new expiry, when the session changes."""
    now = int(time.time())
    if now - request.session.get(SESSION_RENEWED_FIELD, 0) >= SESSION_RENEWAL_INTERVAL.total_seconds():
        request.session[SESSION_RENEWED_FIELD] = now


CurrentUser = Annotated[User, Depends(get_current_user)]
CsrfProtected = Depends(verify_csrf)
