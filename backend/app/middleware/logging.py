"""Request logging with a request id on every line."""

import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config.logging import request_id_var

logger = logging.getLogger("tradingagents.api")

REQUEST_ID_HEADER = "x-request-id"
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class RequestLoggingMiddleware:
    """Give each request an id, log it with its duration, and echo the id in
    the X-Request-ID response header.

    Plain ASGI rather than BaseHTTPMiddleware so streaming responses (SSE)
    are passed through untouched. A caller-supplied X-Request-ID is reused
    when it looks safe, so a request can be followed across services.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        incoming = dict(scope.get("headers") or []).get(REQUEST_ID_HEADER.encode(), b"").decode("latin-1")
        request_id = incoming if _SAFE_ID.match(incoming) else uuid.uuid4().hex[:16]
        token = request_id_var.set(request_id)
        start = time.monotonic()
        status = {"code": 0}
        method = scope.get("method", "WS")
        path = scope.get("path", "")

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                headers = list(message.get("headers") or [])
                headers.append((REQUEST_ID_HEADER.encode(), request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            logger.info(
                "%s %s %d (%.3fs)", method, path, status["code"], time.monotonic() - start
            )
            request_id_var.reset(token)
