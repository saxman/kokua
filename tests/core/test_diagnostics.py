"""The /diag command."""

from __future__ import annotations

import asyncio


from aimu.aio.channels.base import Channel, ChannelMessage

from kokua.core.assistant import Assistant
from tests.channels import _config, delegating_agents
from tests.fakes import _BlockingStreamClient
from tests.helpers import MockAsyncModelClient


async def test_diag_command_does_not_start_a_turn(tmp_path):
    class _DiagOnly(Channel):
        name = "fake"

        def __init__(self):
            self.sent: list[str] = []

        async def receive(self):
            yield ChannelMessage(text="/diag", channel="fake")

        async def send(self, content, *, reply_to=None):
            if isinstance(content, str):
                self.sent.append(content)
            else:
                async for _ in content:
                    pass

    channel = _DiagOnly()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    await assistant._serve_channel()
    assert assistant._tracker.get(assistant._active_id) is None  # /diag must not dispatch a turn
    assert any("turn in flight: no" in s.lower() for s in channel.sent)


class _DiagChannel(Channel):
    """Yields a normal message, waits until the turn is running, then yields '/diag'."""

    name = "fake"

    def __init__(self, started):
        self._started = started
        self.sent: list[str] = []

    async def receive(self):
        yield ChannelMessage(text="long task", channel="fake")
        await self._started.wait()
        yield ChannelMessage(text="/diag", channel="fake")

    async def send(self, content, *, reply_to=None):
        if isinstance(content, str):
            self.sent.append(content)
            return
        async for _ in content:
            pass


async def test_diag_reports_wedged_turn_with_stack(tmp_path):
    client = _BlockingStreamClient()
    channel = _DiagChannel(client.started)
    assistant = await Assistant.create(_config(tmp_path), channel, client=client)

    await assistant._serve_channel()  # starts the hung turn, then answers /diag while it is wedged
    report = "\n".join(channel.sent)
    assert "turn in flight: yes" in report.lower()
    assert "active turns: 1" in report.lower()
    assert "stuck turn stack" in report.lower()

    # cleanup: cancel the hung turn
    info = assistant._tracker.get(assistant._active_id)
    if info is not None:
        info.handle.cancel()
        await asyncio.gather(info.handle.task, return_exceptions=True)


async def test_diag_reports_the_model_each_agent_runs_on(tmp_path):
    """The model is read once at startup, so /diag is where a terminal session says which one it is (the
    web header is the page's answer to the same question, off the same `build.model_record`) -- and with
    per-agent overrides, one line for the default is not the whole answer."""
    from tests.channels import FakeChannel

    agents = delegating_agents()
    agents["researcher"].model = "ollama:qwen4:35b-a3b"
    config = _config(tmp_path, model="ollama:qwen3:8b", agents=agents)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))

    assert "- model: ollama:qwen3:8b | researcher: ollama:qwen4:35b-a3b" in assistant._diag_report()


async def test_diag_names_the_model_aimu_resolved_when_the_config_declares_none(tmp_path):
    """With nothing declared, the label is the string AIMU's default resolved to, endpoint included.

    It used to be read off the live client, which reports a ``Model`` enum: that rendered as
    ``OllamaModel.QWEN_3_8_27B``, a form you cannot type back into config.toml and which cannot show
    the endpoint at all. The client argument is gone with the fallback it served.
    """
    from kokua.core.build import model_label

    from tests.conftest import TEST_DEFAULT_MODEL

    config = _config(tmp_path, model=None)
    assert model_label(config, config.entry_agent) == TEST_DEFAULT_MODEL


async def test_diag_reports_the_thinking_each_agent_runs_at(tmp_path):
    """Reasoning effort is startup-only with no panel field, exactly like the model, and unlike the model
    it has no header label either, so /diag is the only place a running session says what it resolved to."""
    from tests.channels import FakeChannel

    agents = delegating_agents()
    agents["researcher"].thinking = "high"
    agents["coder"].thinking = False
    config = _config(tmp_path, thinking="low", agents=agents)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))

    assert "- thinking: low | coder: off | researcher: high" in assistant._diag_report()


async def test_diag_omits_the_thinking_line_when_nothing_is_declared(tmp_path):
    """The common case emits nothing, so a line reading 'thinking: unset' would be noise on every /diag."""
    from tests.channels import FakeChannel

    config = _config(tmp_path)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))

    assert "thinking:" not in assistant._diag_report()


async def test_diag_reports_a_default_of_off_with_no_overrides(tmp_path):
    from tests.channels import FakeChannel

    config = _config(tmp_path, thinking=False)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))

    assert "- thinking: off" in assistant._diag_report()


async def test_diag_reports_the_generation_parameters_each_agent_runs_with(tmp_path):
    """Startup-only with no panel field, exactly like the model and the effort, so /diag is the only
    place a running session says what it is sampling at."""
    from tests.channels import FakeChannel

    agents = delegating_agents()
    agents["researcher"].generation = {"temperature": 0.2}
    config = _config(tmp_path, generation={"temperature": 0.7, "context_length": 32768}, agents=agents)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))

    assert (
        "- generation: context_length=32768, temperature=0.7 | researcher: temperature=0.2" in assistant._diag_report()
    )


async def test_diag_omits_the_generation_line_when_nothing_is_declared(tmp_path):
    """The common case is every parameter at the model card's own value, so a line saying so is noise."""
    from tests.channels import FakeChannel

    config = _config(tmp_path)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))

    assert "generation:" not in assistant._diag_report()


async def test_diag_counts_the_approvals_waiting(tmp_path):
    """Several gated calls can wait at once, so "is one waiting" undersells what a wedged turn holds."""
    import asyncio

    from tests.channels import FakeChannel

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    assert "- pending approvals: 0 |" in assistant._diag_report()

    async def shown(prompt_id):
        pass

    waiting = [
        asyncio.create_task(assistant._human.approval.ask(shown, conversation_id=assistant._active_id))
        for _ in range(2)
    ]
    await asyncio.sleep(0)
    assert "- pending approvals: 2 |" in assistant._diag_report()
    assistant._human.leave(assistant._active_id)
    await asyncio.gather(*waiting)


async def test_diag_reports_what_each_mcp_server_is_doing(tmp_path):
    from kokua.config import MCPServerConfig
    from kokua.mcp.startup import ServerState
    from tests.channels import FakeChannel

    config = _config(
        tmp_path,
        mcp_servers=[
            MCPServerConfig(url="https://one/mcp", name="github"),
            MCPServerConfig(url="https://two/mcp", name="stocks"),
        ],
    )
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    assistant._state.servers._set("github", state=ServerState.CONNECTED)
    assistant._state.servers._set("stocks", state=ServerState.FAILED, reason="Name not known")

    assert "- MCP servers: github connected | stocks failed (Name not known)" in assistant._diag_report()


async def test_diag_says_nothing_of_mcp_servers_when_none_are_configured(tmp_path):
    from tests.channels import FakeChannel

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assert "MCP servers" not in assistant._diag_report()
