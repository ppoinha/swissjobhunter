"""Tests for job storage and cross-board deduplication."""
from datetime import datetime, timedelta, timezone

import pytest

from swissjobhunter.db import Job, _normalize, get_session, make_dedup_hash, upsert_scraped_job
from swissjobhunter.scrapers.base import ScrapedJob
from swissjobhunter.users import get_or_create_user

U = 1


@pytest.fixture(autouse=True)
def alice(isolated_data):
    global U
    U = get_or_create_user("alice").id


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
    first, created = upsert_scraped_job(_scraped(), U, keyword="ml")
    assert created and first.id and first.search_keyword == "ml"

    again, created = upsert_scraped_job(_scraped(source="linkedin.com", url="https://li/1"), U)
    assert not created
    assert again.id == first.id
    assert again.source == "jobs.ch"  # the first board to list it stays canonical


def test_upsert_fills_in_what_the_stored_record_lacks():
    upsert_scraped_job(_scraped(), U)
    posted = datetime(2026, 9, 1, 8, tzinfo=timezone(timedelta(hours=2)))
    job, _ = upsert_scraped_job(_scraped(description="A long description " * 20,
                                         posted_at=posted, salary_raw="CHF 120k"), U)
    with get_session() as session:
        stored = session.get(Job, job.id)
        assert stored.description.startswith("A long description")
        assert stored.salary_raw == "CHF 120k"
        # timezone-aware timestamps are stored as naive UTC
        assert stored.posted_at == datetime(2026, 9, 1, 6)


def test_the_same_vacancy_is_a_separate_row_for_each_user():
    bob = get_or_create_user("bob").id
    alice_job, _ = upsert_scraped_job(_scraped(), U)
    bob_job, created = upsert_scraped_job(_scraped(), bob)
    assert created and bob_job.id != alice_job.id


def test_a_full_disk_gives_a_clear_startup_error(tmp_path, monkeypatch):
    import shutil

    from swissjobhunter import db

    monkeypatch.setattr(shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(10**9, 10**9, 1024))
    with pytest.raises(SystemExit, match="MB free on the disk"):
        db.init_db(f"sqlite:///{tmp_path}/full.db")
