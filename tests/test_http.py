"""
Tests for the streamable-HTTP app: per-user tokens, and that each request acts
for exactly the user its own token belongs to.
"""
from __future__ import annotations

import json

import httpx
import pytest

from swissjobhunter import users
from swissjobhunter.config import settings
from swissjobhunter.http import build_http_app
from swissjobhunter.server import mcp

INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "test", "version": "0"}},
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
CV_A = "Alice Example — Platform Engineer. Kubernetes, Go, Terraform, AWS. German B2, English C2."


@pytest.fixture(autouse=True)
def listen_like_the_container(monkeypatch):
    # The image sets MCP_HOST=0.0.0.0. Listening on 127.0.0.1 instead makes the
    # SDK reject any Host header but localhost (421) — right for a local-only
    # server, but then https://jobs.example.com behind a proxy would not work.
    monkeypatch.setattr(settings, "mcp_host", "0.0.0.0")
    monkeypatch.setattr(settings, "mcp_auth_token", "")


@pytest.fixture
def tokens():
    users.create_user("alice")
    users.create_user("bob")
    return {"alice": users.create_token("alice")[0], "bob": users.create_token("bob")[0]}


class Http:
    """A minimal MCP-over-HTTP client: one session, any token per request."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.session_id: str | None = None
        self._id = 1

    async def post(self, body: dict, token: str | None) -> httpx.Response:
        headers = dict(HEADERS)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
        return await self.client.post("/mcp", json=body, headers=headers)

    async def initialize(self, token: str) -> None:
        response = await self.post(INIT, token)
        assert response.status_code == 200, response.text
        self.session_id = response.headers.get("mcp-session-id")
        await self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, token)

    async def call(self, tool: str, args: dict, token: str) -> dict:
        self._id += 1
        response = await self.post({"jsonrpc": "2.0", "id": self._id, "method": "tools/call",
                                    "params": {"name": tool, "arguments": args}}, token)
        assert response.status_code == 200, response.text
        for line in response.text.splitlines():
            if line.startswith("data:"):
                message = json.loads(line[5:])
                if message.get("id") == self._id:
                    return message["result"]
        raise AssertionError(f"no result in {response.text!r}")


async def _with_app(fn):
    app = build_http_app(mcp)
    inner = app.app
    async with inner.router.lifespan_context(inner):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://jobs.example.com") as http:
            return await fn(Http(http))


@pytest.mark.parametrize("auth", [None, "Bearer wrong", "Basic {alice}", "{alice}", "Bearer "])
async def test_requests_without_a_valid_token_are_rejected(tokens, auth):
    async def go(http: Http):
        headers = {**HEADERS}
        if auth:
            headers["Authorization"] = auth.format(**tokens)
        return await http.client.post("/mcp", json=INIT, headers=headers)

    response = await _with_app(go)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_a_user_token_reaches_the_server(tokens):
    async def go(http: Http):
        return await http.post(INIT, tokens["alice"])

    response = await _with_app(go)
    assert response.status_code == 200
    assert "swiss-job-hunter" in response.text


async def test_revoked_tokens_and_disabled_users_are_rejected(tokens):
    _, info = users.create_token("alice", label="laptop")
    second = users.create_token("alice", label="phone")[0]
    users.revoke_token(users.list_tokens("alice")[0].id)
    assert info.id  # the other tokens keep working
    users.set_disabled("bob", True)

    async def go(http: Http):
        return [(await http.post(INIT, t)).status_code
                for t in (tokens["alice"], second, tokens["bob"])]

    assert await _with_app(go) == [401, 200, 401]


async def test_legacy_shared_token_acts_as_mcp_user(monkeypatch):
    monkeypatch.setattr(settings, "mcp_auth_token", "legacy-secret")

    async def go(http: Http):
        await http.initialize("legacy-secret")
        await http.call("save_cv", {"text": CV_A}, "legacy-secret")

    await _with_app(go)
    default = users.get_user(settings.mcp_user)
    assert (settings.cv_dir(default.id) / "default.txt").is_file()


async def test_users_see_only_their_own_cvs_and_jobs(tokens):
    async def go(http: Http):
        await http.initialize(tokens["alice"])
        saved = await http.call("save_cv", {"text": CV_A, "name": "main"}, tokens["alice"])
        assert not saved.get("isError"), saved

        alice = await http.call("list_cvs", {}, tokens["alice"])
        # Bob reuses Alice's MCP session id with his own token: identity follows
        # the token of each request, not the session.
        bob = await http.call("list_cvs", {}, tokens["bob"])
        bob_get = await http.call("get_cv", {"name": "main"}, tokens["bob"])
        return alice, bob, bob_get

    alice, bob, bob_get = await _with_app(go)
    assert [c["name"] for c in alice["structuredContent"]["cvs"]] == ["main"]
    assert bob["structuredContent"]["cvs"] == []
    assert bob_get["isError"] and "available: none" in bob_get["content"][0]["text"]


async def test_health_check_needs_no_token():
    async def go(http: Http):
        return await http.client.get("/healthz")

    response = await _with_app(go)
    assert response.status_code == 200 and response.text == "ok"


async def test_a_forged_user_id_in_the_scope_is_ignored(tokens):
    """The middleware resets whatever user id a request arrives with."""
    async def go(http: Http):
        app = build_http_app(mcp)
        scope = {"type": "http", "path": "/mcp", "headers": [], users.SCOPE_KEY: 1,
                 "method": "POST"}
        sent = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)

        await app(scope, receive, send)
        return sent[0]["status"]

    assert await _with_app(go) == 401
