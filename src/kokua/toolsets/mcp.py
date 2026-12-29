"""The ``mcp`` toolset: ``add_mcp_server`` / ``remove_mcp_server`` over ``kokua.mcp.servers``.

The connection machinery is in ``mcp/servers.py``; everything here is what the model reads. That split
matters most for the docstrings below, which are long because they are load-bearing: both tools have to
tell the model exactly how far a runtime change reaches, or it promises the user a capability it will
not have this session.

Two separate things bound when a change takes effect. Distinguish the cases, because only one of them
is reachable in-process:

* **A server already declared in ``[[mcp.server]]`` at startup** (possibly unreachable then, or removed
  earlier this session) has a name in the toolset registry, so an agent's ``available`` may already
  reference it, and an ``available = "all"`` agent already holds it. An agent that defers it, as every
  agent does one that was not connected when the assistant started, loads it from the next ``load_tools``.
  An agent already holding its tools, as resident or from an earlier load, keeps those callables, which
  are dead once it is disconnected. A change reaches that agent's *workers* on their next spawn, through
  ``refresh_workers``, and the agent itself when it is rebuilt (a new conversation, an LRU eviction, a
  reload or restart).
* **A genuinely new server reaches nothing at all until a restart,** and then only an agent that
  declares ``available = "all"`` holds it without being told its name; a list agent needs a human to
  name it too. ``build_registry`` runs once, in ``Assistant.create``, over ``config.mcp_servers`` as
  loaded at startup, and the one mid-session refresh (``core.build.refresh_skills``) re-reads skills
  only, so a new server's name is not a key in it. An ``[agents.*]`` edit *may* name the server, because
  ``update_config``'s dry run rereads the file and so sees the ``[[mcp.server]]`` entry written here, but
  that declaration resolves against no live registry either: it, too, is for the next start.
  ``add_mcp_server`` therefore persists the server for the *next* start and connects it for nothing
  else. This is the dominant flow, and both tool results say so.

One consequence worth knowing for a config where a live agent declares a server directly: it holds
callables from the connection it was built with, so a disconnect leaves that agent with stale ones until
it is rebuilt.
"""

from __future__ import annotations

import logging
from typing import Callable, Collection, Optional

from aimu.tools import tool

from kokua.config import store as config_store
from kokua.config.file import ConfigError
from kokua.config.schema import AssistantConfig
from kokua.mcp import servers
from kokua.mcp.servers import (
    AlreadyConnected,
    AlreadyConnecting,
    BearerTokenRequired,
    ConnectFailed,
    NotConnected,
    SignInPending,
)
from kokua.mcp.startup import ServerConnector, ServerState
from kokua.registry.registry import Toolset, claimed_names

logger = logging.getLogger(__name__)

# The toolset registry is built once, in Assistant.create, so a server that was not a [[mcp.server]] entry
# at startup has no name in it, and only a restart makes it referable. One that was has a name already.
_REACH_CONFIGURED = (
    "An agent that lists this server in available can now load it with load_tools. An agent that already held "
    "its tools before it was disconnected still has the old ones, which no longer work: it needs a new "
    "conversation or a reload."
)
_REACH_NEW = (
    "Nothing can use them this session, and you cannot call these yourself: after Kokua restarts, an agent "
    'declaring available = "all" can, and any other agent once the user names the server in its available '
    "list."
)
# A bearer-token server is never written to config.toml, so a restart drops it, and a server new to this
# session has no name in the registry, so nothing can name it.
_REACH_SESSION_ONLY = (
    "You cannot call these yourself, and no agent can name a server added at runtime, so nothing can use "
    "it. The connection lasts this session only, and its token is not saved, so no restart brings it back."
)
_KEEP_BEARER = (
    " To keep it, the user adds an [[mcp.server]] entry with url, name and token_env (the name of an "
    "environment variable holding the token), names that server in an agent's available list (or uses an "
    '"all" agent), and restarts Kokua.'
)


def make_mcp_tools(
    for_each_agent,
    connections: list,
    *,
    notify,
    retire_alert,
    oauth,
    config_path,
    refresh_workers: Optional[Callable] = None,
    taken_names: Callable[[], Collection[str]] = lambda: (),
    connector: Optional[ServerConnector] = None,
    config: Optional[AssistantConfig] = None,
) -> list[Callable]:
    """Build the runtime add/remove tools over the live connection list and the agent fan-out.

    ``taken_names`` is asked at each add, since a skill written mid-session joins the registry after this
    was built. ``connector`` and ``config`` say which servers were configured at startup, what each is
    doing, and which settings name it.
    """

    @tool
    async def add_mcp_server(url: str, bearer_token: Optional[str] = None) -> str:
        """Connect to a remote MCP server by URL so its tools can be used.

        An unauthenticated or OAuth connection is remembered and restored the next time the assistant
        starts; a bearer-token one lasts only this session, since its secret is never written to disk.
        Returns the tool names the server exposes and which agents can use them. A server that was already
        declared in config.toml when Kokua started can be loaded with load_tools by an agent that names it
        or declares available = "all", unless that agent already held its tools before a disconnect: then the
        old ones stay, broken, until a new conversation or a reload. A server new to this session is usable only after a restart, and
        only if it was remembered (see above): by an agent declaring available = "all" or one the user
        edits config.toml to name. Do not promise to use a new server in this conversation.

        Authentication is handled for you: just pass the URL. If the server is unprotected it
        connects directly. If it requires OAuth, you post an authorization link into the chat and
        open a browser window for the user to approve; once they do, the connection completes and
        the token is saved for future sessions. Do not claim you cannot authenticate or that this
        is impossible from here, that flow is built in. Pass bearer_token only when the user gives
        you a static token to use instead of the OAuth flow.

        Some servers require authentication but do not support the automatic OAuth flow. When that
        happens this returns a message asking for a bearer token: relay it, ask the user for a
        token, then call this tool again with that bearer_token.

        When a server is recorded, its name is derived from the URL, but that name reaches an
        agent declaring available = "all" at the next restart, if the server was remembered, and any other
        agent only once a human adds it to that agent's available list in config.toml's [agents.*.tools]
        table AND restarts Kokua: that section is locked by default and is read only at startup, so this
        tool cannot grant a named agent the capability it just connected.
        """
        try:
            result = await servers.add_server(
                connections,
                url,
                bearer_token=bearer_token,
                notify=notify,
                retire_alert=retire_alert,
                oauth=oauth,
                config_path=config_path,
                for_each_agent=for_each_agent,
                refresh_workers=refresh_workers,
                taken_names=taken_names(),
                connector=connector,
            )
        except AlreadyConnected:
            return f"Already connected to {url}. Use remove_mcp_server first if you need to reconnect it."
        except AlreadyConnecting as exc:
            if exc.status.state is ServerState.SIGNING_IN:
                return f"{url} is waiting for the user to approve its sign-in."
            return f"{url} is already connecting."
        except SignInPending as exc:
            return (
                f"Another server, {exc.url}, is waiting for the user to approve a sign-in, and only one can run "
                "at a time. Ask them to finish that one, then add this again."
            )
        except BearerTokenRequired as exc:
            return str(exc)
        except ConnectFailed as exc:
            return f"Failed to connect to MCP server {url!r}: {exc}"
        names = ", ".join(result.tool_names) if result.tool_names else "(no new tools)"
        # A tool result, so it says what the model can do next, not why.
        if result.configured:
            reach = _REACH_CONFIGURED
            if not result.persisted:
                reach += " The token is not saved, so this connection lasts this session only."
        else:
            reach = _REACH_NEW if result.persisted else _REACH_SESSION_ONLY + _KEEP_BEARER
        return f"Connected to {url}. Its tools: {names}. {reach}"

    def _still_named(url: str) -> str:
        """The settings that would stop the next start, now that the entry they name is gone."""
        if connector is None or config is None:
            return ""
        named = [
            setting for status in connector.statuses_at(url) for setting in servers.references_to(config, status.name)
        ]
        settings = list(dict.fromkeys(named))
        if not settings:
            return ""
        return (
            f" config.toml still names it in {', '.join(settings)}. Tell the user to take it out there, because "
            "Kokua will not start while it is named."
        )

    @tool
    async def remove_mcp_server(url: str) -> str:
        """Disconnect a remote MCP server and stop offering its tools, or forget one that failed to connect.

        Closes the connection and forgets the server, so it is not reconnected on the next restart.
        If the result says config.toml still names it, tell the user which settings to edit. A sub-agent
        spawned from then on will not have its tools. Pass the same URL used to add it.
        """
        try:
            result = await servers.remove_server(
                connections,
                url,
                config_path=config_path,
                for_each_agent=for_each_agent,
                refresh_workers=refresh_workers,
                connector=connector,
            )
        except NotConnected:
            return f"No MCP server is connected at {url!r}."
        if not result.was_connected:
            return f"Forgot {url}. It was not connected, so no tools were lost.{_still_named(url)}"
        names = ", ".join(result.freed_tool_names) if result.freed_tool_names else "(none)"
        # The mirror of the connect message, and wrong in the same way if it claimed the tools are gone
        # now: a live agent's tool list is not rewritten either, so the change shows up in the next
        # sub-agent spawned rather than immediately.
        gone = "A sub-agent you spawn from now on will not have them."
        return f"Disconnected {url}. Tools no longer provided: {names}. {gone}{_still_named(url)}"

    return [add_mcp_server, remove_mcp_server]


def _build(ctx) -> list:
    """Wire the MCP management tools to the live connection list and the agent fan-out.

    ``refresh_workers`` comes off the context rather than being imported: it lives in ``core.build``,
    which imports this module, so a direct import would be circular.
    """
    return make_mcp_tools(
        ctx.state.for_each_agent,
        ctx.state.connections,
        notify=ctx.state.notify,
        retire_alert=ctx.state.retire_alert,
        oauth=ctx.state.oauth,
        config_path=ctx.config.config_path,
        refresh_workers=ctx.state.refresh_workers,
        taken_names=lambda: claimed_names(ctx.state.registry) | _persisted_collection_claims(ctx.config.config_path),
        connector=ctx.state.servers,
        config=ctx.config,
    )


def _persisted_collection_claims(config_path) -> set[str]:
    """Names of collections on file, which a server name must avoid though the registry has not seen them.

    An unreadable file claims nothing here: the write that follows refuses it with its own error.
    """
    try:
        return config_store.collection_claims(config_path)
    except ConfigError, OSError, ValueError:
        return set()


TOOLSET = Toolset(
    name="mcp",
    description="Connect and disconnect remote MCP servers at runtime.",
    build=_build,
    cross_cutting=True,
)
