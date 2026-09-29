"""
Streamable-HTTP app, optionally protected by a shared bearer token.

When the server is reachable from other machines (e.g. on your home network),
set MCP_AUTH_TOKEN: every request must then carry

    Authorization: Bearer <MCP_AUTH_TOKEN>

or it is rejected with 401 before it reaches the MCP handler. Without a token
the endpoint is open to anyone who can reach the port.
"""
from __future__ import annotations

import hmac
import logging
from typing import Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import settings

log = logging.getLogger(__name__)


class BearerTokenMiddleware:
    """Reject HTTP requests whose Authorization header lacks the shared token."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            supplied = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(supplied, self._expected):
                response = JSONResponse(
                    {"error": "unauthorized",
                     "detail": "Send 'Authorization: Bearer <MCP_AUTH_TOKEN>'."},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_http_app(mcp: Any, token: str | None = None) -> ASGIApp:
    """The MCP streamable-HTTP app (served at /mcp), wrapped in token auth if set."""
    app: ASGIApp = mcp.streamable_http_app(host=settings.mcp_host)
    token = settings.mcp_auth_token if token is None else token
    if token:
        return BearerTokenMiddleware(app, token)
    log.warning(
        "MCP_AUTH_TOKEN is not set: anyone who can reach port %s can use this server "
        "and read your saved CVs. Set a token before exposing it beyond localhost.",
        settings.mcp_port,
    )
    return app
