"""What the user is told about the configured MCP servers."""

from __future__ import annotations

import pytest

from kokua.core.server_status import settled_alert, status_lines
from kokua.mcp.startup import ServerState, ServerStatus


def _status(state: ServerState, *, source: str = "https://svc/mcp", **fields) -> ServerStatus:
    return ServerStatus("stocks", source, state, **fields)


@pytest.mark.parametrize(
    ("status", "late_resident", "expected"),
    [
        (
            _status(ServerState.FAILED, reason="Name not known"),
            False,
            "The MCP server 'stocks' could not connect: Name not known. The rest of Kokua works without it. "
            "Fix it and reload, or ask the assistant to remove it.",
        ),
        (
            _status(ServerState.FAILED, source="npx stocks", command=True, reason="No such file."),
            False,
            "The MCP server 'stocks' could not connect: No such file. The rest of Kokua works without it. "
            "Fix it in config.toml and reload.",
        ),
        (
            _status(ServerState.CONNECTED, signed_in=True),
            True,
            "Signed in. The MCP server 'stocks' is connected.",
        ),
        (
            _status(ServerState.CONNECTED),
            True,
            "The MCP server 'stocks' is connected. The assistant loads it when it needs it.",
        ),
        (_status(ServerState.CONNECTED), False, None),
    ],
)
def test_the_alert_for_how_a_connect_ended(status, late_resident, expected):
    assert settled_alert(status, late_resident=late_resident) == expected


def test_status_lines_words_each_state():
    statuses = [
        _status(ServerState.CONNECTING),
        _status(ServerState.SIGNING_IN),
        _status(ServerState.CONNECTED),
        _status(ServerState.FAILED, reason="Name not known"),
        _status(ServerState.REMOVED),
    ]

    assert status_lines(statuses) == [
        "stocks connecting",
        "stocks waiting for a sign-in",
        "stocks connected",
        "stocks failed (Name not known)",
        "stocks removed",
    ]
