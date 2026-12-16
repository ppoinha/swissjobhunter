"""
Terms of use and privacy notice: pages, acceptance, and the re-accept link.

The texts are templates (swissjobhunter/legal_texts/*.html, or your own copies in
LEGAL_DIR) with the operator's details filled in from settings, so nothing
personal lives in the repository. They are TEMPLATES, NOT LEGAL ADVICE.

Acceptance is required when PUBLIC_URL and TERMS_VERSION are set:

- The sign-in page has a required "I agree" checkbox; signing in records the
  version and time on the user (users.terms_version / terms_accepted_at).
- When TERMS_VERSION changes, or for users who never accepted (e.g. people
  using sjh_ tokens), tool calls answer with a one-time link to /terms/accept
  instead of running, until the user has accepted the current version.
"""
from __future__ import annotations

import hashlib
import html
import re
import secrets
from datetime import timedelta
from importlib import resources
from pathlib import Path
from string import Template
from typing import Optional

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import Route

from .config import settings
from .db import OAuthGrant, User, get_session, utcnow

_LINK_TTL = timedelta(days=2)
_LINK_KIND = "terms"


def terms_required() -> bool:
    return bool(settings.public_url and settings.terms_version)


def _base() -> str:
    return settings.public_url.rstrip("/")


# ── texts ─────────────────────────────────────────────────────────────────────

def _template(name: str) -> str:
    if settings.legal_dir:
        own = Path(settings.legal_dir) / f"{name}.html"
        if own.is_file():
            return own.read_text(encoding="utf-8")
    return resources.files("swissjobhunter.legal_texts").joinpath(f"{name}.html").read_text(encoding="utf-8")


def render_text(name: str) -> str:
    """The terms or privacy text (an HTML fragment) with the operator's details filled in."""
    values = {
        "operator_name": settings.operator_name,
        "operator_contact": settings.operator_contact,
        "operator_jurisdiction": settings.operator_jurisdiction,
        "terms_version": settings.terms_version or "-",
        "public_url": _base() or "this server",
    }
    text = re.sub(r"<!--.*?-->", "", _template(name), flags=re.S).strip()  # drop the template notes
    return Template(text).safe_substitute({k: html.escape(v) for k, v in values.items()})


STYLE = """
 body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#f4f5f8;color:#1d2330;margin:0}
 main{background:#fff;border-radius:12px;box-shadow:0 2px 16px rgba(0,0,0,.08);padding:28px 32px;
      max-width:760px;margin:32px auto;line-height:1.55}
 h1{font-size:24px;margin:0 0 4px} h2{font-size:17px;margin:22px 0 6px} .meta{color:#5b6475;font-size:14px}
 a{color:#c8102e} label.agree{display:flex;gap:8px;align-items:flex-start;font-size:14px;margin:14px 0 0}
 label.agree input{width:auto;margin-top:3px}
 button{margin-top:14px;padding:11px 18px;border:0;border-radius:8px;background:#c8102e;color:#fff;
        font-size:15px;font-weight:600;cursor:pointer}
 .error{color:#c8102e;font-size:14px}
"""

_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)} · Swiss Job Hunter</title><style>{STYLE}</style></head>"
        f"<body><main>{body}</main></body></html>", status_code=status, headers=_HEADERS)


def agree_checkbox() -> str:
    """The required checkbox every sign-in form includes (name: accept_terms)."""
    if not terms_required():
        return ""
    return ('<label class="agree"><input type="checkbox" name="accept_terms" value="yes" required> '
            '<span>I agree to the <a href="/terms" target="_blank">Terms of use</a> and the '
            '<a href="/privacy" target="_blank">Privacy notice</a>.</span></label>')


def agreed(form: object) -> bool:
    return not terms_required() or getattr(form, "get", lambda *_: None)("accept_terms") == "yes"


# ── acceptance ────────────────────────────────────────────────────────────────

def record_acceptance(user_id: int) -> None:
    if not settings.terms_version:
        return
    with get_session() as session:
        user = session.get(User, user_id)
        if user is not None:
            user.terms_version = settings.terms_version
            user.terms_accepted_at = utcnow()


def needs_acceptance(user_id: int) -> bool:
    if not terms_required():
        return False
    with get_session() as session:
        user = session.get(User, user_id)
        return user is not None and user.terms_version != settings.terms_version


def acceptance_link(user_id: int) -> str:
    """A one-time link (valid two days) where the user accepts the current terms."""
    token = secrets.token_urlsafe(24)
    with get_session() as session:
        session.query(OAuthGrant).filter(OAuthGrant.kind == _LINK_KIND,
                                         OAuthGrant.expires_at < utcnow()).delete()
        session.add(OAuthGrant(token_hash=hashlib.sha256(token.encode()).hexdigest(), kind=_LINK_KIND,
                               family=secrets.token_hex(8), client_id=_LINK_KIND, user_id=user_id,
                               expires_at=utcnow() + _LINK_TTL))
    return f"{_base()}/terms/accept?t={token}"


def acceptance_message(user_id: int) -> str:
    return ("The terms of use of this Swiss Job Hunter server have changed (or have not been accepted yet). "
            "Please show the user this link, ask them to open it and accept the terms, then try again: "
            f"{acceptance_link(user_id)}")


def _link_user(token: str, consume: bool) -> Optional[int]:
    if not token:
        return None
    with get_session() as session:
        row = session.get(OAuthGrant, hashlib.sha256(token.encode()).hexdigest())
        if row is None or row.kind != _LINK_KIND or row.revoked_at is not None or row.expires_at < utcnow():
            return None
        if consume:
            row.revoked_at = utcnow()
        return row.user_id


# ── routes ────────────────────────────────────────────────────────────────────

async def _terms(_: Request) -> Response:
    return _page("Terms of use", render_text("terms"))


async def _privacy(_: Request) -> Response:
    return _page("Privacy notice", render_text("privacy"))


def _accept_form(token: str, error: str = "") -> str:
    err = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return (f"<h1>Accept the terms</h1><p>To keep using Swiss Job Hunter, please read and accept the current "
            f"<a href='/terms' target='_blank'>Terms of use</a> and <a href='/privacy' target='_blank'>Privacy "
            f"notice</a> (version {html.escape(settings.terms_version)}).</p>"
            f"<form method='post' action='/terms/accept'><input type='hidden' name='t' value='{html.escape(token)}'>"
            f"{agree_checkbox()}{err}<button type='submit'>Accept and continue</button></form>")


async def _accept_get(request: Request) -> Response:
    token = request.query_params.get("t", "")
    if _link_user(token, consume=False) is None:
        return _page("Link expired", "<p>This link has expired or was already used. Ask Claude again and "
                                     "it will give you a new one.</p>", status=400)
    return _page("Accept the terms", _accept_form(token))


async def _accept_post(request: Request) -> Response:
    form = await request.form()
    token = str(form.get("t", ""))
    if _link_user(token, consume=False) is None:
        return _page("Link expired", "<p>This link has expired or was already used.</p>", status=400)
    if not agreed(form):
        return _page("Accept the terms", _accept_form(token, "Please tick the box to accept."), status=400)
    user_id = _link_user(token, consume=True)
    if user_id is not None:
        record_acceptance(user_id)
    return _page("Thank you", "<h1>Thank you</h1><p>You accepted the terms. Go back to Claude and try again.</p>")


def legal_routes() -> list[Route]:
    return [
        Route("/terms", _terms, methods=["GET"]),
        Route("/privacy", _privacy, methods=["GET"]),
        Route("/terms/accept", _accept_get, methods=["GET"]),
        Route("/terms/accept", _accept_post, methods=["POST"]),
    ]
