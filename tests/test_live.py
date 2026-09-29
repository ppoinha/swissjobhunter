"""
Live checks against the real job boards (network required).

Deselected by default; run with:

    pytest -m live            # all boards
    pytest -m live -k jobs.ch # one board

Besides "did it return anything", each check asserts that the results are
actually about the keyword. A board that silently ignores the search term
(as JobScout24, jobup.ch and Michael Page did before their parameters were
fixed) still returns jobs, just not relevant ones — only this catches it.
"""
from __future__ import annotations

import pytest

from swissjobhunter.config import settings
from swissjobhunter.scrapers import SCRAPER_REGISTRY

pytestmark = pytest.mark.live

# source, keyword, location, words of which a relevant title contains at least one
# jobup.ch goes first: it shares a burst rate limit with jobs.ch/jobscout24.ch
# (all JobCloud) and briefly answers 403 right after them.
CASES = [
    ("jobup.ch", "data scientist", "Genève", ("data", "scien", "analy", "données", "ml")),
    ("jobs.ch", "software engineer", "Zürich", ("engineer", "ingenieur", "entwickler", "developer", "software")),
    ("jobscout24.ch", "data engineer", "Zürich", ("data", "engineer", "ingenieur", "daten")),
    ("züri.jobs", "engineer", "Zürich", ("engineer", "ingenieur", "entwickler")),
    ("linkedin.com", "software engineer", "Switzerland", ("engineer", "developer", "software", "entwickler")),
    ("michael-page.ch", "controller", "Zürich", ("controll", "finan", "account")),
]

# Known to fail from data-centre IPs / headless browsers or currently down.
FLAKY = {
    "swissdevjobs.ch": "Cloudflare bot challenge for headless browsers",
    "efinancialcareers.ch": "site intermittently in maintenance",
    "indeed.ch": "RSS feed usually blocked by Cloudflare (HTTP 403)",
}


@pytest.fixture(autouse=True)
def polite(monkeypatch):
    # conftest zeroes the delays for offline tests; be polite to the real sites.
    monkeypatch.setattr(settings, "scraper_delay_min", 1.0)
    monkeypatch.setattr(settings, "scraper_delay_max", 2.0)


async def _scrape(source: str, keyword: str, location: str, limit: int = 12):
    jobs = []
    async with SCRAPER_REGISTRY[source]() as scraper:
        async for job in scraper.scrape(keyword, location, 1):
            jobs.append(job)
            if len(jobs) >= limit:
                break
    return jobs


@pytest.mark.parametrize("source, keyword, location, words", CASES, ids=[c[0] for c in CASES])
async def test_board_returns_relevant_jobs(source, keyword, location, words):
    jobs = await _scrape(source, keyword, location)
    assert jobs, f"{source} returned no jobs for {keyword!r}"

    relevant = [j for j in jobs if any(w in j.title.lower() for w in words)]
    assert len(relevant) >= len(jobs) / 2, (
        f"{source} ignored the search term? only {len(relevant)}/{len(jobs)} relevant: "
        f"{[j.title for j in jobs]}"
    )
    for job in jobs:
        assert job.title and job.url.startswith("http") and job.source == source

    fetch = getattr(SCRAPER_REGISTRY[source], "fetch_full_description", None)
    if fetch and not jobs[0].description:
        from swissjobhunter.db import Job
        from swissjobhunter.pipeline import _detail_key

        key = _detail_key(Job(source_job_id=jobs[0].source_job_id, url=jobs[0].url))
        async with SCRAPER_REGISTRY[source]() as scraper:
            detail = await scraper.fetch_full_description(key)
        assert detail and len(detail[0]) > 100, f"{source} detail fetch failed for {jobs[0].url}"


@pytest.mark.parametrize("source", list(FLAKY))
async def test_unreliable_board(source):
    try:
        jobs = await _scrape(source, "software engineer", "Zürich")
    except Exception as exc:
        pytest.xfail(f"{FLAKY[source]}: {exc}")
    if not jobs:
        pytest.xfail(f"{FLAKY[source]}: no jobs")
