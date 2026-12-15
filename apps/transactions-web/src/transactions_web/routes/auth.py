from typing import Annotated

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import auth
from ..auth import CsrfProtected
from ..dependencies import DbSession
from ..models import User
from ..network import client_ip
from ..templating import render

router = APIRouter()


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html")


@router.post("/login", dependencies=[CsrfProtected])
def login(
    request: Request,
    session: DbSession,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
):
    throttle: auth.LoginThrottle = request.app.state.login_throttle
    key = username.strip()
    if len(key) > auth.MAX_USERNAME_LENGTH:
        # No account can have this name; refuse it before the throttle stores it.
        return _invalid_login(request, "")
    ip = client_ip(request, request.app.state.settings.trusted_proxies)
    attempt = throttle.begin_attempt(key, ip)
    if attempt is None:
        minutes = int(throttle.window.total_seconds() // 60)
        return render(
            request,
            "login.html",
            {"error": f"Too many failed attempts. Try again in {minutes} minutes.", "username": username},
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    # The attempt already counts as a failure, so concurrent guesses can't exceed the limit.
    user = session.scalar(select(User).where(User.username == key))
    # Always check a password, so unknown usernames take as long as wrong passwords.
    if not auth.verify_password(password, user.password_hash if user else None) or user is None:
        return _invalid_login(request, username)

    throttle.succeeded(attempt)
    auth.login(request, user)
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


def _invalid_login(request: Request, username: str) -> Response:
    return render(
        request,
        "login.html",
        {"error": "Invalid username or password", "username": username},
        status_code=status.HTTP_400_BAD_REQUEST,
    )


@router.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    return render(request, "register.html")


@router.post("/register", dependencies=[CsrfProtected])
def register(
    request: Request,
    session: DbSession,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
):
    throttle: auth.RegisterThrottle = request.app.state.register_throttle
    if not throttle.begin_attempt(client_ip(request, request.app.state.settings.trusted_proxies)):
        minutes = int(throttle.window.total_seconds() // 60)
        return render(
            request,
            "register.html",
            {"error": f"Too many registration attempts. Try again in {minutes} minutes.", "username": username.strip()},
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )
    username = username.strip()
    error = None
    if not username:
        error = "Username is required"
    elif len(username) > auth.MAX_USERNAME_LENGTH:
        error = f"Username must be at most {auth.MAX_USERNAME_LENGTH} characters"
    elif not username.isprintable():
        error = "Username can't contain control characters"
    elif len(password) < auth.MIN_PASSWORD_LENGTH:
        error = f"Password must be at least {auth.MIN_PASSWORD_LENGTH} characters"
    elif len(password.encode()) > auth.MAX_PASSWORD_BYTES:
        error = f"Password must be at most {auth.MAX_PASSWORD_BYTES} bytes"
    elif session.scalar(select(User.id).where(User.username == username)) is not None:
        error = "Username is taken"
    if error:
        return _invalid_registration(request, username, error)

    user = User(username=username, password_hash=auth.hash_password(password))
    session.add(user)
    try:
        session.commit()
    except IntegrityError:
        # Another request registered the same name after the check above.
        session.rollback()
        return _invalid_registration(request, username, "Username is taken")

    auth.login(request, user)
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


def _invalid_registration(request: Request, username: str, error: str) -> Response:
    return render(
        request,
        "register.html",
        {"error": error, "username": username},
        status_code=status.HTTP_400_BAD_REQUEST,
    )


@router.post("/logout", dependencies=[CsrfProtected])
def logout(request: Request, session: DbSession):
    auth.logout(request, session)
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
