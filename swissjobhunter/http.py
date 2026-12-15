"""
Streamable-HTTP app with per-user bearer tokens.

Every request to /mcp must carry

    Authorization: Bearer <token>

where <token> is a per-user token (`swissjobhunter-admin token create <user>`)
or, for compatibility with the single-user server, MCP_AUTH_TOKEN (which acts
as MCP_USER). Requests without a valid token are rejected with 401 before they
reach the MCP handler. The resolved user id is put in the ASGI scope of that
request, and tools read it from there (users.current_user_id), so the identity
is decided per request by the server, never by anything the client sends.

GET /healthz answers without a token, for container health checks; it reveals
nothing but "ok".
"""
from __future__ import annotations

import logging
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import users
from .config import settings

log = logging.getLogger(__name__)

PUBLIC_PATHS = frozenset({"/healthz"})


def _bearer(scope: Scope) -> str:
    raw = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
    scheme, _, token = raw.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


class UserTokenMiddleware:
    """Resolve the bearer token to a user id, or reject the request with 401."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return
        # Never trust a user id that arrived some other way.
        scope.pop(users.SCOPE_KEY, None)
        token = _bearer(scope)
        user_id = await run_in_threadpool(users.authenticate, token) if token else None
        if user_id is None:
            response = JSONResponse(
                {"error": "unauthorized",
                 "detail": "Send 'Authorization: Bearer <your token>'. Ask the server's "
                           "admin for a token (swissjobhunter-admin token create <user>)."},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        scope[users.SCOPE_KEY] = user_id
        await self.app(scope, receive, send)


async def _healthz(_: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


def build_http_app(mcp: Any) -> ASGIApp:
    """The MCP streamable-HTTP app (served at /mcp) behind per-user token auth."""
    app = mcp.streamable_http_app(host=settings.mcp_host)
    app.add_route("/healthz", _healthz, methods=["GET"])
    if not users.any_credentials():
        log.warning(
            "No API tokens exist yet, so every request will be refused. Create a user and "
            "a token:  swissjobhunter-admin user add <name>"
        )
    return UserTokenMiddleware(app)
