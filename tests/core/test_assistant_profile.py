"""A profile write reaches the next turn, including one already queued behind the writing turn."""

from __future__ import annotations

import asyncio

from aimu.aio.channels.base import ChannelMessage

from kokua.core.assistant import Assistant
from kokua.core.build import entry_agent_system_message
from tests.channels import FakeChannel, _config
from tests.helpers import BlockingModelClient, MockAsyncModelClient, settle_titles


def _update_profile_tool(agent):
    return next(tool for tool in agent.tools if getattr(tool, "__name__", "") == "update_profile")


def _with_system_message(assistant, conversation_id):
    """The agent for ``conversation_id``, its client carrying the message a real client is built with (an
    injected mock is given none)."""
    agent = assistant._book.agent_for(conversation_id)
    agent.model_client.system_message = entry_agent_system_message(assistant._config, assistant._state)
    return agent


async def test_a_turn_queued_behind_a_profile_write_runs_on_the_new_profile_and_is_saved(tmp_path):
    client = BlockingModelClient("first")
    client._responses.append("second")
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=lambda cid: client)
    conversation_id = assistant._active_id
    agent = _with_system_message(assistant, conversation_id)
    assert "Ada Lovelace" not in agent.model_client.system_message

    turn_a = asyncio.create_task(
        assistant._handle(ChannelMessage(text="I am Ada", channel="fake"), conversation_id=conversation_id)
    )
    await asyncio.wait_for(client.started.wait(), timeout=5)
    turn_b = asyncio.create_task(
        assistant._handle(ChannelMessage(text="Who am I?", channel="fake"), conversation_id=conversation_id)
    )
    await asyncio.sleep(0.05)  # B has fetched its agent and waits behind A on the gate
    try:
        assert _update_profile_tool(agent)("Name: Ada Lovelace").startswith("Profile saved")
    finally:
        client.release.set()
    await asyncio.wait_for(asyncio.gather(turn_a, turn_b), timeout=5)
    await asyncio.wait_for(settle_titles(assistant), timeout=5)

    assert assistant._book.agent_for(conversation_id) is agent
    assert "Name: Ada Lovelace" in agent.model_client.system_message
    stored = [
        m["content"] for m in assistant._store.get(conversation_id).messages if m["role"] in ("user", "assistant")
    ]
    assert stored == ["I am Ada", "first", "Who am I?", "second"]


async def test_a_second_write_replaces_the_first(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    agent = _with_system_message(assistant, assistant._active_id)
    update = _update_profile_tool(agent)

    update("Name: Ada")
    assert "Name: Ada" in agent.model_client.system_message
    _read = next(tool for tool in agent.tools if getattr(tool, "__name__", "") == "read_profile")
    _read()
    update("Name: Grace")

    message = agent.model_client.system_message
    assert "Name: Grace" in message
    assert "Name: Ada" not in message


async def test_a_message_without_the_profile_text_is_left_alone_and_the_write_stands(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    agent = assistant._book.agent_for(assistant._active_id)
    agent.model_client.system_message = "No profile here."

    assert _update_profile_tool(agent)("Name: Ada").startswith("Profile saved")
    assert agent.model_client.system_message == "No profile here."
    assert assistant._config.profile_path.read_text() == "Name: Ada"
