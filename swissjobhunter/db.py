"""
Job storage — SQLAlchemy 2.x models, session handling and exact deduplication.

The same vacancy is routinely posted on several boards (jobs.ch, JobScout24,
LinkedIn, …). Jobs are deduplicated on a hash of normalised title + company +
location, so a listing seen on a second board updates the stored record instead
of creating a new one.
"""
from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, Optional

from sqlalchemy import (
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .config import settings
from .scrapers.base import ScrapedJob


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


class Job(Base):
    """Deduplicated, canonical job record."""
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dedup_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)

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

    __table_args__ = (Index("ix_jobs_status_posted", "status", "posted_at"),)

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
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)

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

    Base.metadata.create_all(bind=engine)
    if _engine is not None:
        _engine.dispose()
    _engine = engine
    _SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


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


def upsert_scraped_job(scraped: ScrapedJob, keyword: Optional[str] = None) -> tuple[Job, bool]:
    """
    Store a scraped job, or refresh the record it duplicates.

    Returns (job, created). For an existing record, fields the new scrape knows
    and the stored one does not (a description, a posting date, a salary) are
    filled in, and `last_seen_at` is bumped.
    """
    h = make_dedup_hash(scraped.title, scraped.company, scraped.location)
    with get_session() as session:
        existing = session.query(Job).filter(Job.dedup_hash == h).first()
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
