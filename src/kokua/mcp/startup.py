"""The servers config.toml declares, each connecting in a task of its own.

A handshake waits on a machine Kokua does not control, and a sign-in waits on a person, so the assistant
starts without them. :class:`ServerConnector` runs one attempt per server and keeps one
:class:`ServerStatus` for each, which is what lets a tool load answer "still connecting" rather than fail.
It records facts and formats no sentences: ``core/server_status.py`` words them for the model and the user.

A server's tools reach an agent the way any deferred toolset's do, by being looked up in ``connections``
when they are loaded, so nothing here touches an agent.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import traceback
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Awaitable, Callable, Collection, Optional

from aimu.tools.client import MCPConnectionError

from kokua.config import AssistantConfig, MCPServerConfig
from kokua.mcp import servers
from kokua.mcp.auth import Notify, OAuthSettings, RetireAlert, alert_group, innermost

logger = logging.getLogger(__name__)


class ServerState(StrEnum):
    CONNECTING = "connecting"  # in progress, including queued behind another server's sign-in
    SIGNING_IN = "signing_in"  # its authorization link is posted and unanswered
    CONNECTED = "connected"
    FAILED = "failed"
    REMOVED = "removed"  # the user disconnected it this session


@dataclass(frozen=True)
class ServerStatus:
    """What one configured server is doing.

    ``reason`` is set only for a failure. ``signed_in`` says a sign-in link was posted during the attempt,
    so someone is likely waiting to hear how it ended. ``alert_group`` names the server's one alert card,
    shared with its authorization link so the outcome replaces the link.
    """

    name: str
    source: str
    state: ServerState = ServerState.CONNECTING
    reason: str = ""
    signed_in: bool = False
    alert_group: str = ""
    command: bool = False  # a local command server, which only a hand edit of config.toml can change

    @property
    def in_progress(self) -> bool:
        return self.state in (ServerState.CONNECTING, ServerState.SIGNING_IN)

    @property
    def failed(self) -> bool:
        return self.state is ServerState.FAILED


def failure_reason(error: BaseException) -> str:
    """Why a connect failed, in words safe to show.

    AIMU's own message repeats the whole transport, resolved ``env`` values and headers included, so the
    error it wraps is read instead.
    """
    if isinstance(error, asyncio.CancelledError):
        return "the connection ended before it was ready"
    if isinstance(error, MCPConnectionError) and error.__cause__ is not None:
        error = error.__cause__
    if isinstance(error, BaseExceptionGroup):
        error = innermost(error)
    return str(error) or type(error).__name__


def _redacted(text: str, server: MCPServerConfig) -> str:
    """``text`` without the values of the environment variables ``server`` reads its secrets from.

    Each is looked for as itself, without surrounding whitespace, and as ``repr`` escapes it, since an
    HTTP client that refuses a header quotes the header.
    """
    for variable in (server.token_env, *server.env):
        value = os.environ.get(variable, "") if variable else ""
        for form in (value, repr(value)[1:-1], value.strip()):
            if form.strip():
                text = text.replace(form, f"[{variable}]")
    return text


class ServerConnector:
    """Connects every configured server in the background and says how each is getting on.

    Everything but :meth:`wait_in_thread` belongs to the event loop. ``on_settled`` hears each attempt's
    end once, connected or failed.
    """

    def __init__(
        self,
        config: AssistantConfig,
        connections: list,
        *,
        notify: Notify,
        retire_alert: RetireAlert,
        oauth: OAuthSettings,
        on_settled: Callable[[ServerStatus], Awaitable[None]],
    ):
        self._servers = {server.name: server for server in config.mcp_servers}
        self._connections = connections
        self._notify = notify
        self._retire_alert = retire_alert
        self._oauth = oauth
        self._on_settled = on_settled
        self._statuses = {
            server.name: ServerStatus(
                server.name,
                server.source,
                alert_group=alert_group(server.url) if server.url else f"mcp-server:{server.name}",
                command=server.command is not None,
            )
            for server in config.mcp_servers
        }
        self._tasks: dict[str, asyncio.Task] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._changed = asyncio.Event()
        self._closed = False

    def start(self) -> None:
        """Begin every attempt. A second call does nothing."""
        if self._loop is not None:
            return
        self._loop = asyncio.get_running_loop()
        for server in self._servers.values():
            self._tasks[server.name] = self._loop.create_task(self._attempt(server))

    def status(self, name: str) -> Optional[ServerStatus]:
        """The named server's status, or None for a name config.toml gave no server."""
        return self._statuses.get(name)

    def statuses_at(self, url: str) -> list[ServerStatus]:
        """Every configured server at ``url``: usually one, but two accounts on one service share a URL."""
        return [self._statuses[server.name] for server in self._servers.values() if server.url == url]

    def status_for_url(self, url: str) -> Optional[ServerStatus]:
        return next(iter(self.statuses_at(url)), None)

    def statuses(self) -> list[ServerStatus]:
        return list(self._statuses.values())

    async def wait_until_settled(self, names: Optional[Collection[str]] = None, timeout: float = 5.0) -> None:
        """Return once none of ``names`` (every server, when None) is still connecting, or at ``timeout``.

        A posted sign-in counts as settled: how long a person takes is not something to wait out.
        """
        waited = self._statuses if names is None else names
        try:
            async with asyncio.timeout(timeout):
                while not self._closed and any(self._statuses[name].state is ServerState.CONNECTING for name in waited):
                    await self._changed.wait()
        except TimeoutError:
            return

    def wait_in_thread(self, name: str, timeout: float) -> Optional[ServerStatus]:
        """:meth:`wait_until_settled` for one server, from a worker thread, returning its status then.

        A deferred toolset builds in a worker thread, so its wait blocks that thread and never the loop.
        """
        if self._loop is not None and not self._closed and name in self._statuses:
            waiting = asyncio.run_coroutine_threadsafe(self.wait_until_settled({name}, timeout), self._loop)
            try:
                waiting.result(timeout + 1)
            except concurrent.futures.CancelledError, TimeoutError:
                waiting.cancel()
        return self.status(name)

    async def record_connected(self, name: str) -> None:
        """Note a connection made outside this class, by ``add_mcp_server``."""
        await self._record(name, ServerState.CONNECTED)

    async def record_removed(self, name: str) -> None:
        await self._record(name, ServerState.REMOVED)

    async def _record(self, name: str, state: ServerState) -> None:
        """Set what the user just did to a server, and take down a card saying it failed."""
        self._set(name, state=state, reason="")
        await self._retire_alert(self._statuses[name].alert_group)

    async def cancel(self, name: str) -> None:
        """End an attempt still in progress and take down the card it may have up."""
        task = self._tasks.get(name)
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self._retire_alert(self._statuses[name].alert_group)

    async def aclose(self) -> None:
        """Cancel what is unfinished and release every waiter. Recorded connections are not closed here."""
        self._closed = True
        self._announce_change()
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def _attempt(self, server: MCPServerConfig) -> None:
        """Connect one server and record it, or record why not.

        A cancellation asked of this task is a teardown and passes through. One that came from inside the
        connect is a failure like any other.
        A client that connected but was not recorded is closed on every way out, since nothing else holds
        it and a command server's child process would outlive the assistant.
        """
        client: Any = None
        recorded = False
        try:
            client, mode = await self._connect(server)
            tools = await servers.attach_server(self._connections, server.url, client, mode, name=server.name)
            recorded = True
        except (Exception, asyncio.CancelledError) as error:
            if isinstance(error, asyncio.CancelledError) and asyncio.current_task().cancelling():
                raise
            # The traceback as redacted text, not `exc_info`: an error's message can quote the server's token.
            logger.warning(
                "Could not connect MCP server %s; continuing without it.\n%s",
                server.source,
                _redacted("".join(traceback.format_exception(error)), server),
            )
            self._set(server.name, state=ServerState.FAILED, reason=_redacted(failure_reason(error), server))
        else:
            _log_connected(server, mode, tools)
            self._set(server.name, state=ServerState.CONNECTED)
        finally:
            if client is not None and not recorded:
                await _close_quietly(client)
        try:
            await self._on_settled(self._statuses[server.name])
        except Exception:
            logger.warning("Could not report how connecting %s ended.", server.source, exc_info=True)

    async def _connect(self, server: MCPServerConfig) -> tuple[Any, str]:
        if server.command is not None:
            return await servers.connect_command(server), "stdio"

        async def notify(text: str, *, url: Optional[str] = None, group: Optional[str] = None) -> None:
            if url is not None:
                self._set(server.name, state=ServerState.SIGNING_IN, signed_in=True)
            await self._notify(text, url=url, group=group)

        async def retire_alert(group: str) -> None:
            self._set(server.name, state=ServerState.CONNECTING)  # the link is answered, the connect is not done
            await self._retire_alert(group)

        return await servers.connect_mcp(
            server.url,
            bearer_token=servers.resolve_server_token(server),
            notify=notify,
            retire_alert=retire_alert,
            oauth=self._oauth,
        )

    def _set(self, name: str, **changes: Any) -> None:
        self._statuses[name] = replace(self._statuses[name], **changes)
        self._announce_change()

    def _announce_change(self) -> None:
        """Wake every waiter to look again. Each change gets a fresh event, so none is ever cleared under
        a waiter that has not run yet."""
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()


async def _close_quietly(client: Any) -> None:
    """Close a client nothing will use, logging rather than raising: it runs on a path already failing."""
    try:
        await client.aclose()
    except Exception:
        logger.debug("Error closing an unattached MCP client", exc_info=True)


def _log_connected(server: MCPServerConfig, mode: str, tools: list[str]) -> None:
    """Log a server's tool names, not just their count.

    A server's tool list is the one part of an agent's capability this repository cannot show you: it is
    not in config.toml, not in `--list-toolsets` (which runs before any connection), and no tool reports
    it, since `add_mcp_server` announces its own tools only on a runtime add. Without this line, an agent
    that answered from its own knowledge instead of calling a server's tool leaves no way to tell whether
    the tool it needed was missing or merely unused.
    """
    logger.info("MCP server %s connected (%s): %s", server.source, mode, ", ".join(tools) if tools else "no tools")
