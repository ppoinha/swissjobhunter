"""
Storage — SQLAlchemy 2.x models, session handling and exact deduplication.

Every job row belongs to one user (`jobs.user_id`): statuses, scores, notes and
the search that surfaced a job are personal, so two users who find the same
vacancy each get their own row. Users authenticate with API tokens, stored
only as SHA-256 hashes (see users.py).

The same vacancy is routinely posted on several boards (jobs.ch, JobScout24,
LinkedIn, …). Jobs are deduplicated on a hash of normalised title + company +
location, so a listing seen on a second board updates the stored record instead
of creating a new one.
"""
from __future__ import annotations

import hashlib
import logging
import re
import shutil
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, Optional

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .config import settings
from .scrapers.base import ScrapedJob

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class JobStatus(str, Enum):
    NEW          = "new"
    SHORTLISTED  = "shortlisted"
    APPLIED      = "applied"
    INTERVIEWING = "interviewing"
    OFFER        = "offer"
    REJECTED     = "rejected"
    ARCHIVED     = "archived"   # set by the user: not interested
    EXPIRED      = "expired"    # set automatically: the board says the vacancy is gone


class User(Base):
    """Someone using the server. All their jobs and CVs are keyed by `id`."""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Set → every token of this user is refused, data is kept.
    disabled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # The TERMS_VERSION the user last accepted, and when (see legal.py).
    terms_version: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    terms_accepted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class ApiToken(Base):
    """A bearer token. Only its SHA-256 hash is stored; the token is shown once."""
    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # The first characters of the token, to tell tokens apart in listings.
    prefix: Mapped[str] = mapped_column(String(16))
    label: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class Invite(Base):
    """A one-time sign-in code for the OAuth login page. Only its hash is stored."""
    __tablename__ = "invites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class OAuthClient(Base):
    """An MCP client registered through OAuth dynamic client registration."""
    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    info_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OAuthPending(Base):
    """An /authorize request waiting for the user to sign in on the login page."""
    __tablename__ = "oauth_pending"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(64))
    params_json: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class OAuthGrant(Base):
    """
    An authorization code, access token or refresh token, stored by hash.

    A sign-in creates one `family`: its code, and every access/refresh token
    issued from it or rotated from those. Revoking one revokes the family.
    """
    __tablename__ = "oauth_grants"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))          # code | access | refresh
    family: Mapped[str] = mapped_column(String(64), index=True)
    client_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    scopes: Mapped[str] = mapped_column(String(500), default="")
    resource: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    # Authorization codes only: PKCE and redirect binding.
    code_challenge: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    redirect_uri: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    redirect_uri_explicit: Mapped[Optional[bool]] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class Job(Base):
    """A user's deduplicated job record."""
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # Unique per user, not globally: see the table args.
    dedup_hash: Mapped[str] = mapped_column(String(64), index=True)

    title: Mapped[str] = mapped_column(String(300))
    company: Mapped[str] = mapped_column(String(300))
    location: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(String(1000))
    source: Mapped[str] = mapped_column(String(100), index=True)
    source_job_id: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)

    salary_raw: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    employment_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    posted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # The search keyword that first surfaced this job.
    search_keyword: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)

    status: Mapped[str] = mapped_column(String(20), default=JobStatus.NEW.value, index=True)

    # Automatic keyword-overlap score from match_jobs_to_cv (0–1).
    keyword_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    keyword_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Claude's own assessment, recorded with update_job (0–1).
    fit_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fit_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Name of the saved CV the scores above refer to.
    scored_cv: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    # When the full description was last fetched from the detail page.
    details_fetched_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_jobs_status_posted", "status", "posted_at"),
        UniqueConstraint("user_id", "dedup_hash", name="uq_jobs_user_dedup"),
    )

    def __repr__(self) -> str:
        return f"<Job id={self.id} '{self.title}' @ {self.company}>"


# ── engine / session ──────────────────────────────────────────────────────────

_engine: Optional[Engine] = None
_SessionLocal: Optional[sessionmaker[Session]] = None


def init_db(database_url: Optional[str] = None) -> None:
    """Create the engine and all tables. Safe to call more than once."""
    global _engine, _SessionLocal
    url = database_url or settings.resolved_database_url
    if url.startswith("sqlite:///"):
        folder = Path(url.removeprefix("sqlite:///")).parent
        folder.mkdir(parents=True, exist_ok=True)
        _check_free_space(folder)

    engine = create_engine(
        url,
        connect_args={"check_same_thread": False} if url.startswith("sqlite") else {},
    )
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _sqlite_pragma(dbapi_conn, _):  # type: ignore[no-untyped-def]
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    _migrate_single_user_jobs(engine)
    Base.metadata.create_all(bind=engine)
    _add_missing_columns(engine)
    if _engine is not None:
        _engine.dispose()
    _engine = engine
    _SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    from .users import migrate_legacy_cvs  # users imports this module
    migrate_legacy_cvs()


_MIN_FREE_BYTES = 50 * 1024 * 1024


def _check_free_space(folder: Path) -> None:
    """A full disk makes SQLite fail with a bare "disk I/O error": say what it is."""
    try:
        free = shutil.disk_usage(folder).free
    except OSError:
        return
    if free < _MIN_FREE_BYTES:
        raise SystemExit(
            f"Only {free // (1024 * 1024)} MB free on the disk holding {folder}: the database can't be "
            "opened. Free up space on the host (e.g. `docker image prune -a`, `docker system df`) and start "
            "again.")


def _migrate_single_user_jobs(engine: Engine) -> None:
    """
    Upgrade a database from the single-user server (no `jobs.user_id`).

    Every existing job is given to the user named LEGACY_OWNER (created if
    needed, "default" unless set), and the global unique index on dedup_hash
    becomes unique per user. Runs once; a no-op on new or migrated databases.
    """
    insp = inspect(engine)
    if "jobs" not in insp.get_table_names():
        return
    if "user_id" in {c["name"] for c in insp.get_columns("jobs")}:
        return
    Base.metadata.tables["users"].create(bind=engine, checkfirst=True)
    owner = settings.legacy_owner
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (name, created_at) SELECT :n, :t "
                          "WHERE NOT EXISTS (SELECT 1 FROM users WHERE name = :n)"),
                     {"n": owner, "t": utcnow().isoformat(" ")})
        owner_id = conn.execute(text("SELECT id FROM users WHERE name = :n"), {"n": owner}).scalar_one()
        conn.execute(text("ALTER TABLE jobs ADD COLUMN user_id INTEGER REFERENCES users(id)"))
        conn.execute(text("UPDATE jobs SET user_id = :u"), {"u": owner_id})
        conn.execute(text("DROP INDEX IF EXISTS ix_jobs_dedup_hash"))
        conn.execute(text("CREATE INDEX ix_jobs_dedup_hash ON jobs (dedup_hash)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_jobs_user_id ON jobs (user_id)"))
        conn.execute(text("CREATE UNIQUE INDEX uq_jobs_user_dedup ON jobs (user_id, dedup_hash)"))
    log.warning("Migrated the single-user database: all existing jobs now belong to user %r.", owner)


# Columns added to existing tables after their first release: (table, column, SQL type).
_ADDED_COLUMNS = [
    ("users", "terms_version", "VARCHAR(50)"),
    ("users", "terms_accepted_at", "DATETIME"),
]


def _add_missing_columns(engine: Engine) -> None:
    """create_all() never alters existing tables: add columns introduced later."""
    insp = inspect(engine)
    for table, column, sql_type in _ADDED_COLUMNS:
        if table in insp.get_table_names() and column not in {c["name"] for c in insp.get_columns(table)}:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))


@contextmanager
def get_session() -> Iterator[Session]:
    """Transactional session: commits on success, rolls back on error."""
    if _SessionLocal is None:
        init_db()
    assert _SessionLocal is not None
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ── exact deduplication ───────────────────────────────────────────────────────

def _normalize(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    text = text.lower()
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def make_dedup_hash(title: str, company: str, location: str) -> str:
    key = f"{_normalize(title)}|{_normalize(company)}|{_normalize(location)}"
    return hashlib.sha256(key.encode()).hexdigest()


def upsert_scraped_job(
    scraped: ScrapedJob, user_id: int, keyword: Optional[str] = None
) -> tuple[Job, bool]:
    """
    Store a scraped job for `user_id`, or refresh that user's record it duplicates.

    Returns (job, created). For an existing record, fields the new scrape knows
    and the stored one does not (a description, a posting date, a salary) are
    filled in, and `last_seen_at` is bumped.
    """
    h = make_dedup_hash(scraped.title, scraped.company, scraped.location)
    with get_session() as session:
        existing = (session.query(Job)
                    .filter(Job.user_id == user_id, Job.dedup_hash == h).first())
        if existing:
            if scraped.description and len(scraped.description) > len(existing.description or ""):
                existing.description = scraped.description
            existing.posted_at = existing.posted_at or _naive(scraped.posted_at)
            existing.salary_raw = existing.salary_raw or scraped.salary_raw
            existing.employment_type = existing.employment_type or scraped.employment_type
            existing.last_seen_at = utcnow()
            session.flush()
            return existing, False

        job = Job(
            user_id=user_id,
            dedup_hash=h,
            title=scraped.title,
            company=scraped.company,
            location=scraped.location,
            description=scraped.description or "",
            url=scraped.url,
            source=scraped.source,
            source_job_id=scraped.source_job_id,
            salary_raw=scraped.salary_raw,
            employment_type=scraped.employment_type,
            posted_at=_naive(scraped.posted_at),
            search_keyword=keyword,
        )
        session.add(job)
        session.flush()
        return job, True


def _naive(dt: Optional[datetime]) -> Optional[datetime]:
    """Store every timestamp as naive UTC so SQLite comparisons stay consistent."""
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)
