from uuid import uuid4

import structlog
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from structlog.contextvars import bind_contextvars, reset_contextvars

from infrapulse.api.problems import problem
from infrapulse.logging import failure_line

log = structlog.get_logger()


class RequestCorrelation:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        request_id = str(uuid4())
        request.state.request_id = request_id
        tokens = bind_contextvars(request_id=request_id)
        status: int | None = None

        async def capture_response(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                path = scope["path"]
                if (
                    path.startswith(("/api/v1/auth/", "/api/v1/workspaces/", "/api/v1/monitors/"))
                    or path in ("/api/v1/users/me", "/api/v1/workspaces", "/api/v1/monitors")
                    or getattr(request.state, "no_store", False)
                ):
                    MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, capture_response)
        except Exception as exc:
            traceback = exc.__traceback__
            log.error(
                "request_failed", exception_line=failure_line(traceback) if traceback else None
            )
            if status is not None:
                raise
            response = problem(request, 500, detail="The server could not complete the request.")
            await response(scope, receive, capture_response)
        finally:
            try:
                if scope["path"] in ("/health/live", "/health/ready"):
                    log.debug("request_completed", status=status)
                else:
                    log.info("request_completed", status=status)
            finally:
                reset_contextvars(**tokens)
