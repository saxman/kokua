"""What startup and tool loading do about an MCP server that is not connected yet.

The connecting itself is :class:`kokua.mcp.startup.ServerConnector`, which knows no agents. This module holds
what depends on them: which servers are worth waiting for before the first agent is built, and what an agent
gets in place of one that has not answered.
"""

from __future__ import annotations

from typing import Iterable

from kokua.config import AssistantConfig
from kokua.mcp.servers import connection_for
from kokua.registry.registry import ToolsetRegistry, with_on_demand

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
