"""Opening a conversation on the model's request, once the turn that asked for it has ended."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from aimu import PROVENANCE_KEY
from aimu.aio.channels.base import ChannelMessage

from kokua.core.assistant import Assistant
from kokua.core.auto_approval import current_review_context
from kokua.core.background import BackgroundOutcome
from kokua.core.messages import PROVENANCE_OPENING, PROVENANCE_OPENING_MESSAGE, OpeningRefused, is_user_turn
from kokua.core.messaging import EVERYONE, USER, current_bus
from tests.channels import AlertCapturingChannel, FakeChannel, _config
from tests.helpers import BlockingModelClient, MockAsyncModelClient, settle_background

OPENING_TEXT = "Use the `about-you` skill to begin."


class _AskingClient(MockAsyncModelClient):
    """Calls ``ask`` from inside its first model call, which is where a tool asking for an opening runs."""

    def __init__(self, responses: list, ask=None):
        super().__init__(responses)
        self.ask = ask

    async def _chat(self, user_message, generate_kwargs=None, use_tools=True, stream=False, images=None, audio=None):
        if self.ask is not None and not stream:
            ask, self.ask = self.ask, None
            ask()
        return await super()._chat(user_message, generate_kwargs, use_tools, stream=stream, images=images, audio=audio)


class _BlockingAskingClient(BlockingModelClient):
    """Asks, then holds the turn in flight until ``release``, so a test can act while it runs."""

    def __init__(self, ask=None):
        super().__init__("done")
        self.ask = ask

    async def _chat_streamed(self, user_message, generate_kwargs=None, use_tools=True, images=None):
        if self.ask is not None:
            ask, self.ask = self.ask, None
            ask()
        async for chunk in super()._chat_streamed(user_message, generate_kwargs, use_tools, images=images):
            yield chunk


async def _build(tmp_path, calling_client, channel=None) -> Assistant:
    """An assistant whose first conversation runs on ``calling_client`` and every other on a fresh mock."""
    holder: dict = {}

    def factory(conversation_id: str):
        if conversation_id == holder.get("calling"):
            return calling_client
        return MockAsyncModelClient(["Hello! Tell me about yourself."])

    assistant = await Assistant.create(_config(tmp_path), channel or FakeChannel(), client_factory=factory)
    holder["calling"] = assistant._active_id
    return assistant


async def _settle(assistant: Assistant) -> None:
    """Wait out every opening and every turn, including the opening turns the openings start."""
    for _ in range(10):
        # Done tasks filtered out: one can linger in the set until its discard callback runs, and a
        # gather of only finished tasks completes without yielding, so the callback never would.
        openings = [task for task in assistant._opening_tasks if not task.done()]
        pending = [*openings, *(handle.task for handle in assistant._tracker.live())]
        if not pending:
            return
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=5)
    raise AssertionError("openings and turns did not settle")


def _ids(assistant: Assistant) -> set[str]:
    return {item["id"] for item in assistant.list_conversations()}


async def test_opening_switches_and_runs_skill_turn(tmp_path):
    client = _AskingClient(["Opening it now."])
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await _settle(assistant)

    opened = assistant._active_id
    assert opened != calling
    session = assistant._store.get(opened)
    assert session.metadata["title"] == "About you"
    assert "opening_skill" not in session.metadata
    first = next(m for m in session.messages if m["role"] == "user")
    assert first["content"] == OPENING_TEXT
    assert first[PROVENANCE_KEY] == PROVENANCE_OPENING
    assert is_user_turn(first)
    assert session.messages[-1]["role"] == "assistant"


async def test_the_switch_does_not_report_the_calling_turn_as_still_running(tmp_path):
    """The opening runs once the calling turn's task has finished, so the switch headline cannot claim
    that turn was left running, which is what it says of any conversation left with a live turn."""
    channel = FakeChannel()
    client = _AskingClient(["Opening it now."])
    assistant = await _build(tmp_path, client, channel)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await _settle(assistant)

    assert "Opened 'About you'." in channel.sent
    assert not any("still running" in text or "keeps running" in text for text in channel.sent)


async def test_second_schedule_replaces_first(tmp_path):
    client = _AskingClient(["Opening it now."])
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    before = _ids(assistant)

    replaced = []

    def ask_twice():
        replaced.append(assistant.schedule_opening(calling, "First", "about-you"))
        replaced.append(assistant.schedule_opening(calling, "Second", "about-you"))

    client.ask = ask_twice
    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await _settle(assistant)

    assert replaced == [False, True]
    created = _ids(assistant) - before
    assert len(created) == 1
    assert assistant._store.get(created.pop()).metadata["title"] == "Second"


async def test_stopped_turn_opens_nothing(tmp_path):
    client = _BlockingAskingClient()
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")
    before = _ids(assistant)

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await asyncio.wait_for(client.started.wait(), timeout=5)
    assistant._stop_active_turn()
    await _settle(assistant)

    assert _ids(assistant) == before
    assert assistant._active_id == calling


async def test_failed_turn_opens_nothing(tmp_path):
    client = _AskingClient([RuntimeError("model down")])
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")
    before = _ids(assistant)

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await _settle(assistant)

    assert _ids(assistant) == before
    assert assistant._active_id == calling


async def test_a_stopped_follow_up_turn_opens_nothing(tmp_path):
    """A follow-up turn runs inside the calling turn's own task, and its stop is caught there, so only
    the return value can say the run the user stopped was the one asking for the opening."""
    assistant = await _build(tmp_path, MockAsyncModelClient(["unused"]))
    calling = assistant._active_id
    agent = assistant._book.agent_for(calling)
    calls = []

    async def run(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            assistant.schedule_opening(calling, "About you", "about-you")
            current_bus.get().send("one more thing", sender=USER, to=EVERYONE)
            return "done"
        raise asyncio.CancelledError()

    agent.run = run
    before = _ids(assistant)

    await assistant._handle(ChannelMessage(text="set me up", channel="fake"), conversation_id=calling)
    await _settle(assistant)

    assert len(calls) == 2
    assert _ids(assistant) == before


async def test_pending_lifecycle_discards_the_opening(tmp_path):
    client = _AskingClient(["Opening it now."])
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    before = _ids(assistant)

    def ask_then_request_reload():
        assistant.schedule_opening(calling, "About you", "about-you")
        assistant._lifecycle._pending = SimpleNamespace(action="reload")

    client.ask = ask_then_request_reload
    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await _settle(assistant)

    assert _ids(assistant) == before
    assert assistant._active_id == calling


async def test_user_elsewhere_gets_notice_not_switch(tmp_path):
    channel = AlertCapturingChannel()
    client = _BlockingAskingClient()
    assistant = await _build(tmp_path, client, channel)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")
    elsewhere = assistant._book.new_session().key
    before = _ids(assistant)

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await asyncio.wait_for(client.started.wait(), timeout=5)
    try:
        await assistant.select_conversation(elsewhere)
    finally:
        client.release.set()
    await _settle(assistant)

    assert assistant._active_id == elsewhere
    (opened,) = _ids(assistant) - before
    assert ("'About you' is ready.", opened) in [(text, cid) for text, cid, _url, _group in channel.alerts]
    session = assistant._store.get(opened)
    assert session.metadata["opening_skill"] == "about-you"
    assert session.messages == []

    await assistant.select_conversation(opened)
    await _settle(assistant)

    session = assistant._store.get(opened)
    assert "opening_skill" not in session.metadata
    first = next(m for m in session.messages if m["role"] == "user")
    assert first["content"] == OPENING_TEXT
    assert first[PROVENANCE_KEY] == PROVENANCE_OPENING


class _TwoTurnClient(MockAsyncModelClient):
    """Holds each of two turns in flight until its own gate opens; the first asks for an opening."""

    def __init__(self, ask=None):
        super().__init__(["first", "second"])
        self.ask = ask
        self.started = [asyncio.Event(), asyncio.Event()]
        self.release = [asyncio.Event(), asyncio.Event()]
        self._turn = 0

    async def _chat_streamed(self, user_message, generate_kwargs=None, use_tools=True, images=None):
        turn, self._turn = self._turn, self._turn + 1
        if turn == 0 and self.ask is not None:
            self.ask()
        self.started[turn].set()
        await self.release[turn].wait()
        async for chunk in super()._chat_streamed(user_message, generate_kwargs, use_tools, images=images):
            yield chunk


async def test_a_turn_still_running_on_the_calling_conversation_keeps_the_view(tmp_path):
    """A message sent during the calling turn that the turn cannot take (an image, a workflow command) is
    submitted as its own turn and runs as the caller releases the gate. The user is watching it, so the
    opening is announced and stays owed rather than moving the view and backgrounding that turn."""
    channel = AlertCapturingChannel()
    client = _TwoTurnClient()
    assistant = await _build(tmp_path, client, channel)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")
    before = _ids(assistant)

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    first = assistant._tracker.get(calling).handle
    await asyncio.wait_for(client.started[0].wait(), timeout=5)
    assistant._submit_turn(ChannelMessage(text="and look at this", channel="fake"), calling)
    try:
        client.release[0].set()
        await asyncio.wait_for(client.started[1].wait(), timeout=5)
        await asyncio.wait_for(first.task, timeout=5)  # its `_handle` has started the opening by now
        openings = list(assistant._opening_tasks)
        assert openings, "the calling turn's opening was never started"
        await asyncio.wait_for(asyncio.gather(*openings), timeout=5)

        assert assistant._active_id == calling
        assert assistant.turn_running(calling)
        (opened,) = _ids(assistant) - before
        assert ("'About you' is ready.", opened) in [(text, cid) for text, cid, _url, _group in channel.alerts]
        assert assistant._store.get(opened).metadata["opening_skill"] == "about-you"
    finally:
        client.release[1].set()
    await _settle(assistant)

    assert assistant._active_id == calling
    stored = [m["content"] for m in assistant._store.get(calling).messages if m["role"] == "assistant"]
    assert stored == ["first", "second"]


async def test_selecting_an_opened_conversation_again_does_not_rerun_its_opening(tmp_path):
    channel = AlertCapturingChannel()
    client = _BlockingAskingClient()
    assistant = await _build(tmp_path, client, channel)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")
    elsewhere = assistant._book.new_session().key
    before = _ids(assistant)

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await asyncio.wait_for(client.started.wait(), timeout=5)
    try:
        await assistant.select_conversation(elsewhere)
    finally:
        client.release.set()
    await _settle(assistant)
    (opened,) = _ids(assistant) - before
    await assistant.select_conversation(opened)
    await _settle(assistant)
    count = len(assistant._store.get(opened).messages)

    await assistant.select_conversation(elsewhere)
    await assistant.select_conversation(opened)
    await _settle(assistant)

    assert len(assistant._store.get(opened).messages) == count


async def test_no_skill_opens_without_turn(tmp_path):
    client = _AskingClient(["Opening it now."])
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "Notes", "")

    assistant._submit_turn(ChannelMessage(text="make me a notes conversation", channel="fake"), calling)
    await _settle(assistant)

    opened = assistant._active_id
    assert opened != calling
    session = assistant._store.get(opened)
    assert session.metadata["title"] == "Notes"
    assert "opening_skill" not in session.metadata
    assert session.messages == []


async def test_an_opening_asked_for_outside_a_turn_is_refused(tmp_path):
    """Only a reactive turn can ask: a scheduled firing never moves the view (invariant 4), and an
    opening with no turn to wait for would have nothing to say when it runs."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))

    with pytest.raises(OpeningRefused):
        assistant.schedule_opening(assistant._active_id, "About you", "about-you")


async def test_reactive_reports_whether_the_turn_succeeded(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["fine", RuntimeError("down")])
    )
    calling = assistant._active_id

    assert await assistant._turns.reactive(ChannelMessage(text="one"), conversation_id=calling) is True
    assert await assistant._turns.reactive(ChannelMessage(text="two"), conversation_id=calling) is False


class _CatchUpRecordingChannel(FakeChannel):
    """Records each catch-up record the core opens, as the web channel would for a page switching in."""

    def __init__(self):
        super().__init__()
        self.catch_ups: list[tuple[str, bool]] = []

    def begin_catch_up(self, conversation_id, text, image_paths=None, *, token=None, opening=False):
        self.catch_ups.append((text, opening))

    def end_catch_up(self, conversation_id):
        pass


async def test_the_opening_turns_catch_up_record_is_marked_as_kokuas(tmp_path):
    """While the opening turn runs, the catch-up record is the only bubble the page has for it. The turn
    opens its own record when it starts, replacing the one `_start_opening` made, so the mark has to be
    on that one."""
    channel = _CatchUpRecordingChannel()
    client = _AskingClient(["Opening it now."])
    assistant = await _build(tmp_path, client, channel)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await _settle(assistant)

    assert channel.catch_ups[0] == ("set me up", False)
    assert channel.catch_ups[-1] == (OPENING_TEXT, True)
    assert all(not opening for text, opening in channel.catch_ups if text != OPENING_TEXT)


async def test_a_start_on_a_conversation_owing_its_opening_runs_it_once(tmp_path):
    """The web front end builds an assistant per connection, so a page reload is a start that lands on the
    newest conversation with no select. An opening still owed there runs as the serve loop begins, and
    only once however many starts follow."""
    config = _config(tmp_path)
    seed = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    owed = seed._book.new_session(title="About you", extra={"opening_skill": "about-you"}).key
    await seed.aclose()

    for _ in range(2):
        assistant = await Assistant.create(
            config, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["Hello! Tell me about yourself."])
        )
        assert assistant._active_id == owed
        await assistant.start()
        await assistant._serve_channel()
        await _settle(assistant)
        session = assistant._store.get(owed)
        await assistant.aclose()

    assert "opening_skill" not in session.metadata
    openings = [m for m in session.messages if m.get(PROVENANCE_KEY) == PROVENANCE_OPENING]
    assert [m["content"] for m in openings] == [OPENING_TEXT]


async def test_a_turn_finishing_during_shutdown_starts_no_opening(tmp_path, monkeypatch):
    """Teardown cancels the openings before the turns, so a turn is still running while that cancellation
    settles. One finishing then, having asked for an opening, would start a task the cancel loop never
    saw, and it would outlive the store. Here an opening already in flight lets the turn finish from
    inside its own cancellation, which is the window."""
    client = _BlockingAskingClient()
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")
    await assistant.start()
    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    turn = assistant._tracker.get(calling).handle.task
    await asyncio.wait_for(client.started.wait(), timeout=5)

    async def opening_in_flight():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            client.release.set()
            await turn
            raise

    assistant._track_opening(opening_in_flight())
    opened = []
    monkeypatch.setattr(assistant, "_open_pending", lambda calling_id, opening: opened.append(opening.title))

    await asyncio.wait_for(assistant.run(), timeout=5)

    assert turn.done() and not turn.cancelled()
    assert opened == []
    assert not assistant._opening_tasks


async def test_an_opened_conversations_title_is_one_line_and_capped(tmp_path):
    from kokua.core.messages import TITLE_MAX

    client = _AskingClient(["Opening it now."])
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    long_title = "About   you\nand " + "x" * (TITLE_MAX * 2)
    client.ask = lambda: assistant.schedule_opening(calling, long_title, "")

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await _settle(assistant)

    title = assistant._store.get(assistant._active_id).metadata["title"]
    assert title == " ".join(long_title.split())[:TITLE_MAX]
    assert title.startswith("About you and x") and len(title) == TITLE_MAX


async def test_selecting_an_opened_conversation_retires_its_ready_alert(tmp_path):
    """The alert is raised under the conversation's id. Its own "Open" button retires itself, but a click on
    the sidebar does not, so select has to."""
    channel = AlertCapturingChannel()
    client = _BlockingAskingClient()
    assistant = await _build(tmp_path, client, channel)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")
    elsewhere = assistant._book.new_session().key

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await asyncio.wait_for(client.started.wait(), timeout=5)
    try:
        await assistant.select_conversation(elsewhere)
    finally:
        client.release.set()
    await _settle(assistant)
    (opened,) = _ids(assistant) - {calling, elsewhere}
    assert opened not in channel.retired_groups

    await assistant.select_conversation(opened)
    await _settle(assistant)

    assert opened in channel.retired_groups


async def test_shutdown_cancels_an_opening_still_to_run(tmp_path):
    assistant = await _build(tmp_path, _AskingClient([]))
    await assistant.start()
    started = asyncio.Event()
    outcome = []

    async def opening():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            outcome.append("cancelled")
            raise

    assistant._track_opening(opening())
    await asyncio.wait_for(started.wait(), timeout=5)

    await asyncio.wait_for(assistant.run(), timeout=5)

    assert outcome == ["cancelled"]
    assert not assistant._opening_tasks


async def test_an_opening_owed_while_a_lifecycle_action_is_pending_waits_for_a_later_select(tmp_path):
    assistant = await _build(tmp_path, _AskingClient([]))
    owed = assistant._book.new_session(title="About you", extra={"opening_skill": "about-you"}).key
    assistant._lifecycle._pending = SimpleNamespace(action="reload")

    await assistant.select_conversation(owed)
    await _settle(assistant)

    session = assistant._store.get(owed)
    assert session.metadata["opening_skill"] == "about-you"
    assert session.messages == []

    assistant._lifecycle._pending = None
    await assistant.select_conversation(owed)
    await _settle(assistant)

    session = assistant._store.get(owed)
    assert "opening_skill" not in session.metadata
    assert [m["content"] for m in session.messages if m["role"] == "user"] == [OPENING_TEXT]


async def test_deleting_the_calling_conversation_mid_opening_still_opens_the_new_one(tmp_path):
    client = _AskingClient(["Opening it now."])
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")

    original = assistant._open_pending

    async def delete_first(calling_id, opening):
        await assistant._delete_conversation(calling_id)
        await original(calling_id, opening)

    assistant._open_pending = delete_first
    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await _settle(assistant)

    titles = {item["title"] for item in assistant.list_conversations()}
    assert calling not in _ids(assistant)
    assert "About you" in titles


async def test_deleting_the_opened_conversation_before_its_first_select_runs_nothing(tmp_path):
    channel = AlertCapturingChannel()
    client = _BlockingAskingClient()
    assistant = await _build(tmp_path, client, channel)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")
    elsewhere = assistant._book.new_session().key

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await asyncio.wait_for(client.started.wait(), timeout=5)
    try:
        await assistant.select_conversation(elsewhere)
    finally:
        client.release.set()
    await _settle(assistant)
    (opened,) = _ids(assistant) - {calling, elsewhere}

    await assistant.delete_conversation(opened)
    await _settle(assistant)

    assert opened not in _ids(assistant)
    assert not assistant._tracker.live()
    assert assistant._active_id == elsewhere


async def test_the_opening_that_just_minted_a_conversation_does_not_read_it_back(tmp_path):
    client = _AskingClient(["Opening it now."])
    assistant = await _build(tmp_path, client)
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "About you", "about-you")
    reads = []
    original_get = assistant._book.get
    original_start = assistant._start_opening

    def start_opening(conversation_id, session=None):
        assistant._book.get = lambda cid: (reads.append(cid), original_get(cid))[1]
        try:
            return original_start(conversation_id, session)
        finally:
            assistant._book.get = original_get

    assistant._start_opening = start_opening

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    await _settle(assistant)

    assert assistant._active_id != calling
    assert reads == []


# --- background results owed to a conversation -------------------------------------------------------


async def test_selecting_a_conversation_runs_the_background_result_it_owes(tmp_path):
    """Owed while a request was pending (or at shutdown); it reaches the model once the user is back there."""
    clients: dict = {}
    assistant = await Assistant.create(
        _config(tmp_path),
        FakeChannel(),
        client_factory=lambda conversation_id: clients.setdefault(conversation_id, MockAsyncModelClient(["Noted."])),
    )
    owing = assistant._active_id
    await assistant.new_conversation()
    outcome = BackgroundOutcome(owing, "bg-1", "r", "answer", "X is fine.", "research X")
    assistant._book.owe_background(owing, outcome)

    await assistant.select_conversation(owing)
    await settle_background(assistant)

    assert outcome.text() in [m["content"] for m in clients[owing].messages]
    assert assistant._book.take_owed_background(owing) == []


async def test_a_result_owed_while_a_lifecycle_action_is_pending_waits_for_a_later_select(tmp_path):
    clients: dict = {}
    assistant = await Assistant.create(
        _config(tmp_path),
        FakeChannel(),
        client_factory=lambda conversation_id: clients.setdefault(conversation_id, MockAsyncModelClient(["Noted."])),
    )
    owing = assistant._active_id
    await assistant.new_conversation()
    outcome = BackgroundOutcome(owing, "bg-1", "r", "answer", "X is fine.", "research X")
    assistant._book.owe_background(owing, outcome)
    assistant._lifecycle._pending = SimpleNamespace(action="reload")

    await assistant.select_conversation(owing)

    assert not assistant.turn_running(owing)
    assistant._lifecycle._pending = None
    await assistant.new_conversation()
    await assistant.select_conversation(owing)
    await settle_background(assistant)
    assert outcome.text() in [m["content"] for m in clients[owing].messages]


# --- what a completion turn shows ---------------------------------------------------------------------------


@pytest.mark.parametrize(("outcome", "line"), [("answer", "finished"), ("failed", "failed"), ("stopped", "stopped")])
async def test_a_completion_turn_prints_a_line_on_a_channel_that_prints_as_it_goes(tmp_path, outcome, line):
    """The terminal draws no bubble for a message it did not send, so without the line the reply would arrive
    from nowhere."""
    channel = FakeChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["Noted."]))
    viewed = assistant._active_id

    assistant._deliver_background(BackgroundOutcome(viewed, "bg-1", "r", outcome, "body", "research X"))
    await settle_background(assistant)

    assert channel.sent == [f'Background task "r" {line}.', "Noted."]


async def test_a_completion_turn_off_screen_still_prints_its_line_on_the_terminal(tmp_path):
    """The terminal prints every turn's reply wherever the user has moved, so the line goes with it."""
    channel = FakeChannel()
    clients: dict = {}
    assistant = await Assistant.create(
        _config(tmp_path),
        channel,
        client_factory=lambda cid: clients.setdefault(cid, MockAsyncModelClient(["Noted."])),
    )
    owning = assistant._active_id
    await assistant.new_conversation()

    assistant._deliver_background(BackgroundOutcome(owning, "bg-1", "r", "answer", "X is fine.", "research X"))
    await settle_background(assistant)

    assert channel.sent[0] == 'Background task "r" finished.'


# --- an opening message the model wrote ---------------------------------------------------------------

DRAFT = "Revise this draft with the user:\n\nDear all, the launch moves to May."


class _RecordingClient(MockAsyncModelClient):
    """Records whether each model call ran in a turn whose request the model wrote."""

    def __init__(self, seen: list):
        super().__init__(["Here is the draft.", "And again."])
        self.seen = seen

    async def _chat(self, user_message, generate_kwargs=None, use_tools=True, stream=False, images=None, audio=None):
        if not stream:
            self.seen.append(current_review_context.get().model_written)
        return await super()._chat(user_message, generate_kwargs, use_tools, stream=stream, images=images, audio=audio)


async def _open_with(tmp_path, *, skill: str = "", message: str = DRAFT):
    """Run a turn that asks for an opening; returns the assistant and what the opened conversation's calls saw."""
    client, seen, holder = _AskingClient(["Opening it now."]), [], {}

    def factory(conversation_id: str):
        return client if conversation_id == holder.get("calling") else _RecordingClient(seen)

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=factory)
    calling = holder["calling"] = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "Launch note", skill, message)
    assistant._submit_turn(ChannelMessage(text="open a conversation for the draft", channel="fake"), calling)
    await _settle(assistant)
    assert assistant._active_id != calling
    return assistant, seen


def _first_user(assistant: Assistant) -> dict:
    messages = assistant._store.get(assistant._active_id).messages
    return next(m for m in messages if m["role"] == "user")


async def test_an_opening_message_is_the_new_conversations_first_and_is_answered(tmp_path):
    assistant, _ = await _open_with(tmp_path)

    session = assistant._store.get(assistant._active_id)
    first = _first_user(assistant)
    assert first["content"] == DRAFT
    assert first[PROVENANCE_KEY] == PROVENANCE_OPENING_MESSAGE
    assert is_user_turn(first)
    assert session.messages[-1]["role"] == "assistant"
    assert "opening_message" not in session.metadata


async def test_an_opening_message_follows_the_request_for_its_skill(tmp_path):
    assistant, seen = await _open_with(tmp_path, skill="about-you")

    assert _first_user(assistant)["content"] == f"{OPENING_TEXT}\n\n{DRAFT}"
    assert seen == [True]


async def test_only_a_message_the_model_wrote_marks_the_turns_request_as_the_models(tmp_path):
    assistant, seen = await _open_with(tmp_path)
    assistant._submit_turn(ChannelMessage(text="shorter please", channel="fake"), assistant._active_id)
    await _settle(assistant)

    assert seen == [True, False]

    _, skill_only = await _open_with(tmp_path / "skill", skill="about-you", message="")
    assert skill_only == [False]


async def test_a_retried_opening_message_is_still_the_models(tmp_path):
    assistant, seen = await _open_with(tmp_path)
    messages = assistant._store.get(assistant._active_id).messages
    index = next(i for i, m in enumerate(messages) if m["role"] == "user")

    await assistant.retry_turn(assistant._active_id, index)
    await _settle(assistant)

    assert seen == [True, True]
    assert _first_user(assistant)[PROVENANCE_KEY] == PROVENANCE_OPENING_MESSAGE


async def test_an_opening_message_waits_for_a_user_who_is_elsewhere(tmp_path):
    client = _BlockingAskingClient()
    assistant = await _build(tmp_path, client, AlertCapturingChannel())
    calling = assistant._active_id
    client.ask = lambda: assistant.schedule_opening(calling, "Launch note", "", DRAFT)
    elsewhere = assistant._book.new_session().key
    before = _ids(assistant)

    assistant._submit_turn(ChannelMessage(text="open it", channel="fake"), calling)
    await asyncio.wait_for(client.started.wait(), timeout=5)
    try:
        await assistant.select_conversation(elsewhere)
    finally:
        client.release.set()
    await _settle(assistant)
    (opened,) = _ids(assistant) - before
    assert assistant._store.get(opened).messages == []

    await assistant.select_conversation(opened)
    await _settle(assistant)

    assert _first_user(assistant)["content"] == DRAFT
