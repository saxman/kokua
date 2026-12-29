"""What startup and tool loading do about an MCP server that is not connected yet.

The connecting itself is :class:`kokua.mcp.startup.ServerConnector`, which knows no agents. This module holds
what depends on them: which servers are worth waiting for before the first agent is built, and what an agent
gets in place of one that has not answered.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Optional

from kokua.config import AssistantConfig
from kokua.mcp.servers import connection_for
from kokua.mcp.startup import ServerState, ServerStatus
from kokua.registry.registry import ToolsetRegistry, with_on_demand

if TYPE_CHECKING:
    from kokua.registry.context import LiveState

#: How long building the first agent waits for the servers it would hold. A healthy handshake takes well
#: under a second or two, and past that the page and the prompt are worth more than the server's tools.
STARTUP_WAIT_SECONDS = 5.0

#: How long a tool load waits for a server still connecting. Longer than startup's, since here one call
#: waits and nothing else does.
LOAD_WAIT_SECONDS = 10.0


def servers_to_await(config: AssistantConfig, registry: ToolsetRegistry, messages: list[dict]) -> tuple[str, ...]:
    """The servers whose tools the first agent should be built with, in config order.

    Those some agent holds from its first turn, and those the open conversation had already loaded, which
    building its agent restores. The rest load on demand and are worth no wait.
    """
    # Late for the cycle `Assistant.create` documents.
    from kokua.core.agents import resident_servers
    from kokua.core.build import loaded_toolsets_in

    wanted = resident_servers(config, registry) | set(loaded_toolsets_in(messages))
    return tuple(server.name for server in config.mcp_servers if server.name in wanted)


def defer_absent_servers(config: AssistantConfig, registry: ToolsetRegistry, connections: Iterable) -> ToolsetRegistry:
    """``registry`` with each resident server that is not connected made a toolset to load on demand.

    Built as resident, an absent server contributes no tools for the rest of the session, and an approval
    entry naming it gates nothing, which startup refuses. Deferred, it loads whenever it connects, and its
    entry resolves on that load.
    """
    from kokua.core.agents import resident_servers

    resident = resident_servers(config, registry)
    absent = [s.name for s in config.mcp_servers if s.name in resident and connection_for(s, connections) is None]
    return with_on_demand(registry, absent) if absent else registry


class ServerNotReady(ConnectionError):
    """A configured MCP server has no live connection to build from. The message is written for the model.

    ``status`` is what its connector knew, or None where nothing is connecting it.
    """

    def __init__(self, message: str, status: Optional[ServerStatus]):
        super().__init__(message)
        self.status = status

    @property
    def alerts_user(self) -> bool:
        """Whether a load refused for this is news to the user. A server still connecting is not a failure,
        a sign-in already has a card, and a removed server was removed at their request."""
        return self.status is None or self.status.state in (ServerState.FAILED, ServerState.CONNECTED)


def server_refusal(state: LiveState, name: str, *, wait: float = 0.0) -> Optional[ServerNotReady]:
    """Why the toolset ``name`` cannot be built yet, or None when it is no server or is connected.

    ``wait`` gives a server still connecting that many seconds to arrive, and may be used only off the
    event loop, which the connect it waits for runs on.
    """
    server = next((server for server in state.config.mcp_servers if server.name == name), None)
    if server is None or connection_for(server, state.connections) is not None:
        return None
    status = state.servers.status(name) if state.servers is not None else None
    if wait and status is not None and status.state is ServerState.CONNECTING:
        status = state.servers.wait_in_thread(name, wait)
        if connection_for(server, state.connections) is not None:
            return None
    return ServerNotReady(f"the MCP server {name!r} ({server.source}) {_refusal(status)}", status)


def _refusal(status: Optional[ServerStatus]) -> str:
    match status.state if status is not None else None:
        case ServerState.CONNECTING:
            return "is still connecting. Carry on without it, or try again shortly."
        case ServerState.SIGNING_IN:
            return (
                "is waiting for the user to approve a sign-in. Ask them to use the authorization link, then try again."
            )
        case ServerState.FAILED:
            return f"could not connect: {status.reason.rstrip('.')}. Trying again will not help until that is fixed."
        case ServerState.REMOVED:
            return "was disconnected this session. Adding it again with add_mcp_server brings it back."
        case _:
            return "is not connected"


def settled_alert(status: ServerStatus, *, late_resident: bool) -> Optional[str]:
    """What to tell the user once a server's connect has ended, or None when it ended as expected.

    ``late_resident`` says the agent was to hold this server from its first turn and was built without it.
    """
    if status.state is ServerState.FAILED:
        fix = (
            "Fix it in config.toml and reload."
            if status.command
            else "Fix it and reload, or ask the assistant to remove it."
        )
        reason = status.reason.rstrip(".")
        return f"The MCP server {status.name!r} could not connect: {reason}. The rest of Kokua works without it. {fix}"
    if status.state is not ServerState.CONNECTED:
        return None
    if status.signed_in:
        return f"Signed in. The MCP server {status.name!r} is connected."
    if late_resident:
        return f"The MCP server {status.name!r} is connected. The assistant loads it when it needs it."
    return None


_STATE_WORDS = {ServerState.SIGNING_IN: "waiting for a sign-in"}


def status_lines(statuses: Iterable[ServerStatus]) -> list[str]:
    """Each server and what it is doing, for the ``/diag`` report."""
    return [
        f"{status.name} {_STATE_WORDS.get(status.state, status.state.value)}"
        + (f" ({status.reason})" if status.reason else "")
        for status in statuses
    ]
