"""Tests for job storage and cross-board deduplication."""
from datetime import datetime, timedelta, timezone

from swissjobhunter.db import Job, _normalize, get_session, make_dedup_hash, upsert_scraped_job
from swissjobhunter.scrapers.base import ScrapedJob


def _scraped(**overrides) -> ScrapedJob:
    fields = dict(title="Senior ML Engineer", company="Google", location="Zürich",
                  description="", url="https://example.ch/1", source="jobs.ch",
                  source_job_id="1")
    fields.update(overrides)
    return ScrapedJob(**fields)


def test_normalize_lowercases():
    assert _normalize("Senior ML Engineer") == "senior ml engineer"


def test_normalize_strips_punctuation():
    assert _normalize("C++ Developer") == "c developer"


def test_dedup_hash_ignores_case_and_punctuation():
    assert make_dedup_hash("Senior ML Engineer", "Google", "Zürich") == \
        make_dedup_hash("senior ml engineer!", "GOOGLE", "zürich")


def test_dedup_hash_different_company():
    assert make_dedup_hash("ml engineer", "google", "zürich") != \
        make_dedup_hash("ml engineer", "microsoft", "zürich")


def test_upsert_creates_then_deduplicates_across_boards():
    first, created = upsert_scraped_job(_scraped(), keyword="ml")
    assert created and first.id and first.search_keyword == "ml"

    again, created = upsert_scraped_job(_scraped(source="linkedin.com", url="https://li/1"))
    assert not created
    assert again.id == first.id
    assert again.source == "jobs.ch"  # the first board to list it stays canonical


def test_upsert_fills_in_what_the_stored_record_lacks():
    upsert_scraped_job(_scraped())
    posted = datetime(2026, 9, 1, 8, tzinfo=timezone(timedelta(hours=2)))
    job, _ = upsert_scraped_job(_scraped(description="A long description " * 20,
                                         posted_at=posted, salary_raw="CHF 120k"))
    with get_session() as session:
        stored = session.get(Job, job.id)
        assert stored.description.startswith("A long description")
        assert stored.salary_raw == "CHF 120k"
        # timezone-aware timestamps are stored as naive UTC
        assert stored.posted_at == datetime(2026, 9, 1, 6)
