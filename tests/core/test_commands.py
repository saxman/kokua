"""Command dispatch: a workflow's command exists only where its toolset is declared."""

from __future__ import annotations

import asyncio

import pytest

from aimu.aio.channels.base import ChannelMessage
from aimu.models import StreamChunk, StreamingContentType

from kokua.config import AssistantConfig
from kokua.config.file import ConfigError
from kokua.core import lifecycle_commands
from kokua.core.assistant import Assistant
from kokua.core.lifecycle import Action, ChangeReport
from kokua.core.agents import (
    RESERVED_COMMANDS,
    build_command_map,
    undeclared_workflow_commands,
    validated_registry,
)
from kokua.registry.registry import Toolset, register
from kokua.workflows import Workflow
from tests.channels import FakeChannel, _config, example_agents
from tests.core.test_lifecycle import FakeHost, QueueChannel, lifecycle_assistant, start_blocked_turn
from tests.helpers import BlockingModelClient, MockAsyncModelClient


def _workflow(name: str, command: str) -> Workflow:
    """A workflow named after its carrying toolset, which ``build_command_map`` requires."""
    return Workflow(name=name, description="W.", command=command, usage=f"/{command} <x>", build=lambda ctx: None)


def _registry(*toolsets: Toolset):
    return register([("test", list(toolsets))])


def test_a_declared_workflow_gets_its_command():
    agents = example_agents()
    agents["assistant"].available = ["planning"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="planning", description="P.", build=lambda ctx: [], workflow=_workflow("planning", "plan"))
    )

    assert set(build_command_map(config, registry)) == {"plan"}


def test_the_shipped_entry_agent_earns_the_plan_command():
    """The one link between the shipped `[agents.assistant].tools` and `/plan` existing at all: drop
    "planning" from that list and the command (and the web UI's Plan toggle) silently stops working."""
    config = AssistantConfig(agents=example_agents(), entry_agent="assistant")

    commands = build_command_map(config, validated_registry(config))

    assert commands["plan"].usage == "/plan <task>"


@pytest.mark.parametrize("command", sorted(RESERVED_COMMANDS))
def test_a_workflow_claiming_a_serve_loop_command_fails_at_startup(command):
    """Every word the serve loop dispatches itself, including the three conversation commands.

    A shadowed workflow presents as one that inexplicably never runs, so the collision is refused where
    it can still name the fix rather than left to be discovered at the prompt.
    """
    agents = example_agents()
    agents["assistant"].available = ["shadow"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="shadow", description="S.", build=lambda ctx: [], workflow=_workflow("shadow", command))
    )

    with pytest.raises(ConfigError) as raised:
        build_command_map(config, registry)
    assert f"/{command}" in str(raised.value)
    assert "Rename the workflow's command." in str(raised.value)


def test_an_undeclared_workflow_gets_no_command():
    agents = example_agents()
    agents["assistant"].available = ["time"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="time", description="T.", build=lambda ctx: []),
        Toolset(name="planning", description="P.", build=lambda ctx: [], workflow=_workflow("planning", "plan")),
    )

    assert build_command_map(config, registry) == {}


def test_a_workflow_may_not_claim_a_reserved_command():
    agents = example_agents()
    agents["assistant"].available = ["stopper"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="stopper", description="S.", build=lambda ctx: [], workflow=_workflow("stopper", "stop"))
    )

    with pytest.raises(ConfigError, match="reserved"):
        build_command_map(config, registry)


def test_undeclared_workflow_commands_excludes_declared_and_includes_undeclared():
    agents = example_agents()
    agents["assistant"].available = ["declared"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="declared", description="D.", build=lambda ctx: [], workflow=_workflow("declared", "d")),
        Toolset(name="undeclared", description="U.", build=lambda ctx: [], workflow=_workflow("undeclared", "u")),
    )

    assert undeclared_workflow_commands(config, registry) == {"u": "undeclared"}


def test_two_workflows_may_not_claim_one_command():
    agents = example_agents()
    agents["assistant"].available = ["a", "b"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="a", description="A.", build=lambda ctx: [], workflow=_workflow("a", "go")),
        Toolset(name="b", description="B.", build=lambda ctx: [], workflow=_workflow("b", "go")),
    )

    with pytest.raises(ConfigError, match="both offer the /go command"):
        build_command_map(config, registry)


def test_a_workflow_must_share_its_toolsets_name():
    """A workflow's settings are its toolset's ``[<name>]`` section, resolved by the workflow's name, so a
    disagreeing name would hand the workflow either nothing or another capability's section."""
    agents = example_agents()
    agents["assistant"].available = ["widgets"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="widgets", description="W.", build=lambda ctx: [], workflow=_workflow("gadgets", "go"))
    )

    with pytest.raises(ConfigError, match="carries workflow 'gadgets'"):
        build_command_map(config, registry)


# --- command shape: dispatch only ever matches a lowercase, whitespace-free word ------------------


def test_an_empty_command_is_rejected():
    agents = example_agents()
    agents["assistant"].available = ["planning"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="planning", description="P.", build=lambda ctx: [], workflow=_workflow("planning", ""))
    )

    with pytest.raises(ConfigError, match="not a single lowercase word"):
        build_command_map(config, registry)


def test_a_command_containing_whitespace_is_rejected():
    agents = example_agents()
    agents["assistant"].available = ["planning"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="planning", description="P.", build=lambda ctx: [], workflow=_workflow("planning", "do it"))
    )

    with pytest.raises(ConfigError, match="not a single lowercase word"):
        build_command_map(config, registry)


def test_a_non_lowercase_command_is_rejected():
    """Dispatch lowercases the incoming word before lookup, so an uppercase command could never be
    reached -- and worse, it would slip past the reserved-word check under its own, different case
    (``"Stop"`` isn't ``"stop"``) and then be silently shadowed by the real `/stop` at runtime."""
    agents = example_agents()
    agents["assistant"].available = ["stopper"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="stopper", description="S.", build=lambda ctx: [], workflow=_workflow("stopper", "Stop"))
    )

    with pytest.raises(ConfigError, match="not a single lowercase word"):
        build_command_map(config, registry)


# --- the serve loop's own parsing: word/task split, unknown commands, empty task ------------------


class _RecordingRunner:
    """A base-tier runner that records the task text it is handed and echoes it back."""

    def __init__(self):
        self.tasks: list[str] = []

    async def run(self, task, generate_kwargs=None, stream=False, images=None):
        self.tasks.append(task)
        if not stream:
            return f"ran:{task}"

        async def chunks():
            yield StreamChunk(StreamingContentType.GENERATING, f"ran:{task}", agent="t", iteration=0)

        return chunks()

    @property
    def messages(self):
        return {}


async def _run_one_message(assistant: Assistant, channel: FakeChannel) -> None:
    """Drive the serve loop over ``channel``'s fixed inbound list, then let whatever turn it started
    finish. ``FakeChannel.receive()`` is a finite generator (no ``/stop`` needed to end it), so a
    workflow-dispatching turn (e.g. ``/plan``) completing normally is enough to end this helper."""
    await assistant._serve_channel()
    info = assistant._tracker.get(assistant._active_id)
    if info is not None:
        await asyncio.gather(info.handle.task, return_exceptions=True)


async def test_a_matched_command_routes_to_its_workflow_with_the_task_text(tmp_path):
    channel = FakeChannel(inbound=["/plan hello"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["unused"]))
    runner = _RecordingRunner()
    assistant._workflows = {
        "plan": Workflow(name="plan", description="P.", command="plan", usage="/plan <task>", build=lambda ctx: runner)
    }

    await _run_one_message(assistant, channel)

    assert runner.tasks == ["hello"]
    assert channel.sent == ["ran:hello"]


async def test_extra_spaces_after_the_slash_do_not_corrupt_the_task(tmp_path):
    """Regression for a length-based re-slice that assumed exactly one character preceded the word:
    it undercounted whenever more than one space followed the slash, running the workflow on a
    truncated, off-by-one task ("an hello" instead of "hello")."""
    channel = FakeChannel(inbound=["/  plan hello"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["unused"]))
    runner = _RecordingRunner()
    assistant._workflows = {
        "plan": Workflow(name="plan", description="P.", command="plan", usage="/plan <task>", build=lambda ctx: runner)
    }

    await _run_one_message(assistant, channel)

    assert runner.tasks == ["hello"]


async def test_an_unrecognized_command_runs_a_plain_turn(tmp_path):
    channel = FakeChannel(inbound=["/foo bar"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["a reply"]))
    # No toolset offers "foo" (the shipped config's only command is /plan), so the text runs through
    # unchanged rather than being read as a command.

    await _run_one_message(assistant, channel)

    assert channel.sent == ["a reply"]
    assert assistant._agent.model_client.messages[0]["content"] == "/foo bar"


async def test_a_known_command_with_no_task_replies_with_its_usage(tmp_path):
    channel = FakeChannel(inbound=["/plan"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    assistant._workflows = {
        "plan": Workflow(
            name="plan", description="P.", command="plan", usage="/plan <task>", build=lambda ctx: _RecordingRunner()
        )
    }

    await _run_one_message(assistant, channel)

    assert channel.sent == ["Usage: /plan <task>"]


# --- an installed workflow's command with no declaring agent (the un-migrated-config case) --------


async def test_an_undeclared_workflow_command_gets_an_actionable_reply_and_starts_no_turn(tmp_path):
    """The finding this guards against: a config that predates naming "planning" in
    [agents.assistant].tools must not let /plan fall through to a plain turn. That path would run the
    model on the literal "/plan do the thing" string and `_persist` would write that literal string into
    the saved transcript as the user's message -- disagreeing with the web UI's Plan toggle, whose chat
    bubble shows the user's own words. Proven here by leaving a real turn's history untouched by the
    /plan attempt that follows it, in the same conversation.
    """
    cfg = _config(tmp_path)
    channel1 = FakeChannel()
    assistant1 = await Assistant.create(cfg, channel1, client=MockAsyncModelClient(["hi there"]))
    await assistant1._handle(ChannelMessage(text="hi"), conversation_id=assistant1._active_id)
    before = [dict(m) for m in assistant1._store.get(assistant1._active_id).messages]
    assistant1._store.close()  # flush TinyDB before assistant2 reopens the same file

    agents = example_agents()
    agents["assistant"].available = [name for name in agents["assistant"].available if name != "planning"]
    channel2 = FakeChannel(inbound=["/plan do the thing"])
    assistant2 = await Assistant.create(
        _config(tmp_path, agents=agents), channel2, client=MockAsyncModelClient(["should not run"])
    )

    await _run_one_message(assistant2, channel2)

    assert channel2.sent == [
        "The 'planning' toolset offers /plan, but no agent declares it. Add 'planning' to "
        "[agents.assistant.tools].available in your config.toml."
    ]
    after = [dict(m) for m in assistant2._store.get(assistant2._active_id).messages]
    assert after == before


# --- /reload and /restart --------------------------------------------------------------------------


async def _pending_ready(tmp_path):
    """A running assistant whose viewed conversation has a turn blocked, so a request waits on it."""
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    assistant, resolve = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    return assistant, host, channel, client, run, resolve


async def _finish(client, run, channel):
    """Release the turn and close the channel, which ends a run with nothing pending (a pending one ends itself)."""
    client.release.set()
    channel.inbox.put_nowait(None)
    await asyncio.wait_for(run, timeout=5)


async def test_reload_command_schedules_with_active_conversation(tmp_path):
    assistant, host, channel, client, run, _ = await _pending_ready(tmp_path)

    channel.inbox.put_nowait("/reload")
    reply = await channel.outbox.get()

    request = host.held
    assert request.action == Action.RELOAD and request.source == "command" and not request.force
    assert request.conversation_id == assistant.active_id
    # A typed command names the conversation in view too: its turn is in flight and is what the drain awaits.
    assert lifecycle_commands.short_id(assistant.active_id) in reply
    await _finish(client, run, channel)


async def test_restart_force_skips_check_and_warns(tmp_path):
    assistant, host, channel, client, run, resolve = await _pending_ready(tmp_path)

    channel.inbox.put_nowait("/restart force")
    reply = await channel.outbox.get()

    assert "a failed start leaves nothing running" in reply
    assert "has not changed" not in reply and "was not compared" in reply
    assert host.held.force is True and resolve.calls == []
    await _finish(client, run, channel)


@pytest.mark.parametrize("text", ["/reload force", "/restart now", "/reload cancel please"])
async def test_reload_force_is_usage_error(tmp_path, text):
    assistant, host, channel, client, run, _ = await _pending_ready(tmp_path)

    channel.inbox.put_nowait(text)

    assert await channel.outbox.get() == lifecycle_commands.USAGE
    assert host.holds == []
    await _finish(client, run, channel)


async def test_cancel_withdraws(tmp_path):
    assistant, host, channel, client, run, _ = await _pending_ready(tmp_path)
    channel.inbox.put_nowait("/reload")
    await channel.outbox.get()

    # While pending, either command is answered with what is pending, not a second request.
    channel.inbox.put_nowait("/restart")
    reply = await channel.outbox.get()
    assert "reload" in reply and "already pending" in reply and len(host.holds) == 1

    channel.inbox.put_nowait("/restart cancel")
    assert "reload" in await channel.outbox.get()
    assert host.withdrawals == 1 and host.held is None and assistant._lifecycle.pending is None

    channel.inbox.put_nowait("/reload cancel")
    assert "No reload is pending" in await channel.outbox.get()
    await _finish(client, run, channel)


@pytest.mark.parametrize("command", ["reload", "restart"])
def test_workflow_cannot_claim_reload(command):
    assert command in RESERVED_COMMANDS
    agents = example_agents()
    agents["assistant"].available = ["claimant"]
    config = AssistantConfig(agents=agents, entry_agent="assistant")
    registry = _registry(
        Toolset(name="claimant", description="C.", build=lambda ctx: [], workflow=_workflow("claimant", command))
    )

    with pytest.raises(ConfigError, match="reserved"):
        build_command_map(config, registry)


def test_report_text_names_locked_and_restart_only_keys():
    report = ChangeReport(
        changed=("assistant.model", "security.locked_config_keys", "web.port"),
        locked=("security.locked_config_keys",),
        process_level=("web.port",),
        flag_overridden=("assistant.model",),
        plugins_added=("extra",),
    )

    text = lifecycle_commands.describe_report(report)

    assert "Locked" in text and "security.locked_config_keys" in text
    assert "Needs a restart" in text and "web.port" in text
    assert "flag" in text and "Toolsets installed since start: extra." in text
    assert "no changes" not in text
    assert "has not changed" in lifecycle_commands.describe_report(ChangeReport())


def test_restart_note_names_process_level_keys_as_applied():
    """The new process delivers this note after applying them, so "needs a restart" would be false there."""
    text = lifecycle_commands.restarted(ChangeReport(changed=("web.port",), process_level=("web.port",)))

    assert "Needs a restart" not in text
    assert "Applied by the restart: web.port." in text


def test_parse_accepts_the_five_commands_and_nothing_else():
    assert lifecycle_commands.parse("reload", "") == (Action.RELOAD, "go")
    assert lifecycle_commands.parse("restart", "FORCE") == (Action.RESTART, "force")
    assert lifecycle_commands.parse("reload", "cancel") == (Action.RELOAD, "cancel")
    assert lifecycle_commands.parse("reload", "force") is None
    assert lifecycle_commands.parse("plan", "") is None
