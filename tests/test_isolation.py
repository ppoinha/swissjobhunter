"""
User A must never read, change or match against user B's data.

Every tool is called as Alice to create data, then as Bob against Alice's ids
and names: each call must behave as if Alice's data did not exist.
"""
from __future__ import annotations

import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from swissjobhunter import pipeline, users
from swissjobhunter.db import Job, get_session
from swissjobhunter.server import mcp

from .test_server import CV_TEXT, FakeJobsCh


@pytest.fixture(autouse=True)
def fake_boards(monkeypatch):
    monkeypatch.setitem(pipeline.SCRAPER_REGISTRY, FakeJobsCh.source_name, FakeJobsCh)


@pytest.fixture
def alice():
    return users.create_user("alice").id


@pytest.fixture
def bob():
    return users.create_user("bob").id


async def _call(client: Client, tool: str, **args):
    return await client.call_tool(tool, args)


async def _as(user_id: int, fn):
    with users.acting_as(user_id):
        async with Client(mcp) as client:
            return await fn(client)


async def _alice_setup(client: Client) -> list[int]:
    found = await _call(client, "search_jobs", keywords=["data engineer"], location="Zürich",
                        sources=["jobs.ch"])
    await _call(client, "save_cv", text=CV_TEXT, name="main")
    ids = [j["id"] for j in found.structured_content["jobs"]]
    await _call(client, "update_job", job_id=ids[0], status="applied", fit_score=0.9,
                fit_notes="Alice's private notes")
    return ids


async def test_bob_cannot_see_alices_jobs_or_cvs(alice, bob):
    alice_ids = await _as(alice, _alice_setup)

    async def as_bob(client: Client):
        listed = (await _call(client, "query_jobs")).structured_content
        assert listed == {"total": 0, "offset": 0, "jobs": []}

        details = (await _call(client, "get_job_details", job_ids=alice_ids,
                               fetch_missing=True)).structured_content
        assert all(j == {"id": i, "error": "No stored job with this id."}
                   for j, i in zip(details["jobs"], alice_ids, strict=True))

        assert (await _call(client, "list_cvs")).structured_content == {"cvs": []}
        assert (await _call(client, "get_cv", name="main")).is_error

        updated = await _call(client, "update_job", job_id=alice_ids[0], status="rejected")
        assert updated.is_error and "No stored job" in updated.content[0].text

        matched = await _call(client, "match_jobs_to_cv", cv_text=CV_TEXT, job_ids=alice_ids)
        assert matched.structured_content["ranked"] == []

        # Alice's CV name is unknown to Bob too.
        assert (await _call(client, "match_jobs_to_cv", cv_name="main")).is_error

        with pytest.raises(MCPError):  # the SDK hides the reason from the client
            await client.get_prompt("evaluate_fit", {"job_id": str(alice_ids[0])})

    await _as(bob, as_bob)

    # Bob's attempts left Alice's data untouched.
    with get_session() as session:
        job = session.get(Job, alice_ids[0])
        assert (job.user_id, job.status, job.fit_notes) == (alice, "applied", "Alice's private notes")
        assert job.details_fetched_at is None  # Bob's get_job_details did not fetch it either


async def test_alice_can_render_prompts_for_her_own_job(alice):
    """Positive control for the prompt check above: the failure is about ownership."""
    async def go(client: Client):
        ids = await _alice_setup(client)
        prompt = await client.get_prompt("evaluate_fit", {"job_id": str(ids[0]), "cv_name": "main"})
        return prompt.messages[0].content.text

    assert "Jane Doe" in await _as(alice, go)


async def test_same_search_gives_each_user_their_own_rows(alice, bob):
    alice_ids = await _as(alice, _alice_setup)

    async def bob_search(client: Client):
        found = await _call(client, "search_jobs", keywords=["data engineer"], location="Zürich",
                            sources=["jobs.ch"])
        return found.structured_content

    bob_result = await _as(bob, bob_search)
    assert bob_result["new"] == 2  # new for Bob, although Alice already has them
    bob_ids = {j["id"] for j in bob_result["jobs"]}
    assert not bob_ids & set(alice_ids)
    assert all(j["status"] == "new" and j["fit_score"] is None for j in bob_result["jobs"])


async def test_fetch_details_ignores_other_users_ids(alice, bob):
    alice_ids = await _as(alice, _alice_setup)
    results = await pipeline.fetch_details(bob, alice_ids, time_budget=5)
    assert results == {}
