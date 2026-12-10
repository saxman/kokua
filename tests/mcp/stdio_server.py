"""A one-tool MCP server over stdio, launched as a child process by the command-server round trip.

Before serving, it writes its pid and the value of ``KOKUA_TEST_MCP_VALUE`` to the path given as its first
argument, so the test can check that a named variable was passed through and that the process exits when
its client closes.
"""

import os
import sys
from pathlib import Path

from fastmcp import FastMCP

server = FastMCP("kokua-test")


@server.tool
def echo(text: str) -> str:
    return text


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(f"{os.getpid()}\n{os.environ.get('KOKUA_TEST_MCP_VALUE', '')}", encoding="utf-8")
    server.run(show_banner=False)
