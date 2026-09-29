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
    # Shared secret for streamable-http: clients must send
    # "Authorization: Bearer <token>". Set it whenever the port is reachable
    # from other machines. Empty = no authentication.
    mcp_auth_token: str = ""
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @property
    def cv_dir(self) -> Path:
        return self.data_dir / "cvs"

    @property
    def resolved_database_url(self) -> str:
        # Not "jobs.db": that name holds the pre-MCP web app's (incompatible) schema.
        return self.database_url or f"sqlite:///{self.data_dir / 'swissjobhunter.db'}"


# Singleton — import this everywhere
settings = Settings()
