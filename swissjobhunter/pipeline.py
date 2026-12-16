"""
Scraping pipeline — runs the scrapers, stores results, fetches full descriptions.

Both entry points work under a wall-clock budget. MCP clients cancel tool calls
that run too long, so rather than let a slow board (JobScout24 fetches every
detail page; the Playwright boards start a browser) sink the whole call, sources
still running when the budget is spent are stopped and reported as timed out.
Every job is written to the database the moment it is scraped, so whatever a
stopped source already delivered is kept.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from .db import Job, JobStatus, get_session, upsert_scraped_job, utcnow
from .scrapers import ALL_SOURCES, DEFAULT_SOURCES, SCRAPER_REGISTRY

log = logging.getLogger(__name__)

Progress = Callable[[str], Awaitable[None]]

# What each board is, as shown to Claude by the list_sources tool.
SOURCE_INFO: dict[str, str] = {
    "jobs.ch": "Switzerland's largest job board (all sectors, German/English). "
               "Search returns no description — fetch it with get_job_details.",
    "jobscout24.ch": "Second-largest Swiss board (JobCloud group). Full descriptions "
                     "at search time, but slow: every result is a detail-page fetch.",
    "jobup.ch": "Leading board for French-speaking Switzerland (Geneva, Lausanne, …). "
                "Search returns a short teaser.",
    "swissdevjobs.ch": "IT / software jobs with salary ranges. Search reads the site's "
                       "job-list API; descriptions use a headless browser.",
    "züri.jobs": "Zürich-focused aggregator.",
    "linkedin.com": "LinkedIn public guest job search. Filterable by posting age and "
                    "experience level. Description via get_job_details.",
    "efinancialcareers.ch": "Banking, finance and fintech roles. Uses a headless browser.",
    "michael-page.ch": "Recruitment agency, mostly senior roles; client company is hidden.",
    "indeed.ch": "Indeed Switzerland RSS feed. Indeed has withdrawn the feed (HTTP 404), "
                 "so this source currently fails; not searched unless named.",
}

LINKEDIN_TIME_RANGES = {"24h": "r86400", "7d": "r604800", "30d": "r2592000"}
LINKEDIN_EXPERIENCE_LEVELS = {
    "internship": "1", "entry": "2", "associate": "3",
    "mid_senior": "4", "director": "5", "executive": "6",
}
# LinkedIn rate-limits back-to-back searches; pause between keywords as the
# original web UI did.
_LINKEDIN_COOLDOWN_SECONDS = 5

# A stored description shorter than this is a search-card stub worth replacing.
_STUB_DESCRIPTION_CHARS = 500
_UUID_IN_URL = re.compile(r"/detail/([a-f0-9-]{36})")


# ── search ────────────────────────────────────────────────────────────────────

@dataclass
class SourceReport:
    source: str
    keyword: str
    status: str = "ok"          # ok | failed | timed_out | skipped
    found: int = 0
    new: int = 0
    error: Optional[str] = None


@dataclass
class SearchOutcome:
    job_ids: list[int] = field(default_factory=list)     # in discovery order, unique
    new_ids: set[int] = field(default_factory=set)
    reports: list[SourceReport] = field(default_factory=list)
    timed_out: bool = False


def validate_sources(sources: Optional[list[str]]) -> list[str]:
    if not sources:
        return list(DEFAULT_SOURCES)
    aliases = {"zueri.jobs": "züri.jobs", "zuri.jobs": "züri.jobs", "linkedin": "linkedin.com",
               "indeed": "indeed.ch", "michaelpage.ch": "michael-page.ch"}
    resolved = []
    for s in sources:
        name = aliases.get(s.strip().lower(), s.strip().lower())
        if name not in SCRAPER_REGISTRY:
            raise ValueError(f"Unknown source {s!r}. Valid sources: {', '.join(ALL_SOURCES)}")
        if name not in resolved:
            resolved.append(name)
    return resolved


async def search(
    user_id: int,
    keywords: list[str],
    location: str,
    sources: list[str],
    max_pages: int,
    time_budget: float,
    linkedin_time_range: str = "r604800",
    linkedin_experience_level: str = "3,4",
    progress: Optional[Progress] = None,
) -> SearchOutcome:
    """
    Scrape every (keyword, source) pair, sources in parallel, keywords in turn.

    Results are stored as `user_id`'s jobs.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + time_budget
    outcome = SearchOutcome()
    seen: set[int] = set()

    def record(job_id: int, created: bool) -> None:
        if job_id not in seen:
            seen.add(job_id)
            outcome.job_ids.append(job_id)
        if created:
            outcome.new_ids.add(job_id)

    async def scrape_source(keyword: str, report: SourceReport) -> None:
        scraper_cls = SCRAPER_REGISTRY[report.source]
        kwargs = {}
        if report.source == "linkedin.com":
            kwargs = {"time_range": linkedin_time_range,
                      "experience_level": linkedin_experience_level}
        try:
            async with scraper_cls(**kwargs) as scraper:
                async for scraped in scraper.scrape(keyword, location, max_pages):
                    report.found += 1
                    try:
                        job, created = upsert_scraped_job(scraped, user_id, keyword=keyword)
                    except Exception as exc:  # one bad record must not end the source
                        log.warning("[%s] could not store %r: %s", report.source, scraped.title, exc)
                        continue
                    record(job.id, created)
                    report.new += created
        except asyncio.CancelledError:
            report.status = "timed_out"
            raise
        except Exception as exc:
            # A dead board is not a quiet one: report it, never as "0 results".
            report.status = "failed"
            report.error = str(exc)[:300]
            log.warning("[%s] failed: %s", report.source, exc)
        if progress:
            await progress(_describe(report))

    for index, keyword in enumerate(keywords):
        remaining = deadline - loop.time()
        if remaining <= 0:
            outcome.timed_out = True
            outcome.reports += [SourceReport(s, keyword, status="skipped") for s in sources]
            continue
        if index > 0 and "linkedin.com" in sources:
            await asyncio.sleep(min(_LINKEDIN_COOLDOWN_SECONDS, remaining))

        reports = [SourceReport(s, keyword) for s in sources]
        outcome.reports += reports
        tasks = [asyncio.create_task(scrape_source(keyword, r)) for r in reports]
        _, pending = await asyncio.wait(tasks, timeout=max(deadline - loop.time(), 0))
        if pending:
            outcome.timed_out = True
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for report, task in zip(reports, tasks, strict=True):
                if task in pending:
                    report.status = "timed_out"

    return outcome


def _describe(r: SourceReport) -> str:
    if r.status == "failed":
        return f"✗ {r.source} failed: {r.error}"
    return f"✓ {r.source} ({r.keyword}): {r.found} found, {r.new} new"


# ── full descriptions ─────────────────────────────────────────────────────────

def needs_details(job: Job) -> bool:
    """True when the stored description is a stub and the board can do better."""
    return (
        job.details_fetched_at is None
        and len(job.description or "") < _STUB_DESCRIPTION_CHARS
        and hasattr(SCRAPER_REGISTRY.get(job.source), "fetch_full_description")
    )


def _detail_key(job: Job) -> Optional[str]:
    """
    The identifier each scraper's fetch_full_description expects.

    - UUID source_job_id → as-is (jobs.ch, jobscout24.ch)
    - URL source_job_id → as-is (züri.jobs, michael-page.ch)
    - numeric source_job_id → the job URL instead (jobup.ch, efinancialcareers.ch
      and linkedin.com store numeric ids but fetch by URL)
    - slug source_job_id → as-is (swissdevjobs.ch)
    - no source_job_id → UUID from the URL, else the URL
    """
    sjid = job.source_job_id
    if sjid and sjid.isdigit() and job.url:
        return job.url
    if not sjid and job.url:
        m = _UUID_IN_URL.search(job.url)
        return m.group(1) if m else job.url
    return sjid or None


async def fetch_details(
    user_id: int,
    job_ids: list[int],
    time_budget: float,
    concurrency: int = 3,
    progress: Optional[Progress] = None,
) -> dict[int, str]:
    """
    Fetch full descriptions for the given jobs of `user_id` where needed.

    Ids of other users' jobs are ignored, as if they did not exist.

    Returns {job_id: outcome}, outcome being one of: fetched, expired (the
    board says the vacancy is gone — the job is marked expired), unavailable,
    error, timed_out. Jobs that did not need fetching are left out.
    """
    with get_session() as session:
        jobs = session.query(Job).filter(Job.user_id == user_id, Job.id.in_(job_ids)).all()
        todo: dict[str, list[tuple[int, str]]] = {}
        for job in jobs:
            key = _detail_key(job)
            if key and needs_details(job):
                todo.setdefault(job.source, []).append((job.id, key))

    results: dict[int, str] = {}
    if not todo:
        return results

    async def fetch_source(source: str, items: list[tuple[int, str]]) -> None:
        sem = asyncio.Semaphore(concurrency)
        async with SCRAPER_REGISTRY[source]() as scraper:

            async def fetch_one(job_id: int, key: str) -> None:
                async with sem:
                    try:
                        result = await scraper.fetch_full_description(key)  # type: ignore[attr-defined]
                    except Exception as exc:
                        log.warning("[%s] detail fetch for job %s: %s", source, job_id, exc)
                        results[job_id] = "error"
                        return
                with get_session() as session:
                    job = session.get(Job, job_id)
                    if job is None or job.user_id != user_id:
                        return
                    if result == ():
                        job.status = JobStatus.EXPIRED.value
                        job.details_fetched_at = utcnow()
                        results[job_id] = "expired"
                    elif result and len(result) == 2 and len(result[0]) > 100:
                        description, canonical_url = result
                        job.description = description
                        if canonical_url:
                            job.url = canonical_url
                        job.details_fetched_at = utcnow()
                        results[job_id] = "fetched"
                    else:
                        # Left retryable: None also covers transient errors.
                        results[job_id] = "unavailable"
                if progress:
                    await progress(f"{results[job_id]}: job #{job_id} ({source})")

            await asyncio.gather(*(fetch_one(jid, key) for jid, key in items))

    tasks = {asyncio.create_task(fetch_source(s, items)): items for s, items in todo.items()}
    _, pending = await asyncio.wait(tasks, timeout=time_budget)
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    for task, items in tasks.items():
        # A source that crashed outright (e.g. the browser would not start)
        # is an error; one that was still working when time ran out timed out.
        crashed = task not in pending and task.exception() is not None
        if crashed:
            log.warning("detail fetch failed: %s", task.exception())
        for job_id, _ in items:
            results.setdefault(job_id, "error" if crashed else "timed_out")
    return results
