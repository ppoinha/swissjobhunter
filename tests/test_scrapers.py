"""Tests for scrapers — uses mocked HTTP responses."""
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

_UUID_A = "550e8400-e29b-41d4-a716-446655440000"
_UUID_B = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"


def _jobs_ch_page(*ids: str) -> str:
    """
    Build a jobs.ch search page the way the real one is shaped: one JSON-LD
    ItemList plus one result card per hit, joined on the vacancy UUID.

    The JSON-LD deliberately leaves out the city for the first hit and carries
    the site's generated stub description — both are real behaviours the parser
    has to cover.
    """
    postings = []
    cards = []
    for n, uuid in enumerate(ids):
        title = f"Senior ML Engineer {n}"
        address = {"@type": "PostalAddress", "addressCountry": "CH"}
        if n:  # only some hits carry a locality in the JSON-LD
            address["addressLocality"] = "Bern"
        postings.append({
            "@type": "ListItem",
            "position": n + 1,
            "item": {
                "@type": "JobPosting",
                "title": title,
                "description": f"We are looking for a {title} to join our team.",
                "identifier": {"@type": "PropertyValue", "name": "jobs.ch", "value": uuid},
                "datePosted": "2026-01-15T08:00:00+01:00",
                "employmentType": "Permanent position",
                "hiringOrganization": {"@type": "Organization", "name": "Acme AG"},
                "jobLocation": {"@type": "Place", "address": address},
                "url": f"https://www.jobs.ch/en/vacancies/detail/{uuid}/",
            },
        })
        cards.append(
            f'<div data-cy="serp-item">'
            f'<a data-cy="job-link" href="/en/vacancies/detail/{uuid}/">{title}</a>'
            f"<div><span><svg></svg></span><span>Place of work:</span><p>Zurich</p></div>"
            f"<div><span><svg></svg></span><span>Workload:</span><p>80 – 100%</p></div>"
            f"<div><span><svg></svg></span><span>Contract type:</span>"
            f"<p>Permanent position</p></div>"
            f"</div>"
        )
    ld = json.dumps([
        {"@type": "WebSite", "name": "jobs.ch"},
        {"@type": "ItemList", "numberOfItems": len(ids), "itemListElement": postings},
    ])
    return (
        f'<html><head><script type="application/ld+json">{ld}</script></head>'
        f"<body>{''.join(cards)}</body></html>"
    )


@pytest.mark.asyncio
async def test_jobs_ch_scraper_parse():
    from swissjobhunter.scrapers.jobs_ch import JobsChScraper

    jobs = JobsChScraper()._parse_search_page(_jobs_ch_page(_UUID_A))
    assert len(jobs) == 1
    job = jobs[0]

    assert job.title == "Senior ML Engineer 0"
    assert job.company == "Acme AG"
    assert job.source_job_id == _UUID_A
    assert job.url == f"https://www.jobs.ch/en/vacancies/detail/{_UUID_A}/"
    # The card supplies the city the JSON-LD omitted, and "Zurich" is normalized.
    assert job.location == "Zürich"
    # Workload is stored the way the old API's employment_grades were rendered.
    assert job.employment_type == "80–100%"
    assert job.posted_at is not None and job.posted_at.year == 2026
    # The generated stub is dropped so `enrich` fetches the real text instead.
    assert job.description == ""


@pytest.mark.asyncio
async def test_jobs_ch_falls_back_to_json_ld_locality_without_a_card():
    from swissjobhunter.scrapers.jobs_ch import JobsChScraper

    html = _jobs_ch_page(_UUID_A, _UUID_B)
    # Strip the second hit's card, keeping its JSON-LD entry.
    second_card = (
        f'<div data-cy="serp-item"><a data-cy="job-link" '
        f'href="/en/vacancies/detail/{_UUID_B}/">Senior ML Engineer 1</a>'
    )
    html = html.replace(second_card, "<div>", 1)

    jobs = JobsChScraper()._parse_search_page(html)
    assert [j.location for j in jobs] == ["Zürich", "Bern"]


@pytest.mark.asyncio
async def test_jobs_ch_missing_itemlist_is_an_error_not_an_empty_result():
    """A page without the ItemList means the markup moved — never "0 jobs"."""
    from swissjobhunter.scrapers.jobs_ch import JobsChScraper

    with pytest.raises(ValueError):
        JobsChScraper()._parse_search_page("<html><body>redesigned</body></html>")


@pytest.mark.asyncio
async def test_jobs_ch_stops_when_the_site_wraps_back_to_page_one():
    """
    Past the last page jobs.ch silently re-serves page 1 with HTTP 200, so the
    scraper must stop on repeated ids instead of looping to max_pages.
    """
    from swissjobhunter.scrapers.jobs_ch import _PAGE_SIZE, JobsChScraper

    scraper = JobsChScraper()
    # A *full* page, so the short-page check cannot end the run early — only
    # noticing that every id repeats can.
    ids = [f"550e8400-e29b-41d4-a716-4466554400{n:02d}" for n in range(_PAGE_SIZE)]
    page = _jobs_ch_page(*ids)
    calls = []

    async def fake_fetch(url, **kwargs):
        calls.append(url)
        return MagicMock(text=page, status_code=200)

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    jobs = [j async for j in scraper.scrape("ml", "Zürich", max_pages=10)]

    assert [j.source_job_id for j in jobs] == ids  # each vacancy exactly once
    assert len(calls) == 2  # page 2 came back as page 1, so we stopped there


def _jobs_ch_state_page(*ids: str, cards: bool = True) -> str:
    """
    Build a jobs.ch search page in its current shape (since Dec 2026): no
    JSON-LD job list, the hits live in the inline `__INIT__` app state, plus
    one result card per hit.
    """
    records = []
    card_html = []
    for n, uuid in enumerate(ids):
        title = f"Head of HR Systems {n}"
        records.append({
            "id": uuid,
            "title": title,
            "company": {"id": "1", "name": "Acme AG"},
            "place": "Zurich" if not n else "Basel",
            "locations": [{"city": "Zurich", "countryCode": "CH"}],
            "employmentGrades": [80, 100] if not n else [100, 100],
            "initialPublicationDate": "2026-12-01T08:00:00+01:00",
            "publicationDate": "2026-12-02T09:30:00+01:00",
            "isBoosted": False,
        })
        card_html.append(
            f'<div data-cy="serp-item">'
            f'<a data-cy="job-link" href="/en/vacancies/detail/{uuid}/">{title}</a>'
            f"<div><span>Place of work:</span><p>Zug</p></div>"
            f"<div><span>Workload:</span><p>60 - 80%</p></div>"
            f"</div>"
        )
    state = {
        "vacancy": {"results": {"main": {
            "results": records,
            "meta": {"numPages": 1, "totalHits": len(ids)},
        }}},
    }
    ld = json.dumps([{"@type": "WebSite", "name": "jobs.ch"},
                     {"@type": "BreadcrumbList", "itemListElement": []}])
    script = (
        f'__GLOBAL__ = {{"x": 1}};\n__INIT__ = {json.dumps(state)};\n'
        f"__LOCALE__ = \"en\";"
    )
    return (
        f'<html><head><script type="application/ld+json">{ld}</script></head>'
        f"<body>{''.join(card_html) if cards else ''}<script>{script}</script></body></html>"
    )


@pytest.mark.asyncio
async def test_jobs_ch_parses_the_embedded_state_without_json_ld():
    from swissjobhunter.scrapers.jobs_ch import JobsChScraper

    jobs = JobsChScraper()._parse_search_page(_jobs_ch_state_page(_UUID_A, _UUID_B))
    assert [j.source_job_id for j in jobs] == [_UUID_A, _UUID_B]
    job = jobs[0]
    assert job.title == "Head of HR Systems 0"
    assert job.company == "Acme AG"
    assert job.url == f"https://www.jobs.ch/en/vacancies/detail/{_UUID_A}/"
    # The card wins for place and workload, as with the JSON-LD path.
    assert job.location == "Zug"
    assert job.employment_type == "60–80%"
    assert job.posted_at is not None and (job.posted_at.month, job.posted_at.day) == (12, 2)
    assert job.description == ""


@pytest.mark.asyncio
async def test_jobs_ch_state_falls_back_to_record_place_and_grades_without_cards():
    from swissjobhunter.scrapers.jobs_ch import JobsChScraper

    html = _jobs_ch_state_page(_UUID_A, _UUID_B, cards=False)
    jobs = JobsChScraper()._parse_search_page(html)
    assert [j.location for j in jobs] == ["Zürich", "Basel"]
    assert [j.employment_type for j in jobs] == ["80–100%", "100%"]


@pytest.mark.asyncio
async def test_jobs_ch_empty_state_results_mean_nothing_found():
    from swissjobhunter.scrapers.jobs_ch import JobsChScraper

    assert JobsChScraper()._parse_search_page(_jobs_ch_state_page()) == []


@pytest.mark.asyncio
async def test_jobs_ch_state_pages_stop_when_the_site_wraps_back_to_page_one():
    from swissjobhunter.scrapers.jobs_ch import _PAGE_SIZE, JobsChScraper

    scraper = JobsChScraper()
    ids = [f"550e8400-e29b-41d4-a716-4466554400{n:02d}" for n in range(_PAGE_SIZE)]
    page = _jobs_ch_state_page(*ids)
    calls = []

    async def fake_fetch(url, **kwargs):
        calls.append(url)
        return MagicMock(text=page, status_code=200)

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    jobs = [j async for j in scraper.scrape("hr", "Zürich", max_pages=10)]
    assert [j.source_job_id for j in jobs] == ids
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_jobs_ch_detail_404_reports_an_expired_vacancy():
    from swissjobhunter.scrapers.jobs_ch import JobsChScraper

    scraper = JobsChScraper()

    async def fake_fetch(url, **kwargs):
        assert kwargs.get("allow_status") == {404, 410}
        return MagicMock(status_code=410, text="")

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    assert await scraper.fetch_full_description(_UUID_A) == ()


@pytest.mark.asyncio
async def test_jobup_ch_scraper_parse():
    from swissjobhunter.scrapers.jobup_ch import JobupChScraper

    doc = {
        "id": "99",
        "title": "Data Scientist",
        "company": {"name": "Swiss Bank"},
        "place": {"name": "Genève"},
        "teaser": "Exciting data science role",
        "slug": "data-scientist-swiss-bank",
        "publication_date": "2025-02-01T09:00:00Z",
    }

    scraper = JobupChScraper()
    job = scraper._parse(doc)

    assert job is not None
    assert job.title == "Data Scientist"
    assert job.company == "Swiss Bank"
    assert job.source == "jobup.ch"


# ── source-level failure reporting ────────────────────────────────────────────


def _scraper():
    from swissjobhunter.scrapers.base import BaseScraper, ScrapedJob

    class _Dummy(BaseScraper):
        source_name = "dummy.ch"

        async def scrape(self, keyword, location, max_pages):  # pragma: no cover
            yield ScrapedJob("t", "c", "l", "d", "u", self.source_name)

    return _Dummy()


def test_page_error_raises_when_the_source_produced_nothing():
    """Zero jobs plus an error is a broken source, not an empty search."""
    from swissjobhunter.scrapers.base import ScraperError

    with pytest.raises(ScraperError, match="dummy.ch"):
        _scraper()._page_error(page=1, exc=RuntimeError("410 Gone"), yielded=0)


def test_page_error_only_logs_once_some_jobs_are_through(caplog):
    """A later page failing is a truncated run — keep what we have."""
    _scraper()._page_error(page=4, exc=RuntimeError("timeout"), yielded=60)
    assert "after 60 jobs" in caplog.text


@pytest.mark.asyncio
async def test_fetch_does_not_retry_a_permanent_status():
    """410 will never recover; retrying it just burns polite-delay seconds."""
    from swissjobhunter.scrapers.base import PermanentHTTPError

    scraper = _scraper()
    calls = []

    async def fake_get(url, **kwargs):
        calls.append(url)
        return MagicMock(status_code=410)

    scraper._get_client = AsyncMock(return_value=MagicMock(get=fake_get))
    scraper._polite_delay = AsyncMock()

    with pytest.raises(PermanentHTTPError) as excinfo:
        await scraper._fetch("https://example.ch/gone")
    assert excinfo.value.status_code == 410
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_fetch_hands_back_statuses_the_caller_asked_for():
    """allow_status lets a detail fetch tell 'vacancy gone' from 'fetch broke'."""
    scraper = _scraper()

    async def fake_get(url, **kwargs):
        return MagicMock(status_code=404)

    scraper._get_client = AsyncMock(return_value=MagicMock(get=fake_get))
    scraper._polite_delay = AsyncMock()

    resp = await scraper._fetch("https://example.ch/x", allow_status={404, 410})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_fetch_still_retries_a_transient_status():
    import httpx

    scraper = _scraper()
    calls = []

    async def fake_get(url, **kwargs):
        calls.append(url)
        resp = MagicMock(status_code=503)
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "503", request=MagicMock(), response=resp
        )
        return resp

    scraper._get_client = AsyncMock(return_value=MagicMock(get=fake_get))
    scraper._polite_delay = AsyncMock()

    with pytest.raises(httpx.HTTPStatusError):
        await scraper._fetch("https://example.ch/flaky")
    assert len(calls) == 3


# ── search parameters the boards actually honour ─────────────────────────────


@pytest.mark.asyncio
async def test_jobup_ch_sends_the_keyword_as_query():
    """The API ignores `term` and would return every open job in Switzerland."""
    from swissjobhunter.scrapers.jobup_ch import JobupChScraper

    scraper = JobupChScraper()
    urls = []

    async def fake_fetch(url, **kwargs):
        urls.append(url)
        return MagicMock(json=lambda: {"documents": [], "numPages": 0})

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    assert [j async for j in scraper.scrape("data scientist", "Genève", 1)] == []
    assert "query=data+scientist" in urls[0]
    assert "term=" not in urls[0]
    assert "location=Gen%C3%A8ve" in urls[0]


@pytest.mark.asyncio
async def test_michael_page_sends_the_keyword_as_search():
    from swissjobhunter.scrapers.michael_page import MichaelPageScraper

    scraper = MichaelPageScraper()
    urls = []

    async def fake_fetch(url, **kwargs):
        urls.append(url)
        return MagicMock(text="<html></html>")

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    assert [j async for j in scraper.scrape("finance", "Zürich", 1)] == []
    assert urls == ["https://www.michaelpage.ch/jobs?search=finance&location=Z%C3%BCrich"]


@pytest.mark.parametrize(
    "location, slug",
    [("Zürich", "zurich"), ("Genève", "geneva"), ("St. Gallen", "st-gallen"),
     ("Zürich, ZH", "zurich"), ("Switzerland", ""), ("", "")],
)
def test_jobscout24_city_slugs(location, slug):
    from swissjobhunter.scrapers.jobscout24 import _city_slug

    assert _city_slug(location) == slug


def test_jobscout24_search_urls_put_keyword_and_city_in_the_path():
    from swissjobhunter.scrapers.jobscout24 import _search_url

    assert _search_url("Data Engineer", "zurich", 1) == (
        "https://www.jobscout24.ch/en/jobs-in-zurich/data%20engineer/"
    )
    assert _search_url("data engineer", "", 3) == (
        "https://www.jobscout24.ch/en/jobs/data%20engineer/?p=3"
    )


def _js24_search_page(uuids, next_page=None):
    links = "".join(f'<a href="/en/job/{u}/">job</a>' for u in uuids)
    more = f'<a href="/en/jobs/x/?p={next_page}">next</a>' if next_page else ""
    return f"<html><body>{links}{more}</body></html>"


@pytest.mark.asyncio
async def test_jobscout24_falls_back_to_all_switzerland_for_an_unknown_city():
    from swissjobhunter.scrapers.base import ScrapedJob
    from swissjobhunter.scrapers.jobscout24 import JobScout24Scraper

    scraper = JobScout24Scraper()
    urls = []

    async def fake_fetch(url, **kwargs):
        urls.append(url)
        if "jobs-in-" in url:
            return MagicMock(status_code=404, text="")
        return MagicMock(status_code=200, text=_js24_search_page([_UUID_A]))

    async def fake_detail(url, uuid):
        return ScrapedJob("Dev", "Acme", "Bern", "desc", url, "jobscout24.ch", source_job_id=uuid)

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    scraper._fetch_detail = fake_detail  # type: ignore[assignment]
    jobs = [j async for j in scraper.scrape("developer", "Neuchâtel", 1)]

    assert urls == [
        "https://www.jobscout24.ch/en/jobs-in-neuchatel/developer/",
        "https://www.jobscout24.ch/en/jobs/developer/",
    ]
    assert [j.source_job_id for j in jobs] == [_UUID_A]


@pytest.mark.asyncio
async def test_jobscout24_follows_p_pagination_and_stops_at_the_last_page():
    from swissjobhunter.scrapers.base import ScrapedJob
    from swissjobhunter.scrapers.jobscout24 import JobScout24Scraper

    scraper = JobScout24Scraper()
    pages = {
        "https://www.jobscout24.ch/en/jobs-in-zurich/developer/":
            _js24_search_page([_UUID_A], next_page=2),
        "https://www.jobscout24.ch/en/jobs-in-zurich/developer/?p=2":
            _js24_search_page([_UUID_B]),
    }
    urls = []

    async def fake_fetch(url, **kwargs):
        urls.append(url)
        return MagicMock(status_code=200, text=pages[url])

    async def fake_detail(url, uuid):
        return ScrapedJob("Dev", "Acme", "Zürich", "desc", url, "jobscout24.ch", source_job_id=uuid)

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    scraper._fetch_detail = fake_detail  # type: ignore[assignment]
    jobs = [j async for j in scraper.scrape("developer", "Zürich", 5)]

    assert [j.source_job_id for j in jobs] == [_UUID_A, _UUID_B]
    assert len(urls) == 2  # page 2 has no link to p=3, so no third request


@pytest.mark.asyncio
async def test_fetch_stops_at_once_when_cancelled():
    """
    Cancellation (the search time budget running out) must not be retried:
    tenacity sees CancelledError as just another failure, and retrying it
    kept a "stopped" source running for another ~30 s.
    """
    import asyncio

    scraper = _scraper()
    calls = []

    async def hanging_get(url, **kwargs):
        calls.append(url)
        await asyncio.sleep(60)

    scraper._get_client = AsyncMock(return_value=MagicMock(get=hanging_get))
    scraper._polite_delay = AsyncMock()

    task = asyncio.create_task(scraper._fetch("https://example.ch/slow"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    assert len(calls) == 1


# ── rate limits, country-wide locations, retired and empty sources ────────────


def _client_answering(*statuses, retry_after=None):
    """A fake httpx client whose GETs answer `statuses` in turn (last one repeats)."""
    calls = []

    async def fake_get(url, **kwargs):
        status = statuses[min(len(calls), len(statuses) - 1)]
        calls.append(url)
        resp = MagicMock(status_code=status, headers={})
        if retry_after is not None:
            resp.headers = {"retry-after": retry_after}
        return resp

    return MagicMock(get=fake_get), calls


@pytest.mark.asyncio
async def test_fetch_waits_out_a_429_as_the_host_asks(monkeypatch):
    import asyncio

    scraper = _scraper()
    client, calls = _client_answering(429, 200, retry_after="7")
    scraper._get_client = AsyncMock(return_value=client)
    scraper._polite_delay = AsyncMock()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    resp = await scraper._fetch("https://example.ch/busy")
    assert resp.status_code == 200
    assert len(calls) == 2
    assert sleeps == [7.0]


@pytest.mark.asyncio
async def test_fetch_reports_a_persistent_429_as_rate_limited(monkeypatch):
    import asyncio

    from swissjobhunter.scrapers.base import RATE_LIMIT_RETRIES, RateLimitedError

    scraper = _scraper()
    client, calls = _client_answering(429)
    scraper._get_client = AsyncMock(return_value=client)
    scraper._polite_delay = AsyncMock()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with pytest.raises(RateLimitedError, match="rate limited"):
        await scraper._fetch("https://example.ch/busy")
    # Backs off with growing pauses, then gives up without tenacity piling on.
    assert len(calls) == RATE_LIMIT_RETRIES + 1
    assert sleeps == sorted(sleeps) and sleeps[0] >= 10


@pytest.mark.parametrize(
    "location, expected",
    [("Switzerland", ""), (" schweiz ", ""), ("Suisse", ""), ("CH", ""), ("", ""),
     (None, ""), ("Zürich", "Zürich"), ("Genève", "Genève")],
)
def test_place_filter_drops_country_wide_locations(location, expected):
    from swissjobhunter.scrapers.base import place_filter

    assert place_filter(location) == expected


@pytest.mark.asyncio
async def test_jobs_ch_searches_all_of_switzerland_without_a_location():
    """jobs.ch answers 'No … jobs in Switzerland' when sent location=Switzerland."""
    from swissjobhunter.scrapers.jobs_ch import JobsChScraper

    scraper = JobsChScraper()
    urls = []

    async def fake_fetch(url, **kwargs):
        urls.append(url)
        return MagicMock(text=_jobs_ch_page())

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    assert [j async for j in scraper.scrape("SAP HCM", "Switzerland", 1)] == []
    assert "term=SAP+HCM" in urls[0]
    assert "location=" not in urls[0]


@pytest.mark.asyncio
async def test_michael_page_404_search_means_no_matches():
    from swissjobhunter.scrapers.michael_page import _SEARCH_URL, MichaelPageScraper

    scraper = MichaelPageScraper()
    urls = []

    async def fake_fetch(url, **kwargs):
        urls.append(url)
        return MagicMock(status_code=404 if "search=" in url else 200, text="<html></html>")

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    assert [j async for j in scraper.scrape("SAP HCM", "Switzerland", 3)] == []
    assert urls == ["https://www.michaelpage.ch/jobs?search=SAP+HCM", _SEARCH_URL]


@pytest.mark.asyncio
async def test_michael_page_404_everywhere_is_a_broken_source():
    from swissjobhunter.scrapers.base import ScraperError
    from swissjobhunter.scrapers.michael_page import MichaelPageScraper

    scraper = MichaelPageScraper()

    async def fake_fetch(url, **kwargs):
        return MagicMock(status_code=404, text="")

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    with pytest.raises(ScraperError, match="moved"):
        [j async for j in scraper.scrape("controller", "Zürich", 1)]


@pytest.mark.asyncio
async def test_indeed_404_says_the_feed_is_gone():
    from swissjobhunter.scrapers.base import PermanentHTTPError, ScraperError
    from swissjobhunter.scrapers.indeed_ch import IndeedChScraper

    scraper = IndeedChScraper()

    async def fake_fetch(url, **kwargs):
        raise PermanentHTTPError(404, url)

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    with pytest.raises(ScraperError, match="no longer serves its RSS feed"):
        [j async for j in scraper.scrape("SAP HCM", "Switzerland", 1)]


def test_default_sources_leave_out_retired_boards():
    from swissjobhunter.pipeline import validate_sources

    assert "indeed.ch" not in validate_sources(None)
    assert "jobs.ch" in validate_sources(None)
    assert validate_sources(["indeed"]) == ["indeed.ch"]  # still selectable by name


def _sdj_job(slug, name, city="Zürich", category="Zurich", **extra):
    return {
        "jobUrl": slug, "name": name, "company": "Acme AG", "actualCity": city,
        "cityCategory": category, "workplace": "hybrid", "jobType": "Full-Time",
        "annualSalaryFrom": 110000, "annualSalaryTo": 130000, "techCategory": "Java",
        "technologies": ["Java", "Spring Boot"], "filterTags": ["Backend", "SAP HCM"],
        "activeFrom": "2026-10-13T00:00:00.000+02:00", "isPaused": False, **extra,
    }


@pytest.mark.asyncio
async def test_swissdevjobs_matches_keyword_and_city_from_the_api():
    from swissjobhunter.scrapers.swissdevjobs import SwissDevJobsScraper

    data = [
        _sdj_job("Acme-AG-Senior-Java-Engineer", "Senior Java Engineer"),
        _sdj_job("Acme-AG-Java-Dev-Bern", "Java Developer", city="Bern", category="Bern"),
        _sdj_job("Acme-AG-Rust-Dev", "Rust Developer", technologies=["Rust"], filterTags=[],
                 techCategory="Rust"),
        _sdj_job("Acme-AG-Paused", "Java Lead", isPaused=True),
        _sdj_job("Acme-AG-Closed", "Java Architect", deactivatedOn="2026-10-14T00:00:00.000+02:00"),
    ]
    scraper = SwissDevJobsScraper()

    async def fake_fetch(url, **kwargs):
        assert url.endswith("/api/jobsLight")
        return MagicMock(json=lambda: data)

    scraper._fetch = fake_fetch  # type: ignore[assignment]

    zurich = [j async for j in scraper.scrape("java", "Zurich", 1)]
    assert [j.source_job_id for j in zurich] == ["Acme-AG-Senior-Java-Engineer"]
    job = zurich[0]
    assert job.url == "https://swissdevjobs.ch/jobs/Acme-AG-Senior-Java-Engineer"
    assert job.company == "Acme AG" and job.location == "Zürich"
    assert job.salary_raw == "CHF 110'000–130'000"
    assert job.posted_at is not None

    nationwide = [j async for j in scraper.scrape("Java", "Switzerland", 1)]
    assert {j.source_job_id for j in nationwide} == {
        "Acme-AG-Senior-Java-Engineer", "Acme-AG-Java-Dev-Bern"}

    # Multi-word keywords match across title and tags.
    assert len([j async for j in scraper.scrape("SAP HCM", "", 1)]) == 2


@pytest.mark.asyncio
async def test_swissdevjobs_mixed_timezone_timestamps_do_not_fail_the_source():
    from swissjobhunter.scrapers.swissdevjobs import SwissDevJobsScraper

    data = [
        # activeFrom carries an offset, deactivatedOn does not (and the reverse).
        _sdj_job("Acme-AG-Reopened", "Java Lead", deactivatedOn="2026-10-01T00:00:00"),
        _sdj_job("Acme-AG-Closed-Naive", "Java Architect", deactivatedOn="2026-10-20T00:00:00"),
        _sdj_job("Acme-AG-Closed-Z", "Java Architect", deactivatedOn="2026-10-20T00:00:00Z"),
        _sdj_job("Acme-AG-Naive-Active", "Java Dev", activeFrom="2026-10-13T00:00:00",
                 deactivatedOn="2026-10-01T00:00:00Z"),
    ]
    scraper = SwissDevJobsScraper()

    async def fake_fetch(url, **kwargs):
        return MagicMock(json=lambda: data)

    scraper._fetch = fake_fetch  # type: ignore[assignment]

    jobs = [j async for j in scraper.scrape("java", "Zurich", 1)]
    assert {j.source_job_id for j in jobs} == {"Acme-AG-Reopened", "Acme-AG-Naive-Active"}


@pytest.mark.asyncio
async def test_swissdevjobs_api_failure_is_a_failed_source():
    from swissjobhunter.scrapers.base import PermanentHTTPError, ScraperError
    from swissjobhunter.scrapers.swissdevjobs import SwissDevJobsScraper

    scraper = SwissDevJobsScraper()

    async def fake_fetch(url, **kwargs):
        raise PermanentHTTPError(403, url)

    scraper._fetch = fake_fetch  # type: ignore[assignment]
    with pytest.raises(ScraperError, match="API failed"):
        [j async for j in scraper.scrape("java", "Zürich", 1)]
