"""The ``lifecycle`` toolset: the sentences a model reads back, and the shipped config that gates it."""

from __future__ import annotations

import tomllib
from pathlib import Path

from kokua.channels.web import streaming_conversation
from kokua.core.lifecycle import Action, AlreadyPending, ChangeReport, Refused, Scheduled, Unsupported
from kokua.toolsets.lifecycle import TOOLSET, make_lifecycle_tools

EXAMPLE = Path(__file__).parents[2] / "src" / "kokua" / "config.example.toml"


def _tools(answer):
    calls = []

    async def request_lifecycle(action, **kwargs):
        calls.append((action, kwargs))
        return answer

    tools = {fn.__name__: fn for fn in make_lifecycle_tools(request_lifecycle)}
    return tools, calls


async def test_reload_tool_reports_scheduled():
    tools, calls = _tools(Scheduled(ChangeReport(changed=("web.port",)), waiting=("abcdef123456",)))
    token = streaming_conversation.set("conv-1")
    try:
        text = await tools["reload"]()
    finally:
        streaming_conversation.reset(token)

    # Never forced: a tool may not skip the check a typed `/restart force` can.
    assert calls == [(Action.RELOAD, {"source": "tool", "conversation_id": "conv-1"})]
    assert "after this reply" in text
    assert "abcdef" in text
    assert "web.port" in text


async def test_a_scheduled_request_names_the_command_that_calls_it_off():
    tools, _ = _tools(Scheduled(ChangeReport(), waiting=()))

    assert "/reload cancel" in await tools["reload"]()
    assert "/restart cancel" in await tools["restart"]()


def test_the_restart_description_does_not_assume_a_front_end():
    tools, _ = _tools(Scheduled(ChangeReport(), waiting=()))

    assert "connection" not in tools["restart"].__doc__


async def test_restart_tool_relays_refusal_errors():
    tools, calls = _tools(Refused(("[web] port must be an integer",)))

    text = await tools["restart"]()

    assert calls[0][0] is Action.RESTART
    assert "port must be an integer" in text
    assert "nothing was scheduled" in text


async def test_tool_reports_unsupported_front_end():
    tools, _ = _tools(Unsupported(Action.RESTART))

    assert "cannot restart" in await tools["restart"]()


async def test_tool_reports_already_pending():
    tools, _ = _tools(AlreadyPending(Action.RESTART))

    assert "already pending" in await tools["reload"]()


async def test_toolset_without_an_assistant_says_it_is_unavailable():
    class State:
        request_lifecycle = None

    class Context:
        state = State()

    tools = {fn.__name__: fn for fn in TOOLSET.build(Context())}

    assert "not available" in await tools["reload"]()
    assert "not available" in await tools["restart"]()


def test_lifecycle_is_entry_point_only():
    assert TOOLSET.entry_point_only and TOOLSET.cross_cutting


def test_shipped_config_gates_lifecycle():
    config = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    agent_tools = config["agents"]["assistant"]["tools"]

    assert "lifecycle" in agent_tools["available"]
    assert "lifecycle" not in agent_tools["resident"]
    assert "lifecycle" in config["assistant"]["tools"]["confirm"]
    assert "lifecycle" in config["security"]["never_auto_approve"]
