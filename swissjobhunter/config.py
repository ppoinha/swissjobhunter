"""
Central configuration — loaded from environment variables (and an optional .env).

Every setting can be overridden with an upper-case environment variable of the
same name, e.g. `SCRAPER_DELAY_MIN=2`. See `.env.example` for the full list.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Storage ────────────────────────────────────────────────────────────────
    # Everything the server persists lives here: the SQLite job database and
    # the saved CVs (DATA_DIR/cvs). Mount it as a volume in Docker.
    data_dir: Path = Path("./data")
    # Override to use another SQLAlchemy URL. Empty → sqlite in DATA_DIR.
    database_url: str = ""

    # ── Search defaults ────────────────────────────────────────────────────────
    default_location: str = "Zürich"
    # Hard ceiling on pages per source, whatever a tool call asks for.
    scraper_max_pages: int = 10
    # Wall-clock budget for one search_jobs / fetch call. Sources still running
    # when it runs out are stopped; jobs they already returned are kept. Keep it
    # below your MCP client's tool-call timeout.
    search_time_budget_seconds: int = 50

    # ── Scraper politeness ─────────────────────────────────────────────────────
    scraper_delay_min: float = 1.5
    scraper_delay_max: float = 4.0
    playwright_headless: bool = True

    # ── LinkedIn ───────────────────────────────────────────────────────────────
    # Optional value of the `li_at` cookie from a logged-in browser session.
    # Leave empty to use the public guest search.
    linkedin_cookie: str = ""

    # ── MCP transport ──────────────────────────────────────────────────────────
    # "stdio" for Claude Desktop / Claude Code launching the container directly,
    # "streamable-http" to serve MCP over HTTP at http://MCP_HOST:MCP_PORT/mcp.
    mcp_transport: Literal["stdio", "streamable-http"] = "stdio"
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8000
    # streamable-http always requires "Authorization: Bearer <token>": a
    # per-user token from `swissjobhunter-admin token create <user>`, or this
    # optional legacy shared token, which acts as MCP_USER.
    mcp_auth_token: str = ""
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # ── OAuth sign-in (HTTP mode) ─────────────────────────────────────────────
    # The server's public base URL, e.g. https://jobs.example.com. Set → the
    # server is also an OAuth 2.1 authorization server, so Claude's "Add custom
    # connector" dialog (Desktop, web, mobile) can sign users in with an invite
    # code. Empty → only bearer tokens (sjh_…) are accepted.
    public_url: str = ""
    invite_ttl_days: int = 7
    oauth_access_token_ttl_seconds: int = 3600
    oauth_refresh_token_ttl_days: int = 90

    # ── Terms of use and privacy notice (needs PUBLIC_URL) ─────────────────────
    # Users must accept them on the sign-in page. Raise TERMS_VERSION after
    # changing the texts: everyone is asked to accept again. Empty = no terms.
    terms_version: str = "1"
    # Filled into the templates (swissjobhunter/legal_texts/*.html), so the texts
    # carry the operator's details without them being in the repository.
    operator_name: str = "[operator name]"
    operator_contact: str = "[contact e-mail]"
    operator_jurisdiction: str = "Switzerland"
    # A folder with your own terms.html / privacy.html (same placeholders),
    # e.g. /data/legal. Empty = the bundled templates.
    legal_dir: str = ""

    # ── Users ──────────────────────────────────────────────────────────────────
    # stdio mode has no tokens: every call acts as this user (created on first
    # use). In HTTP mode the user comes from the bearer token instead.
    mcp_user: str = "default"
    # Upgrading from the single-user server: existing jobs and CVs are given to
    # this user on first start. Rename it later with `swissjobhunter-admin`.
    legacy_owner: str = "default"

    @property
    def legacy_cv_dir(self) -> Path:
        """Where the single-user server kept CVs (migrated into users/<id>/cvs)."""
        return self.data_dir / "cvs"

    def user_dir(self, user_id: int) -> Path:
        return self.data_dir / "users" / str(int(user_id))

    def cv_dir(self, user_id: int) -> Path:
        return self.user_dir(user_id) / "cvs"

    @property
    def resolved_database_url(self) -> str:
        # Not "jobs.db": that name holds the pre-MCP web app's (incompatible) schema.
        return self.database_url or f"sqlite:///{self.data_dir / 'swissjobhunter.db'}"


# Singleton — import this everywhere
settings = Settings()
