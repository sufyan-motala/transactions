import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from transactions_core.network import create_provider_transport
from transactions_core.security import Encryptor

from . import demo
from .auth import LoginRequired, LoginThrottle, RegisterThrottle
from .body_limit import BodySizeLimit
from .config import Settings
from .db import create_db_engine, run_migrations
from .headers import OriginCheckMiddleware, SecurityHeadersMiddleware
from .routes import auth, connect, dashboard, health, settings
from .sync import SyncService, run_background_sync
from .templating import create_templates, is_htmx

STATIC_DIR = Path(__file__).parent / "static"
SESSION_MAX_AGE = timedelta(days=30)
PROVIDER_TIMEOUT = httpx.Timeout(30.0)


def create_app(app_settings: Settings | None = None) -> FastAPI:
    app_settings = app_settings or Settings.from_env()
    engine = create_db_engine(app_settings.database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        run_migrations(engine)
        if app_settings.demo_mode:
            demo.check_database(app)
        transport = demo.NoNetworkTransport() if app_settings.demo_mode else create_provider_transport()
        async with httpx.AsyncClient(timeout=PROVIDER_TIMEOUT, transport=transport) as client:
            sync = SyncService(
                engine, Encryptor.from_secret(app_settings.secret_key), client, app_settings.sync_cooldown
            )
            app.state.sync = sync
            background: list[asyncio.Task[None]] = []
            if app_settings.sync_interval:
                background.append(asyncio.create_task(run_background_sync(sync, app_settings.sync_interval)))
            if app_settings.demo_mode:
                background.append(asyncio.create_task(demo.run_cleanup(app.state.demo)))
            try:
                yield
            finally:
                for task in background:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
        engine.dispose()

    # No public API, so no interactive API docs.
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = app_settings
    app.state.engine = engine
    app.state.templates = create_templates(app_settings.timezone)
    app.state.templates.env.globals["demo_mode"] = app_settings.demo_mode
    app.state.login_throttle = LoginThrottle()
    app.state.register_throttle = RegisterThrottle()

    app.add_middleware(OriginCheckMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=app_settings.secret_key,
        max_age=int(SESSION_MAX_AGE.total_seconds()),
        same_site="lax",
        https_only=app_settings.secure_cookies,
    )
    # Outside everything that could read a body, inside the security headers so its 413 carries them.
    app.add_middleware(BodySizeLimit)
    app.add_middleware(SecurityHeadersMiddleware, https=app_settings.secure_cookies)
    if app_settings.demo_mode:
        demo.install(app)
    else:
        app.add_exception_handler(LoginRequired, _redirect_to_login)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    _add_root_files(app)
    for module in (auth, connect, dashboard, health, settings):
        app.include_router(module.router)
    return app


def _redirect_to_login(request: Request, exc: Exception) -> Response:
    if is_htmx(request):
        # HTMX swaps redirected responses into the page; ask it to navigate instead.
        return Response(headers={"HX-Redirect": "/login"})
    return RedirectResponse("/login", status_code=303)


def _add_root_files(app: FastAPI) -> None:
    """Files browsers expect at the site root."""
    root_files = {
        "/favicon.ico": "icons/favicon.png",
        "/apple-touch-icon.png": "icons/apple-touch-icon.png",
        "/apple-touch-icon-precomposed.png": "icons/apple-touch-icon.png",
        # Served from the root so the service worker's scope covers the whole site.
        "/sw.js": "sw.js",
    }
    for url, path in root_files.items():
        app.add_api_route(url, _file_endpoint(STATIC_DIR / path), include_in_schema=False)


def _file_endpoint(path: Path):
    async def endpoint() -> FileResponse:
        return FileResponse(path)

    return endpoint
