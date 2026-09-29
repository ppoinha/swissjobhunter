"""
Entry point: `swissjobhunter-mcp` or `python -m swissjobhunter`.

The transport comes from MCP_TRANSPORT: "stdio" (default — the client launches
this process, e.g. via `docker run -i`) or "streamable-http" (serves
http://MCP_HOST:MCP_PORT/mcp).
"""
from __future__ import annotations

import logging
import sys

from .config import settings
from .db import init_db


def main() -> None:
    # stdout carries the MCP protocol on the stdio transport, so all logging
    # must go to stderr.
    logging.basicConfig(
        stream=sys.stderr,
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if settings.log_level != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request otherwise
    init_db()

    from .server import mcp

    if settings.mcp_transport == "streamable-http":
        mcp.run("streamable-http", host=settings.mcp_host, port=settings.mcp_port)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
