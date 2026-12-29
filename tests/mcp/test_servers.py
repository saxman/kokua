"""Unit tests for the auth-required heuristic that gates the runtime-add OAuth fallback."""

import asyncio

import pytest
from aimu import aio

from kokua.mcp import servers as mcp
from kokua.config import AssistantConfig, MCPServerConfig
from kokua.config.schema import ALL_TOOLSETS, AgentConfig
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
    assert mcp.resolve_server_token(server) == "secret"


def test_resolve_server_token_none_without_token_env():
    assert mcp.resolve_server_token(MCPServerConfig(url="https://svc/mcp", name="svc")) is None


def test_resolve_server_token_warns_when_env_unset(monkeypatch, caplog):
    monkeypatch.delenv("MISSING_MCP_TOKEN", raising=False)
    server = MCPServerConfig(url="https://svc/mcp", name="svc", token_env="MISSING_MCP_TOKEN")
    with caplog.at_level("WARNING"):
        assert mcp.resolve_server_token(server) is None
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


# --- Adding and removing while the configured servers connect ----------------------------------------


_URL = "https://svc/mcp"


def _connecting(tmp_path, state: str | None = None, **server_fields):
    """A connector whose one server, `stocks`, is in ``state``; it connects nothing by itself."""
    from kokua.mcp.startup import ServerState
    from tests.fakes import idle_connector

    config = AssistantConfig(data_dir=tmp_path, mcp_servers=[MCPServerConfig(url=_URL, name="stocks", **server_fields)])
    connector = idle_connector(config, [])
    if state is not None:
        connector._set("stocks", state=ServerState(state), reason="offline" if state == "failed" else "")
    return connector


def _answering(monkeypatch, tools=("quote",)):
    async def fake_connect(url, **kw):
        return _FakeClient(list(tools)), "none"

    monkeypatch.setattr(mcp, "connect_mcp", fake_connect)


@pytest.mark.parametrize("state", ["connecting", "signing_in"])
async def test_adding_a_server_already_in_progress_starts_nothing(tmp_path, state):
    connector = _connecting(tmp_path, state)

    with pytest.raises(mcp.AlreadyConnecting) as refused:
        await mcp.add_server([], _URL, connector=connector, **_kwargs(tmp_path))

    assert refused.value.url == _URL and refused.value.status.state == state


@pytest.mark.parametrize("state", ["failed", "removed"])
async def test_adding_a_configured_server_that_is_not_connected_connects_it(monkeypatch, tmp_path, state):
    _answering(monkeypatch)
    connector = _connecting(tmp_path, state)
    connections = []

    result = await mcp.add_server(connections, _URL, connector=connector, **_kwargs(tmp_path))

    assert result.configured is True and len(connections) == 1
    assert connector.status("stocks").state == "connected"


async def test_adding_a_connected_server_is_refused_and_a_new_one_is_not_configured(monkeypatch, tmp_path):
    _answering(monkeypatch)
    connector = _connecting(tmp_path, "connected")
    connections = [mcp.ServerConnection(url=_URL, client=None, tools=[], auth_mode="none")]

    with pytest.raises(mcp.AlreadyConnected):
        await mcp.add_server(connections, _URL, connector=connector, **_kwargs(tmp_path))

    result = await mcp.add_server(connections, "https://new/mcp", connector=connector, **_kwargs(tmp_path))
    assert result.configured is False


async def test_adding_back_a_removed_server_keeps_the_name_the_config_uses(monkeypatch, tmp_path):
    """Its entry is gone from the file, so a name derived from the URL would leave every list that
    names it naming nothing, which stops the next start."""
    _answering(monkeypatch)
    config_path = tmp_path / "config.toml"

    await mcp.add_server(
        [], _URL, connector=_connecting(tmp_path, "removed"), **_kwargs(tmp_path), taken_names={"stocks"}
    )

    assert 'name = "stocks"' in config_path.read_text(encoding="utf-8")


def _sign_in_waiting(monkeypatch, url="https://other/mcp"):
    from kokua.mcp import auth

    monkeypatch.setitem(auth._waiting, "state", auth.WaitingSignIn(url, "http://localhost:1/callback"))


async def _requires_sign_in(*, url=None, auth=None, **kw):
    if auth is None:
        raise Exception("401 Unauthorized")
    return _FakeClient([])


async def test_adding_during_another_servers_sign_in_says_so_at_once(monkeypatch, tmp_path):
    monkeypatch.setattr(aio.MCPClient, "connect", _requires_sign_in)
    _sign_in_waiting(monkeypatch)

    async with mcp._OAUTH_CONNECT_LOCK:
        with pytest.raises(mcp.SignInPending) as refused:
            await asyncio.wait_for(mcp.add_server([], _URL, **_kwargs(tmp_path)), 1)

    assert refused.value.url == "https://other/mcp"


async def test_a_sign_in_posted_while_an_add_waits_ends_the_wait(monkeypatch, tmp_path):
    monkeypatch.setattr(aio.MCPClient, "connect", _requires_sign_in)
    asyncio.get_running_loop().call_later(0.15, _sign_in_waiting, monkeypatch)

    async with mcp._OAUTH_CONNECT_LOCK:
        with pytest.raises(mcp.SignInPending):
            await asyncio.wait_for(mcp.add_server([], _URL, **_kwargs(tmp_path)), 1)


async def test_an_add_waits_out_a_silent_token_reuse(monkeypatch, tmp_path):
    """The lock is held for a saved token's handshake too, which ends by itself."""
    monkeypatch.setattr(aio.MCPClient, "connect", _requires_sign_in)
    await mcp._OAUTH_CONNECT_LOCK.acquire()
    asyncio.get_running_loop().call_later(0.15, mcp._OAUTH_CONNECT_LOCK.release)

    result = await asyncio.wait_for(mcp.add_server([], _URL, **_kwargs(tmp_path)), 1)

    assert result.auth_mode == "oauth"


@pytest.mark.parametrize("state", ["connecting", "signing_in", "failed"])
async def test_removing_a_server_that_is_not_connected_forgets_it(tmp_path, state):
    config_path = tmp_path / "config.toml"
    config_path.write_text(f'[[mcp.server]]\nurl = "{_URL}"\nname = "stocks"\n', encoding="utf-8")
    connector = _connecting(tmp_path, state)

    result = await mcp.remove_server([], _URL, connector=connector, **_remove_kwargs(tmp_path))

    assert result.freed_tool_names == []
    assert _URL not in config_path.read_text(encoding="utf-8")
    assert connector.status("stocks").state == "removed"


async def test_removing_a_connected_server_records_it(tmp_path):
    connector = _connecting(tmp_path, "connected")
    connections = [mcp.ServerConnection(url=_URL, client=_FakeClient(), tools=["quote"], auth_mode="none")]

    await mcp.remove_server(connections, _URL, connector=connector, **_remove_kwargs(tmp_path))

    assert connections == [] and connector.status("stocks").state == "removed"


async def test_removing_a_server_twice_is_refused(tmp_path):
    with pytest.raises(mcp.NotConnected):
        await mcp.remove_server([], _URL, connector=_connecting(tmp_path, "removed"), **_remove_kwargs(tmp_path))


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"agents": {"a": AgentConfig(available=["time", "stocks"])}}, ["agents.a.tools.available"]),
        (
            {"agents": {"a": AgentConfig(available=["stocks"], resident=["stocks"])}},
            ["agents.a.tools.available", "agents.a.tools.resident"],
        ),
        ({"agents": {"a": AgentConfig(confirm=["stocks.buy"], review=[])}}, ["agents.a.tools.confirm"]),
        ({"agents": {"a": AgentConfig(confirm=[], review=["stocks.*"])}}, ["agents.a.tools.review"]),
        ({"default_confirm": ["stocks"]}, ["assistant.tools.confirm"]),
        ({"default_review": ["stocks.buy"]}, ["assistant.tools.review"]),
        ({"never_auto_approve": ["stocks.buy"]}, ["security.never_auto_approve"]),
        ({"agents": {"a": AgentConfig(available=ALL_TOOLSETS)}, "default_confirm": ["stockstar.buy"]}, []),
    ],
)
def test_references_to_finds_every_setting_that_names_a_server(tmp_path, overrides, expected):
    base = {"default_confirm": [], "default_review": [], "never_auto_approve": []}
    config = AssistantConfig(data_dir=tmp_path, **{**base, **overrides})

    assert mcp.references_to(config, "stocks") == expected
