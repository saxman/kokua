"""MCP connection management: connect, attach, and the runtime add/remove.

Two kinds of server: remote ones reached by URL, and local commands Kokua launches and talks to over
stdio. Only a remote server can be added at runtime; a command server comes from config.toml alone (see
:class:`~kokua.config.MCPServerConfig` for why).

Split out of the assistant core (which only orchestrates); these functions touch the passed-in
connections list, not `Assistant` state. Lives alongside `auth.py` (the OAuth flow). A runtime-added
server is recorded straight into config.toml's ``[[mcp.server]]`` (via config_store), so config.toml is
the single source of servers to connect at the next startup, which ``startup.py`` does.

Nothing here formats a sentence. ``add_server`` and ``remove_server`` return a result record or raise,
and the ``mcp`` toolset renders what the model reads -- including the long explanation of what a
newly connected server can and cannot reach this session, which is presentation and belongs there.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Collection, Iterable, Optional

from aimu import aio

from kokua.config import AssistantConfig, MCPServerConfig
from kokua.config import store as config_store
from kokua.mcp.auth import Notify, OAuthSettings, RetireAlert, build_chat_oauth, pending_sign_in

if TYPE_CHECKING:
    from kokua.mcp.startup import ServerConnector, ServerStatus

logger = logging.getLogger(__name__)


# Auth modes a server can be reconnected in at boot without a stored secret: unauthenticated, or the
# persisted-token OAuth flow. A bearer-token server is session-only (its secret is never written to
# config.toml); persist that via a hand-authored [[mcp.server]] with a token_env instead.
RECONNECTABLE = ("none", "oauth")

#: Seconds a command server has to answer the MCP handshake. A command that launches but never speaks MCP (a
#: wrong program, or one waiting on stdin) would otherwise read as still connecting for the whole session.
COMMAND_CONNECT_TIMEOUT = 30.0


class BearerTokenRequired(Exception):
    """A server needs authentication that the automatic OAuth flow can't obtain (no dynamic client
    registration), so the user must supply a bearer token. Its message is user-facing and actionable.
    """

    def __init__(self, url: str):
        super().__init__(
            f"The MCP server {url} requires authentication, but its OAuth flow can't complete because "
            "the server does not support automatic client registration. To connect, provide a bearer "
            "token (for example a personal access token from the service) and add the server again with "
            "that token."
        )


def _looks_like_auth_required(exc: BaseException) -> bool:
    """Heuristic: did this connection failure come from an auth challenge (so OAuth should run)?

    Matches the failure text against common auth signals (401/403, an authorization/
    authentication requirement, a WWW-Authenticate / OAuth hint). "authoriz"/"authentic" also
    catch servers that signal the requirement with a 400 + "missing Authorization header"
    instead of a standard 401. Deliberately narrow so a plain unreachable host (DNS, connection
    refused) does not trigger an OAuth attempt.
    """
    text = f"{exc} {getattr(exc, '__cause__', '') or ''}".lower()
    signals = ("401", "403", "authoriz", "authentic", "forbidden", "www-authenticate", "oauth")
    return any(s in text for s in signals)


def _looks_like_registration_unsupported(exc: BaseException) -> bool:
    """Did the OAuth flow fail because the server has no dynamic client registration endpoint?

    fastmcp auto-registers a client (RFC 7591) before the authorization redirect; a server without a
    ``/register`` endpoint fails that step (e.g. "Registration failed: 404"). That means OAuth can't
    proceed and the user must supply a bearer token instead.
    """
    text = f"{exc} {getattr(exc, '__cause__', '') or ''}".lower()
    return "registration" in text


# Applies a per-agent mutation to every live agent. Injected so add/remove fan the change out across
# all conversations instead of touching a single captured agent.
ForEachAgent = Callable[[Callable[[Any], None]], None]

# Serializes the OAuth branch of `connect_mcp` across whatever connects are running concurrently.
# `ChatOAuth`'s callback listener binds one port (`OAuthSettings.callback_port`, pinned deliberately so
# a later process's re-auth presents the same registered redirect_uri it did before), and a socket can
# only be bound once. Two servers each running an interactive OAuth flow at the same time would both
# try to bind it; the second bind fails, and since a connect failure at startup is read as "this server
# is unreachable", a port collision that has nothing to do with either server's
# reachability would be reported as exactly that. The lock costs the overlap
# between two OAuth servers specifically, which is the truth about a port that cannot be shared; a
# bearer-token connect and an unauthenticated probe never touch it, so they still overlap fully, and the
# common shape of one bearer server plus one OAuth server keeps essentially the whole benefit.
#
# The lock is held for the whole `connect(auth=provider)` call, not just an interactive authorization,
# so two OAuth servers with valid cached tokens still serialize their handshakes; fastmcp decides
# inside `connect` whether a token is reusable, and nothing here can tell in advance which kind of
# connect it is about to hold the lock for. When the call this holds the lock for really is interactive,
# the wait is not network time: it is however long the person takes to open the link and approve it, so
# a second OAuth server's own authorization link is not even posted until the first server's flow
# completes, and nothing bounds that wait. A posted link does not hold up startup: see ``kokua.mcp.startup``.
_OAUTH_CONNECT_LOCK = asyncio.Lock()

#: How often an add waiting for that lock looks for a posted sign-in link.
_SIGN_IN_POLL_SECONDS = 0.1


class SignInPending(Exception):
    """Another server's sign-in link is unanswered, so this connect cannot start its own. Carries its url."""

    def __init__(self, url: str):
        super().__init__(url)
        self.url = url


@contextlib.asynccontextmanager
async def _oauth_turn(*, wait_for_sign_in: bool) -> AsyncIterator[None]:
    """Hold the OAuth lock, giving up with :class:`SignInPending` on a person's sign-in if asked to.

    The lock is also held while a saved token is reused, which ends by itself, so being held is not
    reason enough to give up, and a link may be posted at any point during the wait.
    """
    while True:
        if not wait_for_sign_in and (url := pending_sign_in()) is not None:
            raise SignInPending(url)
        try:
            async with asyncio.timeout(None if wait_for_sign_in else _SIGN_IN_POLL_SECONDS):
                await _OAUTH_CONNECT_LOCK.acquire()
            break
        except TimeoutError:
            continue
    try:
        yield
    finally:
        _OAUTH_CONNECT_LOCK.release()


@dataclass
class ServerConnection:
    """A live MCP connection and the tools it contributed (for teardown and removal)."""

    url: Optional[str]  # None for a command server
    client: Any  # aio.MCPClient
    tools: list[str]  # __name__ of each tool this server added to agent.tools
    auth_mode: str  # "none" | "oauth" | "bearer" | "stdio"
    callables: list = field(default_factory=list)  # the tool callables, so a new agent can reattach without re-fetch
    name: Optional[str] = None  # the configured server's name, set at boot; a runtime add has none yet


async def connect_mcp(
    url: str,
    *,
    bearer_token: Optional[str] = None,
    auth_mode: Optional[str] = None,
    notify: Notify,
    retire_alert: RetireAlert,
    oauth: OAuthSettings,
    wait_for_sign_in: bool = True,
) -> tuple[Any, str]:
    """Connect to a remote MCP server, returning ``(client, auth_mode_used)``.

    A ``bearer_token`` always takes precedence. Otherwise the connection tries unauthenticated first
    and falls back to the OAuth flow on an auth challenge, discovering the mode rather than being told
    it: nothing persists a server's auth mode across restarts, so every non-bearer server rediscovers
    it this way on every boot. That costs one rejected request per server per boot and buys having no
    stored mode that can go stale against a server that changed its mind.

    Passing ``auth_mode`` explicitly skips the discovery for a caller that already knows. No caller
    currently does; it exists for one that connects to a server it just probed.

    OAuth persists tokens under ``oauth.storage_dir``, so the usual path through the challenge branch
    below finds a cached token and connects without involving the user at all. ``notify`` posts an
    authorization link only when there is no usable token, which is why its absence from a log is the
    signal that token reuse is working. ``retire_alert`` takes that link back once the flow no longer
    needs it (see :class:`~kokua.mcp.auth.ChatOAuth`).

    One sign-in runs at a time. ``wait_for_sign_in=False`` raises :class:`SignInPending` in place of
    waiting out another server's, for a caller inside a turn, which that wait would hold for minutes.
    """
    if bearer_token:
        return await aio.MCPClient.connect(url=url, auth=bearer_token), "bearer"
    if auth_mode == "oauth":
        async with _oauth_turn(wait_for_sign_in=wait_for_sign_in):
            provider = build_chat_oauth(url, notify=notify, retire_alert=retire_alert, oauth=oauth)
            return await aio.MCPClient.connect(url=url, auth=provider), "oauth"
    if auth_mode == "none":
        return await aio.MCPClient.connect(url=url), "none"
    try:
        return await aio.MCPClient.connect(url=url), "none"
    except Exception as exc:
        if not _looks_like_auth_required(exc):
            raise
        # Deliberately not "starting OAuth flow": this is the routine path for every OAuth server on
        # every boot, and a cached token makes it silent. Wording it as the start of an interactive
        # flow reads like the user is about to be prompted, and sends anyone reading the log after a
        # tool came back empty off hunting a token-persistence bug that isn't there.
        logger.info("MCP server %s rejected an unauthenticated request; trying OAuth credentials.", url)
        async with _oauth_turn(wait_for_sign_in=wait_for_sign_in):
            provider = build_chat_oauth(url, notify=notify, retire_alert=retire_alert, oauth=oauth)
            try:
                return await aio.MCPClient.connect(url=url, auth=provider), "oauth"
            except Exception as oauth_exc:
                if _looks_like_registration_unsupported(oauth_exc):
                    raise BearerTokenRequired(url) from oauth_exc
                raise


async def connect_command(server: MCPServerConfig) -> Any:
    """Launch a command server as a child process and connect to it over stdio.

    A one-server FastMCP config is connected without a name prefix, so the tools keep the names the
    server declares, exactly as a remote server's do.
    """
    stdio = {
        "command": server.command,
        "args": list(server.args),
        "env": _resolve_server_env(server),
        "cwd": server.cwd,
        # FastMCP keeps a stdio child alive across client contexts by default, and aclose() only exits
        # the context, so without this every reload and shutdown would leave the process running.
        "keep_alive": False,
    }
    try:
        return await asyncio.wait_for(
            aio.MCPClient.connect(config={"mcpServers": {server.name: stdio}}), COMMAND_CONNECT_TIMEOUT
        )
    except TimeoutError:
        raise ConnectionError(
            f"{server.source} did not answer the MCP handshake within {COMMAND_CONNECT_TIMEOUT:g} seconds"
        ) from None
    except Exception as exc:
        # AIMU's error message repeats the whole transport config, resolved env values included, and the
        # boot log prints it with its traceback. Re-raise from the underlying cause so a secret passed
        # through `env` never reaches the log file.
        raise ConnectionError(f"{server.source} could not be started: {exc.__cause__ or type(exc).__name__}") from (
            exc.__cause__
        )


def _resolve_server_env(server: MCPServerConfig) -> dict[str, str]:
    """The values of the variables a command server's ``env`` names, read from Kokua's own environment.

    An unset variable is logged and left out rather than failing the server, the same tolerance
    ``resolve_server_token`` gives a missing token. The MCP SDK lays this over its own minimal default
    environment, so the child still gets ``HOME``, ``PATH``, and the like.
    """
    values = {}
    for variable in server.env:
        value = os.environ.get(variable)
        if value is None:
            logger.warning(
                "MCP server %s: environment variable %s is unset; starting it without that variable.",
                server.name,
                variable,
            )
            continue
        values[variable] = value
    return values


def connection_for(server: MCPServerConfig, connections: Iterable) -> Optional[Any]:
    """The live connection for a configured server, or None when it is not connected.

    By name, since two configured servers can share a URL with different credentials. A server added at
    runtime has no name until config.toml gives it one, so an unnamed connection is matched by URL.
    """
    for connection in connections:
        name = getattr(connection, "name", None)
        if name == server.name:
            return connection
        if name is None and server.url is not None and getattr(connection, "url", None) == server.url:
            return connection
    return None


async def attach_server(
    connections: list, url: Optional[str], client: Any, auth_mode: str, *, name: Optional[str] = None
) -> list[str]:
    """Record a connected server and return the names of the tools it makes usable.

    This mounts nothing on any agent; it only records the connection. An agent reaches the server by
    naming it in its ``[agents.<name>.tools].available`` (or declaring ``"all"``), which is resolved when that
    agent (or a sub-agent's spec) is built, so recording the callables here is what lets a later build
    resolve against them without re-fetching. The full tool-name list is returned for the caller's message.
    """
    new_tools = await client.as_tools()
    added_names = [fn.__name__ for fn in new_tools]
    connections.append(
        ServerConnection(
            url=url,
            client=client,
            tools=[fn.__name__ for fn in new_tools],
            auth_mode=auth_mode,
            callables=list(new_tools),
            name=name,
        )
    )
    return added_names


class AlreadyConnected(Exception):
    """This URL is already in the live connection list. Carries the url."""

    def __init__(self, url: str):
        super().__init__(url)
        self.url = url


class AlreadyConnecting(Exception):
    """This URL's own connect at startup has not finished. Carries the url and what it is waiting on."""

    def __init__(self, url: str, status: ServerStatus):
        super().__init__(url)
        self.url = url
        self.status = status


class NotConnected(Exception):
    """No live connection for this URL, nor a configured server there to forget. Carries the url."""

    def __init__(self, url: str):
        super().__init__(url)
        self.url = url


class ConnectFailed(Exception):
    """A connection (or its tool fetch) failed for a reason that is not an auth challenge.

    Its message is the underlying failure's, so a caller can report the cause without unwrapping.
    """

    def __init__(self, url: str, cause: BaseException):
        super().__init__(str(cause))
        self.url = url
        self.cause = cause


@dataclass(frozen=True)
class ServerAdded:
    """The outcome of :func:`add_server`.

    ``persisted`` is False for a bearer-token server, which stays session-only because its secret is
    never written to disk. ``tool_names`` is everything the server exposes, not everything it newly
    makes callable, which is the asymmetry with :class:`ServerRemoved`. ``configured`` says the server was
    in config.toml at startup, so its name is a toolset an agent may already list.
    """

    url: str
    tool_names: list[str]
    auth_mode: str
    persisted: bool
    configured: bool = False


@dataclass(frozen=True)
class ServerRemoved:
    """The outcome of :func:`remove_server`.

    ``freed_tool_names`` excludes any name a still-connected server also provides, since removing this
    one did not actually take those away. ``was_connected`` is False for a server that was only forgotten.
    """

    url: str
    freed_tool_names: list[str]
    was_connected: bool = True


async def add_server(
    connections: list,
    url: str,
    *,
    bearer_token: Optional[str] = None,
    notify: Notify,
    retire_alert: RetireAlert,
    oauth: OAuthSettings,
    config_path: Path,
    for_each_agent: ForEachAgent,
    refresh_workers: Optional[Callable] = None,
    taken_names: Collection[str] = (),
    connector: Optional[ServerConnector] = None,
) -> ServerAdded:
    """Connect a remote MCP server at runtime and record it.

    Nothing is mounted on any live agent: an agent's own tool list was built once, and this only records
    the connection. ``refresh_workers``, fanned out over ``for_each_agent``, rebuilds each agent's
    ``spawn_subagent`` so a worker declaring this server resolves it. A reconnectable server (see
    :data:`RECONNECTABLE`) is written to config.toml so it returns on the next start, under a name clear
    of ``taken_names`` (every name the registry holds), since the next start registers it beside them.

    ``connector`` is what connects the configured servers. One of its own still in progress is left to it.

    Raises :class:`AlreadyConnected`, :class:`AlreadyConnecting`, :class:`SignInPending`,
    :class:`BearerTokenRequired`, or :class:`ConnectFailed`.
    """
    if any(conn.url == url for conn in connections):
        raise AlreadyConnected(url)
    configured = connector.status_for_url(url) if connector is not None else None
    if configured is not None and configured.in_progress:
        raise AlreadyConnecting(url, configured)
    try:
        client, auth_mode = await connect_mcp(
            url,
            bearer_token=bearer_token,
            notify=notify,
            retire_alert=retire_alert,
            oauth=oauth,
            wait_for_sign_in=False,
        )
        name = configured.name if configured is not None else None
        added = await attach_server(connections, url, client, auth_mode, name=name)
    except BearerTokenRequired, SignInPending:
        raise
    except Exception as exc:
        raise ConnectFailed(url, exc) from exc
    if configured is not None:
        await connector.record_connected(configured.name)
    if refresh_workers is not None:
        for_each_agent(refresh_workers)  # rebuild spawn_subagent so a worker declaring it resolves it
    persisted = auth_mode in RECONNECTABLE
    if persisted:
        config_store.add_mcp_server(config_path, url, name=name, taken=taken_names)
    return ServerAdded(
        url=url,
        tool_names=added,
        auth_mode=auth_mode,
        persisted=persisted,
        configured=configured is not None,
    )


async def remove_server(
    connections: list,
    url: str,
    *,
    config_path: Path,
    for_each_agent: ForEachAgent,
    refresh_workers: Optional[Callable] = None,
    connector: Optional[ServerConnector] = None,
) -> ServerRemoved:
    """Disconnect every server at ``url``, forget them, and stop connecting them at startup.

    A configured server that failed or is still connecting can be removed too: ``connector`` ends the
    attempt, so nothing connects it behind the removal.

    Nothing is stripped from a live agent's own tool list, which this does not own; the change reaches
    the next sub-agent spawned, via the same ``refresh_workers`` fan-out ``add_server`` uses.

    Raises :class:`NotConnected`.
    """
    configured = connector.statuses_at(url) if connector is not None else []
    for status in configured:
        if status.in_progress:
            await connector.cancel(status.name)
    # Looked up after the cancel, which an attempt about to finish can beat.
    going = [conn for conn in connections if conn.url == url]
    if not going and not any(status.in_progress or status.failed for status in configured):
        raise NotConnected(url)
    for status in configured:
        await connector.record_removed(status.name)

    # `conn.tools` lists every tool name a server exposes, but a same-named tool from another
    # still-connected server was never separately recorded; only report names this removal actually
    # frees up.
    still_owned = {name for conn in connections if conn not in going for name in conn.tools}
    freed = sorted({name for conn in going for name in conn.tools} - still_owned)
    for conn in going:
        connections.remove(conn)
    if going and refresh_workers is not None:
        for_each_agent(refresh_workers)  # rebuild spawn_subagent so a worker declaring it stops seeing it
    for conn in going:
        try:
            await conn.client.aclose()
        except Exception:
            logger.debug("Error closing MCP client for %s", url, exc_info=True)
    while config_store.remove_mcp_server(config_path, url):
        pass
    return ServerRemoved(url=url, freed_tool_names=freed, was_connected=bool(going))


def resolve_server_token(server: MCPServerConfig) -> Optional[str]:
    """Read a startup server's bearer token from its ``token_env`` environment variable.

    Returns ``None`` when no ``token_env`` is configured. If one is configured but the variable is
    unset or empty, logs a warning and returns ``None`` so the assistant still starts (the connection
    then proceeds tokenless, surfacing the auth requirement) rather than crashing on a missing secret.
    """
    if not server.token_env:
        return None
    token = os.environ.get(server.token_env, "").strip()  # a secret read from a file often ends in a newline
    if not token:
        logger.warning(
            "MCP server %s: environment variable %s is unset; connecting without a token.",
            server.url,
            server.token_env,
        )
        return None
    return token


def references_to(config: AssistantConfig, name: str) -> list[str]:
    """The settings in ``config`` that name the server ``name``, as dotted keys.

    Each stops the next start once the server's own entry is gone, since a list naming no toolset is an error.
    """
    lists = {
        "assistant.tools.confirm": config.default_confirm,
        "assistant.tools.review": config.default_review,
        "security.never_auto_approve": config.never_auto_approve,
    }
    for agent_name, agent in config.agents.items():
        for key in ("available", "resident", "confirm", "review"):
            lists[f"agents.{agent_name}.tools.{key}"] = getattr(agent, key)
    return [
        setting
        for setting, entries in lists.items()
        if isinstance(entries, list) and any(entry == name or entry.startswith(f"{name}.") for entry in entries)
    ]
