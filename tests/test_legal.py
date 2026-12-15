"""Terms of use and privacy notice: pages, the sign-in checkbox, and re-acceptance."""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from swissjobhunter import legal, oauth, users
from swissjobhunter.config import settings
from swissjobhunter.db import Invite, User, get_session

from .test_oauth import (
    BASE,
    CV_A,
    REDIRECT,
    app_client,
    mcp_call,
    oauth_mode,  # noqa: F401  (autouse: PUBLIC_URL set)
    register,
    sign_in,
)


@pytest.fixture(autouse=True)
def operator(monkeypatch):
    monkeypatch.setattr(settings, "operator_name", "Example Operator")
    monkeypatch.setattr(settings, "operator_contact", "privacy@example.com")
    monkeypatch.setattr(settings, "terms_version", "1")


async def _login_request(http) -> str:
    client_id = await register(http)
    response = await http.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "s",
        "resource": f"{BASE}/mcp"})
    return parse_qs(urlparse(response.headers["location"]).query)["req"][0]


async def test_pages_show_the_operator_details():
    async with app_client() as http:
        terms = await http.get("/terms")
        privacy = await http.get("/privacy")
    assert terms.status_code == privacy.status_code == 200
    for page in (terms.text, privacy.text):
        assert "Example Operator" in page and "privacy@example.com" in page
        assert "$operator" not in page and "TEMPLATE" not in page
    assert "Version 1" in terms.text


async def test_values_are_escaped(monkeypatch):
    monkeypatch.setattr(settings, "operator_name", "<script>x</script>")
    assert "<script>" not in legal.render_text("terms")


async def test_own_texts_from_legal_dir(tmp_path, monkeypatch):
    (tmp_path / "terms.html").write_text("<h1>My terms</h1><p>$operator_name v$terms_version</p>")
    monkeypatch.setattr(settings, "legal_dir", str(tmp_path))
    assert legal.render_text("terms") == "<h1>My terms</h1><p>Example Operator v1</p>"
    assert "Privacy notice" in legal.render_text("privacy")  # missing file → bundled template


async def test_sign_in_needs_the_checkbox_and_keeps_the_code():
    async with app_client() as http:
        code, _ = oauth.create_invite("dora")
        req = await _login_request(http)
        page = await http.get("/login", params={"req": req})
        assert 'name="accept_terms"' in page.text and 'href="/terms"' in page.text

        refused = await http.post("/login/invite", data={"req": req, "code": code})
        assert refused.status_code == 400 and "accept the terms" in refused.text
        with get_session() as session:
            assert session.query(Invite).one().used_at is None  # the code still works

        client_id = await register(http)
        tokens = await sign_in(http, client_id, code)
        result = await mcp_call(http, tokens["access_token"], "save_cv", {"text": CV_A})
        assert not result.get("isError"), result
    with get_session() as session:
        dora = session.query(User).filter_by(name="dora").one()
        assert dora.terms_version == "1" and dora.terms_accepted_at is not None


async def test_new_version_asks_again_with_a_one_time_link(monkeypatch):
    async with app_client() as http:
        code, _ = oauth.create_invite("erin")
        tokens = await sign_in(http, await register(http), code)
        token = tokens["access_token"]

        monkeypatch.setattr(settings, "terms_version", "2")
        blocked = await mcp_call(http, token, "list_cvs", {})
        assert blocked.get("isError")
        link = blocked["content"][0]["text"].split()[-1]
        assert link.startswith(f"{BASE}/terms/accept?t=")
        t = parse_qs(urlparse(link).query)["t"][0]

        page = await http.get("/terms/accept", params={"t": t})
        assert page.status_code == 200 and "version 2" in page.text
        no_tick = await http.post("/terms/accept", data={"t": t})
        assert no_tick.status_code == 400
        ok = await http.post("/terms/accept", data={"t": t, "accept_terms": "yes"})
        assert ok.status_code == 200 and "Thank you" in ok.text
        again = await http.post("/terms/accept", data={"t": t, "accept_terms": "yes"})
        assert again.status_code == 400  # one-time

        assert not (await mcp_call(http, token, "list_cvs", {})).get("isError")
    assert users.get_user("erin") is not None


async def test_empty_terms_version_turns_it_off(monkeypatch):
    monkeypatch.setattr(settings, "terms_version", "")
    async with app_client() as http:
        users.create_user("finn")
        token, _ = users.create_token("finn")
        assert not (await mcp_call(http, token, "list_cvs", {})).get("isError")
        req = await _login_request(http)
        assert "accept_terms" not in (await http.get("/login", params={"req": req})).text


def test_no_terms_without_public_url(monkeypatch):
    monkeypatch.setattr(settings, "public_url", "")
    users.create_user("gina")
    assert not legal.terms_required()
    assert not legal.needs_acceptance(users.get_user("gina").id)
