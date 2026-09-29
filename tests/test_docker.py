"""
Static consistency checks for the Docker setup (no Docker daemon needed).

They guard against drift that silently breaks the containerised server: the
stdio entry point, the data volume, the bundled browser, secrets or state
leaking into the image, or the unauthenticated HTTP port being exposed.
"""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _instructions(dockerfile: str) -> list[str]:
    return [ln.strip() for ln in dockerfile.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def test_entrypoint_is_the_console_script():
    scripts = tomllib.loads(_read("pyproject.toml"))["project"]["scripts"]
    assert "swissjobhunter-mcp" in scripts
    assert 'ENTRYPOINT ["swissjobhunter-mcp"]' in _instructions(_read("Dockerfile"))


def test_state_lives_in_the_data_volume():
    dockerfile = _read("Dockerfile")
    assert "DATA_DIR=/data" in dockerfile
    assert 'VOLUME ["/data"]' in dockerfile
    assert "swissjobhunter-data:/data" in _read("docker-compose.yml")


def test_runs_as_non_root_with_bundled_chromium():
    lines = _instructions(_read("Dockerfile"))
    assert any("playwright install --with-deps chromium" in ln for ln in lines)
    assert "USER app" in lines


def test_readme_is_in_the_build_context():
    """pyproject's `readme` must be present or `pip install .` fails in the image."""
    assert tomllib.loads(_read("pyproject.toml"))["project"]["readme"] == "README.md"
    ignored = {ln.strip() for ln in _read(".dockerignore").splitlines()}
    assert "README.md" not in ignored and "*.md" not in ignored


@pytest.mark.parametrize("pattern", [".env", "data/"])
def test_dockerignore_excludes_secrets_and_state(pattern):
    lines = {ln.strip() for ln in _read(".dockerignore").splitlines()}
    assert pattern in lines


def test_http_port_is_published_on_localhost_only():
    """The server has no auth, so compose must not expose it on all interfaces."""
    compose = _read("docker-compose.yml")
    assert '"127.0.0.1:8000:8000"' in compose
    assert "MCP_TRANSPORT: streamable-http" in compose
