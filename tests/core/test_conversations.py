"""ConversationBook: the store, the active pointer, and switching between conversations."""

from __future__ import annotations


import asyncio

import pytest

from aimu.aio.channels.base import ChannelMessage
from aimu.models import PROVENANCE_CONTINUATION, PROVENANCE_KEY

from kokua.core.assistant import Assistant
from kokua.core.background import BackgroundOutcome
from kokua.core.conversations import ConversationNotFound, TurnInFlight, TurnNotFound
from kokua.core.messages import PROVENANCE_AGENT, PROVENANCE_BACKGROUND, PROVENANCE_MIXED, TITLE_MAX
from tests.channels import FakeChannel, _ConvCapturingChannel, _config
from tests.helpers import BlockingModelClient, MockAsyncModelClient, settle_titles


def _fixed_title(title: str):
    """A title writer that answers *title* whatever it is asked."""

    async def write(model, first_message, **kwargs):
        return title

    return write


async def test_turn_persists_to_active_session_with_title(tmp_path):
    channel = FakeChannel()
    client = MockAsyncModelClient(["Sure."])
    assistant = await Assistant.create(_config(tmp_path), channel, client=client)

    await assistant._handle(
        ChannelMessage(text="plan my trip to Kauai", channel="fake"), conversation_id=assistant._active_id
    )

    stored = assistant._store.get(assistant._session.key)
    assert any(m.get("content") == "plan my trip to Kauai" for m in stored.messages)
    assert stored.metadata["title"] == "plan my trip to Kauai"


async def test_history_view_returns_active_session_messages_and_metadata(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    await assistant._handle(ChannelMessage(text="hello", channel="fake"), conversation_id=assistant._active_id)
    messages, metadata = assistant.history_view()
    assert messages == assistant._session.messages
    assert metadata == assistant._session.metadata
    assert any(m.get("content") == "hello" for m in messages)


async def test_history_view_reads_the_session_once(tmp_path, monkeypatch):
    """One repaint costs one store read.

    `history` and `history_metadata` used to fetch the session separately, which both doubled the
    cost and left two independent snapshots with nothing saying they must be read together.
    """
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    await assistant._handle(ChannelMessage(text="hello", channel="fake"), conversation_id=assistant._active_id)

    reads = []
    original_get = assistant._store.get
    monkeypatch.setattr(assistant._store, "get", lambda key: (reads.append(key), original_get(key))[1])

    messages, metadata = assistant.history_view()

    assert reads == [assistant._active_id]
    assert any(m.get("content") == "hello" for m in messages)
    assert metadata["title"]
    assert not hasattr(assistant, "history_metadata")


async def test_fresh_start_has_empty_active_session(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    assert assistant._session.messages == []
    assert assistant._store.list_keys() == [assistant._session.key]


async def test_first_turn_pushes_conversations(tmp_path):
    channel = _ConvCapturingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["a", "b"]))

    await assistant._handle(ChannelMessage(text="hello there", channel="fake"), conversation_id=assistant._active_id)
    assert len(channel.conversation_pushes) == 1  # title just set -> one push
    assert channel.conversation_pushes[0][0]["title"] == "hello there"

    await assistant._handle(ChannelMessage(text="again", channel="fake"), conversation_id=assistant._active_id)
    assert len(channel.conversation_pushes) == 1  # title already set -> no further push


async def test_list_conversations_recency_desc(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["a"])
    )
    await assistant._handle(ChannelMessage(text="first chat", channel="fake"), conversation_id=assistant._active_id)
    first_id = assistant._session.key
    await assistant.new_conversation()
    await assistant._handle(ChannelMessage(text="second chat", channel="fake"), conversation_id=assistant._active_id)
    second_id = assistant._session.key

    items = assistant.list_conversations()
    assert [i["id"] for i in items] == [second_id, first_id]  # most recent first
    assert items[0]["title"] == "second chat"
    assert items[0]["active"] is True and items[1]["active"] is False


async def test_new_conversation_resets_agent(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["a"])
    )
    await assistant._handle(ChannelMessage(text="old chat", channel="fake"), conversation_id=assistant._active_id)
    assert assistant._agent.model_client.messages  # has the old turn

    new_id = await assistant.new_conversation()
    assert assistant._session.key == new_id
    assert assistant._session.messages == []
    assert assistant._agent.model_client.messages == []  # the new conversation's agent is freshly built


async def test_select_conversation_restores_messages(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["a"])
    )
    await assistant._handle(ChannelMessage(text="keep me", channel="fake"), conversation_id=assistant._active_id)
    first_id = assistant._session.key
    await assistant.new_conversation()
    assert not any(m.get("content") == "keep me" for m in assistant._agent.model_client.messages)

    await assistant.select_conversation(first_id)
    assert assistant._session.key == first_id
    assert any(m.get("content") == "keep me" for m in assistant._agent.model_client.messages)


async def test_delete_inactive_conversation_leaves_active(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["a"])
    )
    await assistant._handle(ChannelMessage(text="old chat", channel="fake"), conversation_id=assistant._active_id)
    old_id = assistant._session.key
    await assistant.new_conversation()
    await assistant._handle(ChannelMessage(text="current chat", channel="fake"), conversation_id=assistant._active_id)
    active_id = assistant._session.key

    await assistant.delete_conversation(old_id)
    assert old_id not in assistant._store.list_keys()
    assert assistant._session.key == active_id  # active unchanged
    assert any(m.get("content") == "current chat" for m in assistant._agent.model_client.messages)


async def test_delete_active_switches_to_most_recent_remaining(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["a"])
    )
    await assistant._handle(ChannelMessage(text="keep me", channel="fake"), conversation_id=assistant._active_id)
    keep_id = assistant._session.key
    await assistant.new_conversation()
    await assistant._handle(ChannelMessage(text="delete me", channel="fake"), conversation_id=assistant._active_id)
    delete_id = assistant._session.key

    await assistant.delete_conversation(delete_id)
    assert delete_id not in assistant._store.list_keys()
    assert assistant._session.key == keep_id  # switched to the remaining one
    assert any(m.get("content") == "keep me" for m in assistant._agent.model_client.messages)


async def test_delete_last_conversation_creates_fresh_empty(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["a"])
    )
    await assistant._handle(ChannelMessage(text="only chat", channel="fake"), conversation_id=assistant._active_id)
    only_id = assistant._session.key

    await assistant.delete_conversation(only_id)
    assert only_id not in assistant._store.list_keys()
    assert assistant._session.key != only_id  # a fresh, empty active conversation
    assert assistant._session.messages == []
    assert assistant._agent.model_client.messages == []


async def test_registry_used_for_active_conversation(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    agent = assistant._registry.get(assistant._active_id)
    assert assistant._agent is agent  # the _agent property resolves to the active conversation's agent


async def test_switch_conversation_isolates_message_lists(tmp_path):
    cfg = _config(tmp_path)
    factory = lambda cid: MockAsyncModelClient(["reply in c1"])  # noqa: E731
    assistant = await Assistant.create(cfg, FakeChannel(), client_factory=factory)
    first_id = assistant._active_id
    # Run a turn in the first conversation.
    await assistant._handle(ChannelMessage(text="hello", sender="t", channel="t"), conversation_id=assistant._active_id)
    second_id = await assistant.new_conversation()
    assert second_id != first_id
    # The new conversation's agent has its own (empty) message list.
    assert assistant._agent.model_client.messages == []
    # Switching back does not replay onto the wrong agent.
    await assistant.select_conversation(first_id)
    assert any("reply in c1" == m.get("content") for m in assistant._agent.model_client.messages)


async def test_handle_persists_to_its_own_conversation_not_active(tmp_path):
    # A turn bound to conversation A must persist to A even if _active_id moved to B mid-flight.
    cfg = _config(tmp_path)
    assistant = await Assistant.create(cfg, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["reply-A"]))
    conv_a = assistant._active_id
    conv_b = await assistant.new_conversation()  # _active_id now B
    assert assistant._active_id == conv_b
    await assistant._handle(ChannelMessage(text="hi", sender="t", channel="t"), conversation_id=conv_a)
    stored_a = assistant._store.get(conv_a)
    assert any(m.get("content") == "reply-A" for m in stored_a.messages)
    stored_b = assistant._store.get(conv_b)
    assert not any(m.get("content") == "reply-A" for m in stored_b.messages)


async def test_select_conversation_reverts_active_id_on_build_failure(tmp_path):
    from kokua.core.assistant import ModelClientError

    calls = {"n": 0}

    def factory(conversation_id):
        calls["n"] += 1
        if calls["n"] > 1:  # the initial conversation builds fine; the selected one fails
            raise ModelClientError("model no longer available")
        return MockAsyncModelClient([])

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=factory)
    await assistant.start()
    original_id = assistant._active_id

    with pytest.raises(ModelClientError):
        await assistant.select_conversation("does-not-exist-yet")

    # The failed build must not leave the assistant pointed at an unbuildable conversation.
    assert assistant._active_id == original_id


async def test_new_conversation_reverts_active_id_on_build_failure(tmp_path):
    from kokua.core.assistant import ModelClientError

    calls = {"n": 0}

    def factory(conversation_id):
        calls["n"] += 1
        if calls["n"] > 1:  # the initial conversation builds fine; the new one fails
            raise ModelClientError("model no longer available")
        return MockAsyncModelClient([])

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=factory)
    await assistant.start()
    original_id = assistant._active_id

    with pytest.raises(ModelClientError):
        await assistant.new_conversation()

    # The failed build must not leave the assistant pointed at the unbuildable new conversation;
    # it reverts to the one that was active before the call (its session record still lingers in
    # the store, unused but harmless).
    assert assistant._active_id == original_id


async def test_delete_conversation_reverts_active_id_to_deleted_id_on_build_failure(tmp_path):
    """delete_conversation's revert is documented as best-effort: the deleted conversation's store
    record and registry entry are already gone by the time the replacement's build fails, so
    reverting only restores the id, not a working conversation. This asserts that documented
    behavior (not a full rollback, which would need deferring the delete itself)."""
    from kokua.core.assistant import ModelClientError

    calls = {"n": 0}

    def factory(conversation_id):
        calls["n"] += 1
        if calls["n"] > 1:  # the initial (soon-to-be-deleted) conversation builds fine; its
            # replacement (a fresh empty conversation, since none remain) fails
            raise ModelClientError("model no longer available")
        return MockAsyncModelClient([])

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=factory)
    await assistant.start()
    original_id = assistant._active_id

    with pytest.raises(ModelClientError):
        await assistant.delete_conversation(original_id)

    # Reverts to the just-deleted id (documented best-effort semantics), not to some other,
    # never-vetted conversation.
    assert assistant._active_id == original_id
    # The delete itself was not rolled back: the store no longer has a record for that id
    # (TinyDBSessionStore.get returns a fresh, unsaved Session for a missing key, not None).
    assert original_id not in assistant._store.list_keys()


async def test_persist_writes_active_conversation(tmp_path):
    cfg = _config(tmp_path)
    assistant = await Assistant.create(
        cfg, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["hi there"])
    )
    active = assistant._active_id
    await assistant._handle(ChannelMessage(text="hello", sender="t", channel="t"), conversation_id=assistant._active_id)
    reloaded = assistant._store.get(active)
    assert any(m.get("content") == "hi there" for m in reloaded.messages)


async def test_switch_methods_sync_channel_active_conversation_id(tmp_path):
    """The muting key (WebChannel.active_conversation_id) and the
    background-completion notification key (Assistant._active_id) must agree on what's viewed, so
    every switch method mirrors _active_id onto the channel (when it tracks one)."""

    class _TrackingChannel(FakeChannel):
        def __init__(self):
            super().__init__()
            self.active_conversation_id = None

    channel = _TrackingChannel()
    cfg = _config(tmp_path)
    assistant = await Assistant.create(cfg, channel, client_factory=lambda cid: MockAsyncModelClient([]))

    new_id = await assistant.new_conversation()
    assert channel.active_conversation_id == new_id == assistant._active_id

    other_id = await assistant.new_conversation()
    assert channel.active_conversation_id == other_id == assistant._active_id

    await assistant.select_conversation(new_id)
    assert channel.active_conversation_id == new_id == assistant._active_id

    await assistant.delete_conversation(other_id)
    assert channel.active_conversation_id == assistant._active_id  # unaffected: not the deleted one

    await assistant.delete_conversation(new_id)  # deletes the viewed one -> falls back to a fresh one
    assert channel.active_conversation_id == assistant._active_id


async def test_recording_subagent_events_extends_rather_than_replaces(tmp_path):
    """A planned turn can both review a plan and spawn sub-agents; neither may erase the other."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    conversation_id = assistant._active_id

    assistant._book.record_turn_provenance([{"id": "a", "status": "done"}], "", 0, conversation_id)
    assistant._book.record_turn_provenance([{"id": "b", "status": "done"}], "", 0, conversation_id)

    stored = assistant._store.get(conversation_id).metadata["subagent"]["0"]
    assert [event["id"] for event in stored] == ["a", "b"]


async def test_recording_a_turn_that_produced_nothing_writes_no_metadata(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance([], "", 0, assistant._active_id)

    metadata = assistant._store.get(assistant._active_id).metadata
    assert "subagent" not in metadata and "model" not in metadata


async def test_record_turn_provenance_records_the_workflow(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance([], "", 1, assistant._active_id, workflow="plan")

    assert assistant._store.get(assistant._active_id).metadata["workflow"] == {"1": "plan"}


async def test_the_turn_model_is_recorded_even_when_no_subagent_ran(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance([], "ollama:qwen3:8b", 0, assistant._active_id)

    metadata = assistant._store.get(assistant._active_id).metadata
    assert metadata["model"] == {"0": "ollama:qwen3:8b"}
    assert "subagent" not in metadata


async def test_new_session_records_the_task_that_minted_it(tmp_path):
    """A scheduled task's conversation carries the task id, which is what lets the sidebar nest it
    under its task. Names are optional and editable, so the id is the only durable link."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["a"]))

    session = assistant._book.new_session(title="morning-brief", task_id="abc123")

    assert assistant._store.get(session.key).metadata["task_id"] == "abc123"


async def test_list_projects_task_id_and_leaves_it_none_for_a_chat(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["a"]))
    task_session = assistant._book.new_session(title="morning-brief", task_id="abc123")

    by_id = {item["id"]: item for item in assistant._book.list()}

    assert by_id[task_session.key]["task_id"] == "abc123"
    assert by_id[assistant._active_id]["task_id"] is None


async def test_summaries_backs_list_and_shares_its_ordering(tmp_path):
    """``summaries()`` is the single store-walk-and-order seam; ``list()`` is a projection of it, so the
    two can never disagree about recency."""
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["a"])
    )
    await assistant._handle(ChannelMessage(text="first chat", channel="fake"), conversation_id=assistant._active_id)
    await assistant.new_conversation()
    await assistant._handle(ChannelMessage(text="second chat", channel="fake"), conversation_id=assistant._active_id)

    book = assistant._book
    assert [summary.key for summary in book.summaries()] == [item["id"] for item in book.list()]
    assert len(book.summaries()) == 2


async def test_listing_conversations_does_not_read_transcripts(tmp_path, monkeypatch):
    """The sidebar's question is about metadata, so it costs no transcript reads.

    On a 56.8 MB store this was 4,790 ms per switch: one whole-file parse per stored conversation to
    render a list of titles.
    """
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    book = assistant._book
    book.create()
    book.create()

    reads = []
    original_get = book._store.get
    monkeypatch.setattr(book._store, "get", lambda key: (reads.append(key), original_get(key))[1])

    listed = book.list()

    assert len(listed) == 3
    assert reads == []
    assert [item["id"] for item in listed] == [s.key for s in book.summaries()]


async def test_summaries_are_most_recently_updated_first(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    book = assistant._book
    newest = book.create()

    assert book.summaries()[0].key == newest


def test_resolve_accepts_a_unique_prefix_but_not_an_ambiguous_or_short_one(tmp_path):
    """A caller that saw a 32-hex id in a listing tends to shorten it, so a long-enough unique fragment
    resolves; an ambiguous one must not, or it would silently open the wrong conversation."""
    import asyncio

    from aimu.sessions import Session, TinyDBSessionStore

    from kokua.core.conversations import ConversationBook
    from kokua.core.turn_gate import TurnGate

    config = _config(tmp_path)
    store = TinyDBSessionStore(str(config.sessions_path))
    for key in ("abcdef0000", "abcdef1111", "zzzzzz9999"):
        store.save(Session(key=key, metadata={"updated_at": "2026-08-11T09:14:00"}, messages=[]))
    book = ConversationBook(store, TurnGate(lambda cid: asyncio.Lock()), config, on_active_change=lambda _cid: None)

    assert book.resolve("zzzzzz9999").key == "zzzzzz9999"
    assert book.resolve("zzzzzz").key == "zzzzzz9999"
    assert book.resolve("abcdef") is None  # ambiguous
    assert book.resolve("zzz") is None  # shorter than ID_PREFIX_MIN
    assert book.resolve("") is None


async def test_sessions_for_task_returns_only_that_tasks_conversations_oldest_first(tmp_path):
    """Retention prunes a task's own conversations in the order they were minted, so the book owns
    both the filter and the ``created_at`` ordering rather than each caller re-deriving them."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    book = assistant._book

    first = book.new_session(title="run 1", task_id="task-1")
    second = book.new_session(title="run 2", task_id="task-1")
    book.new_session(title="elsewhere", task_id="task-2")
    book.new_session(title="mine")
    first.metadata["created_at"] = "2026-01-01T00:00:00"
    second.metadata["created_at"] = "2026-01-02T00:00:00"
    book.save(first)
    book.save(second)

    # A later turn on the older conversation must not reorder it: minting order is what counts.
    book.touch(first)

    assert [s.key for s in book.sessions_for_task("task-1")] == [first.key, second.key]


async def test_the_turn_thinking_is_recorded_alongside_the_model(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance([], "ollama:qwen3:8b", 0, assistant._active_id, thinking="high")

    metadata = assistant._store.get(assistant._active_id).metadata
    assert metadata["thinking"] == {"0": "high"}


async def test_record_turn_provenance_persists_usage_under_the_turn_index(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance(
        [], "some-model", 2, assistant._active_id, usage={"calls": 3, "input_tokens": 90}
    )

    stored = assistant._store.get(assistant._active_id).metadata["usage"]["2"]
    assert stored == {"calls": 3, "input_tokens": 90}


async def test_record_turn_provenance_writes_nothing_when_there_is_nothing_to_write(tmp_path):
    """Usage joins the other guards: a call carrying none of them must not touch the file."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance([], "", -1, assistant._active_id, usage=None)

    assert "usage" not in assistant._store.get(assistant._active_id).metadata


async def test_record_undelivered_persists_the_reports_under_the_turn_index(tmp_path):
    """So a reload still shows what one of the turn's own agents sent and nobody read, the thing
    `MessageBus.close()` only ever reports live otherwise."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_undelivered(
        assistant._active_id, 2, [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]
    )

    stored = assistant._store.get(assistant._active_id).metadata["undelivered"]["2"]
    assert stored == [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]


async def test_record_undelivered_writes_nothing_for_an_empty_report(tmp_path):
    """Every turn's agents' messages landing is the common case, and it must not bloat every session
    file the way a present-but-empty entry would."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_undelivered(assistant._active_id, 2, [])

    assert "undelivered" not in assistant._store.get(assistant._active_id).metadata


async def test_record_undelivered_writes_nothing_without_a_turn_to_key_it_under(tmp_path):
    """A negative index means this turn committed no message of its own, so there is nowhere in the
    transcript to anchor the report: the same guard `record_turn_provenance` applies to every entry
    it writes."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_undelivered(
        assistant._active_id, -1, [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]
    )

    assert "undelivered" not in assistant._store.get(assistant._active_id).metadata


async def test_merge_worker_record_on_a_deleted_conversation_does_not_resurrect_it(tmp_path):
    """A background worker can finish after its conversation was deleted; ``store.get`` answers a missing
    key with a fresh empty session, so a blind merge would re-create the row the delete removed."""
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["ok"])
    )
    await assistant._handle(ChannelMessage(text="plan a trip", channel="fake"), conversation_id=assistant._active_id)
    kept_id = assistant._active_id
    assistant._book.merge_worker_record(kept_id, 0, [{"id": "spawn-1", "type": "create"}], {})
    assert assistant._store.get(kept_id).metadata["subagent"]["0"] == [{"id": "spawn-1", "type": "create"}]

    await assistant.new_conversation()
    await assistant.delete_conversation(kept_id)
    assistant._book.merge_worker_record(kept_id, 0, [{"id": "spawn-2", "type": "create"}], {"c": [{"by": "user"}]})

    assert kept_id not in assistant._store.list_keys()


async def test_a_workers_approval_decisions_merge_beside_the_turns_own(tmp_path):
    """The turn wrote its own decisions whole when it recorded; a worker finishing later adds its calls beside them,
    and a call both decided keeps every event in order."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    conversation_id = assistant._active_id
    await assistant._handle(ChannelMessage(text="hello", channel="fake"), conversation_id=conversation_id)
    session = assistant._store.get(conversation_id)
    session.metadata["approvals"] = {"0": {"turn-call": [{"by": "user", "outcome": "allowed"}]}}
    assistant._store.save(session)

    assistant._book.merge_worker_record(
        conversation_id,
        0,
        [],
        {"worker-call": [{"by": "reviewer", "outcome": "allowed"}], "turn-call": [{"by": "stopped"}]},
    )

    assert assistant._store.get(conversation_id).metadata["approvals"]["0"] == {
        "turn-call": [{"by": "user", "outcome": "allowed"}, {"by": "stopped"}],
        "worker-call": [{"by": "reviewer", "outcome": "allowed"}],
    }


async def test_owed_background_outcomes_are_taken_once(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    conversation_id = assistant._active_id
    first = BackgroundOutcome(conversation_id, "bg-1", "research", "answer", "found 3 papers", "find papers")
    second = BackgroundOutcome(conversation_id, "bg-2", "summary", "stopped", "", "summarize")

    assistant._book.owe_background(conversation_id, first)
    assistant._book.owe_background(conversation_id, second)

    assert assistant._book.take_owed_background(conversation_id) == [first, second]
    assert assistant._book.take_owed_background(conversation_id) == []
    assert "background_owed" not in assistant._store.get(conversation_id).metadata
    assistant._book.owe_background("no-such-conversation", first)
    assert "no-such-conversation" not in assistant._store.list_keys()
    assert assistant._book.take_owed_background("no-such-conversation") == []


async def test_record_lifecycle_appends_after_current_messages(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    session = assistant._session
    session.messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    assistant._store.save(session)

    assistant._book.record_lifecycle(assistant._active_id, "Reloaded.")

    stored = assistant._store.get(assistant._active_id)
    (record,) = stored.metadata["lifecycle"]
    assert record["after"] == 2
    assert record["text"] == "Reloaded."
    assert record["ts"]
    assert len(stored.messages) == 2


async def test_record_lifecycle_on_deleted_conversation_is_a_no_op(tmp_path):
    """A conversation deleted before the note lands must stay deleted, not return as a blank one."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    gone = "no-such-conversation"

    assistant._book.record_lifecycle(gone, "Reloaded.")

    assert gone not in assistant._store.list_keys()


async def test_a_turn_that_reasoned_at_no_configured_effort_records_no_thinking(tmp_path):
    """``None`` is the common case (AIMU's own default), so recording it would bloat every session file."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance([], "ollama:qwen3:8b", 0, assistant._active_id, thinking=None)

    assert "thinking" not in assistant._store.get(assistant._active_id).metadata


async def test_a_turn_with_reasoning_off_records_that_rather_than_nothing(tmp_path):
    """``False`` is a declaration, so the guard cannot be a truthiness test or it would read as unset."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance([], "", 0, assistant._active_id, thinking=False)

    assert assistant._store.get(assistant._active_id).metadata["thinking"] == {"0": False}


async def test_retag_task_repoints_every_conversation_the_task_minted(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    book = assistant._book

    book.new_session(title="run 1", task_id="morning-brief")
    book.new_session(title="run 2", task_id="morning-brief")
    book.new_session(title="unrelated")

    moved = book.retag_task("morning-brief", "daily-brief")

    assert moved == 2
    assert book.sessions_for_task("morning-brief") == []
    assert len(book.sessions_for_task("daily-brief")) == 2


async def test_retag_task_is_zero_when_the_task_minted_nothing(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    book = assistant._book

    assert book.retag_task("never-ran", "renamed") == 0


async def test_release_task_leaves_its_conversations_owned_by_no_task(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    book = assistant._book
    run = book.new_session(title="run 1", task_id="morning-brief")
    book.new_session(title="another task's", task_id="evening-brief")

    assert book.release_task("morning-brief") == 1

    assert book.sessions_for_task("morning-brief") == []
    assert book.exists(run.key)
    assert len(book.sessions_for_task("evening-brief")) == 1


async def test_delete_does_not_wait_for_a_turn_on_another_conversation(tmp_path):
    """Deleting one conversation waits for that conversation, not for every conversation.

    ``delete`` took the gate's exclusive (writer) hold, which drains *every* in-flight turn before it
    proceeds. A delete therefore blocked for as long as an unrelated conversation's turn ran, and since
    the web front end's socket reader awaits the delete inline, one long turn wedged the whole UI.
    """
    clients: dict = {}

    def factory(conversation_id):
        client = BlockingModelClient() if not clients else MockAsyncModelClient(["ok"])
        clients[conversation_id] = client
        return client

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=factory)
    await assistant.start()
    busy_id = assistant._active_id
    blocking = clients[busy_id]
    await assistant.new_conversation()
    doomed_id = assistant._active_id
    await assistant.new_conversation()  # somewhere to stand that is neither busy nor doomed

    turn = asyncio.create_task(
        assistant._handle(ChannelMessage(text="a long job", channel="fake"), conversation_id=busy_id)
    )
    await asyncio.wait_for(blocking.started.wait(), timeout=5)

    try:
        await asyncio.wait_for(assistant.delete_conversation(doomed_id), timeout=5)
    finally:
        blocking.release.set()
        await turn

    assert doomed_id not in assistant._store.list_keys()


async def test_retitle_replaces_the_placeholder_it_was_given(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    await assistant._handle(ChannelMessage(text="plan a trip", channel="fake"), conversation_id=assistant._active_id)
    conversation_id = assistant._active_id

    wrote = await assistant._book.retitle(conversation_id, "Kauai trip planning", replacing="plan a trip")

    assert wrote is True
    stored = assistant._store.get(conversation_id)
    assert stored.metadata["title"] == "Kauai trip planning"
    assert any(m.get("content") == "plan a trip" for m in stored.messages)


async def test_retitle_leaves_a_title_that_changed_underneath(tmp_path):
    """Whatever is in the slot now wins. Nothing renames a conversation today; this is the guard
    standing ahead of anything that does, and the same one that keeps a deleted conversation dead."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    await assistant._handle(ChannelMessage(text="plan a trip", channel="fake"), conversation_id=assistant._active_id)
    conversation_id = assistant._active_id
    renamed = assistant._store.get(conversation_id)
    renamed.metadata["title"] = "Kauai, take two"
    assistant._store.save(renamed)

    wrote = await assistant._book.retitle(conversation_id, "Kauai trip planning", replacing="plan a trip")

    assert wrote is False
    assert assistant._store.get(conversation_id).metadata["title"] == "Kauai, take two"


async def test_retitle_does_not_resurrect_a_deleted_conversation(tmp_path):
    """``store.get`` answers a missing key with a fresh empty session, so a blind write would
    re-create the row the delete removed, holding nothing but a title."""
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["ok"])
    )
    await assistant._handle(ChannelMessage(text="plan a trip", channel="fake"), conversation_id=assistant._active_id)
    doomed_id = assistant._active_id
    await assistant.new_conversation()
    await assistant.delete_conversation(doomed_id)

    wrote = await assistant._book.retitle(doomed_id, "Kauai trip planning", replacing="plan a trip")

    assert wrote is False
    assert doomed_id not in assistant._store.list_keys()


async def test_retitle_waits_for_a_turn_running_on_its_conversation(tmp_path):
    """The store saves whole sessions, so an unsynchronized read-modify-write would revert whatever
    the running turn persists between the read and the write. Held under the conversation's own turn
    slot, like ``delete``."""
    clients: dict = {}

    def factory(conversation_id):
        client = BlockingModelClient() if not clients else MockAsyncModelClient(["ok"])
        clients[conversation_id] = client
        return client

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=factory)
    await assistant.start()
    busy_id = assistant._active_id
    blocking = clients[busy_id]

    turn = asyncio.create_task(
        assistant._handle(ChannelMessage(text="a long job", channel="fake"), conversation_id=busy_id)
    )
    await asyncio.wait_for(blocking.started.wait(), timeout=5)
    retitle = asyncio.create_task(assistant._book.retitle(busy_id, "A long job", replacing="a long job"))
    await asyncio.sleep(0)

    try:
        assert not retitle.done(), "retitle wrote while a turn held the conversation"
    finally:
        blocking.release.set()
        await turn

    assert await asyncio.wait_for(retitle, timeout=5) is True
    stored = assistant._store.get(busy_id)
    assert stored.metadata["title"] == "A long job"
    assert any(m.get("role") == "assistant" for m in stored.messages), "the turn's reply was reverted"


async def test_a_first_turn_upgrades_its_derived_title_with_a_generated_one(tmp_path, monkeypatch):
    async def title(model, first_message, **kwargs):
        assert first_message == "plan my trip to Kauai"
        return "Kauai trip planning"

    monkeypatch.setattr("kokua.core.titles.summarize_title", title)
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))

    await assistant._handle(
        ChannelMessage(text="plan my trip to Kauai", channel="fake"), conversation_id=assistant._active_id
    )
    assert assistant._store.get(assistant._active_id).metadata["title"] == "plan my trip to Kauai"

    await settle_titles(assistant)
    assert assistant._store.get(assistant._active_id).metadata["title"] == "Kauai trip planning"


async def test_a_generated_title_pushes_the_conversation_list_again(tmp_path, monkeypatch):
    monkeypatch.setattr("kokua.core.titles.summarize_title", _fixed_title("Kauai trip planning"))
    channel = _ConvCapturingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["ok"]))

    await assistant._handle(ChannelMessage(text="plan my trip", channel="fake"), conversation_id=assistant._active_id)
    await settle_titles(assistant)

    assert [push[0]["title"] for push in channel.conversation_pushes] == ["plan my trip", "Kauai trip planning"]


async def test_a_title_the_model_would_not_write_leaves_the_placeholder(tmp_path):
    """The autouse stub answers None, which is what a down endpoint answers."""
    channel = _ConvCapturingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["ok"]))

    await assistant._handle(ChannelMessage(text="plan my trip", channel="fake"), conversation_id=assistant._active_id)
    await settle_titles(assistant)

    assert assistant._store.get(assistant._active_id).metadata["title"] == "plan my trip"
    assert len(channel.conversation_pushes) == 1


async def test_a_second_turn_writes_no_further_title(tmp_path, monkeypatch):
    calls: list = []

    async def title(model, first_message, **kwargs):
        calls.append(first_message)
        return "Kauai trip planning"

    monkeypatch.setattr("kokua.core.titles.summarize_title", title)
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["a", "b"]))

    await assistant._handle(ChannelMessage(text="plan my trip", channel="fake"), conversation_id=assistant._active_id)
    await settle_titles(assistant)
    await assistant._handle(ChannelMessage(text="and my week", channel="fake"), conversation_id=assistant._active_id)
    await settle_titles(assistant)

    assert calls == ["plan my trip"]


async def test_a_task_conversation_keeps_the_task_name_it_was_minted_with(tmp_path, monkeypatch):
    """A scheduled task's conversation is pre-titled, so no title is derived and none is written.

    On a channel that lists conversations, which is the one where a firing mints its own; without a
    list it runs in the viewed conversation and titles it like any other first turn.
    """
    calls: list = []

    async def title(model, first_message, **kwargs):
        calls.append(first_message)
        return "Something else"

    monkeypatch.setattr("kokua.core.titles.summarize_title", title)
    assistant = await Assistant.create(
        _config(tmp_path), _ConvCapturingChannel(), client_factory=lambda cid: MockAsyncModelClient(["done"])
    )

    await assistant._proactive("run the backup", task_name="nightly backup", task_id="nightly backup")
    await settle_titles(assistant)

    titles_stored = [item["title"] for item in assistant.list_conversations()]
    assert "nightly backup" in titles_stored
    assert calls == []


async def test_the_title_is_written_on_the_model_the_conversation_runs_on(tmp_path, monkeypatch):
    seen: list = []

    async def title(model, first_message, **kwargs):
        seen.append(model)
        return None

    monkeypatch.setattr("kokua.core.titles.summarize_title", title)
    config = _config(tmp_path, model="provider:conversation-model@http://host:1234")
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient(["ok"]))

    await assistant._handle(ChannelMessage(text="plan my trip", channel="fake"), conversation_id=assistant._active_id)
    await settle_titles(assistant)

    assert seen == ["provider:conversation-model@http://host:1234"]


async def test_an_error_writing_a_title_does_not_escape_its_task(tmp_path, monkeypatch):
    """Nobody awaits the title task, so an error in it would become an unretrieved exception on the
    event loop rather than anything a user or a caller sees (the rule invariant 6 in ``core/turns.py``
    states for unattended turns). Its own failures are already handled inside
    ``titles.summarize_title``; this covers the write and the push that follow it."""
    monkeypatch.setattr("kokua.core.titles.summarize_title", _fixed_title("Kauai trip planning"))
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))

    async def boom(*args, **kwargs):
        raise RuntimeError("the store is gone")

    monkeypatch.setattr(assistant._book, "retitle", boom)

    await assistant._handle(ChannelMessage(text="plan my trip", channel="fake"), conversation_id=assistant._active_id)
    await settle_titles(assistant)

    assert assistant._store.get(assistant._active_id).metadata["title"] == "plan my trip"


async def test_titles_are_not_generated_when_the_setting_is_off(tmp_path, monkeypatch):
    calls: list = []

    async def title(model, first_message, **kwargs):
        calls.append(first_message)
        return "Kauai trip planning"

    monkeypatch.setattr("kokua.core.titles.summarize_title", title)
    assistant = await Assistant.create(
        _config(tmp_path, generate_titles=False), FakeChannel(), client=MockAsyncModelClient(["ok"])
    )

    await assistant._handle(ChannelMessage(text="plan my trip", channel="fake"), conversation_id=assistant._active_id)
    await settle_titles(assistant)

    assert calls == []
    assert assistant._store.get(assistant._active_id).metadata["title"] == "plan my trip"


async def test_titles_can_be_turned_off_at_runtime(tmp_path, monkeypatch):
    """A hot setting: no restart, and the change is in config.toml under its own section afterwards."""
    calls: list = []

    async def title(model, first_message, **kwargs):
        calls.append(first_message)
        return "Kauai trip planning"

    monkeypatch.setattr("kokua.core.titles.summarize_title", title)
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["ok"])
    )

    await assistant._settings.apply_and_persist({"generate_titles": False})
    await assistant._handle(ChannelMessage(text="plan my trip", channel="fake"), conversation_id=assistant._active_id)
    await settle_titles(assistant)

    assert calls == []
    assert "generate_titles = false" in assistant._config.config_path.read_text(encoding="utf-8")


# --- renaming: by hand from the sidebar, and by asking the model for a better one -----------------


def _fixed_conversation_title(title: str, seen: list = None):
    """A whole-conversation title writer that answers *title* whatever transcript it is shown."""

    async def write(model, transcript, **kwargs):
        if seen is not None:
            seen.append(transcript)
        return title

    return write


async def _one_turn(assistant, text="plan my trip to Kauai", reply="Sure."):
    await assistant._handle(ChannelMessage(text=text, channel="fake"), conversation_id=assistant._active_id)
    await settle_titles(assistant)


async def test_a_conversation_can_be_renamed_by_hand(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    await _one_turn(assistant)
    conversation_id = assistant._active_id

    written = await assistant.rename_conversation(
        conversation_id, "Kauai snorkelling", replacing="plan my trip to Kauai"
    )

    assert written is True
    assert assistant._store.get(conversation_id).metadata["title"] == "Kauai snorkelling"


async def test_a_rename_loses_to_a_title_that_changed_underneath(tmp_path):
    """The sidebar sends the title it was showing, so a row the page has not caught up with (a
    generated title that landed, a delete) does not overwrite what is there now."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    await _one_turn(assistant)
    conversation_id = assistant._active_id

    written = await assistant.rename_conversation(conversation_id, "Kauai snorkelling", replacing="a stale title")

    assert written is False
    assert assistant._store.get(conversation_id).metadata["title"] == "plan my trip to Kauai"


async def test_a_rename_is_clamped_to_the_length_the_sidebar_shows(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    await _one_turn(assistant)
    conversation_id = assistant._active_id

    await assistant.rename_conversation(conversation_id, "n" * 200, replacing="plan my trip to Kauai")

    assert assistant._store.get(conversation_id).metadata["title"] == "n" * TITLE_MAX


async def test_an_empty_rename_writes_nothing(tmp_path):
    """A cleared input is a cancelled rename, not a request for an untitled conversation."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    await _one_turn(assistant)
    conversation_id = assistant._active_id

    written = await assistant.rename_conversation(conversation_id, "   ", replacing="plan my trip to Kauai")

    assert written is False
    assert assistant._store.get(conversation_id).metadata["title"] == "plan my trip to Kauai"


async def test_regenerating_a_title_shows_the_model_the_whole_conversation(tmp_path, monkeypatch):
    seen: list = []
    monkeypatch.setattr(
        "kokua.core.titles.summarize_conversation_title", _fixed_conversation_title("Kauai snorkelling", seen)
    )
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["Sure."]))
    await _one_turn(assistant)
    conversation_id = assistant._active_id

    assistant.regenerate_title(conversation_id)
    await settle_titles(assistant)

    assert assistant._store.get(conversation_id).metadata["title"] == "Kauai snorkelling"
    assert "plan my trip to Kauai" in seen[0]
    assert "Sure." in seen[0]


async def test_both_title_calls_carry_the_request_timeout(tmp_path, monkeypatch):
    """A title is written in the background, but a stalled one still holds a client open forever."""
    timeouts: list = []

    async def title(model, text, *, request_timeout_seconds, model_keep_alive_seconds):
        timeouts.append(request_timeout_seconds)
        return "Kauai trip planning"

    monkeypatch.setattr("kokua.core.titles.summarize_title", title)
    monkeypatch.setattr("kokua.core.titles.summarize_conversation_title", title)
    config = _config(tmp_path, request_timeout_seconds=42.0)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient(["ok"]))
    await _one_turn(assistant)
    assistant.regenerate_title(assistant._active_id)
    await settle_titles(assistant)

    assert timeouts == [42.0, 42.0]


async def test_regenerating_a_title_repaints_the_sidebar(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "kokua.core.titles.summarize_conversation_title", _fixed_conversation_title("Kauai snorkelling")
    )
    channel = _ConvCapturingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["Sure."]))
    await _one_turn(assistant)
    channel.conversation_pushes.clear()

    assistant.regenerate_title(assistant._active_id)
    await settle_titles(assistant)

    assert channel.conversation_pushes
    assert channel.conversation_pushes[-1][0]["title"] == "Kauai snorkelling"


async def test_regenerating_a_title_does_not_block_the_caller(tmp_path, monkeypatch):
    """The web front end applies controls on one task, so awaiting a model call here would leave every
    control behind it queued for the length of that call."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(model, transcript, **kwargs):
        started.set()
        await release.wait()
        return "Kauai snorkelling"

    monkeypatch.setattr("kokua.core.titles.summarize_conversation_title", slow)
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["Sure."]))
    await _one_turn(assistant)
    conversation_id = assistant._active_id

    assistant.regenerate_title(conversation_id)
    await started.wait()
    assert assistant._store.get(conversation_id).metadata["title"] == "plan my trip to Kauai"

    release.set()
    await settle_titles(assistant)
    assert assistant._store.get(conversation_id).metadata["title"] == "Kauai snorkelling"


async def test_regenerating_a_title_still_works_when_automatic_titles_are_off(tmp_path, monkeypatch):
    """``[assistant].generate_titles`` governs the title nobody asked for. This one was asked for."""
    monkeypatch.setattr(
        "kokua.core.titles.summarize_conversation_title", _fixed_conversation_title("Kauai snorkelling")
    )
    assistant = await Assistant.create(
        _config(tmp_path, generate_titles=False), FakeChannel(), client=MockAsyncModelClient(["Sure."])
    )
    await _one_turn(assistant)
    conversation_id = assistant._active_id

    assistant.regenerate_title(conversation_id)
    await settle_titles(assistant)

    assert assistant._store.get(conversation_id).metadata["title"] == "Kauai snorkelling"


async def test_a_regenerated_title_repaints_the_sidebar_even_when_the_model_declines(tmp_path, monkeypatch):
    """The page disables its rename-with-AI button until a conversation list arrives, so a decline has
    to answer as loudly as an answer does or the control never comes back."""

    async def no_title(model, transcript, **kwargs):
        return None

    monkeypatch.setattr("kokua.core.titles.summarize_conversation_title", no_title)
    channel = _ConvCapturingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["Sure."]))
    await _one_turn(assistant)
    channel.conversation_pushes.clear()

    assistant.regenerate_title(assistant._active_id)
    await settle_titles(assistant)

    assert channel.conversation_pushes


async def test_a_regenerated_title_the_model_declines_leaves_the_old_one(tmp_path, monkeypatch):
    async def no_title(model, transcript, **kwargs):
        return None

    monkeypatch.setattr("kokua.core.titles.summarize_conversation_title", no_title)
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["Sure."]))
    await _one_turn(assistant)
    conversation_id = assistant._active_id

    assistant.regenerate_title(conversation_id)
    await settle_titles(assistant)

    assert assistant._store.get(conversation_id).metadata["title"] == "plan my trip to Kauai"


async def test_an_error_regenerating_a_title_does_not_escape_its_task(tmp_path, monkeypatch):
    """Nothing awaits this task, so an error would surface only as an unretrieved exception on the
    event loop (invariant 6 in ``core/turns.py``)."""
    monkeypatch.setattr(
        "kokua.core.titles.summarize_conversation_title", _fixed_conversation_title("Kauai snorkelling")
    )
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["Sure."]))
    await _one_turn(assistant)

    async def boom(*args, **kwargs):
        raise RuntimeError("the store is gone")

    monkeypatch.setattr(assistant._book, "retitle", boom)

    assistant.regenerate_title(assistant._active_id)
    await settle_titles(assistant)

    assert assistant._store.get(assistant._active_id).metadata["title"] == "plan my trip to Kauai"


async def test_a_scheduled_rename_lands_after_the_turn_that_asked_for_it(tmp_path):
    """The whole reason ``schedule_rename`` exists. The rename tool runs inside a turn, and the write
    takes the turn slot that turn is holding, so writing inline would wait on a lock the waiting task
    itself holds. Queued instead, it waits out the turn and then lands."""
    client = BlockingModelClient()
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=lambda cid: client)
    conversation_id = assistant._active_id

    turn = asyncio.create_task(
        assistant._handle(ChannelMessage(text="plan my trip to Kauai", channel="fake"), conversation_id=conversation_id)
    )
    await asyncio.wait_for(client.started.wait(), timeout=5)
    try:
        assistant._titles.schedule_rename(conversation_id, "Kauai snorkelling")
        await asyncio.sleep(0)  # let the queued write reach the gate and block there
        assert "title" not in assistant._store.get(conversation_id).metadata
    finally:
        client.release.set()
    await asyncio.wait_for(turn, timeout=5)
    await asyncio.wait_for(settle_titles(assistant), timeout=5)

    assert assistant._store.get(conversation_id).metadata["title"] == "Kauai snorkelling"


async def test_a_scheduled_rename_beats_the_title_the_turn_derives(tmp_path):
    """The title being replaced is read when the write runs, not when it was queued, so a rename asked
    for on a conversation's very first turn is not lost to the placeholder ``persist`` derives."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["Sure."]))
    conversation_id = assistant._active_id

    assistant._titles.schedule_rename(conversation_id, "Kauai snorkelling")
    await _one_turn(assistant)

    assert assistant._store.get(conversation_id).metadata["title"] == "Kauai snorkelling"


async def test_an_error_in_a_scheduled_rename_does_not_escape_its_task(tmp_path, monkeypatch):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["Sure."]))
    await _one_turn(assistant)

    async def boom(*args, **kwargs):
        raise RuntimeError("the store is gone")

    monkeypatch.setattr(assistant._book, "retitle", boom)

    assistant._titles.schedule_rename(assistant._active_id, "Kauai snorkelling")
    await settle_titles(assistant)

    assert assistant._store.get(assistant._active_id).metadata["title"] == "plan my trip to Kauai"


async def test_regenerating_a_title_for_a_conversation_that_is_gone_is_quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "kokua.core.titles.summarize_conversation_title", _fixed_conversation_title("Kauai snorkelling")
    )
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["Sure."]))

    assistant.regenerate_title("no-such-conversation")
    await settle_titles(assistant)


# A parent transcript with two complete turns. Turn one runs a tool, so its copy has to carry the
# tool result as well as the answer: the pairing is what a provider validates on the next request.
BRANCH_MESSAGES = [
    {"role": "system", "content": "you are kokua"},
    {"role": "user", "content": "first question"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "function": {"name": "clock", "arguments": "{}"}}],
    },
    {"role": "tool", "tool_call_id": "c1", "content": "12:00"},
    {"role": "assistant", "content": "first answer"},
    {"role": "user", "content": "second question"},
    {"role": "assistant", "content": "second answer"},
]


async def _assistant_with_branchable_parent(tmp_path, **metadata):
    """An assistant whose active conversation holds BRANCH_MESSAGES, plus that session."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    parent = assistant._session
    parent.messages = [dict(message) for message in BRANCH_MESSAGES]
    parent.metadata["title"] = "Kauai trip"
    parent.metadata.update(metadata)
    assistant._store.save(parent)
    return assistant, parent


async def test_branch_copies_through_the_end_of_the_named_turn(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    branch_id = assistant._book.branch(parent.key, 1)

    branched = assistant._store.get(branch_id)
    assert [m.get("content") for m in branched.messages] == [
        "you are kokua",
        "first question",
        "",
        "12:00",
        "first answer",
    ]


async def test_branch_switches_the_view_and_leaves_the_parent_alone(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    branch_id = assistant._book.branch(parent.key, 1)

    assert assistant._active_id == branch_id
    assert assistant._store.get(parent.key).messages == BRANCH_MESSAGES


async def test_branch_of_the_last_turn_copies_the_whole_transcript(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    branch_id = assistant._book.branch(parent.key, 5)

    assert assistant._store.get(branch_id).messages == BRANCH_MESSAGES


async def test_branch_does_not_end_a_turn_at_a_loop_injected_message(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    parent.messages.insert(4, {"role": "user", "content": "continue", PROVENANCE_KEY: PROVENANCE_CONTINUATION})
    assistant._store.save(parent)

    branch_id = assistant._book.branch(parent.key, 1)

    # The injected nudge and the answer after it both belong to turn one.
    assert [m.get("content") for m in assistant._store.get(branch_id).messages][-2:] == ["continue", "first answer"]


async def test_branch_titles_itself_after_its_parent(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    branch_id = assistant._book.branch(parent.key, 1)

    assert assistant._store.get(branch_id).metadata["title"] == "Branch of Kauai trip"


async def test_branch_of_an_untitled_conversation_names_it_as_untitled(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    del parent.metadata["title"]
    assistant._store.save(parent)

    branch_id = assistant._book.branch(parent.key, 1)

    assert assistant._store.get(branch_id).metadata["title"] == "Branch of New conversation"


async def test_branch_keeps_only_the_metadata_of_the_turns_it_copied(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(
        tmp_path,
        usage={"1": {"calls": 1}, "5": {"calls": 2}},
        requests={"1": {"calls": [], "endings": []}, "5": {"calls": [], "endings": []}},
        model={"1": "ollama:gemma", "5": "ollama:gemma"},
        subagent={"5": [{"task": "check the ferry times"}]},
        # Shaped like `usage`/`model` above, not `subagent`'s list-per-event map, but it rides the
        # same TURN_KEYED_METADATA filter: a dict value, not an index, so it needs no further
        # argument than the one every other entry here already makes (see that tuple's own comment).
        undelivered={
            "1": [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}],
            "5": [{"sender": "researcher#2", "to": "assistant", "text": "stale cache"}],
        },
    )

    branch_id = assistant._book.branch(parent.key, 1)

    branched = assistant._store.get(branch_id)
    assert branched.metadata["usage"] == {"1": {"calls": 1}}
    assert branched.metadata["requests"] == {"1": {"calls": [], "endings": []}}
    assert branched.metadata["model"] == {"1": "ollama:gemma"}
    assert "subagent" not in branched.metadata
    assert branched.metadata["undelivered"] == {
        "1": [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]
    }


async def test_branch_records_where_it_came_from(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    branch_id = assistant._book.branch(parent.key, 1)

    assert assistant._store.get(branch_id).metadata["branched_from"] == {
        "conversation_id": parent.key,
        "message_index": 1,
    }


async def test_branch_does_not_inherit_the_task_that_minted_its_parent(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path, task_id="morning-brief")

    branch_id = assistant._book.branch(parent.key, 1)

    assert "task_id" not in assistant._store.get(branch_id).metadata


async def test_branch_refuses_an_index_that_is_not_a_user_turn(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    with pytest.raises(TurnNotFound):
        assistant._book.branch(parent.key, 2)  # an assistant message
    with pytest.raises(TurnNotFound):
        assistant._book.branch(parent.key, 99)  # past the end
    with pytest.raises(TurnNotFound):
        assistant._book.branch(parent.key, -1)


async def test_branchable_answers_what_branch_would_accept(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    assert assistant._book.branchable(parent.key, 1)
    assert not assistant._book.branchable(parent.key, 2)


async def test_branch_conversation_switches_and_abandons_a_pending_question(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    branch_id = await assistant.branch_conversation(parent.key, 1)

    assert assistant._active_id == branch_id
    assert assistant._store.get(branch_id).metadata["title"] == "Branch of Kauai trip"


async def test_branch_conversation_reverts_active_id_on_build_failure(tmp_path):
    """branch reuses _activate verbatim, the same as select/new/delete, so a build failure on the
    new branch's agent must revert the active pointer exactly like it does for the other three."""
    from kokua.core.assistant import ModelClientError

    calls = {"n": 0}

    def factory(conversation_id):
        calls["n"] += 1
        if calls["n"] > 1:  # the parent conversation builds fine; the branch's own build fails
            raise ModelClientError("model no longer available")
        return MockAsyncModelClient([])

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=factory)
    await assistant.start()
    parent = assistant._session
    parent.messages = [dict(message) for message in BRANCH_MESSAGES]
    parent.metadata["title"] = "Kauai trip"
    assistant._store.save(parent)
    original_id = assistant._active_id

    with pytest.raises(ModelClientError):
        await assistant.branch_conversation(parent.key, 1)

    # Reverts to the parent, which was active before the call; the branch's own session record
    # still lingers in the store, unused but harmless, the same best-effort revert new_conversation
    # documents.
    assert assistant._active_id == original_id


async def test_duplicate_copies_the_whole_transcript(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    copy_id = assistant._book.duplicate(parent.key)

    assert assistant._store.get(copy_id).messages == BRANCH_MESSAGES


async def test_duplicate_leaves_the_view_and_the_parent_alone(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    copy_id = assistant._book.duplicate(parent.key)

    assert copy_id != parent.key
    assert assistant._active_id == parent.key
    assert assistant._store.get(parent.key).messages == BRANCH_MESSAGES


async def test_duplicate_titles_itself_after_its_parent(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    copy_id = assistant._book.duplicate(parent.key)

    assert assistant._store.get(copy_id).metadata["title"] == "Copy of Kauai trip"


async def test_duplicate_of_an_untitled_conversation_names_it_as_untitled(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    del parent.metadata["title"]
    assistant._store.save(parent)

    copy_id = assistant._book.duplicate(parent.key)

    assert assistant._store.get(copy_id).metadata["title"] == "Copy of New conversation"


async def test_duplicate_keeps_the_metadata_of_every_turn(tmp_path):
    """Nothing is cut, so unlike a branch there is no per-turn map to filter."""
    assistant, parent = await _assistant_with_branchable_parent(
        tmp_path,
        usage={"1": {"calls": 1}, "5": {"calls": 2}},
        subagent={"5": [{"task": "check the ferry times"}]},
    )

    copy_id = assistant._book.duplicate(parent.key)

    copied = assistant._store.get(copy_id)
    assert copied.metadata["usage"] == {"1": {"calls": 1}, "5": {"calls": 2}}
    assert copied.metadata["subagent"] == {"5": [{"task": "check the ferry times"}]}


async def test_duplicate_records_where_it_came_from(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    copy_id = assistant._book.duplicate(parent.key)

    assert assistant._store.get(copy_id).metadata["copied_from"] == {"conversation_id": parent.key}


async def test_duplicate_does_not_inherit_the_task_that_minted_its_parent(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path, task_id="morning-brief")

    copy_id = assistant._book.duplicate(parent.key)

    assert "task_id" not in assistant._store.get(copy_id).metadata


async def test_duplicate_refuses_a_conversation_the_store_does_not_have(tmp_path):
    assistant, _ = await _assistant_with_branchable_parent(tmp_path)

    with pytest.raises(ConversationNotFound):
        assistant._book.duplicate("nosuchconversation")


async def test_duplicate_conversation_lists_the_copy_without_switching_to_it(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    copy_id = await assistant.duplicate_conversation(parent.key)

    assert assistant.active_id == parent.key
    assert {item["id"] for item in assistant.list_conversations()} == {parent.key, copy_id}


async def test_truncate_removes_the_named_turn_and_everything_after_it(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    removed = await assistant._book.truncate(parent.key, 5)

    assert removed == 2
    # Turn one survives whole, its tool call and the result answering it included: that pairing is
    # what a provider validates on the conversation's next request.
    assert [m.get("content") for m in assistant._store.get(parent.key).messages] == [
        "you are kokua",
        "first question",
        "",
        "12:00",
        "first answer",
    ]


async def test_truncate_leaves_the_conversation_where_it_was(tmp_path):
    """Same id, same active pointer: unlike branch and delete, the view does not move."""
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    await assistant._book.truncate(parent.key, 5)

    assert assistant._active_id == parent.key
    assert parent.key in assistant._store.list_keys()
    kept = assistant._store.get(parent.key)
    assert kept.metadata["title"] == "Kauai trip"
    # Not bumped, unlike `persist` and like `retitle`: the sidebar orders by when a conversation last
    # had activity in it, and tidying a record is not activity in it.
    assert kept.metadata["updated_at"] == parent.metadata["updated_at"]


async def test_truncating_the_first_turn_empties_the_conversation_and_drops_its_title(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    removed = await assistant._book.truncate(parent.key, 1)

    kept = assistant._store.get(parent.key)
    assert removed == 6
    # The system message is not a turn and stays behind: AIMU seeds it as part of a conversation's
    # first turn, so "emptied" means no user message is left, not that the list is empty.
    assert [m.get("role") for m in kept.messages] == ["system"]
    # Untitled again, so the sidebar reads it as a fresh conversation and the next turn derives a
    # title from what is actually in it.
    assert "title" not in kept.metadata


async def test_truncate_keeps_only_the_metadata_of_the_turns_it_kept(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(
        tmp_path,
        usage={"1": {"calls": 1}, "5": {"calls": 2}},
        requests={"1": {"calls": [], "endings": []}, "5": {"calls": [], "endings": []}},
        model={"1": "ollama:gemma", "5": "ollama:gemma"},
        subagent={"5": [{"task": "check the ferry times"}]},
        undelivered={
            "1": [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}],
            "5": [{"sender": "researcher#2", "to": "assistant", "text": "stale cache"}],
        },
    )

    await assistant._book.truncate(parent.key, 5)

    kept = assistant._store.get(parent.key).metadata
    # Filtered, not remapped: a prefix cut leaves every surviving index where it was.
    assert kept["usage"] == {"1": {"calls": 1}}
    assert kept["requests"] == {"1": {"calls": [], "endings": []}}
    assert kept["model"] == {"1": "ollama:gemma"}
    assert "subagent" not in kept
    assert kept["undelivered"] == {"1": [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]}


async def test_truncate_keeps_only_the_workflow_records_of_the_turns_it_kept(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path, workflow={"1": "plan", "5": "plan"})

    await assistant.truncate_conversation(parent.key, 5)

    assert assistant._store.get(parent.key).metadata["workflow"] == {"1": "plan"}


async def test_truncate_rebuilds_the_agent_from_the_shortened_transcript(tmp_path):
    """The store is the single answer to what a conversation holds, so the built agent has to go."""
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    before = assistant._book.agent

    await assistant._book.truncate(parent.key, 5)

    after = assistant._book.agent
    assert after is not before
    # `agent.restore` (the path `build()` rebuilds through) strips every stored `system` message,
    # since the client tracks its own system prompt separately and re-prepends it per call; the
    # rebuilt agent's message list never carries one, whatever the store holds.
    assert [m.get("content") for m in after.model_client.messages] == [
        "first question",
        "",
        "12:00",
        "first answer",
    ]


async def test_truncate_keeps_the_conversations_turn_lock(tmp_path):
    """`discard` would take the lock with the agent, and this holds that lock while it writes."""
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    lock = assistant._registry.lock(parent.key)

    await assistant._book.truncate(parent.key, 5)

    assert assistant._registry.lock(parent.key) is lock


async def test_truncate_refuses_an_index_that_is_not_a_user_turn(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    # A loop-injected nudge carries the `user` role but sits *inside* a turn, between tool-calling
    # iterations, so cutting at it would end that turn before the answer it went on to produce.
    parent.messages.insert(4, {"role": "user", "content": "continue", PROVENANCE_KEY: PROVENANCE_CONTINUATION})
    assistant._store.save(parent)
    expected = list(parent.messages)

    for index in (2, 4, 99, -1):  # an assistant message, an injected nudge, past the end, below the start
        with pytest.raises(TurnNotFound):
            await assistant._book.truncate(parent.key, index)

    assert assistant._store.get(parent.key).messages == expected  # nothing partially applied


async def test_truncate_refuses_a_conversation_the_store_does_not_have(tmp_path):
    """A distinct error from `TurnNotFound`, and it takes the `exists` check to get one.

    `store.get` answers a missing key with a fresh empty `Session`, which has no user turn at any
    index, so without that check a deleted conversation would be reported as an unsaved turn.
    """
    assistant, _ = await _assistant_with_branchable_parent(tmp_path)

    with pytest.raises(ConversationNotFound):
        await assistant._book.truncate("deadbeefdeadbeef", 1)


async def test_truncate_re_asks_about_a_running_turn_once_it_holds_the_slot(tmp_path):
    """The caller's refusal check is made before an await, so the book asks again inside its hold.

    Without the re-check, a turn already in flight when that check ran could still slip through the
    window between the check and the gate. The predicate is injected because the tracker that can answer
    belongs to the assistant, and this layer must not import upward to reach it.
    """
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    with pytest.raises(TurnInFlight):
        await assistant._book.truncate(parent.key, 5, turn_running=lambda _: True)

    assert assistant._store.get(parent.key).messages == BRANCH_MESSAGES  # nothing was cut


async def test_a_turn_after_a_truncation_continues_from_the_shortened_transcript(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["third answer"]))
    conversation = assistant._session
    conversation.messages = [dict(message) for message in BRANCH_MESSAGES]
    conversation.metadata["title"] = "Kauai trip"
    assistant._store.save(conversation)

    await assistant._book.truncate(conversation.key, 5)
    await assistant._handle(ChannelMessage(text="third question", channel="fake"), conversation_id=conversation.key)

    contents = [m.get("content") for m in assistant._store.get(conversation.key).messages]
    assert "second question" not in contents  # the deleted turn is not in the model's context either
    assert "third question" in contents
    assert "third answer" in contents


async def test_truncate_conversation_reports_what_it_removed(tmp_path):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)

    assert await assistant.truncate_conversation(parent.key, 5) == 2


async def test_truncate_conversation_refuses_while_that_conversation_has_a_turn_running(tmp_path):
    """Refused outright rather than queued behind the turn.

    Mostly a bounded wait, since the web front end applies controls on the one task reading its socket,
    and it keeps a deletion from applying minutes later and silently taking a turn that arrived in the
    meantime with it. Partly correctness too: a turn queued behind the cut would run on the agent the
    truncation dropped and have its answer discarded by `persist`.

    Its counterpart is `test_truncate_conversation_waits_for_a_non_turn_gate_holder_rather_than_refusing`,
    which pins the *mechanism* this one only exercises: the refusal asks the turn tracker rather than the
    gate slot. Neither is redundant with the other, and deleting that one would leave nothing saying a
    title write or a delete must be waited out instead of reported as a running turn.
    """
    import time

    from aimu.aio import RunHandle

    from kokua.core.turn_registry import TurnInfo

    client = BlockingModelClient()
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=client)
    conversation_id = assistant._active_id

    # Tracked the way `Assistant._serve_channel` tracks a reactive turn: it wraps `_handle` in a
    # RunHandle and registers that at submit time. Calling `_handle` directly is what a test has, and
    # the tracker is what `turn_running` reads, so the registration has to be made here too.
    handle = RunHandle.start(
        assistant._handle(ChannelMessage(text="a long job", channel="fake"), conversation_id=conversation_id)
    )
    assistant._tracker.add(conversation_id, TurnInfo(handle=handle, started=time.monotonic(), preview="a long job"))
    await asyncio.wait_for(client.started.wait(), timeout=5)

    try:
        with pytest.raises(TurnInFlight):
            await asyncio.wait_for(assistant.truncate_conversation(conversation_id, 1), timeout=5)
    finally:
        client.release.set()
        await handle.task

    # The turn ran to completion and kept its transcript: the refusal cut nothing.
    assert any(m.get("content") == "a long job" for m in assistant._store.get(conversation_id).messages)


async def test_truncate_conversation_allows_a_turn_running_elsewhere(tmp_path):
    """The refusal is per conversation, like the turn slot it stands in for."""
    import time

    from aimu.aio import RunHandle

    from kokua.core.turn_registry import TurnInfo

    clients: dict = {}

    def factory(conversation_id):
        client = BlockingModelClient() if not clients else MockAsyncModelClient(["ok"])
        clients[conversation_id] = client
        return client

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client_factory=factory)
    await assistant.start()
    busy_id = assistant._active_id
    blocking = clients[busy_id]
    await assistant.new_conversation()
    tidy_id = assistant._active_id
    tidy = assistant._store.get(tidy_id)
    tidy.messages = [dict(message) for message in BRANCH_MESSAGES]
    assistant._store.save(tidy)

    handle = RunHandle.start(
        assistant._handle(ChannelMessage(text="a long job", channel="fake"), conversation_id=busy_id)
    )
    assistant._tracker.add(busy_id, TurnInfo(handle=handle, started=time.monotonic(), preview="a long job"))
    await asyncio.wait_for(blocking.started.wait(), timeout=5)

    try:
        assert assistant.turn_running(busy_id) is True
        assert await asyncio.wait_for(assistant.truncate_conversation(tidy_id, 5), timeout=5) == 2
    finally:
        blocking.release.set()
        await handle.task


async def test_truncate_conversation_waits_for_a_non_turn_gate_holder_rather_than_refusing(tmp_path):
    """The refusal asks the turn tracker, not "is this conversation's gate slot held".

    Every `gate.turn` holder takes that slot, including a title write and a delete, so refusing on the
    slot would report a turn in flight when none is running and tell the user to stop something that
    does not exist. A non-turn holder is short, so waiting it out is correct.
    """
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    holding = asyncio.Event()
    release = asyncio.Event()

    async def hold_the_slot():
        async with assistant._gate.turn(parent.key):
            holding.set()
            await release.wait()

    holder = asyncio.create_task(hold_the_slot())
    await asyncio.wait_for(holding.wait(), timeout=5)
    truncating = asyncio.create_task(assistant.truncate_conversation(parent.key, 5))
    try:
        await asyncio.sleep(0.05)  # long enough for it to reach the gate and block there
        assert not truncating.done()  # waiting on the slot, not refused outright
    finally:
        release.set()
    assert await asyncio.wait_for(truncating, timeout=5) == 2
    await holder


# A 1x1 PNG, the smallest valid image, so the retry's image path runs through real files.
_PNG_DATA_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _capture_submits(assistant, monkeypatch, log=None):
    """Replace the submit with a recorder, so a retry's rebuilt message can be read without a model."""
    submitted = [] if log is None else log

    def record(msg, conversation_id, workflow=None):
        submitted.append(("submit", msg, conversation_id, workflow))

    monkeypatch.setattr(assistant, "_submit_turn", record)
    return submitted


async def test_retry_turn_resends_the_opening_text_and_deletes_from_that_turn(tmp_path, monkeypatch):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    assert [m["content"] for m in assistant._store.get(parent.key).messages] == ["you are kokua"]
    [(_, msg, conversation_id, workflow)] = submitted
    assert (msg.text, conversation_id, workflow) == ("first question", parent.key, None)


async def test_retry_turn_resends_only_the_opening_message(tmp_path, monkeypatch):
    """A message typed into the turn while it ran steered a run that is being thrown away."""
    assistant, parent = await _assistant_with_mid_turn_parent(tmp_path)
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)  # the turn holding the mid-turn message at index 4

    assert len(assistant._store.get(parent.key).messages) == 1
    [(_, msg, _, _)] = submitted
    assert msg.text == "plan the trip"


async def test_retry_turn_keeps_the_opening_tag(tmp_path, monkeypatch):
    """Without the key the retried turn would tag Kokua's words as the user's."""
    from aimu.models import PROVENANCE_KEY

    from kokua.core.messages import PROVENANCE_OPENING

    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    parent.messages[1][PROVENANCE_KEY] = PROVENANCE_OPENING
    assistant._store.save(parent)
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    [(_, msg, _, _)] = submitted
    assert msg.metadata["opening"] is True


_RESULT_TEXT = '[Background task bg-1 "r" finished]\nX is fine.'
_RESULT_RECORD = {"handle": "bg-1", "label": "r", "outcome": "answer", "request": "research X"}


async def test_retrying_a_completion_turn_keeps_its_background_record(tmp_path):
    """Resent as the worker's, as an opening is resent as Kokua's: without the record the retried turn would
    tag a model's words as the user's and judge gated calls against them (invariant 8)."""
    from kokua.core.auto_approval import current_review_context

    channel = _CatchUpRecordingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient(["again"]))
    parent = assistant._session
    parent.messages = [
        {"role": "system", "content": "you are kokua"},
        {"role": "user", "content": _RESULT_TEXT, PROVENANCE_KEY: PROVENANCE_BACKGROUND},
        {"role": "assistant", "content": "X checks out."},
    ]
    parent.metadata["background"] = {"1": dict(_RESULT_RECORD)}
    assistant._store.save(parent)

    await assistant.retry_turn(parent.key, 1, token="t-1")
    agent = assistant._book.agent_for(parent.key)
    run, requests = agent.run, []

    async def capture(*args, **kwargs):
        requests.append(current_review_context.get().request)
        return await run(*args, **kwargs)

    agent.run = capture
    await asyncio.wait_for(assistant._tracker.get(parent.key).handle.task, timeout=5)

    assert requests == ["research X"]
    stored = assistant._store.get(parent.key)
    [index] = [i for i, m in enumerate(stored.messages) if m["role"] == "user"]
    assert stored.messages[index]["content"] == _RESULT_TEXT
    assert stored.messages[index][PROVENANCE_KEY] == PROVENANCE_BACKGROUND
    assert stored.metadata["background"][str(index)] == _RESULT_RECORD
    # The repaint after a retry draws the bubble from this record, so it is labeled from the start.
    assert channel.backgrounds[0] == _RESULT_RECORD | {"body": "X is fine."}


@pytest.mark.parametrize("record", [None, {"handle": "bg-1"}], ids=["missing", "malformed"])
async def test_retrying_a_completion_turn_whose_record_is_unusable_is_refused_before_the_cut(tmp_path, record):
    """Without a request to judge against, ``reactive`` would refuse the turn silently after the cut had already
    taken the old one; refusing here deletes nothing and says so through a refusal the front ends handle."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["again"]))
    parent = assistant._session
    parent.messages = [
        {"role": "system", "content": "you are kokua"},
        {"role": "user", "content": _RESULT_TEXT, PROVENANCE_KEY: PROVENANCE_BACKGROUND},
        {"role": "assistant", "content": "X checks out."},
    ]
    if record is not None:
        parent.metadata["background"] = {"1": record}
    assistant._store.save(parent)

    with pytest.raises(TurnNotFound):
        await assistant.retry_turn(parent.key, 1)

    assert len(assistant._store.get(parent.key).messages) == 3
    assert assistant._tracker.get(parent.key) is None


async def test_retry_turn_does_not_tag_a_users_own_message_as_an_opening(tmp_path, monkeypatch):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    [(_, msg, _, _)] = submitted
    assert "opening" not in msg.metadata


async def _assistant_with_image_turn(tmp_path):
    from kokua import images

    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    reference = images.save_data_url(assistant._config.images_path, _PNG_DATA_URL)
    parent.messages[1] = {
        "role": "user",
        "content": [
            {"type": "text", "text": "what is this"},
            {"type": "image_url", "image_url": {"url": reference}},
        ],
    }
    assistant._store.save(parent)
    return assistant, parent, images.reference_to_path(assistant._config.images_path, reference)


async def test_retry_turn_carries_the_turns_images_as_file_paths(tmp_path, monkeypatch):
    assistant, parent, path = await _assistant_with_image_turn(tmp_path)
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    [(_, msg, _, _)] = submitted
    assert (msg.text, msg.images) == ("what is this", [str(path)])


async def test_retry_turn_drops_an_image_whose_file_is_gone(tmp_path, monkeypatch):
    assistant, parent, path = await _assistant_with_image_turn(tmp_path)
    path.unlink()
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    [(_, msg, _, _)] = submitted
    assert msg.text == "what is this" and not msg.images


async def test_retry_turn_says_when_it_dropped_an_image(tmp_path, monkeypatch):
    assistant, parent, path = await _assistant_with_image_turn(tmp_path)
    path.unlink()
    _capture_submits(assistant, monkeypatch)
    alerts: list[str] = []

    async def alert(text, **kwargs):
        alerts.append(text)

    monkeypatch.setattr(assistant._ui, "alert", alert)
    await assistant.retry_turn(parent.key, 1)

    assert alerts == ["1 of 1 images from that turn are no longer on disk, so the retry was sent without them."]


async def test_retry_turn_with_every_image_present_raises_no_notice(tmp_path, monkeypatch):
    assistant, parent, _ = await _assistant_with_image_turn(tmp_path)
    _capture_submits(assistant, monkeypatch)
    alerts: list[str] = []

    async def alert(text, **kwargs):
        alerts.append(text)

    monkeypatch.setattr(assistant._ui, "alert", alert)
    await assistant.retry_turn(parent.key, 1)

    assert alerts == []


async def test_retry_turn_reuses_a_requested_effort(tmp_path, monkeypatch):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path, thinking={"1": "high"})
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    [(_, msg, _, _)] = submitted
    assert msg.metadata["thinking"] == "high"


async def test_retry_turn_reuses_reasoning_off(tmp_path, monkeypatch):
    """The composer's "Think: off" is recorded as False, so a retry has to send it back as "off"."""
    assistant, parent = await _assistant_with_branchable_parent(tmp_path, thinking={"1": False})
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    [(_, msg, _, _)] = submitted
    assert msg.metadata["thinking"] == "off"


async def test_retry_turn_does_not_pass_reasoning_on(tmp_path, monkeypatch):
    """True never comes from a request (no level spells it), so it was the configured effort."""
    assistant, parent = await _assistant_with_branchable_parent(tmp_path, thinking={"1": True})
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    [(_, msg, _, _)] = submitted
    assert "thinking" not in msg.metadata


async def test_retry_turn_refuses_an_image_only_turn_whose_images_are_gone(tmp_path, monkeypatch):
    """Nothing would be left to send, and the turn would already be deleted."""
    from kokua.core.assistant import ImagesUnavailable

    assistant, parent, path = await _assistant_with_image_turn(tmp_path)
    parent.messages[1]["content"] = [parent.messages[1]["content"][1]]  # the image block alone
    assistant._store.save(parent)
    path.unlink()
    before = assistant._store.get(parent.key).messages
    submitted = _capture_submits(assistant, monkeypatch)

    with pytest.raises(ImagesUnavailable):
        await assistant.retry_turn(parent.key, 1)

    assert assistant._store.get(parent.key).messages == before
    assert submitted == []


async def test_retry_turn_opens_nothing_when_the_agent_cannot_be_rebuilt(tmp_path, monkeypatch):
    """The truncation drops the agent, so the retried turn rebuilds it. A build that fails inside the
    turn's task would leave the catch-up record open with a bubble the store does not hold, and say
    nothing; built here, the failure reaches the caller instead."""
    from kokua.core.build import ModelClientError

    channel = _CatchUpRecordingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    parent = assistant._session
    parent.messages = [dict(message) for message in BRANCH_MESSAGES]
    assistant._store.save(parent)
    _capture_submits(assistant, monkeypatch, log=channel.calls)

    def fail(conversation_id):
        raise ModelClientError("no model")

    monkeypatch.setattr(assistant._book, "agent_for", fail)

    with pytest.raises(ModelClientError):
        await assistant.retry_turn(parent.key, 1, token="t-1")

    assert channel.calls == []


async def test_retry_turn_reruns_the_recorded_workflow(tmp_path, monkeypatch):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path, workflow={"1": "plan"})
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    [(_, msg, _, workflow)] = submitted
    assert workflow is assistant._workflows["plan"]
    assert msg.text == "first question"


async def test_retry_turn_refuses_a_workflow_no_longer_offered_and_deletes_nothing(tmp_path, monkeypatch):
    """Rerunning it as a plain turn would change what was asked."""
    from kokua.core.assistant import WorkflowUnavailable

    assistant, parent = await _assistant_with_branchable_parent(tmp_path, workflow={"1": "plan"})
    assistant._workflows = {}
    submitted = _capture_submits(assistant, monkeypatch)

    with pytest.raises(WorkflowUnavailable) as raised:
        await assistant.retry_turn(parent.key, 1)

    assert raised.value.command == "plan"
    assert assistant._store.get(parent.key).messages == BRANCH_MESSAGES
    assert submitted == []


async def test_retry_turn_refuses_an_index_that_is_not_a_user_turn(tmp_path, monkeypatch):
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    submitted = _capture_submits(assistant, monkeypatch)

    with pytest.raises(TurnNotFound):
        await assistant.retry_turn(parent.key, 2)

    assert assistant._store.get(parent.key).messages == BRANCH_MESSAGES
    assert submitted == []


async def test_retry_turn_refuses_a_conversation_the_store_does_not_have(tmp_path, monkeypatch):
    assistant, _ = await _assistant_with_branchable_parent(tmp_path)
    submitted = _capture_submits(assistant, monkeypatch)

    with pytest.raises(ConversationNotFound):
        await assistant.retry_turn("no-such-conversation", 1)

    assert submitted == []


async def test_retry_turn_refuses_while_that_conversation_has_a_turn_running(tmp_path):
    import time

    from aimu.aio import RunHandle

    from kokua.core.turn_registry import TurnInfo

    client = BlockingModelClient()
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=client)
    conversation_id = assistant._active_id
    handle = RunHandle.start(
        assistant._handle(ChannelMessage(text="a long job", channel="fake"), conversation_id=conversation_id)
    )
    assistant._tracker.add(conversation_id, TurnInfo(handle=handle, started=time.monotonic(), preview="a long job"))
    await asyncio.wait_for(client.started.wait(), timeout=5)

    try:
        with pytest.raises(TurnInFlight):
            await asyncio.wait_for(assistant.retry_turn(conversation_id, 1), timeout=5)
    finally:
        client.release.set()
        await handle.task

    assert any(m.get("content") == "a long job" for m in assistant._store.get(conversation_id).messages)


class _CatchUpRecordingChannel(FakeChannel):
    def __init__(self):
        super().__init__()
        self.calls: list[tuple] = []
        self.backgrounds: list[dict] = []

    def begin_catch_up(self, conversation_id, text, image_paths=None, *, token=None, background=None):
        self.calls.append(("begin_catch_up", conversation_id, text, image_paths, token))
        if background is not None:
            self.backgrounds.append(background)

    def end_catch_up(self, conversation_id):
        pass


async def test_retry_turn_opens_the_catch_up_record_with_the_token_before_submitting(tmp_path, monkeypatch):
    """The page draws a bubble only for a message it sent, so the history repaint a retry triggers has
    to find the resent message in the catch-up record, which may be built before the turn's task runs."""
    channel = _CatchUpRecordingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    parent = assistant._session
    parent.messages = [dict(message) for message in BRANCH_MESSAGES]
    assistant._store.save(parent)
    _capture_submits(assistant, monkeypatch, log=channel.calls)

    await assistant.retry_turn(parent.key, 1, token="t-1")

    assert [call[0] for call in channel.calls] == ["begin_catch_up", "submit"]
    assert channel.calls[0] == ("begin_catch_up", parent.key, "first question", [], "t-1")
    assert channel.calls[1][1].metadata["token"] == "t-1"


async def test_retry_turn_runs_the_resent_turn(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["again"]))
    parent = assistant._session
    parent.messages = [dict(message) for message in BRANCH_MESSAGES]
    assistant._store.save(parent)

    await assistant.retry_turn(parent.key, 1)
    info = assistant._tracker.get(parent.key)
    assert info is not None
    await asyncio.wait_for(info.handle.task, timeout=5)

    messages = assistant._store.get(parent.key).messages
    assert [m["content"] for m in messages if m["role"] == "user"] == ["first question"]
    assert messages[-1]["content"] == "again"


async def test_key_lookups_do_not_read_whole_sessions(tmp_path, monkeypatch):
    """`resolve` and `matching_ids` answer from keys alone.

    Both questions are about ids, and reading every stored transcript to answer them is what made a
    conversation switch cost seconds on a large store.
    """
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    book = assistant._book
    first = book.active_id
    second = book.create()

    reads = []
    original_get = book._store.get
    monkeypatch.setattr(book._store, "get", lambda key: (reads.append(key), original_get(key))[1])

    assert book.matching_ids(second[:8]) == [second]
    assert reads == []

    resolved = book.resolve(second[:8])
    assert resolved is not None and resolved.key == second
    assert reads == [second]

    assert book.resolve(first) is not None


# Two turns, each carrying a mid-turn message: an untagged `user` message between the turn's tool
# round and the answer it redirected. That is the only `user`-role message with no tell at all (an
# injected nudge carries a provenance tag), so it is the fixture every claim about
# `metadata["messages"]` has to be made on: without a real one, a test can pin the metadata filter and
# nothing about the cut.
MID_TURN_MESSAGES = [
    {"role": "system", "content": "you are kokua"},
    {"role": "user", "content": "plan the trip"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "function": {"name": "clock", "arguments": "{}"}}],
    },
    {"role": "tool", "tool_call_id": "c1", "content": "12:00"},
    {"role": "user", "content": "actually, use the cache"},
    {"role": "assistant", "content": "here is the cached plan"},
    {"role": "user", "content": "second question"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c2", "function": {"name": "clock", "arguments": "{}"}}],
    },
    {"role": "tool", "tool_call_id": "c2", "content": "13:00"},
    {"role": "user", "content": "and skip the ferry"},
    {"role": "assistant", "content": "second answer"},
]

MID_TURN_METADATA = {"1": [4], "6": [9]}


async def _assistant_with_mid_turn_parent(tmp_path):
    """An assistant whose active conversation holds MID_TURN_MESSAGES and the record of its mid-turn
    messages."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    parent = assistant._session
    parent.messages = [dict(message) for message in MID_TURN_MESSAGES]
    parent.metadata["title"] = "Kauai trip"
    parent.metadata["messages"] = {key: list(value) for key, value in MID_TURN_METADATA.items()}
    assistant._store.save(parent)
    return assistant, parent


async def test_a_mid_turn_record_survives_a_cut_that_keeps_its_turn(tmp_path):
    """The messages map is turn-keyed like every other per-turn record, so a branch or a truncation
    has to carry it: a kept turn whose record was dropped replays its mid-turn messages as turns of
    their own again, which is the cut-in-half control the record exists to prevent."""
    assistant, parent = await _assistant_with_mid_turn_parent(tmp_path)

    await assistant._book.truncate(parent.key, 6)

    # Filtered rather than remapped, like its siblings: a prefix cut leaves surviving indices alone.
    assert assistant._store.get(parent.key).metadata["messages"] == {"1": [4]}


async def test_branching_a_turn_keeps_the_answer_its_mid_turn_message_redirected(tmp_path):
    """A mid-turn message is an untagged `user` entry, so a scan for the next one stops at it and cuts
    the turn in half. The branch would then lose both the redirection and the answer it produced, which
    is normally the whole reason for branching at that turn, and it would do so silently: `branchable`
    reads the same `turn_end`, so the control is offered and honoured and nothing reports the loss.
    """
    assistant, parent = await _assistant_with_mid_turn_parent(tmp_path)

    assert assistant._book.branchable(parent.key, 1)
    branch_id = assistant._book.branch(parent.key, 1)

    # Through index 5, the redirected answer. A scan that stopped at the mid-turn message (index 4)
    # would have cut after index 3, the `tool` result answering the turn's first call, losing both the
    # redirection and the answer it produced.
    assert assistant._store.get(branch_id).messages == MID_TURN_MESSAGES[:6]
    assert assistant._store.get(branch_id).metadata["messages"] == {"1": [4]}


async def test_a_mid_turn_message_is_not_a_turn_any_cut_can_land_on(tmp_path):
    """The other half of the same answer: a message sent into a turn does not start one, so no cut may
    land on it. The page never offers the index (an inbox item carries no `message_index`), which
    leaves this guard as what backstops a stale one, and a cut accepted here would fall between an
    assistant message holding `tool_calls` and the `tool` messages answering them.
    """
    assistant, parent = await _assistant_with_mid_turn_parent(tmp_path)

    assert not assistant._book.branchable(parent.key, 4)
    with pytest.raises(TurnNotFound):
        assistant._book.branch(parent.key, 4)
    with pytest.raises(TurnNotFound):
        await assistant._book.truncate(parent.key, 4)


async def test_a_transcript_with_no_mid_turn_record_cuts_exactly_as_it_always_did(tmp_path):
    """Backward compatibility is the empty default, and it is worth a test of its own because it is
    what lets every conversation stored before mid-turn messaging existed keep its old boundaries: with
    no record, nothing is excluded, and every untagged `user` message is the turn start it has always
    been. Same fixture, record withheld, and the answer moves to the one the old code gave.
    """
    assistant, parent = await _assistant_with_mid_turn_parent(tmp_path)
    parent.metadata.pop("messages")
    assistant._store.save(parent)

    branch_id = assistant._book.branch(parent.key, 1)

    assert assistant._store.get(branch_id).messages == MID_TURN_MESSAGES[:4]
    assert assistant._book.branchable(parent.key, 4)


async def test_an_agent_message_is_no_turn_to_cut_at_even_with_the_record_withheld(tmp_path):
    """What the tag buys over the record, on the pair of claims the record alone answers above.

    An agent's message carries ``messages.PROVENANCE_AGENT``, so ``is_user_turn`` already refuses it
    and ``turn_end`` scans past it with nothing recorded anywhere. Read against the test above, which
    is this same fixture with the record withheld and the message untyped: there the cut lands at 4
    and the branch loses the answer, here it cannot. The record is still what answers for the user's
    own mid-turn message, which is untagged on purpose.
    """
    assistant, parent = await _assistant_with_mid_turn_parent(tmp_path)
    parent.messages[4] = {**parent.messages[4], PROVENANCE_KEY: PROVENANCE_AGENT}
    parent.metadata.pop("messages")
    assistant._store.save(parent)

    assert not assistant._book.branchable(parent.key, 4)
    with pytest.raises(TurnNotFound):
        await assistant._book.truncate(parent.key, 4)
    # Through index 5, the answer the message redirected, exactly as the recorded case keeps it.
    assert assistant._store.get(assistant._book.branch(parent.key, 1)).messages == parent.messages[:6]


async def test_a_mixed_delivery_is_no_turn_to_cut_at_only_because_the_record_says_so(tmp_path):
    """The fourth kind of in-turn ``user`` message, which ``turn_end``'s enumeration used to leave out.

    ``messages.PROVENANCE_MIXED`` is deliberately outside ``INJECTED_USER_PROVENANCE``, because part
    of such a message really is the user's own words, so ``is_user_turn`` answers True for it exactly
    as it does for the untagged kind. Read against the agent-tagged sibling above, which is this same
    fixture with the record withheld and holds anyway: withholding the record here puts the cut back
    at 4. So for a mixed delivery the record is the whole of what keeps a turn from being cut in half,
    which is what that docstring now says rather than implying the tag answers for it too.
    """
    assistant, parent = await _assistant_with_mid_turn_parent(tmp_path)
    parent.messages[4] = {**parent.messages[4], PROVENANCE_KEY: PROVENANCE_MIXED}
    assistant._store.save(parent)

    # With the record in place the tag changes nothing: no cut lands on the message.
    assert not assistant._book.branchable(parent.key, 4)

    parent.metadata.pop("messages")
    assistant._store.save(parent)

    assert assistant._book.branchable(parent.key, 4)
    # Cut at 4, losing the redirected answer, which is the outcome the record alone prevents.
    assert assistant._store.get(assistant._book.branch(parent.key, 1)).messages == parent.messages[:4]


async def test_recording_a_turn_with_no_mid_turn_messages_writes_no_messages_map(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance([], "ollama:qwen3:8b", 0, assistant._active_id, messages=[])

    assert "messages" not in assistant._store.get(assistant._active_id).metadata


async def test_a_turn_that_only_has_messages_to_record_is_still_recorded(tmp_path):
    """The guard that skips a turn with nothing to say has to count this as something to say, or the
    record would be dropped for exactly the turn that needs it."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assistant._book.record_turn_provenance([], "", 0, assistant._active_id, messages=[3])

    assert assistant._store.get(assistant._active_id).metadata["messages"] == {"0": [3]}


async def test_record_turn_provenance_keeps_a_turns_artifacts(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    conversation_id = assistant._active_id
    record = {"url": "/images/a.png", "filename": "cat.png", "mime": "image/png", "after": 2}

    assistant._book.record_turn_provenance([], "", 1, conversation_id, artifacts=[record])

    assert assistant._store.get(conversation_id).metadata["artifacts"] == {"1": [record]}


async def test_record_turn_provenance_keeps_a_turn_that_published_nothing(tmp_path):
    """Unlike an empty `messages`, an empty artifact list is stored: it is what tells replay this turn
    was recorded, so it does not search the turn's tool results for image references."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    conversation_id = assistant._active_id

    assistant._book.record_turn_provenance([], "", 1, conversation_id, artifacts=[])

    assert assistant._store.get(conversation_id).metadata["artifacts"] == {"1": []}


def test_artifacts_are_turn_keyed_so_a_branch_keeps_them():
    from kokua.core.conversations import TURN_KEYED_METADATA

    assert "artifacts" in TURN_KEYED_METADATA


def test_approvals_are_turn_keyed_so_a_branch_keeps_them():
    from kokua.core.conversations import TURN_KEYED_METADATA

    assert "approvals" in TURN_KEYED_METADATA


async def test_a_turns_approvals_are_stored_by_call_id_and_rewritten_whole(tmp_path):
    """The turn's log is cumulative, so a second record call of the same turn replaces the first's map."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    conversation_id = assistant._active_id
    escalated = {"by": "reviewer", "outcome": "escalated", "agent": "assistant", "tool": "t", "ts": "x"}
    allowed = {"by": "user", "outcome": "allowed", "agent": "assistant", "tool": "t", "ts": "y"}

    assistant._book.record_turn_provenance([], "", 1, conversation_id, approvals={"toolu_1": [escalated]})
    assistant._book.record_turn_provenance([], "", 1, conversation_id, approvals={"toolu_1": [escalated, allowed]})

    assert assistant._store.get(conversation_id).metadata["approvals"] == {"1": {"toolu_1": [escalated, allowed]}}


async def test_a_turn_with_no_approvals_stores_none(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    conversation_id = assistant._active_id

    assistant._book.record_turn_provenance([], "m", 1, conversation_id, approvals={})

    assert "approvals" not in assistant._store.get(conversation_id).metadata


def test_turn_numbers_skip_loop_nudges_agent_messages_and_mid_turn_messages():
    from aimu.models import PROVENANCE_CONTINUATION, PROVENANCE_KEY

    from kokua.core.conversations import turn_numbers

    messages = [
        {"role": "user", "content": "first"},  # 0 -> turn 1
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "nudge", PROVENANCE_KEY: PROVENANCE_CONTINUATION},
        {"role": "user", "content": "typed mid-turn"},  # 3, recorded mid-turn
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "second"},  # 5 -> turn 2
    ]
    assert turn_numbers(messages, {"messages": {"0": [3]}}) == {0: 1, 5: 2}


def test_turn_numbers_skip_a_mixed_delivery_which_replay_also_does_not_open_a_turn_at():
    from aimu.models import PROVENANCE_KEY

    from kokua.core.conversations import turn_numbers
    from kokua.core.messages import PROVENANCE_MIXED

    messages = [
        {"role": "user", "content": "first"},
        {"role": "user", "content": "both", PROVENANCE_KEY: PROVENANCE_MIXED},
        {"role": "user", "content": "second"},
    ]
    assert turn_numbers(messages, {}) == {0: 1, 2: 2}


def _book(tmp_path, *sessions):
    from aimu.sessions import TinyDBSessionStore

    from kokua.core.conversations import ConversationBook
    from kokua.core.turn_gate import TurnGate

    config = _config(tmp_path)
    store = TinyDBSessionStore(str(config.sessions_path))
    for session in sessions:
        store.save(session)
    return ConversationBook(store, TurnGate(lambda cid: asyncio.Lock()), config, on_active_change=lambda _cid: None)


def _welcome_note(text="Hello."):
    from kokua.core.welcome import SUGGESTIONS, WelcomeNote

    return lambda: WelcomeNote(text=text, suggestions=SUGGESTIONS)


def test_adopt_mints_welcome_on_empty_store(tmp_path):
    book = _book(tmp_path)

    key = book.adopt_most_recent(welcome=_welcome_note())

    session = book.get(key)
    assert session.metadata["title"] == "Welcome to Kokua"
    assert len(session.metadata["welcome"]["suggestions"]) == 3
    assert session.metadata["welcome"]["text"] == "Hello."
    assert session.messages == []


def test_adopt_remints_untouched_welcome(tmp_path):
    book = _book(tmp_path)
    first = book.adopt_most_recent(welcome=_welcome_note("old"))
    old_ts = book.get(first).metadata["welcome"]["ts"]

    second = book.adopt_most_recent(welcome=_welcome_note("new"))

    assert len(book.summaries()) == 1
    assert book.get(second).metadata["welcome"]["text"] == "new"
    assert book.get(second).metadata["welcome"]["ts"] >= old_ts


def test_adopt_keeps_existing_conversations(tmp_path):
    book = _book(tmp_path)
    existing = book.new_session(title="Mine")
    built = []

    def welcome():
        built.append(1)
        return _welcome_note()()

    key = book.adopt_most_recent(welcome=welcome)

    assert key == existing.key
    assert built == []
    assert len(book.summaries()) == 1


def _counting_welcome(built: list):
    def welcome():
        built.append(1)
        return _welcome_note()()

    return welcome


def test_adopt_keeps_a_welcome_the_user_wrote_in(tmp_path):
    """The re-mint deletes every stored conversation, and it runs on every web connection, so a welcome
    holding a message must be kept rather than rebuilt."""
    book = _book(tmp_path)
    first = book.adopt_most_recent(welcome=_welcome_note())
    session = book.get(first)
    session.messages = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
    book.save(session)
    built = []

    key = book.adopt_most_recent(welcome=_counting_welcome(built))

    assert key == first
    assert built == []
    assert len(book.get(key).messages) == 2


def test_adopt_keeps_a_welcome_beside_another_empty_conversation(tmp_path):
    book = _book(tmp_path)
    first = book.adopt_most_recent(welcome=_welcome_note())
    other = book.new_session(title="Mine")
    built = []

    key = book.adopt_most_recent(welcome=_counting_welcome(built))

    assert built == []
    assert key == other.key
    assert {summary.key for summary in book.summaries()} == {first, other.key}


def test_adopt_reads_the_summaries_once(tmp_path, monkeypatch):
    from kokua.core.conversations import ConversationBook

    book = _book(tmp_path)
    book.new_session(title="Mine")
    reads = []
    real = ConversationBook.summaries
    monkeypatch.setattr(ConversationBook, "summaries", lambda self: reads.append(1) or real(self))

    book.adopt_most_recent(welcome=_welcome_note())

    assert reads == [1]


async def test_retry_turn_resends_the_stored_composed_text_without_its_file(tmp_path, monkeypatch):
    from kokua.attachments import Attachment, compose

    composed = compose(
        "read", [Attachment(name="r.pdf", src="/attachments/" + "e" * 64 + ".pdf", text="body", total_chars=90)]
    )
    assistant, parent = await _assistant_with_branchable_parent(tmp_path)
    parent.messages[1] = {**parent.messages[1], "content": composed}
    assistant._store.save(parent)
    submitted = _capture_submits(assistant, monkeypatch)

    await assistant.retry_turn(parent.key, 1)

    [(_, msg, _, _)] = submitted
    assert msg.text == composed


async def test_a_branch_and_a_duplicate_inherit_no_wake_ups(tmp_path):
    """They would run the same check twice, once in a conversation that never asked for it."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient(["ok"]))
    original = assistant._active_id
    await assistant._handle(ChannelMessage(text="hello", channel="fake"), conversation_id=original)
    assistant._book.save_wake_ups(original, {"used": 1, "pending": [{"handle": "wake-1"}]})
    index = next(i for i, m in enumerate(assistant._store.get(original).messages) if m["role"] == "user")

    copies = [assistant._book.duplicate(original), assistant._book.branch(original, index)]

    assert [assistant._book.wake_ups(copy) for copy in copies] == [{"used": 0, "pending": []}] * 2
    assert assistant._book.conversations_with_wake_ups() == [original]
