"""The conversation commands: /new, /conversations, and /switch."""

from __future__ import annotations

import asyncio

import pytest

from aimu.aio.channels.base import ChannelMessage
from aimu.sessions import Session

from kokua.core import conversation_commands
from kokua.core.assistant import Assistant
from kokua.core.build import ModelClientError
from tests.channels import FakeChannel, _ConvCapturingChannel, _config
from tests.helpers import BlockingModelClient, MockAsyncModelClient


def _transcript(channel: FakeChannel) -> str:
    """Everything the channel was told to show, as one blob to assert against."""
    return "\n".join(channel.sent)


async def _serve(assistant: Assistant) -> None:
    await assistant._serve_channel()


async def test_new_starts_and_switches_to_an_empty_conversation(tmp_path):
    channel = FakeChannel(["/new"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    first = assistant._active_id

    await _serve(assistant)

    assert assistant._active_id != first
    assert assistant._session.messages == []
    assert assistant._active_id in assistant._store.list_keys()


async def test_new_does_not_send_the_command_to_the_model(tmp_path):
    """The gap this feature closes: /new used to be an ordinary chat message."""
    channel = FakeChannel(["/new"])
    client = MockAsyncModelClient(["I cannot start a new conversation."])
    assistant = await Assistant.create(_config(tmp_path), channel, client=client)

    await _serve(assistant)

    assert assistant._tracker.get(assistant._active_id) is None
    assert "I cannot start a new conversation." not in _transcript(channel)


async def test_conversations_lists_every_conversation_and_marks_the_active_one(tmp_path):
    channel = FakeChannel(["/new", "/conversations"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))

    await _serve(assistant)

    listing = channel.sent[-1]
    for key in assistant._store.list_keys():
        assert key[:6] in listing
    active_line = next(line for line in listing.splitlines() if line.startswith("*"))
    assert assistant._active_id[:6] in active_line


async def test_switch_moves_the_active_pointer_by_id_fragment(tmp_path):
    channel = FakeChannel([])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    first = assistant._active_id
    await assistant.new_conversation()
    assert assistant._active_id != first

    channel._inbound = [f"/switch {first[:6]}"]
    await _serve(assistant)

    assert assistant._active_id == first


async def test_switch_without_an_argument_reports_how_to_use_it(tmp_path):
    channel = FakeChannel(["/switch"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    before = assistant._active_id

    await _serve(assistant)

    assert assistant._active_id == before
    assert "/switch" in _transcript(channel)


async def test_switch_to_an_unknown_fragment_says_so_and_stays_put(tmp_path):
    channel = FakeChannel(["/switch ffffffff"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    before = assistant._active_id

    await _serve(assistant)

    assert assistant._active_id == before
    assert "ffffffff" in _transcript(channel)
    assert "/conversations" in _transcript(channel)


async def test_switch_on_a_fragment_shorter_than_the_minimum_says_how_much_is_needed(tmp_path):
    channel = FakeChannel(["/switch ab"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))

    await _serve(assistant)

    assert "6" in _transcript(channel)


async def test_switch_on_an_ambiguous_fragment_prints_the_full_ids(tmp_path):
    """A fragment that names two conversations is a dead end unless the reply carries enough to retype."""
    channel = FakeChannel([])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    twins = ["abcdef" + "1" * 26, "abcdef" + "2" * 26]
    for key in twins:
        assistant._store.save(Session(key=key, metadata={"created_at": "2026-01-01", "updated_at": "2026-01-01"}))

    channel._inbound = ["/switch abcdef"]
    await _serve(assistant)

    assert all(key in _transcript(channel) for key in twins)


async def test_switching_away_leaves_a_running_turn_running(tmp_path):
    """Architecture rule: switching backgrounds a turn, it does not cancel it."""
    started = asyncio.Event()

    class _Channel(FakeChannel):
        async def receive(self):
            yield ChannelMessage(text="long task", channel="fake")
            await started.wait()
            yield ChannelMessage(text="/new", channel="fake")

    client = BlockingModelClient("finished")
    channel = _Channel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=client)
    first = assistant._active_id

    async def watch():
        await client.started.wait()
        started.set()

    try:
        await asyncio.gather(_serve(assistant), watch())
        assert assistant._active_id != first
        info = assistant._tracker.get(first)
        assert info is not None and not info.handle.done
        assert "still running" in _transcript(channel)
    finally:
        client.release.set()
        info = assistant._tracker.get(first)
        if info is not None:
            await asyncio.gather(info.handle.task, return_exceptions=True)

    assert any(m.get("content") == "long task" for m in assistant._store.get(first).messages)


class _ViewChannel(_ConvCapturingChannel):
    """A channel with a whole-conversation view to repaint, like the web page's."""

    def __init__(self):
        super().__init__()
        self.histories: list[list[dict]] = []
        self.working: list[bool] = []
        self.order: list[str] = []
        self.active_conversation_id = None

    async def send_history(self, messages, metadata=None):
        self.histories.append(messages)
        self.order.append("history")

    async def send_working(self, elapsed: float | None) -> None:
        self.working.append(elapsed)
        self.order.append("working")

    async def send_conversations(self, items):
        await super().send_conversations(items)
        self.order.append("conversations")

    async def send(self, content, *, reply_to=None) -> None:
        await super().send(content, reply_to=reply_to)
        self.order.append("message")


async def test_a_switch_repaints_a_channel_that_draws_a_whole_conversation(tmp_path):
    channel = _ViewChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    channel._inbound = ["/new"]

    await _serve(assistant)

    assert channel.histories == [[]]  # the new, empty conversation
    marked_active = [item["id"] for item in channel.conversation_pushes[-1] if item["active"]]
    assert marked_active == [assistant._active_id]
    assert channel.working == [None]  # nothing running: the indicator history frames reset stays off
    # Pinned, because both ends of it are load-bearing on the web page: a history frame replaces the
    # whole transcript (so a notice sent before it is never seen) and an ordinary message clears the
    # working indicator (so the notice cannot come after the frame that re-lights it).
    assert channel.order == ["conversations", "history", "message", "working"]


async def test_switching_into_a_running_turn_relights_the_working_indicator(tmp_path):
    """`show_history` clears the indicator as it repaints, so the switch has to answer for it."""
    started = asyncio.Event()

    class _Channel(_ViewChannel):
        """Starts a turn, leaves it for a new conversation, then goes back to it."""

        switch_target = ""  # only knowable once the assistant has adopted its first conversation

        async def receive(self):
            yield ChannelMessage(text="long task", channel="fake")
            await started.wait()
            yield ChannelMessage(text="/new", channel="fake")
            yield ChannelMessage(text=f"/switch {self.switch_target}", channel="fake")

    client = BlockingModelClient("finished")
    channel = _Channel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=client)
    running_id = assistant._active_id
    channel.switch_target = running_id[:6]

    async def watch():
        await client.started.wait()
        started.set()

    try:
        await asyncio.gather(_serve(assistant), watch())

        assert assistant._active_id == running_id
        assert channel.working[-1] is not None  # the turn it switched back into is still in flight
    finally:
        client.release.set()
        info = assistant._tracker.get(running_id)
        if info is not None:
            await asyncio.gather(info.handle.task, return_exceptions=True)


async def test_a_failure_to_build_the_new_agent_is_reported_not_raised(tmp_path):
    """The serve loop must survive it: an exception here would close the channel for good."""
    channel = FakeChannel(["/new"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    before = assistant._active_id

    def refuse(conversation_id: str):
        raise ModelClientError("no model")

    assistant._registry._build = refuse

    await _serve(assistant)

    assert assistant._active_id == before
    assert "could not" in _transcript(channel).lower()


async def test_a_message_that_merely_starts_with_a_slash_still_runs_a_turn(tmp_path):
    channel = FakeChannel(["/usr/local/bin is missing"])
    client = MockAsyncModelClient(["Check your PATH."])
    assistant = await Assistant.create(_config(tmp_path), channel, client=client)

    await _serve(assistant)
    info = assistant._tracker.get(assistant._active_id)
    if info is not None:
        await info.handle.task

    assert "Check your PATH." in _transcript(channel)


@pytest.mark.parametrize("command", ["/new", "/conversations", "/switch abcdef"])
async def test_the_commands_never_reach_the_model(tmp_path, command):
    channel = FakeChannel([command])
    client = MockAsyncModelClient(["a reply nobody asked for"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=client)

    await _serve(assistant)

    assert "a reply nobody asked for" not in _transcript(channel)


async def test_new_takes_a_waiting_approval_down_and_the_call_waits_for_its_conversation(tmp_path):
    """Leaving a conversation takes its prompt down, the way the sidebar's New does, and the call waits.

    Without the takedown the prompt would stay live while another conversation is on screen; without
    the wait, leaving a turn running would cost it the tool. The call is asked again once its
    conversation is shown.
    """
    from kokua.channels.web import streaming_conversation

    channel = FakeChannel(["/new"])
    assistant = await Assistant.create(
        _config(tmp_path, default_confirm=["skills.add_skill_script"]), channel, client=MockAsyncModelClient([])
    )
    await assistant.start()
    await assistant._agent.load_tool_group("skills")
    original = assistant._active_id
    token = streaming_conversation.set(original)
    try:
        asking = asyncio.create_task(assistant._gate_for("assistant")("add_skill_script", {"skill_name": "x"}))
        await asyncio.sleep(0)  # let it register as pending before the loop reads "/new"
        assert assistant._human.approval.pending

        await _serve(assistant)

        assert not assistant._human.approval.pending
        assert not asking.done()  # waiting for the conversation it belongs to, not denied

        await assistant.select_conversation(original)
        await assistant._human.show_waiting(original)
        async with asyncio.timeout(2.0):
            while not assistant._human.approval.pending:
                await asyncio.sleep(0.001)
        assert assistant._human.resolve_reply("y", "y") is True
        assert await asyncio.wait_for(asking, timeout=2.0) is True
    finally:
        asking.cancel()
        streaming_conversation.reset(token)


async def _waiting_call(assistant: Assistant, conversation_id: str) -> asyncio.Task:
    """A gated call made by a turn in ``conversation_id``, as AIMU's dispatch would make it."""
    from kokua.channels.web import streaming_conversation

    await assistant._agent.load_tool_group("skills")
    token = streaming_conversation.set(conversation_id)
    try:
        return asyncio.create_task(assistant._gate_for("assistant")("add_skill_script", {"skill_name": "x"}))
    finally:
        streaming_conversation.reset(token)


async def _until_prompted(assistant: Assistant) -> None:
    async with asyncio.timeout(2.0):
        while not assistant._human.approval.pending:
            await asyncio.sleep(0.001)


async def test_switching_back_asks_a_waiting_call_again_after_the_switch_notice(tmp_path):
    """`/switch` is a repaint on a page, so the call it brings back into view asks after it: a prompt sent
    before the history frame would be wiped by it. The terminal reads the same in this order."""
    channel = FakeChannel(["/new"])
    assistant = await Assistant.create(
        _config(tmp_path, default_confirm=["skills.add_skill_script"]), channel, client=MockAsyncModelClient([])
    )
    await assistant.start()
    original = assistant._active_id
    asking = await _waiting_call(assistant, original)
    try:
        await _until_prompted(assistant)
        await _serve(assistant)
        assert not assistant._human.approval.pending

        channel._inbound = [f"/switch {original[:6]}"]
        await _serve(assistant)
        await _until_prompted(assistant)

        notice = next(i for i, text in enumerate(channel.sent) if text.startswith("Now in"))
        prompts = [i for i, text in enumerate(channel.sent) if text.startswith("[approve]")]
        assert len(prompts) == 2 and prompts[0] < notice < prompts[1]
        assert assistant._human.resolve_reply("y", "y") is True
        assert await asyncio.wait_for(asking, timeout=2.0) is True
    finally:
        asking.cancel()


async def test_a_switch_that_fails_to_build_asks_the_left_call_again_where_the_user_stayed(tmp_path):
    """A switch withdraws the prompts it leaves before it builds anything, so a build that fails puts
    the user back where they were with the prompt gone. Nothing repaints there, so the call is asked
    again at once, or it would wait with nothing on screen and no card to say so."""
    built: list[str] = []

    def factory(conversation_id):
        built.append(conversation_id)
        if len(built) > 1:
            raise ModelClientError("no model")
        return MockAsyncModelClient([])

    channel = FakeChannel([])
    assistant = await Assistant.create(
        _config(tmp_path, default_confirm=["skills.add_skill_script"]), channel, client_factory=factory
    )
    await assistant.start()
    original = assistant._active_id
    other = assistant._book.new_session().key
    asking = await _waiting_call(assistant, original)
    try:
        await _until_prompted(assistant)
        channel._inbound = [f"/switch {other[:6]}"]
        await _serve(assistant)

        assert assistant._active_id == original
        assert "could not be opened" in _transcript(channel)
        await _until_prompted(assistant)
        assert assistant._human.resolve_reply("y", "y") is True
        assert await asyncio.wait_for(asking, timeout=2.0) is True
    finally:
        asking.cancel()


async def test_a_switch_report_says_the_left_turns_calls_will_wait():
    assert "wait" in conversation_commands.left_running("T", "id", muted=True)


async def test_switch_to_the_conversation_already_in_view_says_so(tmp_path):
    channel = FakeChannel([])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    here = assistant._active_id
    channel._inbound = [f"/switch {here[:6]}"]

    await _serve(assistant)

    assert assistant._active_id == here
    assert "Already in" in _transcript(channel)


def test_the_left_running_notice_reads_differently_on_a_channel_that_mutes():
    """The one sentence that differs between front ends, and the two consequences that do not."""
    muting = conversation_commands.left_running("Trip planning", "a" * 32, muted=True)
    printing = conversation_commands.left_running("Trip planning", "a" * 32, muted=False)

    assert "no longer draws here" in muting
    assert "still prints here" in printing
    for notice in (muting, printing):
        assert "/switch aaaaaa" in notice  # how to get back to the turn you left
        assert "waits for you" in notice  # its gated tool calls wait for the user to come back
