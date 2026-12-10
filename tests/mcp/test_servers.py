"""Unit tests for the auth-required heuristic that gates the runtime-add OAuth fallback."""

import asyncio
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aimu import aio

from kokua.mcp import servers as mcp
from kokua.config import AssistantConfig, MCPServerConfig
from kokua.core.agents import mcp_toolsets
from kokua.mcp.auth import OAuthSettings
from kokua.mcp.servers import (
    _looks_like_auth_required,
    _looks_like_registration_unsupported,
)


@pytest.mark.parametrize(
    "text",
    [
        "401 Unauthorized",
        "403 Forbidden",
        "server returned WWW-Authenticate: Bearer",
        "oauth required",
        # A server that signals its requirement with a 400 + plain message rather than a 401.
        "bad request: missing required Authorization header",
        "authentication required",
    ],
)
def test_auth_signals_trigger_oauth_fallback(text: str):
    assert _looks_like_auth_required(Exception(text))


@pytest.mark.parametrize(
    "text",
    [
        "Name or service not known",
        "Connection refused",
        "500 Internal Server Error",
    ],
)
def test_non_auth_failures_do_not_trigger_oauth(text: str):
    assert not _looks_like_auth_required(Exception(text))


def test_registration_failure_is_detected():
    assert _looks_like_registration_unsupported(Exception("Registration failed: 404 404 page not found"))


def test_ordinary_oauth_failure_is_not_registration():
    assert not _looks_like_registration_unsupported(Exception("token exchange failed: invalid_grant"))


async def test_connect_mcp_bearer_token_skips_oauth(monkeypatch, tmp_path):
    async def fake_connect(*, url=None, auth=None, **kw):
        assert auth == "tok"
        return "client"

    monkeypatch.setattr(aio.MCPClient, "connect", fake_connect)

    client, mode = await mcp.connect_mcp(
        "https://svc/mcp",
        bearer_token="tok",
        notify=_noop_notify,
        retire_alert=_noop_retire,
        oauth=OAuthSettings(storage_dir=tmp_path),
    )
    assert (client, mode) == ("client", "bearer")


async def test_connect_mcp_asks_for_bearer_when_registration_unsupported(monkeypatch, tmp_path):
    async def fake_connect(*, url=None, auth=None, **kw):
        if auth is None:
            raise Exception("401 Unauthorized")
        raise Exception("Registration failed: 404 404 page not found")

    monkeypatch.setattr(aio.MCPClient, "connect", fake_connect)

    with pytest.raises(mcp.BearerTokenRequired) as excinfo:
        await mcp.connect_mcp(
            "https://git.example/mcp",
            notify=_noop_notify,
            retire_alert=_noop_retire,
            oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
        )
    assert "git.example" in str(excinfo.value)
    assert "bearer token" in str(excinfo.value).lower()


async def test_connect_mcp_other_oauth_failure_reraises_unchanged(monkeypatch, tmp_path):
    async def fake_connect(*, url=None, auth=None, **kw):
        if auth is None:
            raise Exception("401 Unauthorized")
        raise RuntimeError("token exchange failed")

    monkeypatch.setattr(aio.MCPClient, "connect", fake_connect)

    with pytest.raises(RuntimeError, match="token exchange failed"):
        await mcp.connect_mcp(
            "https://svc/mcp",
            notify=_noop_notify,
            retire_alert=_noop_retire,
            oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
        )


async def test_connect_mcp_serializes_the_oauth_branch_across_concurrent_connects(monkeypatch, tmp_path):
    """Two servers each running an interactive OAuth flow at once would both try to bind the same
    pinned callback port; the second bind's failure would then be misreported as that server being
    unreachable rather than a port collision. Counted rather than timed, in the same style as the
    connect-concurrency test: the peak number of OAuth connects in flight is exactly what the lock
    bounds.
    """
    live = 0
    peak = 0

    async def fake_connect(*, url=None, auth=None, **kw):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0)  # yield, so a concurrent OAuth connect can start before this one returns
        live -= 1
        return "oauth-client"

    monkeypatch.setattr(aio.MCPClient, "connect", fake_connect)

    async def connect(url: str):
        return await mcp.connect_mcp(
            url,
            auth_mode="oauth",
            notify=_noop_notify,
            retire_alert=_noop_retire,
            oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
        )

    await asyncio.gather(connect("https://one/mcp"), connect("https://two/mcp"))

    assert peak == 1


def test_resolve_server_token_reads_env(monkeypatch):
    monkeypatch.setenv("MY_MCP_TOKEN", "secret")
    server = MCPServerConfig(url="https://svc/mcp", name="svc", token_env="MY_MCP_TOKEN")
    assert mcp._resolve_server_token(server) == "secret"


def test_resolve_server_token_none_without_token_env():
    assert mcp._resolve_server_token(MCPServerConfig(url="https://svc/mcp", name="svc")) is None


def test_resolve_server_token_warns_when_env_unset(monkeypatch, caplog):
    monkeypatch.delenv("MISSING_MCP_TOKEN", raising=False)
    server = MCPServerConfig(url="https://svc/mcp", name="svc", token_env="MISSING_MCP_TOKEN")
    with caplog.at_level("WARNING"):
        assert mcp._resolve_server_token(server) is None
    assert any("MISSING_MCP_TOKEN" in rec.message for rec in caplog.records)


async def _noop_notify(message: str, **fields) -> None:
    pass


async def _noop_retire(group: str) -> None:
    pass


# --- The runtime add/remove ------------------------------------------------------------------------


class _FakeClient:
    def __init__(self, tool_names=()):
        self._tool_names = list(tool_names)
        self.closed = False

    async def as_tools(self):
        return [_named(name) for name in self._tool_names]

    async def aclose(self):
        self.closed = True


def _named(name):
    def fn():
        return None

    fn.__name__ = name
    return fn


async def _noop_notify(message: str, **fields) -> None:
    return None


def _kwargs(tmp_path, **overrides):
    base = {
        "notify": _noop_notify,
        "retire_alert": _noop_retire,
        "oauth": OAuthSettings(storage_dir=tmp_path / "oauth"),
        "config_path": tmp_path / "config.toml",
        "for_each_agent": lambda fn: None,
    }
    base.update(overrides)
    return base


def _remove_kwargs(tmp_path, **overrides):
    """remove_server needs no connect machinery, so it takes neither notify nor the OAuth dir."""
    base = {"config_path": tmp_path / "config.toml", "for_each_agent": lambda fn: None}
    base.update(overrides)
    return base


async def test_add_server_records_the_connection_and_persists_a_reconnectable_one(monkeypatch, tmp_path):
    async def fake_connect(url, **kw):
        return _FakeClient(["search_docs"]), "none"

    monkeypatch.setattr(mcp, "connect_mcp", fake_connect)
    connections = []

    result = await mcp.add_server(connections, "https://svc/mcp", **_kwargs(tmp_path))

    assert result.tool_names == ["search_docs"] and result.auth_mode == "none"
    assert result.persisted is True
    assert [conn.url for conn in connections] == ["https://svc/mcp"]
    assert "https://svc/mcp" in (tmp_path / "config.toml").read_text(encoding="utf-8")


async def test_add_server_keeps_a_bearer_server_out_of_the_config_file(monkeypatch, tmp_path):
    """Its secret is never written to disk, so it cannot be reconnected at boot and is not recorded."""

    async def fake_connect(url, **kw):
        return _FakeClient([]), "bearer"

    monkeypatch.setattr(mcp, "connect_mcp", fake_connect)

    result = await mcp.add_server([], "https://svc/mcp", bearer_token="t", **_kwargs(tmp_path))

    assert result.persisted is False
    assert not (tmp_path / "config.toml").exists()


async def test_add_server_rejects_a_url_already_connected(tmp_path):
    connections = [mcp.ServerConnection(url="https://svc/mcp", client=None, tools=[], auth_mode="none")]

    with pytest.raises(mcp.AlreadyConnected):
        await mcp.add_server(connections, "https://svc/mcp", **_kwargs(tmp_path))


async def test_add_server_wraps_a_connection_failure_but_not_a_bearer_challenge(monkeypatch, tmp_path):
    async def refusing(url, **kw):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(mcp, "connect_mcp", refusing)
    with pytest.raises(mcp.ConnectFailed) as failure:
        await mcp.add_server([], "https://svc/mcp", **_kwargs(tmp_path))
    assert "connection refused" in str(failure.value)

    async def demanding(url, **kw):
        raise mcp.BearerTokenRequired(url)

    monkeypatch.setattr(mcp, "connect_mcp", demanding)
    with pytest.raises(mcp.BearerTokenRequired):
        await mcp.add_server([], "https://svc/mcp", **_kwargs(tmp_path))


async def test_add_server_refreshes_every_live_agents_delegate(monkeypatch, tmp_path):
    """A worker declaring the server resolves it on the next spawn, which is the only in-process reach."""

    async def fake_connect(url, **kw):
        return _FakeClient([]), "none"

    monkeypatch.setattr(mcp, "connect_mcp", fake_connect)
    refreshed = []

    await mcp.add_server(
        [],
        "https://svc/mcp",
        **_kwargs(tmp_path, for_each_agent=lambda fn: refreshed.append(fn)),
        refresh_workers=lambda agent: None,
    )

    assert len(refreshed) == 1


async def test_remove_server_closes_forgets_and_unpersists(tmp_path):
    config_path = tmp_path / "config.toml"
    config_path.write_text('[[mcp.server]]\nurl = "https://svc/mcp"\nname = "svc"\n', encoding="utf-8")
    client = _FakeClient()
    connections = [mcp.ServerConnection(url="https://svc/mcp", client=client, tools=["a"], auth_mode="none")]

    result = await mcp.remove_server(
        connections, "https://svc/mcp", **_remove_kwargs(tmp_path, config_path=config_path)
    )

    assert result.freed_tool_names == ["a"]
    assert connections == [] and client.closed is True
    assert "https://svc/mcp" not in config_path.read_text(encoding="utf-8")


async def test_remove_server_reports_only_the_names_no_other_server_still_provides(tmp_path):
    going = mcp.ServerConnection(url="https://a/mcp", client=_FakeClient(), tools=["shared", "mine"], auth_mode="none")
    staying = mcp.ServerConnection(url="https://b/mcp", client=_FakeClient(), tools=["shared"], auth_mode="none")

    result = await mcp.remove_server([going, staying], "https://a/mcp", **_remove_kwargs(tmp_path))

    assert result.freed_tool_names == ["mine"]


async def test_remove_server_rejects_an_unconnected_url(tmp_path):
    with pytest.raises(mcp.NotConnected):
        await mcp.remove_server([], "https://svc/mcp", **_remove_kwargs(tmp_path))


# --- The boot reconnect ----------------------------------------------------------------------------


def _boot_config(*servers):
    from kokua.config import AssistantConfig

    return AssistantConfig(mcp_servers=list(servers))


async def test_boot_reconnect_logs_the_tool_names_each_server_contributed(monkeypatch, tmp_path, caplog):
    """The only record of a remote server's tool list, so a later "why didn't it call that?" is answerable.

    Neither config.toml nor ``--list-toolsets`` knows a remote server's tools, and ``add_mcp_server``
    reports them only on a runtime add, so without this line a boot leaves no trace of what a server
    actually provided.
    """

    async def fake_connect(url, **kw):
        return _FakeClient(["get_positions", "get_quote"]), "oauth"

    monkeypatch.setattr(mcp, "connect_mcp", fake_connect)
    config = _boot_config(MCPServerConfig(url="https://svc/mcp", name="svc"))

    with caplog.at_level("INFO", logger="kokua.mcp.servers"):
        await mcp.reconnect_mcp_servers(
            lambda fn: None,
            [],
            config,
            notify=_noop_notify,
            retire_alert=_noop_retire,
            oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
        )

    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "get_positions" in logged and "get_quote" in logged


async def test_boot_reconnect_says_so_when_a_server_contributes_no_tools(monkeypatch, tmp_path, caplog):
    """A connected-but-empty server is the case worth naming: it looks identical to a healthy one."""

    async def fake_connect(url, **kw):
        return _FakeClient([]), "none"

    monkeypatch.setattr(mcp, "connect_mcp", fake_connect)
    config = _boot_config(MCPServerConfig(url="https://svc/mcp", name="svc"))

    with caplog.at_level("INFO", logger="kokua.mcp.servers"):
        await mcp.reconnect_mcp_servers(
            lambda fn: None,
            [],
            config,
            notify=_noop_notify,
            retire_alert=_noop_retire,
            oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
        )

    assert any("no tools" in record.getMessage() for record in caplog.records)


async def test_boot_reconnect_through_an_auth_challenge_posts_nothing_to_the_channel(monkeypatch, tmp_path):
    """Every OAuth server rediscovers its mode through a rejected request on every boot, silently.

    ``notify`` reaches the user's conversation, and only the OAuth provider's redirect handler may use
    it, when there is no usable cached token. A `notify` call from the challenge path itself would post
    a message on every single start, and would also destroy the signal that its absence from a log is
    what tells you token reuse is working.
    """
    posted = []

    async def recording_notify(message: str) -> None:
        posted.append(message)

    async def fake_connect(*, url=None, auth=None, **kw):
        if auth is None:
            raise RuntimeError("Client error '401 Unauthorized'")
        return _FakeClient(["get_positions"])

    monkeypatch.setattr(aio.MCPClient, "connect", fake_connect)
    config = _boot_config(MCPServerConfig(url="https://svc/mcp", name="svc"))
    connections = []

    await mcp.reconnect_mcp_servers(
        lambda fn: None,
        connections,
        config,
        notify=recording_notify,
        retire_alert=_noop_retire,
        oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
    )

    assert posted == []
    assert [(c.url, c.auth_mode, c.tools) for c in connections] == [("https://svc/mcp", "oauth", ["get_positions"])]


async def test_boot_reconnect_overlaps_the_handshakes(monkeypatch, tmp_path):
    """Two servers used to cost the sum of their handshakes, which on a real config was most of startup.

    Counted rather than timed: a wall-clock assertion on two sleeps is a flake waiting to happen, while
    the peak number of connects in flight is exactly the property that changed.
    """
    live = 0
    peak = 0

    async def fake_connect(url, **kw):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0)  # yield, so a concurrent connect can start before this one returns
        live -= 1
        return _FakeClient(["tool"]), "none"

    monkeypatch.setattr(mcp, "connect_mcp", fake_connect)
    config = _boot_config(
        MCPServerConfig(url="https://one/mcp", name="one"),
        MCPServerConfig(url="https://two/mcp", name="two"),
    )

    await mcp.reconnect_mcp_servers(
        lambda fn: None,
        [],
        config,
        notify=_noop_notify,
        retire_alert=_noop_retire,
        oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
    )

    assert peak == 2


async def test_boot_reconnect_attaches_in_config_order_not_answer_order(monkeypatch, tmp_path):
    """Which connection lands first in the list decides which server's tool wins a duplicate name when
    an agent is built, so it must follow config.toml rather than whichever endpoint answered first. The
    slow server is declared first, so an attach-as-they-answer implementation fails this.
    """

    async def fake_connect(url, **kw):
        if "slow" in url:
            await asyncio.sleep(0.05)
            return _FakeClient(["slow_tool"]), "none"
        return _FakeClient(["fast_tool"]), "none"

    monkeypatch.setattr(mcp, "connect_mcp", fake_connect)
    config = _boot_config(
        MCPServerConfig(url="https://slow/mcp", name="slow"),
        MCPServerConfig(url="https://fast/mcp", name="fast"),
    )
    connections = []

    await mcp.reconnect_mcp_servers(
        lambda fn: None,
        connections,
        config,
        notify=_noop_notify,
        retire_alert=_noop_retire,
        oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
    )

    assert [c.url for c in connections] == ["https://slow/mcp", "https://fast/mcp"]


async def test_boot_reconnect_keeps_the_healthy_server_when_another_fails(monkeypatch, tmp_path):
    """One unreachable server must not cost the others, which concurrency makes worth re-pinning: a
    single gather with the wrong error handling loses every result to one failure."""

    async def fake_connect(url, **kw):
        if "down" in url:
            raise RuntimeError("unreachable")
        return _FakeClient(["good_tool"]), "none"

    monkeypatch.setattr(mcp, "connect_mcp", fake_connect)
    config = _boot_config(
        MCPServerConfig(url="https://down/mcp", name="down"),
        MCPServerConfig(url="https://good/mcp", name="good"),
    )
    connections = []

    await mcp.reconnect_mcp_servers(
        lambda fn: None,
        connections,
        config,
        notify=_noop_notify,
        retire_alert=_noop_retire,
        oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
    )

    assert [c.url for c in connections] == ["https://good/mcp"]


# --- Local command servers --------------------------------------------------------------------------


async def test_a_command_server_connects_serves_its_tools_and_exits_on_close(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("KOKUA_TEST_MCP_VALUE", "passed-through")
    started = tmp_path / "started"
    script = Path(__file__).with_name("stdio_server.py")
    workdir = tmp_path / "work"
    workdir.mkdir()
    config = AssistantConfig(
        mcp_servers=[
            MCPServerConfig(
                name="local",
                command=sys.executable,
                args=(str(script), str(started)),
                env=("KOKUA_TEST_MCP_VALUE",),
                cwd=str(workdir),
            ),
            MCPServerConfig(name="broken", command=str(tmp_path / "no-such-binary"), env=("KOKUA_TEST_MCP_VALUE",)),
            MCPServerConfig(name="silent", command=sys.executable, args=("-c", "import time; time.sleep(30)")),
        ]
    )
    connections: list = []
    monkeypatch.setattr(mcp, "COMMAND_CONNECT_TIMEOUT", 3)
    caplog.set_level("WARNING", logger="kokua.mcp.servers")

    began = time.monotonic()
    await mcp.reconnect_mcp_servers(
        lambda fn: None,
        connections,
        config,
        notify=_noop_notify,
        retire_alert=_noop_retire,
        oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
    )

    assert time.monotonic() - began < 15, "a server that never answers the handshake held startup past its timeout"
    assert [connection.name for connection in connections] == ["local"]
    assert "Could not connect MCP server" in caplog.text
    assert "passed-through" not in caplog.text  # an env value never reaches the log, even in a traceback
    assert mcp.connection_for(config.mcp_servers[0], connections).tools == ["echo"]
    built = mcp_toolsets(config)[0].build(SimpleNamespace(state=SimpleNamespace(connections=connections)))
    assert [tool.__name__ for tool in built] == ["echo"]
    pid_line, value, cwd = started.read_text(encoding="utf-8").splitlines()
    assert value == "passed-through"
    assert os.path.realpath(cwd) == os.path.realpath(workdir)

    await connections[0].client.aclose()

    pid = int(pid_line)
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.1)
    pytest.fail(f"the command server (pid {pid}) was still running 5 seconds after its client closed")


async def test_cancelling_startup_stops_a_command_server_that_already_connected(tmp_path):
    started = tmp_path / "started"
    config = AssistantConfig(
        mcp_servers=[
            MCPServerConfig(
                name="local",
                command=sys.executable,
                args=(str(Path(__file__).with_name("stdio_server.py")), str(started)),
            ),
            MCPServerConfig(name="silent", command=sys.executable, args=("-c", "import time; time.sleep(30)")),
        ]
    )
    boot = asyncio.create_task(
        mcp.reconnect_mcp_servers(
            lambda fn: None,
            [],
            config,
            notify=_noop_notify,
            retire_alert=_noop_retire,
            oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
        )
    )
    for _ in range(100):
        if started.exists():
            break
        await asyncio.sleep(0.1)
    await asyncio.sleep(2)  # the handshake follows the pid file by well under a second
    boot.cancel()
    with pytest.raises(asyncio.CancelledError):
        await boot

    pid = int(started.read_text(encoding="utf-8").splitlines()[0])
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.1)
    pytest.fail(f"the connected command server (pid {pid}) outlived the cancelled startup")
