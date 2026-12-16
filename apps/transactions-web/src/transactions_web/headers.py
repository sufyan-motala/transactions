"""Security headers added to every response."""

from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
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
            # Anything not listed below falls back to this site's own files.
            "default-src 'self'",
            # No inline scripts or handlers: only this site's files and the exact
            # CDN files loaded in base.html.
            f"script-src 'self' {' '.join(CDN_SCRIPTS)}",
            # The Tailwind CDN script injects <style> at runtime and base.html has
            # a small inline <style>, so inline styles must stay allowed.
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data:",
            "font-src 'self' data:",
            "connect-src 'self'",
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

        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                if self.https:
                    headers.setdefault("Strict-Transport-Security", HSTS)
                if headers.get("content-type", "").startswith("text/html"):
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            # Starlette builds its 500 response outside every middleware, so it
            # would carry no security headers. Send it here, then re-raise so the
            # server still logs the error.
            if not started:
                await PlainTextResponse("Internal Server Error", status_code=500)(scope, receive, send_with_headers)
            raise


UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class OriginCheckMiddleware:
    """Rejects cross-site state-changing requests, as defence in depth next to the CSRF token.

    Browsers say where a request came from: ``Sec-Fetch-Site`` (everything current)
    and ``Origin`` (every cross-origin and every non-GET request). A request is
    refused when ``Sec-Fetch-Site`` is ``cross-site`` or ``same-site``, or when
    ``Origin`` doesn't name the ``Host`` the request was sent to. Requests with
    neither header (curl, scripts, older browsers) are allowed; the CSRF token
    still protects them. Only ``Host`` is compared, not the scheme, because a
    TLS-terminating proxy makes the app see plain HTTP. The proxy must pass
    the original ``Host`` header on, as is the default for most proxies.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in UNSAFE_METHODS and not self._allowed(Headers(scope=scope)):
            await PlainTextResponse("Cross-site request refused.", status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _allowed(headers: Headers) -> bool:
        fetch_site = headers.get("sec-fetch-site")
        if fetch_site is not None and fetch_site not in ("same-origin", "none"):
            return False
        origin = headers.get("origin")
        if origin is None:
            return True
        return urlsplit(origin).netloc.lower() == headers.get("host", "").lower() != ""
