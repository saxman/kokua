"""The servers config.toml declares, each connecting in a task of its own while the assistant is already in use."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aimu import aio
from aimu.tools.client import MCPConnectionError

from kokua.config import AssistantConfig, MCPServerConfig
from kokua.core.agents import mcp_toolsets
from kokua.mcp import servers
from kokua.mcp.auth import OAuthSettings
from kokua.mcp.startup import ServerConnector, ServerState, failure_reason
from tests.fakes import _fake_mcp_tool, _FakeMCP


class _Remote:
    """Scripted endpoints: each URL answers once its event is set, or raises what it was given."""

    def __init__(self, monkeypatch, **behaviors):
        self.behaviors = behaviors
        self.release = {name: asyncio.Event() for name in behaviors}
        self.clients: dict[str, _FakeMCP] = {}
        monkeypatch.setattr(servers, "connect_mcp", self.connect)

    async def connect(self, url, *, notify, retire_alert, **kwargs):
        name = url.split("//")[1].split("/")[0]
        behavior = self.behaviors[name]
        if behavior == "sign-in":
            await notify("authorize", url="https://auth/x", group=f"mcp-auth:{url}")
            await self.release[name].wait()
            await retire_alert(f"mcp-auth:{url}")
        elif behavior == "slow":
            await self.release[name].wait()
        elif isinstance(behavior, Exception):
            raise behavior
        client = _FakeMCP([_fake_mcp_tool(f"{name}_tool")])
        self.clients[name] = client
        return client, "none"


class _Harness:
    def __init__(self, tmp_path, *configured: MCPServerConfig):
        self.connections: list = []
        self.settled: list = []
        self.alerts: list[tuple] = []
        self.connector = ServerConnector(
            AssistantConfig(mcp_servers=list(configured)),
            self.connections,
            notify=self._notify,
            retire_alert=self._retire,
            oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
            on_settled=self._settled,
        )

    async def _notify(self, text, *, url=None, group=None):
        self.alerts.append(("raised", group))

    async def _retire(self, group):
        self.alerts.append(("retired", group))

    async def _settled(self, status):
        self.settled.append(status)

    def state(self, name):
        return self.connector.status(name).state

    def connected(self):
        return [connection.name for connection in self.connections]


def _remote(name: str) -> MCPServerConfig:
    return MCPServerConfig(url=f"https://{name}/mcp", name=name)


async def test_a_slow_server_does_not_hold_back_a_quick_one(monkeypatch, tmp_path):
    _Remote(monkeypatch, slow="slow", quick="quick")
    harness = _Harness(tmp_path, _remote("slow"), _remote("quick"))
    assert harness.state("quick") is ServerState.CONNECTING  # before start, nothing has answered
    harness.connector.start()

    await harness.connector.wait_until_settled({"quick"})

    assert harness.state("quick") is ServerState.CONNECTED and harness.connected() == ["quick"]
    assert harness.state("slow") is ServerState.CONNECTING
    assert [status.name for status in harness.connector.statuses()] == ["slow", "quick"]
    assert harness.connector.status("nobody") is None
    await harness.connector.aclose()


async def test_waiting_ends_at_its_limit_and_leaves_the_attempt_running(monkeypatch, tmp_path):
    remote = _Remote(monkeypatch, slow="slow")
    harness = _Harness(tmp_path, _remote("slow"))
    harness.connector.start()

    began = time.monotonic()
    await harness.connector.wait_until_settled(timeout=0.05)
    assert time.monotonic() - began < 1 and harness.state("slow") is ServerState.CONNECTING

    remote.release["slow"].set()
    await harness.connector.wait_until_settled()
    assert harness.state("slow") is ServerState.CONNECTED


async def test_a_posted_sign_in_link_settles_the_server_and_its_answer_connects_it(monkeypatch, tmp_path):
    """Nobody can say how long a person takes to approve, so a wait ends when the link is posted."""
    remote = _Remote(monkeypatch, stocks="sign-in")
    harness = _Harness(tmp_path, _remote("stocks"))
    harness.connector.start()

    await harness.connector.wait_until_settled()
    assert harness.state("stocks") is ServerState.SIGNING_IN
    assert harness.settled == []  # the attempt is not over

    remote.release["stocks"].set()
    while harness.state("stocks") is not ServerState.CONNECTED:
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    (status,) = harness.settled
    assert status.state is ServerState.CONNECTED and status.signed_in


async def test_a_failure_is_recorded_reported_once_and_spares_the_others(monkeypatch, tmp_path):
    _Remote(monkeypatch, down=ConnectionError("offline"), good="quick")
    harness = _Harness(tmp_path, _remote("down"), _remote("good"))
    harness.connector.start()
    await harness.connector.wait_until_settled()
    await asyncio.sleep(0)

    assert harness.connected() == ["good"]
    (failed,) = [status for status in harness.settled if status.name == "down"]
    assert failed.state is ServerState.FAILED and failed.reason == "offline"
    assert failed.alert_group == "mcp-auth:https://down/mcp"  # so a failure replaces that server's sign-in card


def test_a_failure_reason_never_repeats_the_transport():
    """AIMU's own message prints the whole transport, whose resolved `env` can hold a secret, and this
    reason reaches both the model and an alert."""
    error = MCPConnectionError("failed to connect MCP transport env={'TOKEN': 'sekrit'}: boom")
    error.__cause__ = ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("boom")])

    assert failure_reason(error) == "boom"
    assert failure_reason(TimeoutError()) == "TimeoutError"


async def test_a_server_that_never_lists_its_tools_stays_connecting_and_is_closed_at_the_end(monkeypatch, tmp_path):
    client = _FakeMCP([])

    async def never(*args):
        await asyncio.Event().wait()

    async def connect(url, **kwargs):
        client.as_tools = never
        return client, "none"

    monkeypatch.setattr(servers, "connect_mcp", connect)
    harness = _Harness(tmp_path, _remote("mute"))
    harness.connector.start()
    await harness.connector.wait_until_settled(timeout=0.05)
    assert harness.state("mute") is ServerState.CONNECTING and harness.connections == []

    await harness.connector.aclose()

    assert client.closed and harness.settled == []


async def test_a_failed_tool_listing_closes_its_client(monkeypatch, tmp_path):
    client = _FakeMCP([])

    async def broken(*args):
        raise RuntimeError("no tools for you")

    async def connect(url, **kwargs):
        client.as_tools = broken
        return client, "none"

    monkeypatch.setattr(servers, "connect_mcp", connect)
    harness = _Harness(tmp_path, _remote("broken"))
    harness.connector.start()
    await harness.connector.wait_until_settled()

    assert harness.connector.status("broken").reason == "no tools for you" and client.closed


async def test_a_thread_can_wait_for_a_server(monkeypatch, tmp_path):
    remote = _Remote(monkeypatch, slow="slow")
    harness = _Harness(tmp_path, _remote("slow"))
    harness.connector.start()
    waiting = asyncio.create_task(asyncio.to_thread(harness.connector.wait_in_thread, "slow", 5))
    await asyncio.sleep(0.05)

    remote.release["slow"].set()

    assert (await asyncio.wait_for(waiting, 2)).state is ServerState.CONNECTED


async def test_closing_wakes_a_waiting_thread(monkeypatch, tmp_path):
    _Remote(monkeypatch, slow="slow")
    harness = _Harness(tmp_path, _remote("slow"))
    harness.connector.start()
    waiting = asyncio.create_task(asyncio.to_thread(harness.connector.wait_in_thread, "slow", 30))
    await asyncio.sleep(0.05)

    await harness.connector.aclose()

    assert (await asyncio.wait_for(waiting, 1)).state is ServerState.CONNECTING
    assert harness.connector.wait_in_thread("slow", 30).state is ServerState.CONNECTING  # closed, so no wait


async def test_cancelling_an_attempt_retires_its_card(monkeypatch, tmp_path):
    _Remote(monkeypatch, stocks="sign-in", other="slow")
    harness = _Harness(tmp_path, _remote("stocks"), _remote("other"))
    harness.connector.start()
    await harness.connector.wait_until_settled({"stocks"})

    await harness.connector.cancel("stocks")
    await harness.connector.record_removed("stocks")

    assert harness.alerts[-1] == ("retired", "mcp-auth:https://stocks/mcp")
    assert harness.state("stocks") is ServerState.REMOVED and harness.state("other") is ServerState.CONNECTING
    assert harness.settled == []
    await harness.connector.aclose()


async def test_a_connection_made_elsewhere_is_recorded(monkeypatch, tmp_path):
    _Remote(monkeypatch, down=ConnectionError("offline"))
    harness = _Harness(tmp_path, _remote("down"))
    harness.connector.start()
    await harness.connector.wait_until_settled()

    await harness.connector.record_connected("down")

    assert harness.alerts[-1] == ("retired", "mcp-auth:https://down/mcp")  # the card saying it failed
    status = harness.connector.status_for_url("https://down/mcp")
    assert status.state is ServerState.CONNECTED and status.reason == ""
    assert harness.connector.status_for_url("https://unknown/mcp") is None


async def test_two_servers_at_one_url_keep_separate_statuses(monkeypatch, tmp_path):
    attempts = []

    async def connect(url, *, bearer_token=None, **kwargs):
        attempts.append(bearer_token)
        if bearer_token is None:
            raise ConnectionError("needs a token")
        return _FakeMCP([]), "bearer"

    monkeypatch.setenv("SVC_TOKEN", "t")
    monkeypatch.setattr(servers, "connect_mcp", connect)
    harness = _Harness(
        tmp_path,
        MCPServerConfig(url="https://svc/mcp", name="anonymous"),
        MCPServerConfig(url="https://svc/mcp", name="signed", token_env="SVC_TOKEN"),
    )
    harness.connector.start()
    await harness.connector.wait_until_settled()

    assert harness.state("anonymous") is ServerState.FAILED and harness.state("signed") is ServerState.CONNECTED


async def test_starting_twice_connects_once_and_a_raising_listener_is_survived(monkeypatch, tmp_path):
    remote = _Remote(monkeypatch, good="quick")
    harness = _Harness(tmp_path, _remote("good"))

    async def broken(status):
        raise RuntimeError("the page went away")

    harness.connector._on_settled = broken
    harness.connector.start()
    harness.connector.start()
    await harness.connector.wait_until_settled()
    await harness.connector.aclose()

    assert harness.connected() == ["good"] and list(remote.clients) == ["good"]
    assert not remote.clients["good"].closed  # a recorded connection is the assistant's to close


# --- what a boot leaves in the log ----------------------------------------------------------------


@pytest.mark.parametrize(
    "tools, expected", [(["get_positions", "get_quote"], "get_positions, get_quote"), ([], "no tools")]
)
async def test_each_servers_tool_names_are_logged(monkeypatch, tmp_path, caplog, tools, expected):
    """The only record of a server's tool list, so a later "why didn't it call that?" is answerable:
    neither config.toml nor ``--list-toolsets`` knows it. Connected-but-empty is worth naming, since it
    looks identical to a healthy server."""

    async def connect(url, **kwargs):
        return _FakeMCP([_fake_mcp_tool(name) for name in tools]), "oauth"

    monkeypatch.setattr(servers, "connect_mcp", connect)
    harness = _Harness(tmp_path, _remote("svc"))
    with caplog.at_level("INFO", logger="kokua.mcp.startup"):
        harness.connector.start()
        await harness.connector.wait_until_settled()

    assert any(expected in record.getMessage() for record in caplog.records)


async def test_an_auth_challenge_answered_by_a_saved_token_posts_nothing(monkeypatch, tmp_path):
    """Every OAuth server rediscovers its mode through a rejected request on every boot, silently. A
    message from the challenge path itself would be posted on every start, and would destroy the signal
    that its absence from a log means token reuse is working."""

    async def connect(*, url=None, auth=None, **kwargs):
        if auth is None:
            raise RuntimeError("Client error '401 Unauthorized'")
        return _FakeMCP([_fake_mcp_tool("get_positions")])

    monkeypatch.setattr(aio.MCPClient, "connect", connect)
    harness = _Harness(tmp_path, _remote("svc"))
    harness.connector.start()
    await harness.connector.wait_until_settled()

    assert harness.alerts == []
    (connection,) = harness.connections
    assert (connection.auth_mode, connection.tools) == ("oauth", ["get_positions"])


# --- local command servers ------------------------------------------------------------------------


def _python_server(name: str, *args: str, **fields) -> MCPServerConfig:
    return MCPServerConfig(name=name, command=sys.executable, args=args, **fields)


async def _assert_exits(pid: int) -> None:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.1)
    pytest.fail(f"the command server (pid {pid}) was still running 5 seconds after its client closed")


async def test_a_command_server_connects_serves_its_tools_and_exits_on_close(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("KOKUA_TEST_MCP_VALUE", "passed-through")
    monkeypatch.setattr(servers, "COMMAND_CONNECT_TIMEOUT", 3)
    started, workdir = tmp_path / "started", tmp_path / "work"
    workdir.mkdir()
    script = str(Path(__file__).with_name("stdio_server.py"))
    local = _python_server("local", script, str(started), env=("KOKUA_TEST_MCP_VALUE",), cwd=str(workdir))
    harness = _Harness(
        tmp_path,
        local,
        MCPServerConfig(name="broken", command=str(tmp_path / "no-such-binary"), env=("KOKUA_TEST_MCP_VALUE",)),
        _python_server("silent", "-c", "import time; time.sleep(30)"),
    )
    caplog.set_level("WARNING", logger="kokua.mcp.startup")
    harness.connector.start()

    await harness.connector.wait_until_settled(timeout=15)

    assert harness.connected() == ["local"] and harness.state("silent") is ServerState.FAILED
    assert harness.connector.status("broken").alert_group == "mcp-server:broken"
    assert "Could not connect MCP server" in caplog.text
    # An env value reaches neither the log, even in a traceback, nor the reason a user is shown.
    assert "passed-through" not in caplog.text + harness.connector.status("broken").reason
    built = mcp_toolsets(AssistantConfig(mcp_servers=[local]))[0].build(
        SimpleNamespace(state=SimpleNamespace(connections=harness.connections))
    )
    assert [tool.__name__ for tool in built] == ["echo"]
    pid, value, cwd = started.read_text(encoding="utf-8").splitlines()
    assert value == "passed-through" and os.path.realpath(cwd) == os.path.realpath(workdir)

    await harness.connections[0].client.aclose()

    await _assert_exits(int(pid))


async def test_closing_part_way_through_a_connect_stops_the_command_server(monkeypatch, tmp_path):
    """A page closed mid-start leaves nothing holding the child, so whoever cancels has to end it."""
    started = tmp_path / "started"
    listing = asyncio.Event()

    async def never(connections, url, client, mode, *, name=None):
        listing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(servers, "attach_server", never)
    harness = _Harness(
        tmp_path, _python_server("local", str(Path(__file__).with_name("stdio_server.py")), str(started))
    )
    harness.connector.start()
    await asyncio.wait_for(listing.wait(), 20)

    await harness.connector.aclose()

    await _assert_exits(int(started.read_text(encoding="utf-8").splitlines()[0]))


@pytest.mark.parametrize("token", ["SECRETTOKEN", "SECRETTOKEN\n"])
async def test_a_token_in_a_connection_error_reaches_neither_the_reason_nor_the_log(
    monkeypatch, tmp_path, caplog, token
):
    """An HTTP client quotes a header it refuses, and AIMU's message quotes the transport, so the token can
    be in either. The reason goes to an alert, the model, and `/diag`."""

    async def connect(url, *, bearer_token=None, **kwargs):
        error = MCPConnectionError(f"failed to connect headers={{'Authorization': {f'Bearer {token}'!r}}}")
        raise error from RuntimeError(f"Illegal header value {f'Bearer {token}'.encode()!r}")

    monkeypatch.setenv("SVC_TOKEN", token)
    monkeypatch.setattr(servers, "connect_mcp", connect)
    harness = _Harness(tmp_path, MCPServerConfig(url="https://svc/mcp", name="svc", token_env="SVC_TOKEN"))
    harness.connector.start()
    await harness.connector.wait_until_settled()

    assert "Illegal header value" in harness.connector.status("svc").reason
    assert "SECRETTOKEN" not in harness.connector.status("svc").reason
    assert "Illegal header value" in caplog.text and "SECRETTOKEN" not in caplog.text


def test_a_token_read_from_the_environment_loses_its_trailing_newline(monkeypatch):
    monkeypatch.setenv("SVC_TOKEN", "t\n")

    assert servers.resolve_server_token(MCPServerConfig(url="https://x/mcp", name="x", token_env="SVC_TOKEN")) == "t"


@pytest.mark.parametrize("first", ["work", "home"])
async def test_each_of_two_servers_at_one_url_is_found_by_its_own_name(monkeypatch, tmp_path, first):
    """Two accounts on one service. Connections are recorded as they answer, so matching by URL alone would
    hand an agent whichever account answered first."""
    monkeypatch.setenv("WORK", "work")
    monkeypatch.setenv("HOME_TOKEN", "home")

    async def connect(url, *, bearer_token=None, **kwargs):
        if bearer_token != first:
            await asyncio.sleep(0.05)
        return _FakeMCP([_fake_mcp_tool(bearer_token)]), "bearer"

    monkeypatch.setattr(servers, "connect_mcp", connect)
    work = MCPServerConfig(url="https://svc/mcp", name="work", token_env="WORK")
    home = MCPServerConfig(url="https://svc/mcp", name="home", token_env="HOME_TOKEN")
    harness = _Harness(tmp_path, work, home)
    harness.connector.start()
    await harness.connector.wait_until_settled()

    assert servers.connection_for(work, harness.connections).tools == ["work"]
    assert servers.connection_for(home, harness.connections).tools == ["home"]


async def test_removing_a_url_removes_every_server_there(monkeypatch, tmp_path):
    """The tool takes a URL, so one left connecting would come back after the user was told it was gone."""
    monkeypatch.setenv("SVC_TOKEN", "slow")
    never = asyncio.Event()

    async def connect(url, *, bearer_token=None, **kwargs):
        if bearer_token:
            await never.wait()
        return _FakeMCP([_fake_mcp_tool("quote")]), "none"

    monkeypatch.setattr(servers, "connect_mcp", connect)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[[mcp.server]]\nurl = "https://svc/mcp"\nname = "a"\n\n'
        '[[mcp.server]]\nurl = "https://svc/mcp"\nname = "b"\ntoken_env = "SVC_TOKEN"\n',
        encoding="utf-8",
    )
    harness = _Harness(
        tmp_path,
        MCPServerConfig(url="https://svc/mcp", name="a"),
        MCPServerConfig(url="https://svc/mcp", name="b", token_env="SVC_TOKEN"),
    )
    harness.connector.start()
    await harness.connector.wait_until_settled({"a"})

    result = await servers.remove_server(
        harness.connections,
        "https://svc/mcp",
        config_path=config_path,
        for_each_agent=lambda fn: None,
        connector=harness.connector,
    )

    assert result.freed_tool_names == ["quote"] and harness.connections == []
    assert harness.state("a") is ServerState.REMOVED and harness.state("b") is ServerState.REMOVED
    assert harness.connector._tasks["b"].done()
    assert "https://svc/mcp" not in config_path.read_text(encoding="utf-8")


async def test_a_connect_that_cancels_itself_is_a_failure(monkeypatch, tmp_path):
    """Nobody asked for it, so left as a teardown it would read as still connecting for the whole session."""

    async def connect(url, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(servers, "connect_mcp", connect)
    harness = _Harness(tmp_path, _remote("svc"))
    harness.connector.start()
    await harness.connector.wait_until_settled(timeout=1)

    status = harness.connector.status("svc")
    assert status.state is ServerState.FAILED and status.reason == "the connection ended before it was ready"
    assert [settled.name for settled in harness.settled] == ["svc"]
