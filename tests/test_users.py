"""Users, tokens, the admin CLI, and the upgrade from single-user data."""
from __future__ import annotations

import sqlite3

import pytest

from swissjobhunter import admin, db, users
from swissjobhunter.config import settings
from swissjobhunter.db import Job, get_session

CV_TEXT = "Jane Doe — Senior Data Engineer. Python, Spark, Airflow, AWS. German C1, English C2."


def test_tokens_are_stored_only_as_hashes():
    users.create_user("alice")
    token, info = users.create_token("alice", label="laptop")
    assert token.startswith("sjh_") and len(token) > 40
    with get_session() as session:
        row = session.get(db.ApiToken, info.id)
        assert row.token_hash == users.hash_token(token) and token not in row.token_hash
    assert users.authenticate(token) == users.get_user("alice").id
    assert users.authenticate(token + "x") is None
    assert users.authenticate("") is None


def test_revoke_disable_and_enable():
    uid = users.create_user("alice").id
    token, info = users.create_token("alice")
    users.set_disabled("alice", True)
    assert users.authenticate(token) is None
    users.set_disabled("alice", False)
    assert users.authenticate(token) == uid
    users.revoke_token(info.id)
    assert users.authenticate(token) is None


def test_user_names_are_validated_and_unique():
    users.create_user("Alice")
    assert users.get_user("alice").name == "alice"
    with pytest.raises(users.UserError):
        users.create_user("alice")
    with pytest.raises(users.UserError):
        users.create_user("../etc")


def test_delete_user_removes_jobs_tokens_and_cvs():
    from swissjobhunter import cv
    from swissjobhunter.scrapers.base import ScrapedJob

    alice = users.create_user("alice").id
    bob = users.create_user("bob").id
    for uid in (alice, bob):
        db.upsert_scraped_job(ScrapedJob("Dev", "Acme", "Zürich", "", "https://x/1", "jobs.ch"), uid)
        cv.save_cv(uid, CV_TEXT)
    users.create_token("alice")

    assert users.delete_user("alice") == {"jobs": 1, "tokens": 1}
    assert not settings.user_dir(alice).exists()
    with get_session() as session:
        assert session.query(Job).filter(Job.user_id == bob).count() == 1  # Bob untouched
    assert cv.list_cvs(bob)


def test_admin_cli_round_trip(capsys):
    assert admin.main(["user", "add", "alice", "--label", "laptop"]) == 0
    out = capsys.readouterr().out
    token = next(line.strip() for line in out.splitlines() if line.strip().startswith("sjh_"))
    assert users.authenticate(token) is not None

    assert admin.main(["user", "list"]) == 0
    assert "alice" in capsys.readouterr().out
    assert admin.main(["token", "list"]) == 0
    listing = capsys.readouterr().out
    assert token not in listing and token[:10] in listing  # prefix only

    token_id = users.list_tokens("alice")[0].id
    assert admin.main(["token", "revoke", str(token_id)]) == 0
    assert users.authenticate(token) is None

    assert admin.main(["user", "rename", "alice", "alice2"]) == 0
    assert admin.main(["user", "delete", "alice2"]) == 2   # needs --yes
    assert admin.main(["user", "delete", "alice2", "--yes"]) == 0
    assert admin.main(["user", "disable", "nobody"]) == 1


def _old_single_user_db(path):
    """The schema the single-user server (main) creates, with one job in it."""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, dedup_hash VARCHAR(64) NOT NULL,
            title VARCHAR(300) NOT NULL, company VARCHAR(300) NOT NULL,
            location VARCHAR(200) NOT NULL, description TEXT NOT NULL, url VARCHAR(1000) NOT NULL,
            source VARCHAR(100) NOT NULL, source_job_id VARCHAR(300), salary_raw VARCHAR(200),
            employment_type VARCHAR(100), posted_at DATETIME, search_keyword VARCHAR(200),
            status VARCHAR(20) NOT NULL, keyword_score FLOAT, keyword_notes TEXT, fit_score FLOAT,
            fit_notes TEXT, scored_cv VARCHAR(100), details_fetched_at DATETIME,
            first_seen_at DATETIME NOT NULL, last_seen_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL);
        CREATE UNIQUE INDEX ix_jobs_dedup_hash ON jobs (dedup_hash);
        CREATE INDEX ix_jobs_source ON jobs (source);
        CREATE INDEX ix_jobs_status ON jobs (status);
        CREATE INDEX ix_jobs_status_posted ON jobs (status, posted_at);
        INSERT INTO jobs (dedup_hash, title, company, location, description, url, source, status,
                          fit_notes, first_seen_at, last_seen_at, updated_at)
        VALUES ('h1', 'Data Engineer', 'Acme', 'Zürich', '', 'https://x/1', 'jobs.ch', 'applied',
                'my notes', '2026-12-01', '2026-12-01', '2026-12-01');
    """)
    conn.commit()
    conn.close()


def test_single_user_data_is_migrated_to_the_legacy_owner(isolated_data, monkeypatch):
    path = isolated_data / "old.db"
    _old_single_user_db(path)
    (isolated_data / "cvs").mkdir()
    (isolated_data / "cvs" / "default.txt").write_text(CV_TEXT, encoding="utf-8")
    monkeypatch.setattr(settings, "legacy_owner", "alice")

    db.init_db(f"sqlite:///{path}")
    db.init_db(f"sqlite:///{path}")  # a second start changes nothing

    owner = users.get_user("alice")
    with get_session() as session:
        job = session.query(Job).one()
        assert (job.user_id, job.status, job.fit_notes) == (owner.id, "applied", "my notes")
    assert (settings.cv_dir(owner.id) / "default.txt").read_text(encoding="utf-8") == CV_TEXT
    assert not (isolated_data / "cvs" / "default.txt").exists()

    # dedup is now per user: another user can hold the same vacancy.
    from swissjobhunter.scrapers.base import ScrapedJob
    other = users.create_user("bob").id
    scraped = ScrapedJob("Data Engineer", "Acme", "Zürich", "", "https://x/1", "jobs.ch")
    with get_session() as session:
        session.query(Job).update({Job.dedup_hash: db.make_dedup_hash("Data Engineer", "Acme", "Zürich")})
    assert db.upsert_scraped_job(scraped, owner.id)[1] is False
    assert db.upsert_scraped_job(scraped, other)[1] is True


def test_users_table_from_before_the_terms_gets_the_new_columns(isolated_data):
    import sqlite3

    path = isolated_data / "users-v1.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL UNIQUE,
                            created_at DATETIME, disabled_at DATETIME);
        INSERT INTO users (name, created_at) VALUES ('alice', '2026-12-01');
    """)
    conn.commit()
    conn.close()

    db.init_db(f"sqlite:///{path}")
    db.init_db(f"sqlite:///{path}")  # a second start changes nothing

    alice = users.get_user("alice")
    assert alice is not None and alice.terms_version is None
