"""Entry points: ``app`` for ASGI servers, ``start`` for local development."""

import os

import uvicorn

from .app import create_app

app = create_app()


def start():
    """Run a development server that reloads on code changes."""
    uvicorn.run(
        "transactions_web.main:app",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        reload=True,
        # The app reads X-Forwarded-For itself, only from TRUSTED_PROXIES.
        proxy_headers=False,
    )
