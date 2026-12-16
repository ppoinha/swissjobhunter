"""
OAuth sign-in with invite codes, end to end through the HTTP app.

Plays the part of Claude's "Add custom connector": discover metadata, register,
/authorize with PKCE, sign in on /login with an invite code, exchange the code,
call tools, refresh, revoke.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from swissjobhunter import legal, oauth, users
from swissjobhunter.config import settings
from swissjobhunter.db import Invite, get_session, utcnow
from swissjobhunter.http import build_http_app
from swissjobhunter.server import mcp

BASE = "https://jobs.example.com"
REDIRECT = "https://claude.example/api/mcp/auth_callback"
CV_A = "Alice Example — Platform Engineer. Kubernetes, Go, Terraform, AWS. German B2, English C2."
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "0"}}}


@pytest.fixture(autouse=True)
def oauth_mode(monkeypatch):
    monkeypatch.setattr(settings, "mcp_host", "0.0.0.0")
    monkeypatch.setattr(settings, "mcp_auth_token", "")
    monkeypatch.setattr(settings, "public_url", BASE)


@asynccontextmanager
async def app_client():
    app = build_http_app(mcp)
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
                yield client
    finally:
        # Leave the shared server object as other tests expect it (no OAuth).
        mcp.settings.auth = None
        mcp._auth_server_provider = None
        mcp._token_verifier = None


async def register(http: httpx.AsyncClient) -> str:
    response = await http.post("/register", json={
        "redirect_uris": [REDIRECT], "client_name": "Claude", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


async def sign_in(http: httpx.AsyncClient, client_id: str, invite: str) -> dict:
    """The whole browser part of the flow; returns the token response."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    response = await http.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
        "resource": f"{BASE}/mcp"})
    assert response.status_code == 302, response.text
    login = urlparse(response.headers["location"])
    assert login.path == "/login"
    req = parse_qs(login.query)["req"][0]

    page = await http.get("/login", params={"req": req})
    assert page.status_code == 200 and "Invite code" in page.text and "Claude" in page.text

    done = await http.post("/login/invite", data={"req": req, "code": invite, "accept_terms": "yes"})
    assert done.status_code == 302, done.text
    back = urlparse(done.headers["location"])
    assert back.geturl().startswith(REDIRECT)
    query = parse_qs(back.query)
    assert query["state"] == ["xyz"]

    token = await http.post("/token", data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": verifier, "resource": f"{BASE}/mcp"})
    assert token.status_code == 200, token.text
    return token.json()


async def mcp_call(http: httpx.AsyncClient, token: str, tool: str, args: dict) -> dict:
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    init = await http.post("/mcp", json=INIT, headers=headers)
    assert init.status_code == 200, init.text
    headers["mcp-session-id"] = init.headers["mcp-session-id"]
    await http.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
    response = await http.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                             "params": {"name": tool, "arguments": args}}, headers=headers)
    assert response.status_code == 200, response.text
    for line in response.text.splitlines():
        if line.startswith("data:"):
            message = json.loads(line[5:])
            if message.get("id") == 2:
                return message["result"]
    raise AssertionError(response.text)


async def test_metadata_and_401_point_clients_to_the_sign_in():
    async with app_client() as http:
        unauth = await http.post("/mcp", json=INIT, headers=MCP_HEADERS)
        assert unauth.status_code == 401
        challenge = unauth.headers["www-authenticate"]
        assert challenge.startswith("Bearer") and "resource_metadata=" in challenge

        resource = (await http.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert resource["resource"] == f"{BASE}/mcp"
        assert resource["authorization_servers"] == [BASE] or resource["authorization_servers"] == [f"{BASE}/"]

        server = (await http.get("/.well-known/oauth-authorization-server")).json()
        for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint"):
            assert server[key].startswith(BASE)
        assert "S256" in server["code_challenge_methods_supported"]
        assert "offline_access" in server["scopes_supported"]  # Claude needs it for refresh tokens
        assert (await http.get("/healthz")).text == "ok"


async def test_two_users_signed_in_with_oauth_stay_isolated():
    async with app_client() as http:
        alice_code, _ = oauth.create_invite("alice")
        bob_code, _ = oauth.create_invite("bob")
        client_id = await register(http)
        alice = await sign_in(http, client_id, alice_code)
        bob = await sign_in(http, client_id, bob_code)
        assert alice["access_token"] != bob["access_token"] and alice["refresh_token"]

        saved = await mcp_call(http, alice["access_token"], "save_cv", {"text": CV_A, "name": "main"})
        assert not saved.get("isError"), saved
        assert [c["name"] for c in (await mcp_call(http, alice["access_token"], "list_cvs", {}))
                ["structuredContent"]["cvs"]] == ["main"]
        assert (await mcp_call(http, bob["access_token"], "list_cvs", {}))["structuredContent"]["cvs"] == []
        bob_get = await mcp_call(http, bob["access_token"], "get_cv", {"name": "main"})
        assert bob_get["isError"]

        assert (settings.cv_dir(users.get_user("alice").id) / "main.txt").is_file()


async def test_invite_codes_work_once_and_expire():
    async with app_client() as http:
        code, _ = oauth.create_invite("alice")
        client_id = await register(http)
        await sign_in(http, client_id, code.lower().replace("-", " "))  # forgiving about format

        with pytest.raises(AssertionError):
            await sign_in(http, client_id, code)  # already used

        old, _ = oauth.create_invite("alice")
        with get_session() as session:
            session.query(Invite).filter(Invite.used_at.is_(None)).update({"expires_at": utcnow() - timedelta(1)})
        with pytest.raises(AssertionError):
            await sign_in(http, client_id, old)

    states = [r["state"] for r in oauth.list_invites("alice")]
    assert sorted(states) == ["expired", "used"]
    assert oauth.list_invites("nobody") == []


async def test_wrong_code_shows_the_page_again():
    async with app_client() as http:
        client_id = await register(http)
        verifier = "v" * 50
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        response = await http.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"})
        req = parse_qs(urlparse(response.headers["location"]).query)["req"][0]
        wrong = await http.post("/login/invite", data={"req": req, "code": "AAAA-BBBB-CCCC-DDDD", "accept_terms": "yes"})
        assert wrong.status_code == 400 and "not valid" in wrong.text
        stale = await http.post("/login/invite", data={"req": "nope", "code": "x"})
        assert stale.status_code == 400 and "expired" in stale.text


async def test_refresh_rotates_and_revoke_signs_out():
    async with app_client() as http:
        code, _ = oauth.create_invite("alice")
        client_id = await register(http)
        first = await sign_in(http, client_id, code)

        refreshed = await http.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                                     "refresh_token": first["refresh_token"]})
        assert refreshed.status_code == 200, refreshed.text
        second = refreshed.json()
        assert second["access_token"] != first["access_token"]

        # The old pair is dead after rotation; the new access token works.
        assert (await http.post("/mcp", json=INIT, headers={**MCP_HEADERS,
                "Authorization": f"Bearer {first['access_token']}"})).status_code == 401
        reused = await http.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                                  "refresh_token": first["refresh_token"]})
        assert reused.status_code == 400
        ok = await http.post("/mcp", json=INIT, headers={**MCP_HEADERS,
                             "Authorization": f"Bearer {second['access_token']}"})
        assert ok.status_code == 200

        revoked = await http.post("/revoke", data={"token": second["refresh_token"], "client_id": client_id,
                                                         # the SDK's /revoke wants the field, even empty
                                                         "client_secret": ""})
        assert revoked.status_code == 200, revoked.text
        assert (await http.post("/mcp", json=INIT, headers={**MCP_HEADERS,
                "Authorization": f"Bearer {second['access_token']}"})).status_code == 401


async def test_disabled_user_and_signout_lose_access():
    async with app_client() as http:
        code, _ = oauth.create_invite("alice")
        client_id = await register(http)
        tokens = await sign_in(http, client_id, code)
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}

        users.set_disabled("alice", True)
        assert (await http.post("/mcp", json=INIT, headers=headers)).status_code == 401
        users.set_disabled("alice", False)
        assert (await http.post("/mcp", json=INIT, headers=headers)).status_code == 200
        assert oauth.sign_out_user(users.get_user("alice").id) >= 2
        assert (await http.post("/mcp", json=INIT, headers=headers)).status_code == 401


async def test_admin_api_tokens_still_work_in_oauth_mode():
    async with app_client() as http:
        users.create_user("carol")
        token, _ = users.create_token("carol")
        # Token users never saw the sign-in page: the first call asks them to accept the terms.
        first = await mcp_call(http, token, "save_cv", {"text": CV_A})
        assert first.get("isError") and f"{BASE}/terms/accept?t=" in first["content"][0]["text"]
        legal.record_acceptance(users.get_user("carol").id)
        result = await mcp_call(http, token, "save_cv", {"text": CV_A})
        assert not result.get("isError"), result
        assert (settings.cv_dir(users.get_user("carol").id) / "default.txt").is_file()


async def test_tokens_are_stored_hashed():
    async with app_client() as http:
        code, _ = oauth.create_invite("alice")
        client_id = await register(http)
        tokens = await sign_in(http, client_id, code)
        from swissjobhunter.db import OAuthGrant
        with get_session() as session:
            stored = {g.token_hash for g in session.query(OAuthGrant).all()}
            invites = {i.code_hash for i in session.query(Invite).all()}
        for secret in (tokens["access_token"], tokens["refresh_token"]):
            assert secret not in stored and hashlib.sha256(secret.encode()).hexdigest() in stored
        assert code not in invites
