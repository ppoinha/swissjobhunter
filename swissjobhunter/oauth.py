"""
OAuth 2.1 authorization server, so Claude's "Add custom connector" dialog works.

That dialog (Claude Desktop, claude.ai on the web and mobile) takes only a
server URL: it cannot send a fixed bearer token. Instead it discovers this
server's OAuth endpoints, registers itself (dynamic client registration),
sends the user to /authorize, and receives tokens once the user has signed in.
The MCP SDK provides the protocol endpoints and checks (metadata, /register,
/authorize, /token, /revoke, PKCE, the 401 with WWW-Authenticate on /mcp);
this module is the storage behind them (`SwissJobHunterOAuthProvider`) and the
sign-in page in between.

Sign-in flow:

    Claude ── /authorize ──► provider.authorize() stores the request, redirects to
                             /login?req=<id>   (the sign-in page)
    user  ── enters invite code ──► LoginMethod resolves it to a user id
                             complete_login() issues an authorization code and
                             redirects back to Claude's redirect_uri
    Claude ── /token (code + PKCE verifier) ──► access + refresh token for that user

Every token carries the user id as its subject, and users.current_user_id
reads it from there, so all existing per-user isolation applies unchanged.

Sign-in methods are pluggable (`LoginMethod`). Today there is one, invite
codes. A Google sign-in can be added later as a second method on the same
page: a button that starts Google's OAuth flow, and a callback route that maps
the verified Google account to a user and calls `complete_login()`. Nothing
else (tokens, storage, tools) needs to change.

Tokens, codes and invite codes are random and stored only as SHA-256 hashes.
The bearer tokens from `swissjobhunter-admin token create` keep working: the
provider accepts them too, for Claude Code and mcp-remote.
"""
from __future__ import annotations

import hashlib
import html
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional, Protocol

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from . import legal, users
from .config import settings
from .db import Invite, OAuthClient, OAuthGrant, OAuthPending, User, get_session, utcnow

log = logging.getLogger(__name__)

API_TOKEN_CLIENT = "api-token"   # client_id reported for sjh_ bearer tokens
_PENDING_TTL = timedelta(minutes=15)
_CODE_TTL = timedelta(minutes=5)
_INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _epoch(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


# ── invite codes ──────────────────────────────────────────────────────────────

def _normalize_invite(code: str) -> str:
    return "".join(c for c in (code or "").upper() if c.isalnum())


def create_invite(user_name: str, days: Optional[int] = None) -> tuple[str, datetime]:
    """A one-time sign-in code for the user (created if needed). Returns (code, expires_at)."""
    user = users.get_or_create_user(user_name)
    raw = "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(16))  # 80 bits
    code = "-".join(raw[i:i + 4] for i in range(0, 16, 4))
    expires = utcnow() + timedelta(days=days or settings.invite_ttl_days)
    with get_session() as session:
        session.add(Invite(user_id=user.id, code_hash=_hash(_normalize_invite(code)), expires_at=expires))
    return code, expires


def redeem_invite(code: str) -> Optional[int]:
    """The user id of a valid, unused invite code, which is used up. None otherwise."""
    normalized = _normalize_invite(code)
    if len(normalized) != 16:
        log.warning("Invite code refused: %d characters instead of 16.", len(normalized))
        return None
    with get_session() as session:
        invite = session.query(Invite).filter(Invite.code_hash == _hash(normalized)).first()
        if invite is None:
            log.warning("Invite code refused: unknown code.")
            return None
        if invite.used_at is not None:
            log.warning("Invite code refused: invite %s was already used at %s.", invite.id, invite.used_at)
            return None
        if invite.expires_at < utcnow():
            log.warning("Invite code refused: invite %s expired at %s.", invite.id, invite.expires_at)
            return None
        user = session.get(User, invite.user_id)
        if user is None or user.disabled_at is not None:
            log.warning("Invite code refused: invite %s belongs to a disabled user.", invite.id)
            return None
        invite.used_at = utcnow()
        log.info("Invite %s redeemed by user id %s.", invite.id, user.id)
        return user.id


def list_invites(user_name: Optional[str] = None) -> list[dict]:
    """Invites (newest first), optionally for one user: id, user, created, expires, used, state."""
    now = utcnow()
    with get_session() as session:
        query = session.query(Invite, User).join(User, User.id == Invite.user_id)
        if user_name:
            query = query.filter(User.name == users.normalize_user_name(user_name))
        out = []
        for invite, user in query.order_by(Invite.created_at.desc()).all():
            state = ("used" if invite.used_at else "expired" if invite.expires_at < now
                     else "user disabled" if user.disabled_at else "valid")
            out.append({"id": invite.id, "user": user.name, "created": invite.created_at,
                        "expires": invite.expires_at, "used": invite.used_at, "state": state})
        return out


# ── sign-in methods ───────────────────────────────────────────────────────────

class LoginMethod(Protocol):
    """
    One way to sign in on the /login page.

    `form(req_id)` returns the HTML fragment shown on the page (a form or a
    button); `routes()` the HTTP routes it needs. When a user has proven who
    they are, the method calls `complete_login(req_id, user_id, terms_accepted=...)`
    and returns the redirect it gives. Forms must include `legal.agree_checkbox()`
    and pass `legal.agreed(form)` as terms_accepted.
    """

    name: str

    def form(self, req_id: str, error: Optional[str] = None) -> str: ...

    def routes(self) -> list[Route]: ...


class InviteCodeLogin:
    """Sign in with a one-time invite code from `swissjobhunter-admin user invite`."""

    name = "invite"

    def form(self, req_id: str, error: Optional[str] = None) -> str:
        err = f'<p class="error">{html.escape(error)}</p>' if error else ""
        return f"""
<form method="post" action="/login/invite">
  <input type="hidden" name="req" value="{html.escape(req_id)}">
  <label for="code">Invite code</label>
  <input id="code" name="code" autocomplete="one-time-code" placeholder="XXXX-XXXX-XXXX-XXXX"
         required autofocus spellcheck="false">
  {legal.agree_checkbox()}
  {err}
  <button type="submit">Sign in</button>
  <p class="hint">You get an invite code from whoever runs this server. It works once.</p>
</form>"""

    def routes(self) -> list[Route]:
        return [Route("/login/invite", self.submit, methods=["POST"])]

    async def submit(self, request: Request) -> Response:
        form = await request.form()
        req_id = str(form.get("req", ""))
        if _load_pending(req_id) is None:
            return _expired_page()
        if not legal.agreed(form):
            # Checked before redeeming, so the invite code is not used up.
            return login_page(req_id, errors={self.name: "Please accept the terms to continue."}, status=400)
        user_id = redeem_invite(str(form.get("code", "")))
        if user_id is None:
            return login_page(req_id, errors={self.name: "That code is not valid, already used or expired."},
                              status=400)
        return complete_login(req_id, user_id, terms_accepted=True)


LOGIN_METHODS: list[LoginMethod] = [InviteCodeLogin()]


# ── the sign-in page ──────────────────────────────────────────────────────────

_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in · Swiss Job Hunter</title>
<style>
 body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#f4f5f8;color:#1d2330;
      display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
 main{{background:#fff;border-radius:12px;box-shadow:0 2px 16px rgba(0,0,0,.08);padding:32px;
      width:min(380px,90vw)}}
 h1{{font-size:20px;margin:0 0 4px}} .sub{{color:#5b6475;margin:0 0 20px;font-size:14px}}
 label{{display:block;font-weight:600;font-size:14px;margin-bottom:6px}}
 input{{width:100%;box-sizing:border-box;padding:10px 12px;font-size:16px;border:1px solid #c9ced8;
       border-radius:8px;font-family:ui-monospace,monospace;letter-spacing:1px}}
 button{{margin-top:14px;width:100%;padding:11px;border:0;border-radius:8px;background:#c8102e;
        color:#fff;font-size:15px;font-weight:600;cursor:pointer}}
 .error{{color:#c8102e;font-size:14px;margin:8px 0 0}} .hint{{color:#5b6475;font-size:13px}}
 .agree{{display:flex;gap:8px;align-items:flex-start;font-size:14px;margin-top:12px;font-weight:400}}
 .agree input{{width:auto;margin-top:3px}} a{{color:#c8102e}}
 hr{{border:0;border-top:1px solid #e3e6ec;margin:20px 0}}
</style></head>
<body><main>
<h1>Swiss Job Hunter</h1>
<p class="sub">Sign in to connect <b>{client}</b>.</p>
{methods}
<p class="hint" style="margin-top:18px">{legal}</p>
</main></body></html>"""


def login_page(req_id: str, errors: Optional[dict[str, str]] = None, status: int = 200) -> Response:
    pending = _load_pending(req_id)
    if pending is None:
        return _expired_page()
    client = _get_client_sync(pending.client_id)
    client_name = (client.client_name if client and client.client_name else "your MCP client")
    methods = "<hr>".join(m.form(req_id, (errors or {}).get(m.name)) for m in LOGIN_METHODS)
    return HTMLResponse(_PAGE.format(client=html.escape(client_name), methods=methods, legal=_legal_links()), status_code=status,
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                 "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                                            "form-action 'self'"})


def _legal_links() -> str:
    if not legal.terms_required():
        return ""
    return '<a href="/terms" target="_blank">Terms of use</a> · <a href="/privacy" target="_blank">Privacy notice</a>'


def _expired_page() -> Response:
    return HTMLResponse(
        "<!DOCTYPE html><meta charset='utf-8'><title>Sign-in expired</title>"
        "<p style='font-family:system-ui;padding:32px'>This sign-in link has expired. "
        "Go back to Claude and connect again.</p>", status_code=400)


async def _login_get(request: Request) -> Response:
    return login_page(request.query_params.get("req", ""))


def login_routes() -> list[Route]:
    routes = [Route("/login", _login_get, methods=["GET"])]
    for method in LOGIN_METHODS:
        routes += method.routes()
    return routes


# ── pending authorization requests ────────────────────────────────────────────

def _load_pending(req_id: str) -> Optional[OAuthPending]:
    if not req_id:
        return None
    with get_session() as session:
        pending = session.get(OAuthPending, req_id)
        if pending is None or pending.expires_at < utcnow():
            return None
        return pending


def complete_login(req_id: str, user_id: int, terms_accepted: bool = False) -> Response:
    """
    Finish an /authorize request for `user_id`: issue a code, redirect to the client.

    Called by a LoginMethod once it has established who the user is. The
    pending request is consumed, so a sign-in link works only once. When terms
    are required (legal.terms_required()) the user must have ticked the box.
    """
    if legal.terms_required():
        if not terms_accepted:
            return login_page(req_id, status=400)
        legal.record_acceptance(user_id)
    with get_session() as session:
        pending = session.get(OAuthPending, req_id)
        if pending is None or pending.expires_at < utcnow():
            return _expired_page()
        params = AuthorizationParams.model_validate_json(pending.params_json)
        client_id = pending.client_id
        session.delete(pending)
        code = secrets.token_urlsafe(32)
        session.add(OAuthGrant(
            token_hash=_hash(code), kind="code", family=secrets.token_hex(16), client_id=client_id,
            user_id=user_id, scopes=" ".join(params.scopes or []), resource=params.resource,
            code_challenge=params.code_challenge, redirect_uri=str(params.redirect_uri),
            redirect_uri_explicit=params.redirect_uri_provided_explicitly,
            expires_at=utcnow() + _CODE_TTL,
        ))
    log.info("OAuth sign-in completed for user id %s (client %s).", user_id, client_id)
    return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
                            status_code=302)


def _get_client_sync(client_id: str) -> Optional[OAuthClientInformationFull]:
    with get_session() as session:
        row = session.get(OAuthClient, client_id)
        return OAuthClientInformationFull.model_validate_json(row.info_json) if row else None


# ── the provider the MCP SDK calls ────────────────────────────────────────────

class SwissJobHunterOAuthProvider:
    """OAuthAuthorizationServerProvider backed by the server's SQLite database."""

    def __init__(self, public_url: str) -> None:
        self.public_url = public_url.rstrip("/")

    # clients
    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        return _get_client_sync(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with get_session() as session:
            session.merge(OAuthClient(client_id=client_info.client_id,
                                      info_json=client_info.model_dump_json()))

    # authorize → the sign-in page
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not params.code_challenge:
            raise AuthorizeError("invalid_request", "PKCE code_challenge is required.")
        req_id = secrets.token_urlsafe(24)
        with get_session() as session:
            session.query(OAuthPending).filter(OAuthPending.expires_at < utcnow()).delete()
            session.add(OAuthPending(id=req_id, client_id=client.client_id,
                                     params_json=params.model_dump_json(),
                                     expires_at=utcnow() + _PENDING_TTL))
        return f"{self.public_url}/login?req={req_id}"

    # codes
    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[AuthorizationCode]:
        row = self._grant(authorization_code, "code")
        if row is None or row.client_id != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code, scopes=row.scopes.split() if row.scopes else [],
            expires_at=float(_epoch(row.expires_at)), client_id=row.client_id,
            code_challenge=row.code_challenge or "", redirect_uri=row.redirect_uri,
            redirect_uri_provided_explicitly=bool(row.redirect_uri_explicit),
            resource=row.resource, subject=str(row.user_id),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with get_session() as session:
            row = session.get(OAuthGrant, _hash(authorization_code.code))
            if row is None or row.kind != "code" or row.revoked_at is not None:
                raise TokenError("invalid_grant", "authorization code already used")
            row.revoked_at = utcnow()  # single use
            family, user_id = row.family, row.user_id
        return self._issue(client.client_id, user_id, family, authorization_code.scopes,
                           authorization_code.resource)

    # refresh tokens
    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[RefreshToken]:
        row = self._grant(refresh_token, "refresh")
        if row is None or row.client_id != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=row.client_id,
                            scopes=row.scopes.split() if row.scopes else [],
                            expires_at=_epoch(row.expires_at), resource=row.resource,
                            subject=str(row.user_id))

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with get_session() as session:
            row = session.get(OAuthGrant, _hash(refresh_token.token))
            if row is None or row.revoked_at is not None:
                raise TokenError("invalid_grant", "refresh token revoked")
            # Rotate: the old refresh token and its access tokens stop working.
            now = utcnow()
            session.query(OAuthGrant).filter(OAuthGrant.family == row.family,
                                             OAuthGrant.revoked_at.is_(None)).update({"revoked_at": now})
            family, user_id = row.family, row.user_id
        return self._issue(client.client_id, user_id, family, scopes, refresh_token.resource)

    # access tokens (OAuth ones, and the admin-issued sjh_ tokens)
    async def load_access_token(self, token: str) -> Optional[AccessToken]:
        if token.startswith(users.TOKEN_PREFIX) or (settings.mcp_auth_token and token == settings.mcp_auth_token):
            user_id = users.authenticate(token)
            if user_id is None:
                return None
            return AccessToken(token=token, client_id=API_TOKEN_CLIENT, scopes=[], subject=str(user_id))
        row = self._grant(token, "access")
        if row is None:
            return None
        return AccessToken(token=token, client_id=row.client_id, scopes=row.scopes.split() if row.scopes else [],
                           expires_at=_epoch(row.expires_at), resource=row.resource, subject=str(row.user_id))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with get_session() as session:
            row = session.get(OAuthGrant, _hash(token.token))
            if row is None:
                return
            session.query(OAuthGrant).filter(OAuthGrant.family == row.family,
                                             OAuthGrant.revoked_at.is_(None)).update({"revoked_at": utcnow()})

    # helpers
    def _grant(self, token: str, kind: str) -> Optional[OAuthGrant]:
        with get_session() as session:
            row = session.get(OAuthGrant, _hash(token))
            if row is None or row.kind != kind or row.revoked_at is not None or row.expires_at < utcnow():
                return None
            user = session.get(User, row.user_id)
            if user is None or user.disabled_at is not None:
                return None
            return row

    def _issue(self, client_id: str, user_id: int, family: str, scopes: list[str],
               resource: Optional[str]) -> OAuthToken:
        access, refresh = "sja_" + secrets.token_urlsafe(32), "sjr_" + secrets.token_urlsafe(32)
        now = utcnow()
        access_ttl = settings.oauth_access_token_ttl_seconds
        with get_session() as session:
            for value, kind, expires in (
                (access, "access", now + timedelta(seconds=access_ttl)),
                (refresh, "refresh", now + timedelta(days=settings.oauth_refresh_token_ttl_days)),
            ):
                session.add(OAuthGrant(token_hash=_hash(value), kind=kind, family=family, client_id=client_id,
                                       user_id=user_id, scopes=" ".join(scopes), resource=resource,
                                       expires_at=expires))
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=access_ttl,
                          refresh_token=refresh, scope=" ".join(scopes) or None)


def sign_out_user(user_id: int) -> int:
    """Revoke every OAuth token of a user (all their connected clients). Returns the count."""
    with get_session() as session:
        return session.query(OAuthGrant).filter(OAuthGrant.user_id == user_id,
                                                OAuthGrant.revoked_at.is_(None)).update({"revoked_at": utcnow()})
