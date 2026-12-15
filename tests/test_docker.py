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


def test_compose_pulls_the_published_image():
    compose = _read("docker-compose.yml")
    assert "image: ${SJH_IMAGE:-ghcr.io/ppoinha/swissjobhunter-mcp:latest}" in compose
    assert "build:" not in compose
    assert "MCP_TRANSPORT: streamable-http" in compose


def test_compose_publishes_on_localhost_unless_told_otherwise():
    """Reaching the server from the network must be an explicit MCP_BIND=0.0.0.0."""
    assert '"${MCP_BIND:-127.0.0.1}:${MCP_PUBLISHED_PORT:-8000}:8000"' in _read("docker-compose.yml")


def test_publish_workflow_builds_amd64_and_arm64_natively():
    import yaml

    workflow = yaml.safe_load(_read(".github/workflows/docker-publish.yml"))
    on = workflow[True]  # YAML 1.1 reads the `on:` key as True
    # main → :latest; the multi-user branch → :multiuser (deploy/vps).
    assert on["push"]["branches"] == ["main", "claude/project-thread-neuc4u"]
    assert "v*" in on["push"]["tags"]
    build = workflow["jobs"]["build"]
    assert {(m["arch"], m["runner"]) for m in build["strategy"]["matrix"]["include"]} == {
        ("amd64", "ubuntu-latest"), ("arm64", "ubuntu-24.04-arm")}
    assert "'latest'" in build["env"]["TAG"] and "'multiuser'" in build["env"]["TAG"]
    step = next(s["run"] for s in build["steps"] if s.get("name", "").startswith("Build and push"))
    assert "--platform linux/${{ matrix.arch }}" in step and "--push" in step
    publish = workflow["jobs"]["publish"]
    assert publish["needs"] == "build"
    join = next(s["run"] for s in publish["steps"] if "imagetools create" in s.get("run", ""))
    assert "-amd64" in join and "-arm64" in join


def _ci_run_commands() -> list[str]:
    """Run commands of the CI and image-publish workflows."""
    import yaml

    commands = []
    for name in ("ci.yml", "docker-publish.yml"):
        workflow = yaml.safe_load(_read(f".github/workflows/{name}"))
        commands += [step["run"] for job in workflow["jobs"].values()
                     for step in job["steps"] if "run" in step]
    return commands


@pytest.mark.parametrize("bash_only", ["$PWD", "$IMAGE", "||", "&&", "<<", "\\\n", "$("])
def test_ci_steps_run_under_powershell_and_bash(bash_only):
    """
    The self-hosted runner may be Windows (PowerShell 5.1) or Linux/macOS
    (bash): each step must be one plain command using ${{ }} expressions only.
    """
    for command in _ci_run_commands():
        assert "\n" not in command.strip(), f"multi-line step: {command!r}"
        assert bash_only not in command, f"{bash_only!r} is not portable: {command!r}"


def test_ci_scripts_keep_lf_line_endings():
    assert "eol=lf" in _read(".gitattributes")
    assert b"\r\n" not in (ROOT / "ci" / "test.sh").read_bytes()


def test_vps_compose_publishes_no_port_and_matches_the_caddy_upstream():
    override = _read("deploy/vps/docker-compose.yml")
    caddy = _read("deploy/vps/Caddyfile.example")
    assert "ports:" not in override
    assert "ghcr.io/ppoinha/swissjobhunter-mcp:multiuser" in override
    assert "container_name: swissjobhunter-mcp" in override
    assert "reverse_proxy swissjobhunter-mcp:8000" in caddy
    assert "external: true" in override
    # SSE replies must not be buffered by compression.
    assert "flush_interval -1" in caddy
    assert not any(ln.strip().startswith("encode") for ln in caddy.splitlines())


def test_admin_cli_is_installed_in_the_image():
    scripts = tomllib.loads(_read("pyproject.toml"))["project"]["scripts"]
    assert scripts["swissjobhunter-admin"] == "swissjobhunter.admin:main"
