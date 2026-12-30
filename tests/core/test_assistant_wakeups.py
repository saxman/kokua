"""Wake-ups through a whole assistant: what a due one starts, and what cancels one."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from aimu import PROVENANCE_KEY
from aimu.aio import RunHandle

from kokua.core.assistant import Assistant
from kokua.core.auto_approval import current_review_context
from kokua.core.messages import PROVENANCE_BACKGROUND
from kokua.core.turn_registry import TurnInfo
from kokua.core.wakeups import WAKE_UP_LIMIT, WakeUpLimitReached
from tests.channels import FakeChannel, _config
from tests.core.test_lifecycle import FakeHost, QueueChannel, lifecycle_assistant, stored_session
from tests.core.test_turns import message
from tests.helpers import MockAsyncModelClient, settle_background


@pytest.fixture
async def assistant(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["ok"] * 5)
    )
    assistant._book.agent_for(assistant._active_id)
    return assistant


async def _come_due(assistant, wake):
    """What the scheduler's job does once the clock has passed the wake-up's time."""
    assistant._wake_ups._now = lambda: wake.due
    await assistant._scheduler._jobs[f"wake-up:{wake.handle}"].callback()


def _set(assistant, conversation_id=None, note="check the agent"):
    return assistant._wake_ups.set_timer(conversation_id or assistant._active_id, 10, note, "run the agent")


def _make_overdue(assistant, conversation_id):
    state = assistant._book.wake_ups(conversation_id)
    for record in state["pending"]:
        record["due"] = (datetime.now().astimezone() - timedelta(hours=1)).isoformat()
    assistant._book.save_wake_ups(conversation_id, state)


async def _until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def test_a_due_wake_up_starts_a_turn_in_its_conversation(assistant):
    conversation_id = assistant._active_id
    wake = _set(assistant)
    await _come_due(assistant, wake)
    await settle_background(assistant)

    stored = assistant._store.get(conversation_id)
    [user] = [m for m in stored.messages if m["role"] == "user"]
    assert user["content"] == f"[Wake-up {wake.handle}, which you set yourself]\ncheck the agent"
    assert user[PROVENANCE_KEY] == PROVENANCE_BACKGROUND
    assert stored.messages[-1]["content"] == "ok"


async def test_a_wake_up_due_mid_turn_waits_and_then_runs_against_its_own_request(assistant):
    """Read by the running turn, its check and any next wake-up would be judged against whatever that turn was
    asked, and it would be lost if that turn failed."""
    conversation_id = assistant._active_id
    started, release, seen = asyncio.Event(), asyncio.Event(), []

    async def run(text, *args, **kwargs):
        seen.append((text.split("\n")[-1], current_review_context.get().request))
        started.set()
        await release.wait()
        return "done"

    assistant._book.agent_for(conversation_id).run = run
    assistant._submit_turn(message("what is the weather?"), conversation_id)
    await asyncio.wait_for(started.wait(), timeout=5)
    bus = assistant._tracker.get(conversation_id).bus
    wake = _set(assistant)

    await _come_due(assistant, wake)
    assert bus._messages == []
    assert len(assistant._wake_ups.pending(conversation_id)) == 1

    release.set()
    await settle_background(assistant)
    await _come_due(assistant, wake)
    await settle_background(assistant)
    assert seen == [("what is the weather?", "what is the weather?"), ("check the agent", "run the agent")]


async def test_a_woken_turn_judges_gated_calls_against_the_original_request(assistant):
    seen = []

    async def run(text, *args, **kwargs):
        context = current_review_context.get()
        seen.append((context.request, context.completion))
        return "done"

    assistant._book.agent_for(assistant._active_id).run = run
    await _come_due(assistant, _set(assistant))
    await settle_background(assistant)
    assert seen == [("run the agent", True)]


async def test_a_woken_turn_can_set_the_next_wake_up_and_keeps_the_request(assistant):
    conversation_id = assistant._active_id

    async def run(text, *args, **kwargs):
        assistant._wake_ups.set_timer(conversation_id, 10, "look again", current_review_context.get().request)
        return "still going"

    assistant._book.agent_for(conversation_id).run = run
    await _come_due(assistant, _set(assistant))
    await settle_background(assistant)

    [following] = assistant._wake_ups.pending(conversation_id)
    assert (following.body, following.request) == ("look again", "run the agent")
    assert assistant._book.wake_ups(conversation_id)["used"] == 2  # a woken turn does not start the limit over


@pytest.mark.parametrize(
    ("count", "said"),
    [(0, []), (1, ["Cancelled 1 pending wake-up."]), (2, ["Cancelled 2 pending wake-ups."])],
)
async def test_stop_cancels_the_viewed_conversations_wake_ups_and_says_so(tmp_path, count, said):
    channel = FakeChannel(["/stop"])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    viewed, other = assistant._active_id, assistant._book.new_session().key
    _set(assistant, other)
    for _ in range(count):
        _set(assistant)
    pending = {}
    original = assistant._ui.receive

    async def receive():
        async for msg in original():
            yield msg
        pending.update({cid: len(assistant._wake_ups.pending(cid)) for cid in (viewed, other)})

    assistant._ui.receive = receive
    await assistant.run()
    assert channel.sent == said
    assert pending == {viewed: 0, other: 1}


@pytest.mark.parametrize("joins_a_running_turn", [False, True])
async def test_a_typed_message_resets_the_limit(tmp_path, joins_a_running_turn):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(["hello"]), client=MockAsyncModelClient(["ok"]))
    conversation_id = assistant._active_id
    for _ in range(WAKE_UP_LIMIT):
        _set(assistant)
    assistant._wake_ups.cancel_all(conversation_id)
    with pytest.raises(WakeUpLimitReached):
        _set(assistant)
    if joins_a_running_turn:
        assistant._offer_message = lambda msg, cid: True
    await assistant.run()
    assert stored_session(assistant._config, conversation_id).metadata["wake_ups"]["used"] == 0


async def test_truncating_a_conversation_cancels_its_wake_ups(assistant):
    conversation_id = assistant._active_id
    await assistant._handle(message("hello"), conversation_id=conversation_id)
    _set(assistant)
    index = next(i for i, m in enumerate(assistant._store.get(conversation_id).messages) if m["role"] == "user")
    await assistant.truncate_conversation(conversation_id, index)
    assert assistant._wake_ups.pending(conversation_id) == []


async def test_retrying_the_turn_that_set_a_wake_up_does_not_leave_two(assistant):
    conversation_id = assistant._active_id
    await assistant._handle(message("hello"), conversation_id=conversation_id)
    _set(assistant)
    index = next(i for i, m in enumerate(assistant._store.get(conversation_id).messages) if m["role"] == "user")
    await assistant.retry_turn(conversation_id, index)
    await settle_background(assistant)
    assert assistant._wake_ups.pending(conversation_id) == []


async def test_retrying_a_later_turn_keeps_a_wake_up_an_earlier_one_set(assistant):
    """The transcript still promises that check, so dropping it would leave the user waiting for nothing."""
    conversation_id = assistant._active_id
    agent = assistant._book.agent_for(conversation_id)
    original = agent.run

    async def run(text, *args, **kwargs):
        if text in ("start the agent", "and the tests"):
            _set(assistant, note=text)
        return await original(text, *args, **kwargs)

    agent.run = run
    for text in ("start the agent", "and the tests", "unrelated"):
        await assistant._handle(message(text), conversation_id=conversation_id)
    stored = assistant._store.get(conversation_id).messages
    first, second, third = (i for i, m in enumerate(stored) if m["role"] == "user")

    def pending():
        return [wake.body for wake in assistant._wake_ups.pending(conversation_id)]

    await assistant.truncate_conversation(conversation_id, third)
    assert pending() == ["start the agent", "and the tests"]
    await assistant.truncate_conversation(conversation_id, second)
    assert pending() == ["start the agent"]
    await assistant.truncate_conversation(conversation_id, first)
    assert pending() == []


async def test_a_wake_up_due_during_a_task_run_on_the_terminal_waits_for_it(assistant):
    """The run shares the conversation there, and would read the wake-up with nobody to approve the check it asks
    for and no way to set the next one."""
    from kokua.core.messaging import MessageBus

    conversation_id = assistant._active_id
    wake = _set(assistant)
    firing = RunHandle.start(asyncio.Event().wait())
    bus = MessageBus()
    assistant._tracker.add(conversation_id, TurnInfo(handle=firing, started=0.0, preview="", task_id="digest", bus=bus))
    await _come_due(assistant, wake)
    assert bus._messages == []
    assert len(assistant._wake_ups.pending(conversation_id)) == 1

    firing.cancel()
    await asyncio.gather(firing.task, return_exceptions=True)
    assistant._tracker.remove_if(conversation_id, firing)
    await _come_due(assistant, wake)
    await settle_background(assistant)
    assert assistant._store.get(conversation_id).messages[-1]["content"] == "ok"


async def test_deleting_a_conversation_drops_its_wake_ups(assistant):
    conversation_id = assistant._active_id
    wake = _set(assistant)
    await assistant.delete_conversation(conversation_id)
    assert f"wake-up:{wake.handle}" not in assistant._scheduler._jobs
    assert assistant._tracker.live() == []
    assert not assistant._book.exists(conversation_id)


async def test_a_restarted_assistant_runs_an_overdue_wake_up_in_a_conversation_not_on_screen(tmp_path):
    config = _config(tmp_path)
    first = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    waiting = first._active_id
    _set(first)
    _make_overdue(first, waiting)
    await first.aclose()

    channel = QueueChannel()
    second = await Assistant.create(config, channel, client_factory=lambda cid: MockAsyncModelClient(["It is done."]))
    await second.new_conversation()
    assert second._active_id != waiting
    run = asyncio.create_task(second.run())
    try:
        await _until(lambda: any(m.get("content") == "It is done." for m in second._store.get(waiting).messages))
        user = next(m for m in second._store.get(waiting).messages if m["role"] == "user")
        assert "is running late" in user["content"]
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


async def test_a_pending_wake_up_does_not_hold_a_reload(tmp_path):
    from kokua.core.lifecycle import Action

    host = FakeHost()
    assistant, _ = await lifecycle_assistant(tmp_path, QueueChannel(), host=host, client=MockAsyncModelClient([]))
    run = asyncio.create_task(assistant.run())
    await _until(lambda: assistant._scheduler._tg is not None)
    _set(assistant)
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=assistant.active_id)
    await asyncio.wait_for(run, timeout=5)
    assert host.held is not None


class _ListingChannel(QueueChannel):
    """Has a conversation list, so a task's run gets a conversation of its own, as on the web."""

    async def send_conversations(self, items):
        pass


def _scheduling_tools(assistant, agent):
    """The toolset as `build_tools` builds it: ``agent`` is None for every worker."""
    from kokua.registry.context import ToolsetContext
    from kokua.toolsets.scheduling import TOOLSET

    context = ToolsetContext(state=assistant._state, agent=agent, agent_name="assistant")
    return {tool.__name__: tool for tool in TOOLSET.build(context)}


async def test_waiting_for_a_task_run_wakes_the_conversation_with_what_the_run_said(tmp_path):
    """The case that prompted wake-ups: run a new task and report how it went, with no sleep in between."""
    channel = _ListingChannel()
    clients = []

    def factory(conversation_id):
        clients.append(MockAsyncModelClient(["Reported."] if not clients else ["Three new papers."]))
        return clients[-1]

    assistant = await Assistant.create(_config(tmp_path), channel, client_factory=factory)
    asking = assistant._active_id
    run = asyncio.create_task(assistant.run())
    try:
        await _until(lambda: assistant._scheduler._tg is not None)
        agent = assistant._book.agent_for(asking)
        tools = _scheduling_tools(assistant, agent)
        await tools["schedule_task"]("find papers", "daily", time_of_day="09:00", name="digest")

        async def ask():
            from kokua.channels.web import streaming_conversation
            from kokua.core.auto_approval import ReviewContext

            streaming_conversation.set(asking)
            current_review_context.set(ReviewContext(request="make a digest and tell me how it goes"))
            return await tools["run_scheduled_task"]("digest", wake_when_done=True)

        assert "wakes with its result" in await asyncio.create_task(ask())
        await _until(lambda: any(m.get("content") == "Reported." for m in assistant._store.get(asking).messages))
        woken = next(m for m in assistant._store.get(asking).messages if m["role"] == "user")
        assert woken["content"].startswith('[The run of scheduled task "digest" finished]')
        assert woken["content"].endswith("Three new papers.")
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


async def test_a_worker_holding_the_scheduling_toolset_cannot_wait(assistant):
    assert "sub-agent" in await _scheduling_tools(assistant, None)["wake_me"](10, "n")
