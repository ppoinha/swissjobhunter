"""
Scraper for jobs.ch — Switzerland's largest job board.

Reads the server-rendered search page: the private JSON API this used to call
(/api/v1/public/search) was withdrawn and now answers 410 Gone.

Each search page carries the results in more than one form:

  * the app's embedded state (`__INIT__ = {...}` in an inline script), whose
    `vacancy.results.main.results` holds one record per hit — id, title,
    company, place, workload grades and exact publication timestamps. This is
    the primary source since jobs.ch dropped the JSON-LD job list (Dec 2026);
  * formerly, a JSON-LD ItemList of JobPosting nodes — still read as a
    fallback in case it comes back, but the city was filled in barely a third
    of the time and the description was a generated stub;
  * the visible result cards — the real "Place of work" and "Workload" for
    every hit, keyed by the same vacancy UUID.

We parse the records and join the cards onto them by UUID. Full descriptions
still come from the detail pages via `fetch_full_description` (`enrich`).
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import AsyncGenerator, Optional
from urllib.parse import urlencode

from bs4 import BeautifulSoup, Tag

from .base import BaseScraper, PermanentHTTPError, ScrapedJob, place_filter

log = logging.getLogger(__name__)

_SEARCH_BASE = "https://www.jobs.ch/en/vacancies/"
_DETAIL_BASE = "https://www.jobs.ch/en/vacancies/detail/"
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_PAGE_SIZE = 20

# jobs.ch fills the JSON-LD `description` with a stub built from the title.
# Storing it would give the analyzer nothing to score but its own boilerplate,
# so we blank it and let `enrich` fetch the real text from the detail page.
_STUB_DESCRIPTION_RE = re.compile(r"^We are looking for .{0,300} to join our team\.$")


class JobsChScraper(BaseScraper):
    source_name = "jobs.ch"

    async def scrape(
        self, keyword: str, location: str = "Zürich", max_pages: int = 10
    ) -> AsyncGenerator[ScrapedJob, None]:
        """
        Paginate through jobs.ch search results.

        Search page params:
            term        — keyword
            location    — city name (omitted for a country-wide search)
            page        — 1-based

        Page size is fixed at 20 by the site (page 1 adds a promoted listing on
        top). Results come back in relevance order; the page ignores every sort
        parameter the client-side UI uses, so order newest-first downstream on
        `posted_at` if you need it.
        """
        seen: set[str] = set()
        yielded = 0

        for page in range(1, max_pages + 1):
            params = {"term": keyword, "page": page}
            # "Switzerland" is not a place to jobs.ch: it answers "No … jobs in
            # Switzerland" where the same search without a location finds dozens.
            if place := place_filter(location):
                params["location"] = place
            url = f"{_SEARCH_BASE}?{urlencode(params)}"

            try:
                resp = await self._fetch(url)
                postings = self._parse_search_page(resp.text)
            except Exception as exc:
                self._page_error(page, exc, yielded)
                break

            if not postings:
                break

            fresh = 0
            for job in postings:
                if job.source_job_id in seen:
                    continue
                seen.add(job.source_job_id)
                fresh += 1
                yielded += 1
                yield job

            # Past the last page jobs.ch does not 404 or return an empty list —
            # it silently re-serves page 1. An all-seen page therefore means we
            # have reached the end, not that the next page will differ.
            if fresh == 0 or len(postings) < _PAGE_SIZE:
                break

    # ── search page parsing ────────────────────────────────────────────────────

    def _parse_search_page(self, html: str) -> list[ScrapedJob]:
        """
        Parse one search page into jobs.

        Raises ValueError when the page carries neither the embedded result
        state nor a JobPosting ItemList — that means the markup changed under
        us, which the caller must report as a broken source rather than as an
        empty result set. A result list that is present but empty is a genuine
        "nothing found" and returns [].
        """
        soup = BeautifulSoup(html, "lxml")
        cards = self._result_cards(soup)

        records = self._state_vacancies(soup)
        if records is not None:
            parse, items = self._parse_state_vacancy, records
        else:
            items = self._json_ld_postings(soup)
            if items is None:
                raise ValueError(
                    "no job data in search page (neither __INIT__ results nor JSON-LD ItemList)"
                )
            parse = self._parse_posting

        jobs = []
        for item in items:
            job = parse(item, cards)
            if job:
                jobs.append(job)
        return jobs

    def _state_vacancies(self, soup: BeautifulSoup) -> Optional[list[dict]]:
        """
        Return the vacancy records from the embedded `__INIT__` state, or None
        if the page has no such state (or it no longer holds a result list).
        """
        decoder = json.JSONDecoder()
        for script in soup.find_all("script"):
            text = script.string or ""
            start = text.find("__INIT__ = ")
            if start < 0:
                continue
            try:
                state, _ = decoder.raw_decode(text, start + len("__INIT__ = "))
            except ValueError:
                return None
            results = (
                (((state.get("vacancy") or {}).get("results") or {}).get("main") or {})
                .get("results")
                if isinstance(state, dict) else None
            )
            if not isinstance(results, list):
                return None
            return [r for r in results if isinstance(r, dict)]
        return None

    def _parse_state_vacancy(
        self, record: dict, cards: dict[str, dict[str, str]]
    ) -> Optional[ScrapedJob]:
        try:
            job_id = (record.get("id") or "").strip()
            title = (record.get("title") or "").strip()
            if not (title and _UUID_RE.fullmatch(job_id)):
                return None

            card = cards.get(job_id.lower(), {})
            company = ((record.get("company") or {}).get("name") or "").strip()

            location = card.get("Place of work", "").strip() or (record.get("place") or "").strip()
            if not location:
                for loc in record.get("locations") or []:
                    if isinstance(loc, dict) and loc.get("city"):
                        location = loc["city"].strip()
                        break
            location = location or "Switzerland"
            location = location.replace("Zurich", "Zürich").replace(", CH", "").strip()

            # Same "80–100%" rendering as the card's Workload / the old API.
            employment_type: Optional[str] = None
            if workload := card.get("Workload", "").strip():
                employment_type = re.sub(r"\s*[–-]\s*", "–", workload)
            else:
                grades = [g for g in record.get("employmentGrades") or [] if isinstance(g, int)]
                if grades:
                    low, high = min(grades), max(grades)
                    employment_type = f"{low}%" if low == high else f"{low}–{high}%"

            posted_at: Optional[datetime] = None
            for key in ("publicationDate", "initialPublicationDate"):
                if ts := record.get(key):
                    try:
                        posted_at = datetime.fromisoformat(ts)
                        break
                    except ValueError:
                        continue

            return ScrapedJob(
                title=title,
                company=company,
                location=location,
                description="",  # the state carries none; `enrich` fetches it
                url=f"{_DETAIL_BASE}{job_id}/",
                source=self.source_name,
                source_job_id=job_id,
                salary_raw=None,
                employment_type=employment_type,
                posted_at=posted_at,
                raw_json=json.dumps({"state": record, "card": card}, ensure_ascii=False),
            )
        except Exception as exc:
            log.warning(f"[jobs.ch] parse error: {exc}")
            return None

    def _json_ld_postings(self, soup: BeautifulSoup) -> Optional[list[dict]]:
        """Return the JobPosting nodes of the page's ItemList, or None if absent."""
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(script.string or "")
            except (ValueError, TypeError):
                continue
            for node in data if isinstance(data, list) else [data]:
                if not isinstance(node, dict) or node.get("@type") != "ItemList":
                    continue
                return [
                    entry["item"]
                    for entry in node.get("itemListElement") or []
                    if isinstance(entry, dict)
                    and isinstance(entry.get("item"), dict)
                    and entry["item"].get("@type") == "JobPosting"
                ]
        return None

    def _result_cards(self, soup: BeautifulSoup) -> dict[str, dict[str, str]]:
        """
        Map vacancy UUID → the card's labelled fields ("Place of work",
        "Workload", "Contract type").

        The cards carry only hashed utility classes, so the labels themselves
        are the anchor: each field renders as <span>Label:</span><p>Value</p>.
        """
        cards: dict[str, dict[str, str]] = {}
        for card in soup.select('[data-cy="serp-item"]'):
            link = card.select_one('a[href*="/vacancies/detail/"]')
            if not link:
                continue
            match = _UUID_RE.search(link.get("href", ""))
            if not match:
                continue
            fields = {}
            for value in card.find_all("p"):
                label = value.find_previous_sibling("span")
                if not isinstance(label, Tag):
                    continue
                key = label.get_text(strip=True).rstrip(":").strip()
                if key:
                    fields[key] = value.get_text(" ", strip=True)
            cards[match.group(0).lower()] = fields
        return cards

    def _parse_posting(
        self, item: dict, cards: dict[str, dict[str, str]]
    ) -> Optional[ScrapedJob]:
        try:
            title = (item.get("title") or "").strip()
            job_url = (item.get("url") or "").strip()

            job_id = ((item.get("identifier") or {}).get("value") or "").strip()
            if not job_id:
                match = _UUID_RE.search(job_url)
                job_id = match.group(0) if match else ""
            if not (title and job_id):
                return None

            card = cards.get(job_id.lower(), {})
            company = ((item.get("hiringOrganization") or {}).get("name") or "").strip()

            # The card's "Place of work" is populated for every hit; the JSON-LD
            # address is only filled in for about a third of them.
            location = card.get("Place of work", "").strip()
            if not location:
                address = (item.get("jobLocation") or {}).get("address") or {}
                location = ", ".join(
                    filter(None, [address.get("addressLocality"), address.get("addressRegion")])
                )
            location = location or "Switzerland"
            # Normalize common variants → consistent spelling
            location = location.replace("Zurich", "Zürich").replace(", CH", "").strip()

            # Workload is the percentage range the old API exposed as
            # `employment_grades`; render it the way those records were stored
            # ("80–100%") so old and new rows stay comparable.
            employment_type: Optional[str] = None
            if workload := card.get("Workload", "").strip():
                employment_type = re.sub(r"\s*[–-]\s*", "–", workload)
            elif contract := (item.get("employmentType") or "").strip():
                employment_type = contract

            description = (item.get("description") or "").strip()
            if _STUB_DESCRIPTION_RE.match(description):
                description = ""

            posted_at: Optional[datetime] = None
            if ts := item.get("datePosted"):
                try:
                    posted_at = datetime.fromisoformat(ts)
                except ValueError:
                    pass

            return ScrapedJob(
                title=title,
                company=company,
                location=location,
                description=description,
                url=job_url or f"{_DETAIL_BASE}{job_id}/",
                source=self.source_name,
                source_job_id=job_id,
                salary_raw=None,
                employment_type=employment_type,
                posted_at=posted_at,
                raw_json=json.dumps({"json_ld": item, "card": card}, ensure_ascii=False),
            )
        except Exception as exc:
            log.warning(f"[jobs.ch] parse error: {exc}")
            return None

    # ── detail page ────────────────────────────────────────────────────────────

    async def fetch_full_description(self, job_id: str) -> Optional[tuple[str, str]]:
        """
        Fetch full description and canonical URL from the HTML detail page.
        Returns (description, canonical_url), empty tuple () for 404, or None on error.
        """
        url = f"{_DETAIL_BASE}{job_id}/"
        try:
            resp = await self._fetch(url, allow_status={404, 410})
            if resp.status_code in (404, 410):
                return ()  # type: ignore  # job taken down
            soup = BeautifulSoup(resp.text, "lxml")

            # Get canonical URL (contains full slug)
            canonical = ""
            canon_el = soup.select_one("link[rel='canonical']")
            if canon_el:
                canonical = canon_el.get("href", "")

            # Primary selector confirmed via inspection
            el = soup.select_one('[data-cy="vacancy-description"]')
            if el:
                return el.get_text(separator="\n", strip=True), canonical

            # Fallbacks
            for sel in ["div[class*='description']", "article", "main"]:
                el = soup.select_one(sel)
                if el:
                    text = el.get_text(separator="\n", strip=True)
                    if len(text) > 200:
                        return text, canonical

            return None
        except PermanentHTTPError as exc:
            log.warning(f"[jobs.ch] detail fetch for {job_id}: {exc}")
            return None
        except Exception as exc:
            log.warning(f"[jobs.ch] detail fetch error for {job_id}: {exc}")
            return None
