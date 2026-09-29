"""Tests for the streamable-HTTP app and its optional bearer-token check."""
from __future__ import annotations

import httpx
import pytest

from swissjobhunter.config import settings
from swissjobhunter.http import build_http_app
from swissjobhunter.server import mcp

TOKEN = "s3cret-token"
INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "test", "version": "0"}},
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def listen_like_the_container(monkeypatch):
    # The image sets MCP_HOST=0.0.0.0. Listening on 127.0.0.1 instead makes the
    # SDK reject any Host header but localhost (421) — right for a local-only
    # server, but then http://tvdesktop:8000 from another PC would not work.
    monkeypatch.setattr(settings, "mcp_host", "0.0.0.0")


def _inner(app):
    """The Starlette app under the auth middleware (for its lifespan)."""
    return getattr(app, "app", app)


@pytest.mark.parametrize("auth", [None, "Bearer wrong", f"Basic {TOKEN}", TOKEN])
async def test_requests_without_the_token_are_rejected(auth):
    app = build_http_app(mcp, token=TOKEN)
    inner = _inner(app)
    async with inner.router.lifespan_context(inner):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://tvdesktop:8000") as http:
            headers = {**HEADERS, **({"Authorization": auth} if auth else {})}
            response = await http.post("/mcp", json=INIT, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_requests_with_the_token_reach_the_server_by_lan_hostname():
    app = build_http_app(mcp, token=TOKEN)
    inner = _inner(app)
    async with inner.router.lifespan_context(inner):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://tvdesktop:8000") as http:
            response = await http.post("/mcp", json=INIT,
                                       headers={**HEADERS, "Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert "swiss-job-hunter" in response.text


def test_without_a_token_the_app_is_unwrapped_and_warns(caplog):
    app = build_http_app(mcp, token="")
    assert hasattr(app, "router")  # plain Starlette app, no auth layer
    assert "MCP_AUTH_TOKEN is not set" in caplog.text
