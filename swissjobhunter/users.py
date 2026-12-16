"""
Users and API tokens — who is calling, and which data they may see.

Each person connects their own MCP client with their own bearer token. The
token maps to a user id, and every tool call reads and writes only that user's
rows (`jobs.user_id`) and files (DATA_DIR/users/<id>/cvs). Nothing personal is
shared between users; the only things they share are the server and the job
boards it scrapes.

Tokens look like `sjh_<43 random characters>`. Only their SHA-256 hash is
stored: with 256 bits of randomness a slow password hash adds nothing, and a
fast hash lets each request be checked with one indexed lookup. A token is
printed once, when it is created, and cannot be recovered afterwards: lose it
and you revoke it and create another.

In stdio mode there is no token: the client launched the process itself, so
every call acts as MCP_USER ("default").
"""
from __future__ import annotations

import contextvars
import hashlib
import hmac
import logging
import re
import secrets
import shutil
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Optional

from .config import settings
from .db import ApiToken, Job, User, get_session, utcnow

log = logging.getLogger(__name__)

TOKEN_PREFIX = "sjh_"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
# last_used_at is informational: refresh it at most this often, so that a busy
# client does not turn every request into a database write.
_LAST_USED_RESOLUTION = timedelta(minutes=5)

# The ASGI scope key under which the auth middleware leaves the caller's id.
SCOPE_KEY = "swissjobhunter.user_id"

# For callers without an HTTP request (stdio, in-memory tests, the admin CLI):
# the user to act as. Unset → MCP_USER.
_acting_user: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar(
    "swissjobhunter_acting_user", default=None)


class UserError(ValueError):
    """Unknown user, invalid name, and similar admin mistakes."""


@dataclass
class TokenInfo:
    id: int
    user: str
    prefix: str
    label: Optional[str]
    created_at: str
    last_used_at: Optional[str]
    revoked: bool


# ── users ─────────────────────────────────────────────────────────────────────

def normalize_user_name(name: str) -> str:
    slug = (name or "").strip().lower()
    if not _NAME_RE.match(slug):
        raise UserError(f"Invalid user name {name!r}: use lower-case letters, digits, '.', '-' or '_'.")
    return slug


def get_user(name: str) -> User:
    with get_session() as session:
        user = session.query(User).filter(User.name == normalize_user_name(name)).first()
    if user is None:
        raise UserError(f"No user named {name!r}.")
    return user


def get_or_create_user(name: str) -> User:
    name = normalize_user_name(name)
    with get_session() as session:
        user = session.query(User).filter(User.name == name).first()
        if user is None:
            user = User(name=name)
            session.add(user)
            session.flush()
        return user


def create_user(name: str) -> User:
    name = normalize_user_name(name)
    with get_session() as session:
        if session.query(User).filter(User.name == name).first():
            raise UserError(f"User {name!r} already exists.")
        user = User(name=name)
        session.add(user)
        session.flush()
        return user


def list_users() -> list[dict[str, Any]]:
    with get_session() as session:
        users = session.query(User).order_by(User.name).all()
        out = []
        for u in users:
            out.append({
                "id": u.id,
                "name": u.name,
                "created": u.created_at.isoformat(timespec="seconds"),
                "disabled": u.disabled_at is not None,
                "jobs": session.query(Job).filter(Job.user_id == u.id).count(),
                "active_tokens": session.query(ApiToken).filter(
                    ApiToken.user_id == u.id, ApiToken.revoked_at.is_(None)).count(),
                "terms_version": u.terms_version,
                "terms_accepted": (u.terms_accepted_at.isoformat(timespec="seconds")
                                   if u.terms_accepted_at else None),
            })
        return out


def set_disabled(name: str, disabled: bool) -> None:
    with get_session() as session:
        user = session.query(User).filter(User.name == normalize_user_name(name)).first()
        if user is None:
            raise UserError(f"No user named {name!r}.")
        user.disabled_at = utcnow() if disabled else None


def rename_user(old: str, new: str) -> None:
    new = normalize_user_name(new)
    with get_session() as session:
        if session.query(User).filter(User.name == new).first():
            raise UserError(f"User {new!r} already exists.")
        user = session.query(User).filter(User.name == normalize_user_name(old)).first()
        if user is None:
            raise UserError(f"No user named {old!r}.")
        user.name = new


def delete_user(name: str) -> dict[str, int]:
    """Delete a user with all their jobs, tokens and CV files. Not reversible."""
    user = get_user(name)
    with get_session() as session:
        from .db import Invite, OAuthGrant
        session.query(OAuthGrant).filter(OAuthGrant.user_id == user.id).delete()
        session.query(Invite).filter(Invite.user_id == user.id).delete()
        jobs = session.query(Job).filter(Job.user_id == user.id).delete()
        tokens = session.query(ApiToken).filter(ApiToken.user_id == user.id).delete()
        session.query(User).filter(User.id == user.id).delete()
    shutil.rmtree(settings.user_dir(user.id), ignore_errors=True)
    return {"jobs": jobs, "tokens": tokens}


# ── tokens ────────────────────────────────────────────────────────────────────

def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_token(user_name: str, label: Optional[str] = None) -> tuple[str, TokenInfo]:
    """Issue a new token for a user. Returns (token, info); the token is not stored."""
    user = get_user(user_name)
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    with get_session() as session:
        row = ApiToken(user_id=user.id, token_hash=hash_token(token),
                       prefix=token[:len(TOKEN_PREFIX) + 6], label=label)
        session.add(row)
        session.flush()
        return token, _token_info(row, user.name)


def list_tokens(user_name: Optional[str] = None) -> list[TokenInfo]:
    with get_session() as session:
        q = session.query(ApiToken, User).join(User, User.id == ApiToken.user_id)
        if user_name:
            q = q.filter(User.name == normalize_user_name(user_name))
        return [_token_info(t, u.name) for t, u in q.order_by(ApiToken.id).all()]


def revoke_token(token_id: int) -> None:
    with get_session() as session:
        row = session.get(ApiToken, token_id)
        if row is None:
            raise UserError(f"No token with id {token_id}.")
        row.revoked_at = row.revoked_at or utcnow()


def authenticate(token: str) -> Optional[int]:
    """The user id a bearer token belongs to, or None if it is unknown, revoked or disabled."""
    if not token:
        return None
    if settings.mcp_auth_token and hmac.compare_digest(token.encode(), settings.mcp_auth_token.encode()):
        user = get_or_create_user(settings.mcp_user)
        return None if user.disabled_at else user.id
    with get_session() as session:
        row = session.query(ApiToken).filter(ApiToken.token_hash == hash_token(token)).first()
        if row is None or row.revoked_at is not None:
            return None
        user = session.get(User, row.user_id)
        if user is None or user.disabled_at is not None:
            return None
        now = utcnow()
        if row.last_used_at is None or now - row.last_used_at > _LAST_USED_RESOLUTION:
            row.last_used_at = now
        return user.id


def any_credentials() -> bool:
    """True when at least one request could authenticate."""
    if settings.mcp_auth_token:
        return True
    with get_session() as session:
        return session.query(ApiToken).filter(ApiToken.revoked_at.is_(None)).first() is not None


def _token_info(row: ApiToken, user_name: str) -> TokenInfo:
    return TokenInfo(
        id=row.id, user=user_name, prefix=row.prefix + "…", label=row.label,
        created_at=row.created_at.isoformat(timespec="seconds"),
        last_used_at=row.last_used_at.isoformat(timespec="seconds") if row.last_used_at else None,
        revoked=row.revoked_at is not None,
    )


# ── who is calling ────────────────────────────────────────────────────────────

class acting_as:
    """Context manager: act as this user where there is no HTTP request (tests, CLI)."""

    def __init__(self, user_id: int) -> None:
        self._user_id = user_id
        self._reset: Optional[contextvars.Token[Optional[int]]] = None

    def __enter__(self) -> int:
        self._reset = _acting_user.set(self._user_id)
        return self._user_id

    def __exit__(self, *exc: object) -> None:
        assert self._reset is not None
        _acting_user.reset(self._reset)


def current_user_id(ctx: Any) -> int:
    """
    The id of the user a tool call acts for.

    Over HTTP it is the user the auth middleware resolved from this very
    request's bearer token — never a value the client sends in arguments or
    headers. A request that somehow arrives without one is refused rather
    than given a default user. Without an HTTP request (stdio), it is MCP_USER.
    """
    request = None
    try:
        request = ctx.request_context.request
    except (AttributeError, ValueError):
        pass
    scope = getattr(request, "scope", None)
    if scope is not None:
        user_id = scope.get(SCOPE_KEY)
        if user_id is None:
            # OAuth mode: the SDK's auth middleware verified the token and put
            # it in scope["user"]; its subject is the user id (see oauth.py).
            token = getattr(scope.get("user"), "access_token", None)
            subject = getattr(token, "subject", None)
            if subject is not None and str(subject).isdigit():
                user_id = int(subject)
        if user_id is None:
            raise PermissionError("Unauthenticated request.")
        return int(user_id)
    override = _acting_user.get()
    if override is not None:
        return override
    return get_or_create_user(settings.mcp_user).id


# ── migration of single-user data ─────────────────────────────────────────────

def migrate_legacy_cvs() -> int:
    """
    Move CVs from DATA_DIR/cvs (single-user layout) to the legacy owner's folder.

    Returns the number of files moved. Files already present at the
    destination are left where they are, so nothing is overwritten.
    """
    src = settings.legacy_cv_dir
    if not src.is_dir():
        return 0
    files = [p for p in src.iterdir() if p.is_file() and p.suffix in (".txt", ".md", ".pdf")]
    if not files:
        return 0
    owner = get_or_create_user(settings.legacy_owner)
    dest = settings.cv_dir(owner.id)
    dest.mkdir(parents=True, exist_ok=True)
    moved = 0
    for path in files:
        target = dest / path.name
        if target.exists():
            log.warning("Not migrating %s: %s already exists.", path, target)
            continue
        shutil.move(str(path), target)
        moved += 1
    if moved:
        log.warning("Migrated %d CV file(s) from %s to user %r.", moved, src, owner.name)
    return moved
