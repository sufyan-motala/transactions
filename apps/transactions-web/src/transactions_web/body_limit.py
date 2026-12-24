"""A limit on the size of request bodies, applied before anything reads them.

Forms are parsed before the CSRF token and the login throttle are checked, so
without a limit anyone who can reach the app could fill its memory (and ``/tmp``,
where uploads are spooled) without signing in.
"""

from starlette import status
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_BODY_BYTES = 64 * 1024
"""Far above the largest real form, which posts a provider's setup token (well under 1 KB for SimpleFIN)."""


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
