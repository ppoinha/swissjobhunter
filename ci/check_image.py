"""
CI: smoke-test the built image from inside it.

1. An MCP client launches the server's entry point over stdio and checks the
   tools it advertises.
2. The bundled Chromium starts (needed by the JavaScript-rendered boards).
"""
from __future__ import annotations

import asyncio
import os
import platform

from mcp import Client, StdioServerParameters
from playwright.async_api import async_playwright

EXPECTED_TOOLS = {"search_jobs", "query_jobs", "get_job_details", "match_jobs_to_cv", "save_cv"}


async def main() -> None:
    # The SDK starts servers with a minimal environment; pass the image's
    # (DATA_DIR=/data etc.) through.
    server = StdioServerParameters(command="swissjobhunter-mcp", env=dict(os.environ))
    async with Client(server) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
    missing = EXPECTED_TOOLS - tools
    assert not missing, f"server is missing tools: {missing}"
    print(f"[{platform.machine()}] MCP handshake OK, tools: {sorted(tools)}")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        print(f"[{platform.machine()}] Chromium {browser.version} starts")
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
