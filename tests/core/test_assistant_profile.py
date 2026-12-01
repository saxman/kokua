"""A profile write reaches the next turn: the writing conversation's agent is rebuilt after its turn."""

from __future__ import annotations

import asyncio

from aimu.aio.channels.base import ChannelMessage

from kokua.channels.web import streaming_conversation
from kokua.core.assistant import Assistant
from kokua.core.build import entry_agent_system_message
from tests.channels import FakeChannel, _config
from tests.helpers import BlockingModelClient, MockAsyncModelClient, settle_titles


def _update_profile_tool(agent):
    return next(tool for tool in agent.tools if getattr(tool, "__name__", "") == "update_profile")


async def test_profile_write_rebuilds_agent_for_next_turn(tmp_path):
    holder: dict[str, Assistant] = {}

    def factory(conversation_id):
        # What Assistant.create's own factory does: a fresh client carrying the entry agent's message as the
        # config and the profile file read it now. The first client is built before the assistant exists.
        client = BlockingModelClient()
        if holder:
            client.system_message = entry_agent_system_message(holder["assistant"]._config, holder["assistant"]._state)
        return client

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=factory)
    holder["assistant"] = assistant
    conversation_id = assistant._active_id
    client = assistant._book.agent_for(conversation_id).model_client
    turn = asyncio.create_task(
        assistant._handle(ChannelMessage(text="I am Ada", channel="fake"), conversation_id=conversation_id)
    )
    await asyncio.wait_for(client.started.wait(), timeout=5)
    try:
        token = streaming_conversation.set(conversation_id)
        try:
            reply = _update_profile_tool(assistant._book.agent_for(conversation_id))("Name: Ada Lovelace")
        finally:
            streaming_conversation.reset(token)
        assert reply.startswith("Profile saved")
        await asyncio.sleep(0)  # the queued rebuild reaches the turn slot and waits there
        assert assistant._book.agent_for(conversation_id).model_client is client  # not rebuilt mid-turn
    finally:
        client.release.set()
    await asyncio.wait_for(turn, timeout=5)
    await asyncio.wait_for(settle_titles(assistant), timeout=5)

    assert "Name: Ada Lovelace" in assistant._book.agent_for(conversation_id).model_client.system_message


async def test_a_failed_rebuild_does_not_escape_its_task(tmp_path, monkeypatch):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))

    def boom(conversation_id):
        raise RuntimeError("registry gone")

    monkeypatch.setattr(assistant._registry, "drop_agent", boom)

    assistant.schedule_agent_rebuild(assistant._active_id)
    await settle_titles(assistant)


async def test_profile_write_with_no_conversation_in_context_still_saves(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    agent = assistant._book.agent_for(assistant._active_id)

    assert _update_profile_tool(agent)("Name: Ada").startswith("Profile saved")
    assert assistant._config.profile_path.read_text() == "Name: Ada"
