"""What `Assistant.create` does, and what it deliberately leaves to `Assistant.start`.

The split exists so a front end can paint a conversation list without waiting on a remote MCP
handshake. These tests pin both halves: that `create` reaches no network and builds no agent, and
that `start` does both and can be called twice safely.
"""

from __future__ import annotations

import asyncio

import pytest

from kokua.config import AssistantConfig, ConfigError, MCPServerConfig
from kokua.config.schema import AgentConfig
from kokua.core.assistant import Assistant
from tests.channels import FakeChannel, example_agents, planning_settings
from tests.helpers import MockAsyncModelClient


def _config(tmp_path, **overrides) -> AssistantConfig:
    base = {
        "data_dir": tmp_path,
        "agents": example_agents(),
        "entry_agent": "assistant",
        "toolset_settings": planning_settings(),
    }
    base.update(overrides)
    return AssistantConfig(**base)


class _FakeClient:
    def __init__(self, tool_names=()):
        self._tool_names = list(tool_names)

    async def as_tools(self):
        def named(name):
            def fn():
                return None

            fn.__name__ = name
            return fn

        return [named(name) for name in self._tool_names]

    async def aclose(self):
        return None


async def test_create_connects_no_mcp_server(tmp_path, monkeypatch):
    """The reason the split exists: nothing in `create` may wait on a remote endpoint."""
    from kokua.mcp import servers

    calls = []

    async def fake_connect(url, **kw):
        calls.append(url)
        return _FakeClient(["remote_tool"]), "none"

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)
    cfg = _config(tmp_path, mcp_servers=[MCPServerConfig(url="https://svc/mcp", name="svc")])

    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))

    assert calls == []
    assert assistant._mcp_servers == []


async def test_start_connects_the_configured_servers(tmp_path, monkeypatch):
    from kokua.mcp import servers

    async def fake_connect(url, **kw):
        return _FakeClient(["remote_tool"]), "none"

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)
    cfg = _config(tmp_path, mcp_servers=[MCPServerConfig(url="https://svc/mcp", name="svc")])

    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    await assistant._state.servers.wait_until_settled()

    assert [c.url for c in assistant._mcp_servers] == ["https://svc/mcp"]


async def test_start_twice_connects_once(tmp_path, monkeypatch):
    """`run` calls it too, so a front end that called it itself must not pay twice: a second connect
    would append the same server to the live connection list a second time."""
    from kokua.mcp import servers

    calls = []

    async def fake_connect(url, **kw):
        calls.append(url)
        return _FakeClient(["remote_tool"]), "none"

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)
    cfg = _config(tmp_path, mcp_servers=[MCPServerConfig(url="https://svc/mcp", name="svc")])

    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    await assistant.start()
    await assistant._state.servers.wait_until_settled()

    assert calls == ["https://svc/mcp"]
    assert len(assistant._mcp_servers) == 1


async def test_a_failed_start_does_not_retry(tmp_path, monkeypatch):
    """`_started` is set before the body runs, so a failed start is terminal rather than retryable.

    A bad approval entry is a config mistake the user has to fix, not a transient worth retrying. The
    servers have begun connecting by the time it is raised, so a second `start()` that retried would
    connect each of them twice.
    """
    from kokua.mcp import servers

    calls = []

    async def fake_connect(url, **kw):
        calls.append(url)
        return _FakeClient(["remote_tool"]), "none"

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)
    cfg = _config(
        tmp_path,
        mcp_servers=[MCPServerConfig(url="https://svc/mcp", name="svc")],
        default_confirm=["execute_pythn"],
    )
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))

    with pytest.raises(ConfigError):
        await assistant.start()

    await assistant.start()  # does not raise again, and does not retry the connect
    await assistant._state.servers.wait_until_settled()

    assert calls == ["https://svc/mcp"]
    assert len(assistant._mcp_servers) == 1


async def test_create_builds_no_agent_and_start_does(tmp_path):
    """A built agent means a resolved model, which on a real config is a further second of startup."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assert assistant._registry.live_agents() == []

    await assistant.start()

    assert assistant._registry.live_agents() != []


async def test_start_validates_the_approval_gates(tmp_path):
    """`confirm_tools` can only be checked once every tool exists, which is now a `start` concern.
    A gate naming no real tool is a hard error rather than a prompt that never comes."""
    assistant = await Assistant.create(
        _config(tmp_path, default_confirm=["execute_pythn"]), FakeChannel(), client=MockAsyncModelClient([])
    )

    with pytest.raises(ConfigError) as error:
        await assistant.start()

    assert "execute_pythn" in str(error.value)


async def test_run_starts_an_assistant_that_was_never_started(tmp_path):
    """The bound on the two-phase hazard: serving implies started, so the only way to hold an
    unstarted assistant is to deliberately never serve it."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    # Bounded, like the only other tests that drive `run()` (tests/core/test_turns.py): `run()` joins a
    # TaskGroup that includes the scheduler, and there is no pytest-timeout here, so an unbounded await
    # on a serve loop that failed to come down would hang the suite rather than fail one test.
    await asyncio.wait_for(assistant.run(), timeout=5.0)

    assert assistant._registry.live_agents() != []


def test_booting_the_shipped_config_imports_neither_torch_nor_sentence_transformers(tmp_path):
    """Constructing an `hf:` embedding client imports AIMU's HF provider, which imports torch: seconds
    added to every startup. Startup must not build the client, so a bad `[documents].embedding_model`
    is the first documents build's error instead. Run in a subprocess, so an import made earlier in this
    process cannot mask a regression; it uses the real `embedding_client_for`, not the suite's stub."""
    import os
    import subprocess
    import sys
    import textwrap

    home = tmp_path / "home"
    home.mkdir()
    script = textwrap.dedent(
        """
        import asyncio, sys
        from kokua import cli
        from kokua.config import file as settings
        from tests.channels import FakeChannel

        (cli.settings.resolve_path(None)[0]).write_text(settings.example_text(), encoding="utf-8")
        config = cli.resolve_config(cli.build_arg_parser().parse_args([]))
        from kokua.core.assistant import Assistant

        asyncio.run(Assistant.create(config, FakeChannel()))
        heavy = sorted(m for m in ("torch", "sentence_transformers") if m in sys.modules)
        print("HEAVY:" + ",".join(heavy))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "KOKUA_HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "HEAVY:"


def test_building_an_hf_embedding_client_imports_neither_torch_nor_sentence_transformers():
    """A resident `documents` toolset builds its embedding client while the entry agent is wired, on the event
    loop, and building one for an `hf:` model imports torch: seconds during which the server answers nothing.
    So the client builds on first use, inside a search. A subprocess, for the reason the test above gives."""
    import subprocess
    import sys

    script = (
        "import sys\n"
        "from kokua.registry.context import embedding_client_for\n"
        "embedding_client_for('hf:BAAI/bge-base-en-v1.5')\n"
        "print('HEAVY:' + ','.join(sorted(m for m in ('torch', 'sentence_transformers') if m in sys.modules)))\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "HEAVY:"


async def test_start_reports_connecting_with_server_names_then_building(tmp_path, monkeypatch):
    """What a front end shows while startup waits: first the servers the agent would hold, then the tool build."""
    from kokua.core.assistant import StartupStep
    from kokua.mcp import servers

    async def fake_connect(url, **kw):
        return _FakeClient(["remote_tool"]), "none"

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)
    cfg = _config(
        tmp_path,
        agents={"assistant": AgentConfig(available=["github", "stocks"])},
        default_confirm=[],
        default_review=[],
        mcp_servers=[
            MCPServerConfig(url="https://one/mcp", name="github"),
            MCPServerConfig(url="https://two/mcp", name="stocks"),
        ],
    )
    steps = []

    async def progress(step):
        steps.append(step)

    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start(progress=progress)

    assert steps == [StartupStep("connecting", ("github", "stocks")), StartupStep("building")]


async def test_start_with_no_mcp_servers_reports_only_building(tmp_path):
    from kokua.core.assistant import StartupStep

    steps = []

    async def progress(step):
        steps.append(step)

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start(progress=progress)

    assert steps == [StartupStep("building")]


async def test_a_progress_callback_that_raises_does_not_stop_start(tmp_path):
    """A notice is never worth a failed start, the same rule the shadowed-tool notices follow."""

    async def progress(step):
        raise RuntimeError("the page went away")

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start(progress=progress)

    assert assistant._registry.live_agents() != []


# --- starting without waiting for every server ----------------------------------------------------


_REMOTE = MCPServerConfig(url="https://svc/mcp", name="remote")


def _server_config(tmp_path, *, resident: bool, **overrides) -> AssistantConfig:
    """One agent that may use the server `remote`, holding it from its first turn or loading it on demand."""
    tools = {} if resident else {"resident": ["time"]}
    base = {
        "agents": {"assistant": AgentConfig(available=["time", "remote"], **tools)},
        "mcp_servers": [_REMOTE],
        "default_confirm": [],
        "default_review": [],
    }
    return _config(tmp_path, **{**base, **overrides})


def _gated_connect(monkeypatch, *, sign_in: bool = False) -> asyncio.Event:
    """Hold every connect until the returned event is set, posting a sign-in link first when asked."""
    from kokua.mcp import servers

    release = asyncio.Event()

    async def connect(url, *, notify, **kw):
        if sign_in:
            await notify("authorize", url="https://auth/x", group=f"mcp-auth:{url}")
        await release.wait()
        return _FakeClient(["remote_tool"]), "none"

    monkeypatch.setattr(servers, "connect_mcp", connect)
    return release


async def _started(config, **kwargs) -> Assistant:
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await asyncio.wait_for(assistant.start(**kwargs), 3)
    return assistant


def _held(assistant) -> set[str]:
    return {tool.__name__ for tool in assistant._agent.tools}


async def test_start_does_not_wait_for_a_server_loaded_on_demand(tmp_path, monkeypatch):
    from kokua.core.assistant import StartupStep

    release = _gated_connect(monkeypatch)
    steps = []

    async def progress(step):
        steps.append(step)

    assistant = await _started(_server_config(tmp_path, resident=False), progress=progress)
    assert steps == [StartupStep("building")] and assistant._mcp_servers == []

    release.set()
    await assistant._state.servers.wait_until_settled()
    assert (await assistant._agent.load_tool_group("remote")).startswith("Loaded 'remote':")
    await assistant.aclose()


async def test_start_waits_a_bounded_time_for_a_resident_server(tmp_path, monkeypatch):
    from kokua.core import server_status

    monkeypatch.setattr(server_status, "STARTUP_WAIT_SECONDS", 0.05)
    release = _gated_connect(monkeypatch)
    assistant = await _started(_server_config(tmp_path, resident=True))
    assert "remote_tool" not in _held(assistant)

    release.set()
    await assistant._state.servers.wait_until_settled()
    assert (await assistant._agent.load_tool_group("remote")).startswith("Loaded 'remote':")
    await assistant.aclose()


async def test_a_resident_server_that_answers_in_time_is_held_from_the_first_turn(tmp_path, monkeypatch):
    _gated_connect(monkeypatch).set()
    assistant = await _started(_server_config(tmp_path, resident=True))

    assert "remote_tool" in _held(assistant)


async def test_start_does_not_wait_for_a_sign_in(tmp_path, monkeypatch):
    """Against the real five-second limit: a posted link ends the wait at once."""
    _gated_connect(monkeypatch, sign_in=True)
    assistant = await _started(_server_config(tmp_path, resident=True))

    assert "remote_tool" not in _held(assistant)
    await assistant.aclose()


async def test_start_waits_for_a_server_the_open_conversation_had_loaded(tmp_path, monkeypatch):
    """Reloading the page rebuilds the agent, which restores what its conversation loaded. Without a wait
    that would take a working server's tools away from a conversation already using them."""
    release = _gated_connect(monkeypatch)
    config = _server_config(tmp_path, resident=False)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    session = assistant._session
    call = {"id": "a", "type": "function", "function": {"name": "load_tools", "arguments": '{"name": "remote"}'}}
    session.messages = [
        {"role": "user", "content": "use it"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "a", "content": "Loaded 'remote': remote_tool."},
        {"role": "assistant", "content": "done"},
    ]
    assistant._store.save(session)
    asyncio.get_running_loop().call_later(0.1, release.set)

    await asyncio.wait_for(assistant.start(), 3)

    assert "remote_tool" in _held(assistant)


async def test_an_offline_resident_server_with_an_approval_entry_does_not_stop_start(tmp_path, monkeypatch):
    """Regression: it built no tools, so its entry gated nothing and startup refused the whole config."""
    from kokua.core.agents import deferred_for
    from kokua.mcp import servers

    async def refuse(url, **kw):
        raise ConnectionError("offline")

    monkeypatch.setattr(servers, "connect_mcp", refuse)
    config = _server_config(tmp_path, resident=True, default_confirm=["remote"])
    assistant = await _started(config)

    assert deferred_for(config, assistant._state.registry, "assistant") == ["remote"]


async def test_a_late_resident_servers_gate_holds_from_its_first_load(tmp_path, monkeypatch):
    from kokua.core import server_status

    monkeypatch.setattr(server_status, "STARTUP_WAIT_SECONDS", 0.05)
    release = _gated_connect(monkeypatch)
    assistant = await _started(_server_config(tmp_path, resident=True, default_confirm=["remote"]))
    assert "remote_tool" not in assistant._human.policies.for_agent("assistant").confirm

    release.set()
    await assistant._state.servers.wait_until_settled()
    await assistant._agent.load_tool_group("remote")

    assert "remote_tool" in assistant._human.policies.for_agent("assistant").confirm


async def test_a_misnamed_gate_refuses_a_late_servers_load(tmp_path, monkeypatch):
    """Fails closed: an entry naming a tool the server does not have would otherwise gate nothing."""
    from kokua.core import server_status

    monkeypatch.setattr(server_status, "STARTUP_WAIT_SECONDS", 0.05)
    release = _gated_connect(monkeypatch)
    assistant = await _started(_server_config(tmp_path, resident=True, default_confirm=["remote.typo"]))
    release.set()
    await assistant._state.servers.wait_until_settled()

    result = await assistant._agent.load_tool_group("remote")

    assert result.startswith("Could not load 'remote':") and "remote.typo" in result
    assert "remote_tool" not in _held(assistant)


async def test_two_assistants_on_one_config_do_not_share_the_mark(tmp_path, monkeypatch):
    """The web front end builds each connection's assistant on one config object."""
    from kokua.core import server_status

    monkeypatch.setattr(server_status, "STARTUP_WAIT_SECONDS", 0.05)
    release = _gated_connect(monkeypatch)
    config = _server_config(tmp_path, resident=True)
    late = await _started(config)
    await late.aclose()

    release.set()
    on_time = await _started(config)

    assert late._state.registry.on_demand == {"remote"} and on_time._state.registry.on_demand == frozenset()
    assert "remote_tool" in _held(on_time)


async def test_closing_during_a_connect_leaves_nothing_running(tmp_path, monkeypatch):
    _gated_connect(monkeypatch)
    assistant = await _started(_server_config(tmp_path, resident=False))

    await assistant.aclose()

    assert all(task.done() for task in assistant._state.servers._tasks.values())


async def test_which_of_two_servers_keeps_a_shared_tool_name_follows_the_config(tmp_path, monkeypatch):
    """Servers are recorded as they answer, so the order they are declared in has to decide instead."""
    from kokua.mcp import servers

    async def connect(url, **kw):
        if "first" in url:
            await asyncio.sleep(0.05)
        client = _FakeClient(["shared"])
        tools = await client.as_tools()
        tools[0].__doc__ = url
        client.as_tools = lambda: asyncio.sleep(0, tools)
        return client, "none"

    monkeypatch.setattr(servers, "connect_mcp", connect)
    config = _config(
        tmp_path,
        agents={"assistant": AgentConfig(available=["first", "second"])},
        mcp_servers=[
            MCPServerConfig(url="https://first/mcp", name="first"),
            MCPServerConfig(url="https://second/mcp", name="second"),
        ],
        default_confirm=[],
        default_review=[],
    )
    assistant = await _started(config)

    assert [connection.name for connection in assistant._mcp_servers] == ["second", "first"]
    (shared,) = [tool for tool in assistant._agent.tools if tool.__name__ == "shared"]
    assert shared.__doc__ == "https://first/mcp"


async def test_a_failed_server_raises_one_alert_and_a_healthy_one_raises_none(tmp_path, monkeypatch):
    from kokua.mcp import servers
    from tests.channels import AlertCapturingChannel

    async def connect(url, **kw):
        if "bad" in url:
            raise ConnectionError("offline")
        return _FakeClient(["remote_tool"]), "none"

    monkeypatch.setattr(servers, "connect_mcp", connect)
    config = _config(
        tmp_path,
        agents={"assistant": AgentConfig(available=["good", "bad"])},
        mcp_servers=[
            MCPServerConfig(url="https://good/mcp", name="good"),
            MCPServerConfig(url="https://bad/mcp", name="bad"),
        ],
        default_confirm=[],
        default_review=[],
    )
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    await assistant.start()
    await asyncio.gather(*assistant._state.servers._tasks.values())

    ((text, _, _, group),) = [alert for alert in channel.alerts if "MCP server" in alert[0]]
    assert "'bad' could not connect: offline." in text
    assert group == assistant._state.servers.status("bad").alert_group
