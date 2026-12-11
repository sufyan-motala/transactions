import secrets
from typing import Annotated

import bcrypt
from fastapi import Depends, HTTPException, Request, status

from .dependencies import DbSession
from .models import User

CSRF_HEADER = "X-CSRF-Token"
CSRF_FIELD = "csrf_token"
MAX_PASSWORD_BYTES = 72
"""bcrypt only accepts passwords up to this length."""
MIN_PASSWORD_LENGTH = 8
MAX_USERNAME_LENGTH = 64

# Compared against when a username does not exist, so the response takes as long
# as a wrong password and does not reveal which usernames are registered.
_DUMMY_PASSWORD_HASH = bcrypt.hashpw(b"dummy", bcrypt.gensalt()).decode()


class LoginRequired(Exception):
    """Raised by ``get_current_user``; handled by redirecting to the login page."""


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
    request.session[CSRF_FIELD] = secrets.token_urlsafe(32)


def logout(request: Request) -> None:
    request.session.clear()


def csrf_token(request: Request) -> str:
    """The session's CSRF token, created on first use."""
    if CSRF_FIELD not in request.session:
        request.session[CSRF_FIELD] = secrets.token_urlsafe(32)
    return request.session[CSRF_FIELD]


async def verify_csrf(request: Request) -> None:
    """Accepts the token from a form field, or from a header for HTMX requests."""
    expected = request.session.get(CSRF_FIELD)
    provided = request.headers.get(CSRF_HEADER)
    if provided is None:
        provided = (await request.form()).get(CSRF_FIELD)

    if not expected or not isinstance(provided, str) or not secrets.compare_digest(expected, provided):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid CSRF token. Reload the page and try again.")


def get_current_user(request: Request, session: DbSession) -> User:
    user_id = request.session.get("user_id")
    user = session.get(User, user_id) if user_id is not None else None
    if user is None:
        raise LoginRequired
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
CsrfProtected = Depends(verify_csrf)
