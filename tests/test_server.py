"""
End-to-end tests of the MCP server through an in-memory MCP client.

The real scrapers are swapped for fakes, so these run offline and fast; the
live boards are covered by tests/test_live.py.
"""
from __future__ import annotations

import asyncio
from datetime import datetime

import pytest
from mcp import Client

from swissjobhunter import pipeline, users
from swissjobhunter.scrapers.base import BaseScraper, ScrapedJob, ScraperError
from swissjobhunter.server import mcp

LONG_JD = (
    "Responsibilities\nBuild data pipelines in Python and Spark on AWS.\n"
    "Requirements\nPython, Spark, Airflow, Kubernetes. Fluent German.\n" + "Details. " * 60
)
CV_TEXT = "Jane Doe — Data Engineer. Python, Spark, Airflow, AWS, SQL. German C1, English C2."


class FakeJobsCh(BaseScraper):
    source_name = "jobs.ch"

    def __init__(self, **_):
        super().__init__()

    async def scrape(self, keyword, location, max_pages):
        yield ScrapedJob("Data Engineer", "Acme AG", "Zürich", "", "https://jobs.ch/1",
                         self.source_name, source_job_id="11111111-1111-1111-1111-111111111111",
                         posted_at=datetime(2026, 9, 20))
        yield ScrapedJob("Pastry Chef", "Bakery", "Zürich", "", "https://jobs.ch/2",
                         self.source_name, source_job_id="22222222-2222-2222-2222-222222222222")

    async def fetch_full_description(self, key):
        if key.startswith("1111"):
            return LONG_JD, "https://jobs.ch/1-data-engineer"
        return ()  # the vacancy is gone


class FakeLinkedIn(BaseScraper):
    source_name = "linkedin.com"
    seen_kwargs: dict = {}

    def __init__(self, **kwargs):
        super().__init__()
        FakeLinkedIn.seen_kwargs = kwargs

    async def scrape(self, keyword, location, max_pages):
        # Same vacancy as on jobs.ch → deduplicated.
        yield ScrapedJob("Data Engineer", "Acme AG", "Zürich", "", "https://li/1",
                         self.source_name, source_job_id="999")


class BrokenBoard(BaseScraper):
    source_name = "indeed.ch"

    def __init__(self, **_):
        super().__init__()

    async def scrape(self, keyword, location, max_pages):
        raise ScraperError("indeed.ch blocked by Cloudflare (HTTP 403)")
        yield  # pragma: no cover


class SlowBoard(BaseScraper):
    source_name = "züri.jobs"

    def __init__(self, **_):
        super().__init__()

    async def scrape(self, keyword, location, max_pages):
        yield ScrapedJob("Analyst", "Slow AG", "Zürich", "", "https://z/1", self.source_name,
                         source_job_id="https://z/1")
        await asyncio.sleep(30)
        yield ScrapedJob("Never", "Slow AG", "Zürich", "", "https://z/2", self.source_name)  # pragma: no cover


@pytest.fixture(autouse=True)
def fake_boards(monkeypatch):
    for cls in (FakeJobsCh, FakeLinkedIn, BrokenBoard, SlowBoard):
        monkeypatch.setitem(pipeline.SCRAPER_REGISTRY, cls.source_name, cls)


async def call(client: Client, tool: str, **args):
    result = await client.call_tool(tool, args)
    assert not result.is_error, result.content[0].text
    return result.structured_content


async def search(client: Client, sources=("jobs.ch", "linkedin.com", "indeed.ch")):
    return await call(client, "search_jobs", keywords=["data engineer"], location="Zürich",
                      sources=list(sources))


async def test_search_stores_dedups_and_reports_broken_sources():
    async with Client(mcp) as client:
        result = await search(client)

        assert result["total_found"] == 2 and result["new"] == 2
        by_source = {s["source"]: s for s in result["sources"]}
        assert by_source["jobs.ch"]["found"] == 2
        assert by_source["linkedin.com"] == {"source": "linkedin.com", "keyword": "data engineer",
                                             "status": "ok", "found": 1, "new": 0}
        assert by_source["indeed.ch"]["status"] == "failed"
        assert "Cloudflare" in by_source["indeed.ch"]["error"]
        assert any("failed" in n for n in result["notes"])
        assert {j["title"] for j in result["jobs"]} == {"Data Engineer", "Pastry Chef"}
        assert FakeLinkedIn.seen_kwargs == {"time_range": "r604800", "experience_level": "3,4"}

        again = await search(client)
        assert again["new"] == 0 and again["total_found"] == 2


async def test_search_rejects_unknown_sources():
    async with Client(mcp) as client:
        result = await client.call_tool("search_jobs", {"keywords": ["x"], "sources": ["monster.ch"]})
        assert result.is_error
        assert "Unknown source" in result.content[0].text


async def test_time_budget_keeps_partial_results():
    outcome = await pipeline.search(users.get_or_create_user("default").id, ["analyst"], "Zürich", ["züri.jobs", "jobs.ch"], 1,
                                    time_budget=0.5)
    statuses = {r.source: r.status for r in outcome.reports}
    assert statuses == {"züri.jobs": "timed_out", "jobs.ch": "ok"}
    assert outcome.timed_out
    assert len(outcome.job_ids) == 3  # 1 from the slow board before the cut + 2 from jobs.ch


async def test_query_jobs_filters_and_sorts():
    async with Client(mcp) as client:
        await search(client)
        everything = await call(client, "query_jobs")
        assert everything["total"] == 2
        # No posting date → sorted by first-seen (today), so it outranks Sept 20.
        assert [j["title"] for j in everything["jobs"]] == ["Pastry Chef", "Data Engineer"]

        chefs = await call(client, "query_jobs", text="pastry")
        assert [j["title"] for j in chefs["jobs"]] == ["Pastry Chef"]

        assert (await call(client, "query_jobs", sources=["linkedin.com"]))["total"] == 0


async def test_get_job_details_fetches_descriptions_and_expires_dead_jobs():
    async with Client(mcp) as client:
        ids = [j["id"] for j in (await search(client))["jobs"]]
        details = {j["title"]: j for j in (await call(client, "get_job_details", job_ids=ids))["jobs"]}

        engineer = details["Data Engineer"]
        assert engineer["description_fetch"] == "fetched"
        assert engineer["description"].startswith("Responsibilities")
        assert engineer["url"] == "https://jobs.ch/1-data-engineer"
        assert details["Pastry Chef"]["status"] == "expired"

        # Expired jobs drop out of the default listing.
        assert [j["title"] for j in (await call(client, "query_jobs"))["jobs"]] == ["Data Engineer"]

        # Already fetched → no second fetch.
        again = (await call(client, "get_job_details", job_ids=[engineer["id"]]))["jobs"][0]
        assert again["description_fetch"] is None


async def test_match_jobs_to_cv_ranks_fetches_and_saves_scores():
    async with Client(mcp) as client:
        await search(client)
        await call(client, "save_cv", text=CV_TEXT, name="data")

        result = await call(client, "match_jobs_to_cv", cv_name="data",
                            skills=[{"keyword": "spark", "weight": 2.0}])

        assert result["cv"] == "data"
        assert "spark" in result["cv_skills_detected"]
        top = result["ranked"][0]
        assert top["title"] == "Data Engineer"
        assert top["scored_on"] == "description"          # description was fetched on demand
        assert {"python", "spark", "airflow"} <= set(top["matched_skills"])
        assert "kubernetes" in top["missing_skills"]
        assert top["languages_required"] == ["german"]
        assert 0.5 < top["keyword_score"] < 1
        assert all(j["title"] != "Pastry Chef" for j in result["ranked"])  # expired meanwhile

        stored = await call(client, "query_jobs", sort_by="keyword_score")
        assert stored["jobs"][0]["keyword_score"] == top["keyword_score"]


async def test_title_only_scores_are_not_stored():
    async with Client(mcp) as client:
        await search(client)
        result = await call(client, "match_jobs_to_cv", cv_text=CV_TEXT,
                            fetch_missing_descriptions=False)
        assert {j["scored_on"] for j in result["ranked"]} == {"title"}
        stored = await call(client, "query_jobs")
        assert all(j["keyword_score"] is None for j in stored["jobs"])


async def test_match_without_cv_explains_how_to_provide_one():
    async with Client(mcp) as client:
        result = await client.call_tool("match_jobs_to_cv", {})
        assert result.is_error
        assert "save_cv" in result.content[0].text


async def test_update_job_records_assessment_and_status():
    async with Client(mcp) as client:
        job_id = (await search(client))["jobs"][0]["id"]
        updated = await call(client, "update_job", job_id=job_id, status="shortlisted",
                             fit_score=0.82, fit_notes="Strong Spark match; German C1 ok.")
        assert updated["updated"]["status"] == "shortlisted"
        assert updated["updated"]["fit_score"] == 0.82

        best = await call(client, "query_jobs", min_fit_score=0.8, sort_by="fit_score")
        assert [j["id"] for j in best["jobs"]] == [job_id]


async def test_cv_tools_round_trip():
    async with Client(mcp) as client:
        await call(client, "save_cv", text=CV_TEXT)
        assert [c["name"] for c in (await call(client, "list_cvs"))["cvs"]] == ["default"]
        assert (await call(client, "get_cv"))["text"] == CV_TEXT


async def test_prompts_embed_job_and_cv():
    async with Client(mcp) as client:
        job_id = (await search(client))["jobs"][0]["id"]
        await call(client, "save_cv", text=CV_TEXT)

        prompt = await client.get_prompt("evaluate_fit", {"job_id": str(job_id)})
        text = prompt.messages[0].content.text
        assert "Jane Doe" in text and "Data Engineer" in text
        assert "get_job_details" in text  # description is still a stub → tells Claude to fetch it

        for name in ("tailor_cv", "cover_letter"):
            p = await client.get_prompt(name, {"job_id": str(job_id)})
            assert "Acme AG" in p.messages[0].content.text

        workflow = await client.get_prompt("find_jobs_for_my_cv", {"roles": "data engineer"})
        assert "search_jobs" in workflow.messages[0].content.text
