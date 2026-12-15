"""Security headers added to every response."""

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Third-party scripts loaded by base.html. Keep in sync with the template (a test
# checks this); htmx also carries an integrity hash there.
CDN_SCRIPTS = (
    "https://cdn.tailwindcss.com/3.4.17",
    "https://unpkg.com/htmx.org@2.0.11/dist/htmx.min.js",
)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    # The app uses none of these; keep a compromised CDN script from asking for them.
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Content-Security-Policy": "; ".join(
        (
            # No inline scripts or handlers: only this site's files and the exact
            # CDN files loaded in base.html. Styles are left open because the
            # Tailwind CDN generates them at runtime.
            f"script-src 'self' {' '.join(CDN_SCRIPTS)}",
            "frame-ancestors 'none'",
            "object-src 'none'",
            "base-uri 'self'",
            "form-action 'self'",
        )
    ),
}
HSTS = "max-age=31536000"


class SecurityHeadersMiddleware:
    """Adds ``SECURITY_HEADERS``; with ``https`` also HSTS.

    Pages show financial data, so HTML is never stored by the browser: after
    logging out, Back must not bring a page back from cache.
    """

    def __init__(self, app: ASGIApp, https: bool) -> None:
        self.app = app
        self.https = https

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                if self.https:
                    headers.setdefault("Strict-Transport-Security", HSTS)
                if headers.get("content-type", "").startswith("text/html"):
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, send_with_headers)
