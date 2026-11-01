"""
Scraper for SwissDevJobs.ch — niche IT/software jobs in Switzerland.

Search reads the site's own job-list API (/api/jobsLight), which returns every
open vacancy as JSON in one response; keyword and city are matched here. The
headless-browser search this replaced scraped the rendered SPA, which Cloudflare
challenges and whose card markup matched nothing, so it reported "0 results"
for searches that had hits. Full descriptions still come from the detail page
via Playwright (`fetch_full_description`).
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import AsyncGenerator, Iterable, Optional

from playwright.async_api import async_playwright

from ..config import settings
from .base import BaseScraper, ScrapedJob, ScraperError, place_filter

log = logging.getLogger(__name__)

_BASE_URL = "https://swissdevjobs.ch"
_API_URL = f"{_BASE_URL}/api/jobsLight"
_PAGE_SIZE = 20  # jobs per requested "page"; the API itself is not paginated

# The API spells cities in English (cityCategory "Zurich", "Geneva") or as the
# locals do (actualCity "Zürich"); map the other common spellings onto those.
_CITY_ALIASES = {
    "geneve": "geneva", "genf": "geneva", "ginevra": "geneva",
    "bale": "basel", "basilea": "basel",
    "berne": "bern", "berna": "bern",
    "lucerne": "luzern", "lucerna": "luzern",
    "zurigo": "zurich",
}


def _fold(text: str) -> str:
    """Lower-case and strip accents, so 'Zürich' and 'Zurich' compare equal."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower().strip()


def _city_key(text: str) -> str:
    folded = _fold(text.split(",")[0])
    return _CITY_ALIASES.get(folded, folded)


def _matches_keyword(job: dict, keyword: str) -> bool:
    """Every word of the keyword appears in the title, company or tech tags."""
    words = _fold(keyword).split()
    if not words:
        return True
    fields: list = [job.get("name"), job.get("company"), job.get("techCategory")]
    for key in ("technologies", "filterTags"):
        value = job.get(key)
        if isinstance(value, list):
            fields += value
    haystack = " ".join(_fold(str(f)) for f in fields if f)
    return all(re.search(rf"(?<![a-z0-9]){re.escape(w)}", haystack) for w in words)


def _matches_city(job: dict, place: str) -> bool:
    want = _city_key(place)
    return any(_city_key(str(job.get(k) or "")) == want for k in ("actualCity", "cityCategory"))


def _parse_time(value) -> Optional[datetime]:
    """Parse an ISO timestamp as an aware UTC datetime.

    The API mixes offset-carrying ("...+02:00", "...Z") and offset-less values,
    so a bare timestamp is taken as UTC to keep every comparison aware-vs-aware.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except (AttributeError, TypeError, ValueError):
        return None
    if parsed is None:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _is_open(job: dict) -> bool:
    """Paused vacancies, and ones deactivated after they last went live, are closed."""
    if job.get("isPaused"):
        return False
    deactivated = _parse_time(job.get("deactivatedOn"))
    active_from = _parse_time(job.get("activeFrom"))
    if deactivated and (active_from is None or deactivated > active_from):
        return False
    return True


class SwissDevJobsScraper(BaseScraper):
    source_name = "swissdevjobs.ch"

    async def scrape(
        self, keyword: str, location: str = "Zürich", max_pages: int = 5
    ) -> AsyncGenerator[ScrapedJob, None]:
        try:
            resp = await self._fetch(_API_URL, headers={"Accept": "application/json"})
            data = resp.json()
        except Exception as exc:
            raise ScraperError(f"{self.source_name}: job list API failed: {exc}") from exc
        if not isinstance(data, list):
            raise ScraperError(
                f"{self.source_name}: job list API returned {type(data).__name__}, not a list"
            )

        for job in self._select(data, keyword, place_filter(location), max_pages * _PAGE_SIZE):
            yield job

    def _select(
        self, data: Iterable, keyword: str, place: str, limit: int
    ) -> list[ScrapedJob]:
        jobs: list[ScrapedJob] = []
        for raw in data:
            if len(jobs) >= limit:
                break
            if not isinstance(raw, dict) or not _is_open(raw):
                continue
            if not _matches_keyword(raw, keyword):
                continue
            if place and not _matches_city(raw, place):
                continue
            job = self._parse_job(raw)
            if job:
                jobs.append(job)
        return jobs

    def _parse_job(self, raw: dict) -> Optional[ScrapedJob]:
        slug = (raw.get("jobUrl") or "").strip()
        title = (raw.get("name") or "").strip()
        if not (slug and title):
            return None

        salary_raw = None
        low, high = raw.get("annualSalaryFrom"), raw.get("annualSalaryTo")
        if isinstance(low, (int, float)) and isinstance(high, (int, float)) and low and high:
            salary_raw = f"CHF {int(low):,}–{int(high):,}".replace(",", "'")
        elif isinstance(low, (int, float)) and low:
            salary_raw = f"CHF {int(low):,}+".replace(",", "'")

        return ScrapedJob(
            title=title,
            company=(raw.get("company") or "").strip() or "Unknown",
            location=(raw.get("actualCity") or raw.get("cityCategory") or "Switzerland").strip(),
            description="",  # filled by the enrich step
            url=f"{_BASE_URL}/jobs/{slug}",
            source=self.source_name,
            source_job_id=slug,
            salary_raw=salary_raw,
            employment_type=(raw.get("jobType") or "").strip() or None,
            remote_ok=True if (raw.get("workplace") or "").lower() == "remote" else None,
            posted_at=_parse_time(raw.get("activeFrom")),
        )

    async def fetch_full_description(self, source_job_id: str) -> Optional[tuple]:
        """Fetch full JD from the job detail page using Playwright (SPA)."""
        url = f"{_BASE_URL}/jobs/{source_job_id}"
        try:
            await self._polite_delay()
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=settings.playwright_headless)
                context = await browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"
                    )
                )
                page = await context.new_page()
                try:
                    resp = await page.goto(url, wait_until="networkidle", timeout=30_000)
                    if resp and resp.status == 404:
                        return ()
                    await page.wait_for_timeout(1000)
                    for sel in [
                        "[class*='job-description']",
                        "[class*='description']",
                        "[class*='content']",
                        "article",
                        "main",
                    ]:
                        el = await page.query_selector(sel)
                        if el:
                            text = (await el.inner_text()).strip()
                            if len(text) > 200:
                                return text, url
                    return None
                finally:
                    await browser.close()
        except Exception as exc:
            log.warning(f"[swissdevjobs] detail fetch error: {exc}")
            return None
