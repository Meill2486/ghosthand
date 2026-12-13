"""Start the Ghosthand MCP server over stdio."""

import logging
import os
import sys

import asyncssh

from ghosthand.mcp_server import create_server

if __name__ == "__main__":
    # MCP owns stdout; keep all server and AsyncSSH diagnostics on stderr.
    logging.basicConfig(
        level=(os.environ.get("SSH_MCP_LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    level = logging.getLogger().getEffectiveLevel()
    # Suppress per-channel AsyncSSH INFO chatter unless DEBUG is explicitly requested.
    asyncssh.set_log_level(
        level if level == logging.DEBUG else max(level, logging.WARNING)
    )
    create_server().run(transport="stdio")
