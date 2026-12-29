"""MCP servers, remote and local: connecting them, authenticating them, and adding them at runtime.

The agent tools that drive this live in ``kokua.toolsets.mcp``; nothing here formats a sentence.
"""

from .auth import OAuthSettings, build_chat_oauth
from .servers import (
    AlreadyConnected,
    BearerTokenRequired,
    ConnectFailed,
    NotConnected,
    ServerAdded,
    ServerConnection,
    ServerRemoved,
    add_server,
    attach_server,
    connect_command,
    connect_mcp,
    connection_for,
    reconnect_mcp_servers,
    remove_server,
)
from .startup import ServerConnector, ServerState, ServerStatus

__all__ = [
    "ServerConnection",
    "ServerAdded",
    "ServerRemoved",
    "BearerTokenRequired",
    "AlreadyConnected",
    "NotConnected",
    "ConnectFailed",
    "connect_mcp",
    "connect_command",
    "connection_for",
    "attach_server",
    "add_server",
    "remove_server",
    "reconnect_mcp_servers",
    "ServerConnector",
    "ServerState",
    "ServerStatus",
    "OAuthSettings",
    "build_chat_oauth",
]
