"""Shared fixtures: every test gets its own data directory and empty database."""
from __future__ import annotations

import pytest

from swissjobhunter import db
from swissjobhunter.config import settings


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "database_url", "")
    # Scrapers under test must never sleep between (mocked) requests.
    monkeypatch.setattr(settings, "scraper_delay_min", 0.0)
    monkeypatch.setattr(settings, "scraper_delay_max", 0.0)
    db.init_db()
    yield tmp_path
