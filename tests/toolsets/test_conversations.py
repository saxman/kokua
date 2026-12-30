"""The ``conversations`` toolset: bounding, the honesty markers, and what each tool says.

Built over a real ``TinyDBSessionStore`` and ``ConversationBook`` (no agents, no model) and called as
plain coroutines. The transcript helpers underneath are covered in ``tests/core/test_transcripts.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from aimu.aio.channels.base import ChannelMessage
from aimu.sessions import Session, TinyDBSessionStore

from kokua.core.assistant import Assistant
from kokua.toolsets.conversations import (
    ACTIVE_CONVERSATION_NOTE,
    BLANK_QUERY,
    DELEGATING_CONVERSATION_NOTE,
    LARGE_EXPORT_NOTE,
    MAX_CONTEXT_CHARS,
    NO_CONVERSATIONS,
    RUNNING_TURN_NOTE,
    make_conversation_tools,
)
from kokua.core.conversations import ConversationBook
from kokua.core.turn_gate import TurnGate
from tests.channels import FakeChannel, _config
from tests.helpers import MockAsyncModelClient


def _session(key: str, *, title=None, updated_at="2026-08-11T09:14:00", messages=None) -> Session:
    metadata = {"updated_at": updated_at, "created_at": updated_at}
    if title:
        metadata["title"] = title
    return Session(key=key, metadata=metadata, messages=list(messages or []))


def _book(tmp_path, *sessions: Session, adopt=True) -> ConversationBook:
    config = _config(tmp_path)
    store = TinyDBSessionStore(str(config.sessions_path))
    for session in sessions:
        store.save(session)
    book = ConversationBook(store, TurnGate(lambda cid: asyncio.Lock()), config, on_active_change=lambda _cid: None)
    if adopt:
        book.adopt_most_recent()  # sets the active pointer without building an agent
    return book


def _tools(
    book: ConversationBook,
    running=(),
    schedule_rename=None,
    downloads_path=None,
    payloads_path=None,
    is_entry_agent=True,
    schedule_opening=None,
    skills=("about-you", "notes"),
) -> dict:
    tools = make_conversation_tools(
        book,
        lambda conversation_id: conversation_id in running,
        schedule_rename or (lambda cid, title: None),
        schedule_opening,
        lambda: set(skills),
        downloads_path or Path("/nonexistent-downloads"),
        payloads_path or Path("/nonexistent-payloads"),
        is_entry_agent,
    )
    return {fn.__name__: fn for fn in tools}


def _said(role: str, text, **extra) -> dict:
    return {"role": role, "content": text, **extra}


# --- list_conversations ----------------------------------------------------------------------------


async def test_list_newest_first_with_counts_and_marks(tmp_path):
    book = _book(
        tmp_path,
        _session("aaaaaaaa1", title="Oldest", updated_at="2026-08-09T08:00:00"),
        _session(
            "bbbbbbbb2",
            title="Middle",
            updated_at="2026-08-10T08:00:00",
            messages=[_said("user", "hi"), _said("assistant", "hello")],
        ),
        _session("cccccccc3", title="Newest", updated_at="2026-08-11T08:00:00"),
    )
    output = await _tools(book, running={"aaaaaaaa1"})["list_conversations"]()
    lines = output.splitlines()

    assert [line.split()[1] for line in lines] == ["cccccccc3", "bbbbbbbb2", "aaaaaaaa1"]
    assert "2 stored messages" in lines[1]
    assert "(current)" in lines[0] and book.active_id == "cccccccc3"  # newest is adopted at startup
    assert "(current)" not in lines[1] and "(current)" not in lines[2]
    assert "(turn in progress)" in lines[2]
    assert "2026-08-11 08:00" in lines[0]


async def test_list_on_an_empty_store(tmp_path):
    assert await _tools(_book(tmp_path, adopt=False))["list_conversations"]() == NO_CONVERSATIONS


async def test_list_limit_clamped_and_reports_hidden(tmp_path):
    book = _book(tmp_path, *(_session(f"c{n}", updated_at=f"2026-08-1{n}T08:00:00") for n in range(5)))
    list_conversations = _tools(book)["list_conversations"]

    output = await list_conversations(limit=2)
    assert len(output.splitlines()) == 3
    assert "3 older conversations not shown" in output

    for unusable in (0, -1, "nope", None):
        assert len((await list_conversations(limit=unusable)).splitlines()) == 5


async def test_list_untitled_conversation_shows_the_placeholder(tmp_path):
    output = await _tools(_book(tmp_path, _session("c1")))["list_conversations"]()
    assert "New conversation" in output


async def test_list_reports_the_raw_stored_count_not_the_readable_one(tmp_path):
    """``list_conversations`` reads ``summary.message_count``, the raw stored count, not
    ``len(readable_messages(...))``: a system message and a tool result each count here but neither
    counts as something a person said or read, so the two numbers can diverge a lot on a real
    conversation. Pinning the raw number (and the "stored messages" wording next to it) is what keeps
    that divergence from silently drifting back to the smaller, misleading count.
    """
    book = _book(
        tmp_path,
        _session(
            "divergent1",
            title="Has tool calls",
            messages=[
                _said("system", "guidance"),
                _said("user", "hi"),
                {"role": "tool", "tool_call_id": "c1", "content": "flight data"},
                _said("assistant", "hello"),
            ],
        ),
    )
    output = await _tools(book)["list_conversations"]()

    assert "4 stored messages" in output  # the raw count: readable_messages would report 2
    assert "2 stored messages" not in output


# --- read_conversation -----------------------------------------------------------------------------


async def test_read_returns_the_ordered_transcript(tmp_path):
    book = _book(
        tmp_path,
        _session(
            "target01",
            title="Kauai trip",
            updated_at="2026-08-09T08:00:00",
            messages=[
                _said("system", "guidance"),
                _said("user", "plan my trip to Kauai"),
                {"role": "tool", "tool_call_id": "c1", "content": "flight data"},
                _said("assistant", "Here is an itinerary."),
            ],
        ),
        _session("other002", updated_at="2026-08-11T08:00:00"),
    )
    output = await _tools(book)["read_conversation"]("target01")

    assert output.splitlines()[0] == "Conversation target01 -- Kauai trip (2 messages, last active 2026-08-09 08:00)"
    assert output.index("plan my trip") < output.index("Here is an itinerary")
    assert "guidance" not in output and "flight data" not in output
    assert ACTIVE_CONVERSATION_NOTE not in output


async def test_read_truncates_the_oldest_and_marks_it(tmp_path):
    messages = [_said("user" if n % 2 == 0 else "assistant", f"message number {n}") for n in range(50)]
    book = _book(tmp_path, _session("c1", messages=messages))
    output = await _tools(book)["read_conversation"]("c1", max_chars=300)

    assert "older messages omitted to fit max_chars" in output
    assert output.rstrip().endswith("message number 49")
    assert "message number 0" not in output


async def test_read_unknown_id_reports_and_does_not_resurrect_it(tmp_path):
    book = _book(tmp_path, _session("c1"))
    output = await _tools(book)["read_conversation"]("deleted-one")

    assert "No conversation matches" in output and "list_conversations" in output
    assert book._store.list_keys() == ["c1"]  # a store.get() would have created a blank session


async def test_read_accepts_a_unique_id_prefix(tmp_path):
    book = _book(tmp_path, _session("abcdef123456", messages=[_said("user", "the parakeet is named Dexter")]))
    assert "Dexter" in await _tools(book)["read_conversation"]("abcdef")


async def test_read_rejects_an_ambiguous_prefix(tmp_path):
    book = _book(tmp_path, _session("abcdef111"), _session("abcdef222"))
    assert "No conversation matches" in await _tools(book)["read_conversation"]("abcdef")


async def test_read_rejects_a_too_short_prefix(tmp_path):
    book = _book(tmp_path, _session("abcdef123456"))
    assert "No conversation matches" in await _tools(book)["read_conversation"]("abcd")


async def test_read_of_the_active_conversation_warns_the_current_turn_is_unsaved(tmp_path):
    book = _book(
        tmp_path,
        _session("active01", updated_at="2026-08-11T08:00:00", messages=[_said("user", "hi")]),
        _session("older002", updated_at="2026-08-09T08:00:00", messages=[_said("user", "hi")]),
    )
    read_conversation = _tools(book)["read_conversation"]
    assert ACTIVE_CONVERSATION_NOTE in await read_conversation("active01")
    assert ACTIVE_CONVERSATION_NOTE not in await read_conversation("older002")


async def test_a_worker_reading_the_users_conversation_is_not_told_it_is_its_own(tmp_path):
    """The entry agent's note says "use your own context for anything said in this turn", which is
    false twice over for a delegated agent: it is not in that conversation and holds none of it. A
    worker spawned to evaluate the conversation the user is sitting in would be talked out of reading
    the only turn that matters, so it gets the statement that is true for it instead."""
    book = _book(tmp_path, _session("active01", messages=[_said("user", "hi")]))

    output = await _tools(book, is_entry_agent=False)["read_conversation"]("active01")

    assert book.active_id == "active01"
    assert ACTIVE_CONVERSATION_NOTE not in output
    assert DELEGATING_CONVERSATION_NOTE in output


async def test_a_worker_reading_an_unrelated_conversation_gets_neither_note(tmp_path):
    book = _book(
        tmp_path,
        _session("active01", updated_at="2026-08-11T08:00:00", messages=[_said("user", "hi")]),
        _session("older002", updated_at="2026-08-09T08:00:00", messages=[_said("user", "hi")]),
    )

    output = await _tools(book, is_entry_agent=False)["read_conversation"]("older002")

    assert ACTIVE_CONVERSATION_NOTE not in output
    assert DELEGATING_CONVERSATION_NOTE not in output


async def test_the_export_answer_carries_the_same_note_the_reader_does(tmp_path):
    """Both tools report the same fact about the same conversation, so a worker that exports the
    conversation it was spawned from must not read the entry agent's wording there either."""
    book = _book(tmp_path, _session("active01", messages=[_said("user", "hi")]))
    downloads = tmp_path / "downloads"

    entry = await _tools(book, downloads_path=downloads)["export_conversation"]("active01")
    worker = await _tools(book, downloads_path=downloads, is_entry_agent=False)["export_conversation"]("active01")

    assert ACTIVE_CONVERSATION_NOTE in entry and DELEGATING_CONVERSATION_NOTE not in entry
    assert DELEGATING_CONVERSATION_NOTE in worker and ACTIVE_CONVERSATION_NOTE not in worker


async def test_full_export_reads_a_spilled_sub_agent_response_back_off_disk(tmp_path):
    """The tool must pass its own payloads_path through to render_markdown, not just downloads_path:
    without it, a full=True export of a spilled sub-agent tool response could only ever show the
    RESPONSE_PREVIEW_CHARS preview core/subagents.py already capped it to."""
    from kokua import payloads

    full_text = "q" * 9000
    payloads_dir = tmp_path / "payloads"
    reference = payloads.save_text(payloads_dir, full_text)
    session = _session(
        "active01",
        messages=[
            _said("user", "go"),
            _said("assistant", "done"),
        ],
    )
    session.metadata["subagent"] = {
        "0": [
            {"id": "s1", "role": "worker", "task": "fetch", "status": "running"},
            {
                "id": "s1",
                "append": {
                    "kind": "tool",
                    "name": "fetch_url",
                    "arguments": "{}",
                    "response": full_text[:4000],
                    "response_ref": reference,
                    "response_bytes": len(full_text),
                },
            },
            {"id": "s1", "status": "done"},
        ]
    }
    book = _book(tmp_path, session)
    downloads = tmp_path / "downloads"

    answer = await _tools(book, downloads_path=downloads, payloads_path=payloads_dir)["export_conversation"](
        "active01", full=True
    )

    destination = downloads / "active01.full.md"
    assert str(destination) in answer
    assert full_text in destination.read_text(encoding="utf-8")


async def test_read_flags_a_running_turn_as_the_last_line(tmp_path):
    book = _book(tmp_path, _session("c1", messages=[_said("user", "hi")]))
    output = await _tools(book, running={"c1"})["read_conversation"]("c1")
    # Last, because that turn is newer than everything shown.
    assert output.rstrip().endswith(RUNNING_TURN_NOTE)


async def test_read_of_an_empty_conversation(tmp_path):
    output = await _tools(_book(tmp_path, _session("c1")))["read_conversation"]("c1")
    assert output.endswith("(no messages)")
    assert "0 messages" in output


async def test_read_never_builds_an_agent(tmp_path):
    """The store is the only source. A book with no registry bound would raise on any agent path, so this
    pins the rule mechanically rather than by comment."""
    book = _book(tmp_path, _session("c1", messages=[_said("user", "hi")]))
    assert book._registry is None
    assert "hi" in await _tools(book)["read_conversation"]("c1")


# --- search_conversations --------------------------------------------------------------------------


async def test_search_returns_ids_titles_and_snippets(tmp_path):
    book = _book(
        tmp_path,
        _session(
            "match001",
            title="Island plans",
            updated_at="2026-08-09T08:00:00",
            messages=[
                _said("user", f"{'preamble ' * 40}we booked eight nights on Kauai{' and more ' * 40}"),
            ],
        ),
        _session("other002", updated_at="2026-08-11T08:00:00", messages=[_said("user", "unrelated")]),
    )
    output = await _tools(book)["search_conversations"]("kauai")

    assert "match001" in output and "Island plans" in output
    assert "other002" not in output
    snippet = output.splitlines()[1].strip()
    assert "eight nights on Kauai and more" in snippet
    # Ellipsed at both ends, because the match sits in the middle of a longer message.
    assert snippet.startswith("user: ...") and snippet.endswith("...")


async def test_search_falls_back_to_all_terms_when_the_phrase_misses(tmp_path):
    book = _book(tmp_path, _session("c1", messages=[_said("user", "I moved the dentist to Tuesday afternoon")]))
    search = _tools(book)["search_conversations"]

    fallback = await search("dentist tuesday")
    assert "c1" in fallback
    assert "verbatim" in fallback

    direct = await search("dentist to Tuesday")
    assert "c1" in direct
    assert "verbatim" not in direct


async def test_search_all_terms_must_be_in_one_message(tmp_path):
    """Deliberate: a conversation mentioning one term early and another much later is almost never the
    one being looked for."""
    book = _book(tmp_path, _session("c1", messages=[_said("user", "dentist"), _said("assistant", "tuesday")]))
    assert "c1" not in await _tools(book)["search_conversations"]("dentist tuesday")


async def test_search_bounds_snippets_and_results(tmp_path):
    repetitive = _session("c1", messages=[_said("user", f"kauai note {n}") for n in range(10)])
    assert len((await _tools(_book(tmp_path, repetitive))["search_conversations"]("kauai")).splitlines()) == 3

    many = [
        _session(f"conv{n}", updated_at=f"2026-08-0{n}T08:00:00", messages=[_said("user", "kauai")])
        for n in range(1, 9)
    ]
    output = await _tools(_book(tmp_path / "many", *many))["search_conversations"]("kauai", max_results=3)
    assert output.count("| kauai") == 0  # the title is the derived one, not the needle
    assert len([line for line in output.splitlines() if line.startswith("- ")]) == 3
    assert "5 more matching conversations not shown" in output


async def test_search_ignores_tool_output_and_the_system_message(tmp_path):
    book = _book(
        tmp_path,
        _session(
            "c1",
            messages=[
                _said("system", "you may search kauai"),
                {"role": "tool", "tool_call_id": "t1", "content": "kauai weather: sunny"},
                _said("user", "unrelated"),
            ],
        ),
    )
    assert "Nothing in the saved conversations matches" in await _tools(book)["search_conversations"]("kauai")


async def test_search_blank_query(tmp_path):
    assert await _tools(_book(tmp_path, _session("c1")))["search_conversations"]("   ") == BLANK_QUERY


async def test_search_context_chars_clamped(tmp_path):
    book = _book(tmp_path, _session("c1", messages=[_said("user", f"{'a ' * 900}kauai{' b' * 900}")]))
    output = await _tools(book)["search_conversations"]("kauai", context_chars=100_000)
    snippet = output.splitlines()[1]
    assert len(snippet) < 2 * MAX_CONTEXT_CHARS + 100


# --- the wired tools, over the real book -----------------------------------------------------------


async def test_search_and_read_agree_through_the_wired_tools(tmp_path):
    """End to end on the instances the agent actually holds: a past conversation is findable by its text
    and readable by the id search returned."""
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["noted"])
    )
    await assistant._handle(
        ChannelMessage(text="the parakeet is named Dexter", channel="fake"), conversation_id=assistant._active_id
    )
    past_id = assistant._active_id
    await assistant.new_conversation()

    tools = {getattr(fn, "__name__", None): fn for fn in assistant._agent.tools}
    found = await tools["search_conversations"]("parakeet")
    assert past_id in found
    assert past_id != assistant._active_id

    transcript = await tools["read_conversation"](past_id)
    assert "Dexter" in transcript
    assert ACTIVE_CONVERSATION_NOTE not in transcript
    assert assistant._active_id in await tools["list_conversations"]()


def test_the_toolset_builds_its_five_tools(tmp_path):
    """Three reads, one rename, and one export, so what this capability can change stays countable:
    the rename touches a title, the export touches no conversation at all."""
    from kokua.config.schema import AssistantConfig
    from kokua.registry import LiveState, ToolsetContext
    from kokua.toolsets.conversations import TOOLSET

    class FakeBook:
        pass

    state = LiveState(
        config=AssistantConfig(data_dir=tmp_path),
        conversation_book=FakeBook(),
        turn_running=lambda cid: False,
        schedule_rename=lambda cid, title: None,
    )
    names = {fn.__name__ for fn in TOOLSET.build(ToolsetContext(state=state, agent=object(), agent_name="assistant"))}

    assert names == {
        "list_conversations",
        "read_conversation",
        "search_conversations",
        "rename_conversation",
        "export_conversation",
    }


def test_the_guidance_names_the_cross_conversation_tools():
    """Guidance travels with the capability, so an agent that does not declare it never reads a sentence
    about tools it does not have."""
    from kokua.toolsets.conversations import TOOLSET

    for name in (
        "list_conversations",
        "read_conversation",
        "search_conversations",
        "rename_conversation",
        "export_conversation",
    ):
        assert name in TOOLSET.guidance


# --- rename_conversation ---------------------------------------------------------------------------


async def test_rename_schedules_the_write_and_names_the_conversation_it_renamed(tmp_path):
    scheduled: list = []
    book = _book(tmp_path, _session("aaaaaaaa1", title="Oldest"))

    answer = await _tools(book, schedule_rename=lambda cid, title: scheduled.append((cid, title)))[
        "rename_conversation"
    ]("aaaaaaaa1", "Kauai snorkelling")

    assert scheduled == [("aaaaaaaa1", "Kauai snorkelling")]
    assert "Kauai snorkelling" in answer
    assert "Oldest" in answer


async def test_rename_accepts_an_id_prefix_and_schedules_the_full_id(tmp_path):
    scheduled: list = []
    book = _book(tmp_path, _session("aaaaaaaa1", title="Oldest"))

    await _tools(book, schedule_rename=lambda cid, title: scheduled.append((cid, title)))["rename_conversation"](
        "aaaaaa", "Kauai"
    )

    assert scheduled == [("aaaaaaaa1", "Kauai")]


async def test_rename_of_an_unknown_conversation_schedules_nothing(tmp_path):
    scheduled: list = []
    book = _book(tmp_path, _session("aaaaaaaa1", title="Oldest"))

    answer = await _tools(book, schedule_rename=lambda cid, title: scheduled.append((cid, title)))[
        "rename_conversation"
    ]("zzzzzzzz9", "Kauai")

    assert scheduled == []
    assert "list_conversations" in answer


async def test_rename_to_nothing_is_refused_rather_than_clearing_the_title(tmp_path):
    scheduled: list = []
    book = _book(tmp_path, _session("aaaaaaaa1", title="Oldest"))

    answer = await _tools(book, schedule_rename=lambda cid, title: scheduled.append((cid, title)))[
        "rename_conversation"
    ]("aaaaaaaa1", "   ")

    assert scheduled == []
    assert "title" in answer.lower()


async def test_rename_says_the_write_lands_after_the_turn(tmp_path):
    """The tool cannot write inline (turn invariant 1), so the model is told the timing rather than
    left to assume a read straight afterwards would show it."""
    book = _book(tmp_path, _session("aaaaaaaa1", title="Oldest"))

    answer = await _tools(book)["rename_conversation"]("aaaaaaaa1", "Kauai")

    assert "turn" in answer.lower()


# --- export_conversation ---------------------------------------------------------------------------


def _detailed_messages(tool_result="the answer") -> list[dict]:
    """A turn carrying everything the plain reading tools drop: reasoning, a call, and its result."""
    return [
        _said("user", "what is it"),
        _said(
            "assistant",
            "it is this",
            thinking="first I weigh the options",
            tool_calls=[{"id": "c1", "function": {"name": "search_web", "arguments": '{"q": "it"}'}}],
        ),
        {"role": "tool", "tool_call_id": "c1", "content": tool_result},
    ]


async def test_export_writes_the_detail_the_reading_tools_drop(tmp_path):
    """The whole point: reasoning, the call, its arguments, and its result, none of which
    `read_conversation` will ever show."""
    book = _book(tmp_path, _session("aaaaaaaa1", title="Kauai trip", messages=_detailed_messages()))

    await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("aaaaaaaa1")

    written = (tmp_path / "downloads" / "aaaaaaaa1.md").read_text(encoding="utf-8")
    assert "first I weigh the options" in written
    assert "search_web" in written
    assert '{"q": "it"}' in written
    assert "the answer" in written


async def test_export_reports_the_path_and_how_big_the_file_is(tmp_path):
    """The answer is what the model acts on: it has to name the path to hand onward, and enough
    about the size to decide whether to read it here or delegate it."""
    book = _book(tmp_path, _session("aaaaaaaa1", title="Kauai trip", messages=_detailed_messages()))

    answer = await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("aaaaaaaa1")

    assert str(tmp_path / "downloads" / "aaaaaaaa1.md") in answer
    assert "lines" in answer
    assert "Kauai trip" in answer


async def test_export_creates_the_downloads_directory(tmp_path):
    """A fresh $KOKUA_HOME has never had an artifact written into it."""
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages()))

    await _tools(book, downloads_path=tmp_path / "never-existed")["export_conversation"]("aaaaaaaa1")

    assert (tmp_path / "never-existed" / "aaaaaaaa1.md").exists()


async def test_export_caps_a_long_tool_result_by_default(tmp_path):
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages(tool_result="y" * 9000)))

    await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("aaaaaaaa1")

    written = (tmp_path / "downloads" / "aaaaaaaa1.md").read_text(encoding="utf-8")
    assert "truncated" in written
    assert "y" * 9000 not in written


async def test_export_full_keeps_a_long_tool_result_whole(tmp_path):
    """Debugging a tool result is one of the reasons to export at all, so the cap has to be liftable."""
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages(tool_result="y" * 9000)))

    await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("aaaaaaaa1", full=True)

    written = (tmp_path / "downloads" / "aaaaaaaa1.full.md").read_text(encoding="utf-8")
    assert "y" * 9000 in written


async def test_export_of_an_unknown_conversation_writes_nothing(tmp_path):
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages()))

    answer = await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("zzzzzzzz9")

    assert not (tmp_path / "downloads").exists()
    assert "list_conversations" in answer


async def test_export_accepts_an_id_prefix(tmp_path):
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages()))

    await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("aaaaaa")

    assert (tmp_path / "downloads" / "aaaaaaaa1.md").exists()


async def test_re_exporting_at_one_fidelity_overwrites_rather_than_piling_up(tmp_path):
    """Exports stay bounded and predictably named: re-exporting at the same fidelity replaces the
    file rather than accumulating, so repeated exports never leave the model choosing between them.

    Fidelity is the one split allowed, and `transcript_export.export_filename` says why: a full export
    and a trimmed one are different artifacts that read identically, so one path for both let a
    trimmed export silently destroy a full one. Two files is the ceiling, not a step toward per-call
    names.
    """
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages()))
    export = _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]

    await export("aaaaaaaa1")
    await export("aaaaaaaa1")
    await export("aaaaaaaa1", full=True)
    await export("aaaaaaaa1", full=True)

    assert sorted(path.name for path in (tmp_path / "downloads").iterdir()) == [
        "aaaaaaaa1.full.md",
        "aaaaaaaa1.md",
    ]


async def test_export_of_a_conversation_with_a_running_turn_says_the_file_stops_short(tmp_path):
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages()))

    answer = await _tools(book, downloads_path=tmp_path / "downloads", running={"aaaaaaaa1"})["export_conversation"](
        "aaaaaaaa1"
    )

    assert RUNNING_TURN_NOTE in answer


async def test_export_of_the_current_conversation_says_this_turn_is_not_in_the_file(tmp_path):
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages()))

    answer = await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("aaaaaaaa1")

    assert book.active_id == "aaaaaaaa1"
    assert ACTIVE_CONVERSATION_NOTE in answer


async def test_a_long_export_tells_the_model_to_delegate_it_rather_than_read_it(tmp_path):
    """`read_file` returns 2,000 lines per call, so covering a file past this size means paging, and
    every page is spent out of the context of the conversation that asked. A file this long is one the
    model should hand to a sub-agent whose own context can hold it, not read here."""
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages() * 200))

    answer = await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("aaaaaaaa1")

    assert LARGE_EXPORT_NOTE in answer


async def test_a_short_export_does_not_suggest_delegating(tmp_path):
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages()))

    answer = await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("aaaaaaaa1")

    assert LARGE_EXPORT_NOTE not in answer


async def test_a_trimmed_export_does_not_overwrite_a_full_one(tmp_path):
    """Fidelity is part of the file's identity, so the two exports are two files.

    While both fidelities shared one path, a `full=False` call replaced a `full=True` export with a
    trimmed copy that reads exactly like the whole thing: the capped tool results are gone and
    nothing about the file says which version a reader has.
    """
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages(tool_result="y" * 9000)))
    tools = _tools(book, downloads_path=tmp_path / "downloads")

    await tools["export_conversation"]("aaaaaaaa1", full=True)
    await tools["export_conversation"]("aaaaaaaa1")

    assert "y" * 9000 in (tmp_path / "downloads" / "aaaaaaaa1.full.md").read_text(encoding="utf-8")
    assert "truncated" in (tmp_path / "downloads" / "aaaaaaaa1.md").read_text(encoding="utf-8")


async def test_the_export_answer_names_the_file_it_actually_wrote(tmp_path):
    """The model hands this path to a sub-agent, so the answer has to name the fidelity's own file
    rather than the default one."""
    book = _book(tmp_path, _session("aaaaaaaa1", messages=_detailed_messages()))

    answer = await _tools(book, downloads_path=tmp_path / "downloads")["export_conversation"]("aaaaaaaa1", full=True)

    assert str(tmp_path / "downloads" / "aaaaaaaa1.full.md") in answer


# --- start_conversation ------------------------------------------------------------------------------


def _spy():
    calls = []

    def schedule_opening(calling_id, title, skill, message):
        calls.append((calling_id, title, skill, message))
        return False

    return calls, schedule_opening


def _in_turn(conversation_id: str, *, proactive: bool = False):
    """Set the contextvars a reactive (or unattended) turn sets, returning a function that undoes them."""
    from kokua.channels.web import proactive_turn, streaming_conversation

    tokens = (streaming_conversation.set(conversation_id), proactive_turn.set(proactive))

    def leave():
        streaming_conversation.reset(tokens[0])
        proactive_turn.reset(tokens[1])

    return leave


def test_start_conversation_schedules(tmp_path):
    calls, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening)
    leave = _in_turn("calling-id")
    try:
        answer = tools["start_conversation"]("About you", "about-you")
    finally:
        leave()

    assert calls == [("calling-id", "About you", "about-you", "")]
    assert "when this reply finishes" in answer


def test_start_conversation_without_a_skill_opens_with_no_turn(tmp_path):
    calls, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening)
    leave = _in_turn("calling-id")
    try:
        tools["start_conversation"]("Notes")
    finally:
        leave()

    assert calls == [("calling-id", "Notes", "", "")]


def test_start_conversation_says_when_the_conversation_will_be_empty(tmp_path):
    """The model learns it here, while it can still call again, and not after promising the user a draft."""
    _, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening)
    leave = _in_turn("calling-id")
    try:
        empty = tools["start_conversation"]("Notes")
        blank = tools["start_conversation"]("Notes", message="  \n ")
        filled = tools["start_conversation"]("Notes", message="Revise this: hello")
    finally:
        leave()

    assert "It will be empty" in empty and "`message`" in empty
    assert blank == empty
    assert "empty" not in filled


def test_start_conversation_passes_the_message_on_unchanged(tmp_path):
    calls, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening)
    leave = _in_turn("calling-id")
    try:
        answer = tools["start_conversation"]("Draft", "about-you", "  - indented\n\n- list\n")
    finally:
        leave()

    assert calls == [("calling-id", "Draft", "about-you", "  - indented\n\n- list\n")]
    assert "beginning with the about-you skill and your message" in answer


def test_start_conversation_replies_with_the_title_the_sidebar_shows(tmp_path):
    calls, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening)
    leave = _in_turn("calling-id")
    try:
        answer = tools["start_conversation"]("  About \n  you  ", "about-you")
    finally:
        leave()

    assert calls == [("calling-id", "About you", "about-you", "")]
    assert "'About you'" in answer


def test_start_conversation_ignores_stray_spaces_around_the_skill(tmp_path):
    calls, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening)
    leave = _in_turn("calling-id")
    try:
        answer = tools["start_conversation"]("About you", " about-you ")
    finally:
        leave()

    assert calls == [("calling-id", "About you", "about-you", "")]
    assert "beginning with the about-you skill" in answer


def test_start_conversation_refuses_unknown_skill(tmp_path):
    calls, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening)
    leave = _in_turn("calling-id")
    try:
        answer = tools["start_conversation"]("About you", "nope")
    finally:
        leave()

    assert calls == []
    assert "about-you, notes" in answer


def test_start_conversation_refuses_unattended(tmp_path):
    calls, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening)
    leave = _in_turn("calling-id", proactive=True)
    try:
        answer = tools["start_conversation"]("About you", "about-you")
    finally:
        leave()

    assert calls == []
    assert "unattended run cannot open a conversation" in answer


def test_start_conversation_refuses_empty_title(tmp_path):
    calls, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening)
    leave = _in_turn("calling-id")
    try:
        answer = tools["start_conversation"]("   ", "about-you")
    finally:
        leave()

    assert calls == []
    assert "title" in answer


def test_start_conversation_says_when_it_replaced_an_earlier_request(tmp_path):
    tools = _tools(_book(tmp_path), schedule_opening=lambda cid, title, skill, message: True)
    leave = _in_turn("calling-id")
    try:
        answer = tools["start_conversation"]("About you", "about-you")
    finally:
        leave()

    assert "replaces" in answer


def test_start_conversation_renders_a_refusal_in_its_own_words(tmp_path):
    """Core's reason names a raw conversation id, which is for a log, not for the model."""
    from kokua.core.messages import OpeningRefused
    from kokua.toolsets.conversations import OPENING_OUTSIDE_TURN

    def refuse(cid, title, skill, message):
        raise OpeningRefused("No reactive turn on calling-id is running to open a conversation after.")

    tools = _tools(_book(tmp_path), schedule_opening=refuse)
    leave = _in_turn("calling-id")
    try:
        answer = tools["start_conversation"]("About you", "about-you")
    finally:
        leave()

    assert answer == OPENING_OUTSIDE_TURN
    assert "calling-id" not in answer


def test_worker_lacks_start_conversation(tmp_path):
    _, schedule_opening = _spy()
    tools = _tools(_book(tmp_path), schedule_opening=schedule_opening, is_entry_agent=False)

    assert "start_conversation" not in tools


def test_no_opening_seam_means_no_start_conversation(tmp_path):
    assert "start_conversation" not in _tools(_book(tmp_path))


async def test_start_conversation_through_real_dispatch_opens_the_conversation(tmp_path):
    """The tool runs in a worker thread under AIMU's own dispatch, inside a real turn, and the turn's
    opening slot must still be visible there."""
    from aimu.aio._tool_loop import _AsyncToolLoop

    holder: dict = {}

    class DispatchingClient(MockAsyncModelClient):
        async def _chat(
            self, user_message, generate_kwargs=None, use_tools=True, stream=False, images=None, audio=None
        ):
            if not stream and "answer" not in holder:
                tool = next(t for t in holder["tools"]() if t.__name__ == "start_conversation")
                loop = _AsyncToolLoop(self, [tool], agent_name="assistant")
                call = {"name": "start_conversation", "arguments": {"title": "About you", "skill": "about-you"}}
                result = await loop._call_plain_tool(call, "call-1")
                holder["answer"] = result["content"]
            return await super()._chat(
                user_message, generate_kwargs, use_tools, stream=stream, images=images, audio=audio
            )

    config = _config(tmp_path)
    # The skill has to exist for the tool to accept it.
    skill_dir = config.skills_dir / "about-you"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: about-you\ndescription: Get to know the user.\n---\nAsk.\n")
    assistant = await Assistant.create(
        config, FakeChannel(), client_factory=lambda cid: DispatchingClient(["Opening it now."])
    )
    calling = assistant._active_id
    agent = assistant._book.agent_for(calling)
    holder["tools"] = lambda: agent.tools

    assistant._submit_turn(ChannelMessage(text="set me up", channel="fake"), calling)
    for _ in range(10):
        pending = [*[t for t in assistant._opening_tasks if not t.done()], *(h.task for h in assistant._tracker.live())]
        if not pending:
            break
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=5)

    assert "when this reply finishes" in holder["answer"], holder["answer"]
    assert assistant._active_id != calling
    assert assistant._store.get(assistant._active_id).metadata["title"] == "About you"


async def test_the_shipped_policy_leaves_start_conversation_ungated(tmp_path):
    """The dispatch test above builds its loop by hand, so the agent's own approval hook never runs there.
    This asks that hook, as wired onto the real entry agent, and it must not prompt."""
    channel = FakeChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    await assistant.start()

    assert assistant._agent.tool_approval.func == assistant._human.approve
    assert await assistant._gate_for("assistant")("start_conversation", {"title": "About you"}) is True
    assert channel.sent == []
