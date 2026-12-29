"""The ``mcp`` toolset: how a runtime add/remove is reported back to the model."""

from aimu import aio

from kokua.toolsets.mcp import make_mcp_tools
from kokua.mcp.auth import OAuthSettings
from tests.helpers import core_table


async def _noop_notify(message: str, **fields) -> None:
    return None


async def _noop_retire(group: str) -> None:
    return None


def _tools(tmp_path, connections=None, **kwargs):
    return make_mcp_tools(
        lambda fn: None,
        connections if connections is not None else [],
        notify=_noop_notify,
        retire_alert=_noop_retire,
        oauth=OAuthSettings(storage_dir=tmp_path / "oauth"),
        config_path=tmp_path / "config.toml",
        **kwargs,
    )


async def test_add_relays_the_bearer_token_instruction(monkeypatch, tmp_path):
    async def fake_connect(*, url=None, auth=None, **kw):
        if auth is None:
            raise Exception("401 Unauthorized")
        raise Exception("Registration failed: 404")

    monkeypatch.setattr(aio.MCPClient, "connect", fake_connect)

    add_mcp_server, _ = _tools(tmp_path)
    message = await add_mcp_server(url="https://git.example/mcp")

    assert "bearer token" in message.lower()
    assert "git.example" in message


async def test_add_reports_a_connection_failure_with_its_cause(monkeypatch, tmp_path):
    from kokua.mcp import servers

    async def fake_connect(url, **kw):
        raise Exception(f"refused {url}")

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)

    add_mcp_server, _ = _tools(tmp_path)

    assert "refused https://svc/mcp" in await add_mcp_server(url="https://svc/mcp")


async def test_add_reports_an_already_connected_server(tmp_path):
    from kokua.mcp.servers import ServerConnection

    connections = [ServerConnection(url="https://svc/mcp", client=None, tools=[], auth_mode="none")]
    add_mcp_server, _ = _tools(tmp_path, connections)

    message = await add_mcp_server(url="https://svc/mcp")

    assert "Already connected" in message and "remove_mcp_server" in message


async def test_add_says_a_new_server_reaches_nothing_until_a_restart(monkeypatch, tmp_path):
    """The load-bearing qualifier: the toolset registry is built once at startup, so a model that
    reads this must not promise the user it can use the server in this conversation."""

    class FakeClient:
        async def as_tools(self):
            return [_named("search_docs")]

    async def fake_connect(url, **kw):
        return FakeClient(), "none"

    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", fake_connect)

    add_mcp_server, _ = _tools(tmp_path)
    message = await add_mcp_server(url="https://svc/mcp")

    assert "search_docs" in message
    assert "cannot call these yourself" in message.lower()
    assert "restart" in message.lower()


async def _added(monkeypatch, tmp_path, auth_mode):
    class FakeClient:
        async def as_tools(self):
            return [_named("search_docs")]

    async def fake_connect(url, **kw):
        return FakeClient(), auth_mode

    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", fake_connect)
    add_mcp_server, _ = _tools(tmp_path)
    return await add_mcp_server(url="https://svc/mcp")


async def test_a_persisted_result_says_an_all_agent_gets_it_after_a_restart(monkeypatch, tmp_path):
    message = await _added(monkeypatch, tmp_path, "none")

    assert 'available = "all"' in message
    assert "restart" in message.lower()


async def test_a_new_server_says_nothing_can_use_it_this_session(monkeypatch, tmp_path):
    message = await _added(monkeypatch, tmp_path, "none")

    assert "Nothing can use them this session" in message
    assert "load_tools" not in message


def _configured(tmp_path, state, **config_overrides):
    """The tools over a config whose one server, `stocks`, is in ``state``."""
    from kokua.config import AssistantConfig, MCPServerConfig
    from kokua.mcp.startup import ServerState
    from tests.fakes import idle_connector

    base = {"default_confirm": [], "default_review": []}
    config = AssistantConfig(
        data_dir=tmp_path,
        mcp_servers=[MCPServerConfig(url="https://svc/mcp", name="stocks")],
        **{**base, **config_overrides},
    )
    connector = idle_connector(config, [])
    connector._set("stocks", state=ServerState(state))
    return _tools(tmp_path, connector=connector, config=config)


async def test_adding_a_configured_server_says_an_agent_can_load_it_now(monkeypatch, tmp_path):
    class FakeClient:
        async def as_tools(self):
            return [_named("search_docs")]

    async def fake_connect(url, **kw):
        return FakeClient(), "none"

    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", fake_connect)
    add_mcp_server, _ = _configured(tmp_path, "failed")

    message = await add_mcp_server(url="https://svc/mcp")

    assert "An agent that lists this server in available can now load it with load_tools." in message
    assert "An agent that already held its tools" in message and "new conversation" in message


async def test_adding_a_server_in_progress_says_what_it_is_doing(tmp_path):
    connecting, _ = _configured(tmp_path, "connecting")
    signing_in, _ = _configured(tmp_path, "signing_in")

    assert await connecting(url="https://svc/mcp") == "https://svc/mcp is already connecting."
    assert await signing_in(url="https://svc/mcp") == "https://svc/mcp is waiting for the user to approve its sign-in."


async def test_adding_during_another_sign_in_names_it(monkeypatch, tmp_path):
    from kokua.mcp import servers

    async def fake_connect(url, **kw):
        raise servers.SignInPending("https://other/mcp")

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)
    add_mcp_server, _ = _tools(tmp_path)

    assert await add_mcp_server(url="https://svc/mcp") == (
        "Another server, https://other/mcp, is waiting for the user to approve a sign-in, and only one can run "
        "at a time. Ask them to finish that one, then add this again."
    )


async def test_removing_a_server_the_config_still_names_says_where(tmp_path):
    """The next start refuses a list naming no toolset, and `[agents.*]` is locked, so the user has to
    be told what to edit while there is still a running assistant to tell them."""
    from kokua.config.schema import AgentConfig

    _, remove_mcp_server = _configured(
        tmp_path,
        "failed",
        agents={"assistant": AgentConfig(available=["mcp", "stocks"])},
        default_review=["stocks.buy"],
    )

    assert (
        "config.toml still names it in assistant.tools.review, agents.assistant.tools.available. Tell the user to "
        "take it out there, because Kokua will not start while it is named."
    ) in await remove_mcp_server(url="https://svc/mcp")


async def test_removing_a_server_nothing_names_warns_of_nothing(tmp_path):
    _, remove_mcp_server = _configured(tmp_path, "failed")

    assert await remove_mcp_server(url="https://svc/mcp") == (
        "Forgot https://svc/mcp. It was not connected, so no tools were lost."
    )


async def test_a_bearer_result_promises_no_reach_and_says_no_restart_brings_it_back(monkeypatch, tmp_path):
    message = await _added(monkeypatch, tmp_path, "bearer")

    assert 'available = "all"' not in message
    assert "no restart brings it back" in message
    assert "[[mcp.server]]" in message and "token_env" in message
    assert "[mcp]" not in message
    assert "no agent can name a server added at runtime, so nothing can use it" in message
    assert "A sub-agent you spawn can" not in message
    assert "with url, name and token_env" in message and "and restarts Kokua." in message


async def test_remove_reports_an_unconnected_server(tmp_path):
    _, remove_mcp_server = _tools(tmp_path)

    assert "No MCP server is connected" in await remove_mcp_server(url="https://svc/mcp")


async def test_remove_lists_only_the_names_it_actually_freed(tmp_path):
    """A same-named tool from another still-connected server is not reported as gone."""
    from kokua.mcp.servers import ServerConnection

    class FakeClient:
        async def aclose(self):
            return None

    going = ServerConnection(url="https://a/mcp", client=FakeClient(), tools=["shared", "only_here"], auth_mode="none")
    staying = ServerConnection(url="https://b/mcp", client=FakeClient(), tools=["shared"], auth_mode="none")
    _, remove_mcp_server = _tools(tmp_path, [going, staying])

    message = await remove_mcp_server(url="https://a/mcp")

    assert "only_here" in message and "shared" not in message
    assert "sub-agent you spawn from now on" in message


def _named(name):
    def fn():
        return None

    fn.__name__ = name
    return fn


def test_the_toolset_builds_the_add_and_remove_tools(tmp_path):
    """What the entry-point table hands the registry, asserted beside the tool behavior above."""
    from kokua.config.schema import AssistantConfig
    from kokua.registry import LiveState, ToolsetContext
    from kokua.toolsets.mcp import TOOLSET

    state = LiveState(
        config=AssistantConfig(data_dir=tmp_path),
        for_each_agent=lambda apply: None,
        oauth=OAuthSettings(storage_dir=tmp_path),
        refresh_workers=lambda agent: None,
    )
    ctx = ToolsetContext(state=state, agent=object(), agent_name="assistant")

    assert {fn.__name__ for fn in TOOLSET.build(ctx)} == {"add_mcp_server", "remove_mcp_server"}


async def test_a_server_added_at_runtime_is_named_clear_of_every_registry_name(monkeypatch, tmp_path):
    """A URL-derived name lands in the registry at the next start, beside every toolset, skill, and
    collection part. Disambiguated only against other servers, a server on host `notes` would claim the
    name of the `notes` collection, and that next start would refuse the config."""
    import dataclasses

    from kokua.config import file as settings
    from kokua.config.schema import AgentConfig, AssistantConfig, DocumentCollectionConfig
    from kokua.core.agents import build_registry
    from kokua.mcp import servers
    from kokua.registry.context import LiveState, ToolsetContext
    from kokua.toolsets.mcp import TOOLSET

    class _Client:
        async def as_tools(self):
            return []

    async def fake_connect(url, **kw):
        return _Client(), "none"

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)
    vault = tmp_path / "vault"
    vault.mkdir()
    config_path = tmp_path / "config.toml"
    config_path.write_text("", encoding="utf-8")
    config = AssistantConfig(
        data_dir=tmp_path / "data",
        config_path=config_path,
        agents={"assistant": AgentConfig(available=["mcp", "notes"])},
        entry_agent="assistant",
        document_collections=[DocumentCollectionConfig("notes", vault)],
    )
    state = LiveState(config=config, registry=build_registry(config), for_each_agent=lambda fn: None)
    add_mcp_server, _ = TOOLSET.build(ToolsetContext(state=state, agent=None, agent_name="assistant"))

    await add_mcp_server(url="https://notes/mcp")

    (server,) = settings.load(str(config_path), table=core_table())["mcp_servers"]
    assert server.name == "notes-2"
    build_registry(dataclasses.replace(config, mcp_servers=[server]))  # must not raise


async def test_a_server_name_avoids_a_collection_added_this_session(monkeypatch, tmp_path):
    """A collection `add_document_collection` persisted is on file and not in the registry, and the next start
    would refuse a server of the same name, so the derived name is disambiguated against it."""
    from kokua.config.schema import AssistantConfig
    from kokua.mcp import servers
    from kokua.registry import LiveState, ToolsetContext
    from kokua.toolsets.mcp import TOOLSET

    async def fake_connect(url, **kw):
        class Client:
            async def as_tools(self):
                return []

        return Client(), "none"

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)
    folder = tmp_path / "papers"
    folder.mkdir()
    config_path = tmp_path / "config.toml"
    config_path.write_text(f'[[documents.collection]]\nname = "broker-example"\npath = "{folder}"\n', encoding="utf-8")
    state = LiveState(config=AssistantConfig(data_dir=tmp_path / "data", config_path=config_path))
    tools = {fn.__name__: fn for fn in TOOLSET.build(ToolsetContext(state=state, agent=None, agent_name="a"))}

    await tools["add_mcp_server"](url="https://broker.example/mcp")

    assert 'name = "broker-example-2"' in config_path.read_text()
    state.close()
