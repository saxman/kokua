"""Mock-only tests for the web front end (WebChannel + Starlette server)."""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import ANY

import pytest

from tests.helpers import BlockingModelClient, MockAsyncModelClient
from kokua.channels.web import WebChannel
from kokua.core.messages import PROVENANCE_AGENT, PROVENANCE_MIXED
from kokua.core.transcripts import SPAWN_SUBAGENT_TOOL_NAME, SPAWN_TOOL_NAMES
from kokua.core.transcripts import replay_items
from kokua.config import AssistantConfig
from kokua.config.schema import AgentConfig
from tests.channels import example_agents, planning_settings
from kokua.frontends.web import CLOSE_IN_USE, CLOSE_STILL_CLOSING, CLOSE_TAKEN_OVER, build_app

from aimu.aio.channels.base import ChannelMessage
from aimu.models import (
    PROVENANCE_CONTINUATION,
    PROVENANCE_FINAL_ANSWER,
    PROVENANCE_KEY,
    PROVENANCE_PROACTIVE,
    StreamChunk,
    StreamingContentType,
)


class _FakeWS:
    """Captures send_json frames; stands in for a Starlette WebSocket in unit tests."""

    def __init__(self):
        self.frames = []
        self.closed = 0

    async def send_json(self, frame):
        self.frames.append(frame)

    async def close(self):
        self.closed += 1


# Enough for the whole connect sequence (conversations, history, working, settings, tasks, ready) with
# room to spare, and far short of waiting forever for a frame the server may not send.
_FRAME_LIMIT = 12

# A mock-only test never legitimately waits this long for a frame, so a read stuck past this deadline
# means the frame is never coming rather than merely running late.
_RECEIVE_DEADLINE = 5.0


def _receive_json(ws, type_, deadline=_RECEIVE_DEADLINE):
    """Read one frame off `ws`, bounded by a wall-clock deadline instead of `ws.receive_json()`'s own.

    `WebSocketTestSession.receive()` blocks on a queue with no timeout argument, so a frame the server
    never sends again (the regression this exists to catch) would otherwise hang the read forever
    rather than failing the test. The read runs on a daemon thread, not a `ThreadPoolExecutor`, because
    a pool joins its workers at process exit and a read still blocked there would reintroduce the same
    hang one step later. A `queue.Queue` of size 1 carries the outcome, success or a raised exception,
    back to the caller, which is what applies the timeout the read itself cannot take. `type_` names the
    frame the caller is waiting for, so a timeout can say what never arrived.
    """
    outcome: queue.Queue = queue.Queue(maxsize=1)

    def read():
        try:
            outcome.put((True, ws.receive_json()))
        except BaseException as exc:  # propagate a real failure (e.g. WebSocketDisconnect), don't swallow it
            outcome.put((False, exc))

    threading.Thread(target=read, daemon=True).start()
    try:
        ok, value = outcome.get(timeout=deadline)
    except queue.Empty:
        raise AssertionError(f"no {type_} frame arrived within the {deadline}s deadline") from None
    if not ok:
        raise value
    return value


def _drain_until_limit(ws, type_, limit=_FRAME_LIMIT):
    """Receive at most `limit` frames, each bounded by `_RECEIVE_DEADLINE`, looking for one of the given type.

    The count bound guards against a server that keeps sending other frames past the one under test;
    the per-read deadline guards against a server that sends nothing further at all, which the count
    alone would not catch, since a read blocked waiting for a frame that never comes never reaches the
    next iteration to be counted.
    """
    for _ in range(limit):
        frame = _receive_json(ws, type_)
        if frame["type"] == type_:
            return frame
    raise AssertionError(f"no {type_} frame in the first {limit} frames")


class _FakeMCPClient:
    """A connected MCP client that reports a fixed tool list. Stands in for `aio.MCPClient`."""

    def __init__(self, tool_names=()):
        self._tool_names = list(tool_names)

    async def as_tools(self):
        def named(name):
            def fn():
                return None

            fn.__name__ = name
            return fn

        return [named(name) for name in self._tool_names]

    async def aclose(self):
        return None


def _config(tmp_path, **overrides) -> AssistantConfig:
    base = {
        "data_dir": tmp_path,
        "agents": example_agents(),
        "entry_agent": "assistant",
        # A resolved config always carries the declared [planning] section; a planned turn through this
        # config reads its settings the way a real one does.
        "toolset_settings": planning_settings(),
    }
    base.update(overrides)
    return AssistantConfig(**base)


# --- WebChannel unit tests -------------------------------------------------------------------


async def test_web_channel_send_str_flags_proactive():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send("hello")  # no reply_to -> proactive
    await channel.send("hi back", reply_to=ChannelMessage(text="x"))
    assert ws.frames[0] == {"type": "message", "text": "hello", "proactive": True}
    assert ws.frames[1] == {"type": "message", "text": "hi back", "proactive": False}


async def test_web_channel_send_stream_emits_tokens_then_done():
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "a")
        yield StreamChunk(StreamingContentType.GENERATING, "b")

    await channel.send(gen())
    assert ws.frames == [
        {"type": "token", "text": "a"},
        {"type": "token", "text": "b"},
        {"type": "done"},
    ]


async def test_web_channel_emits_thinking_and_tool_frames_by_default():
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.THINKING, "hmm")
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": "calc", "arguments": {"x": 2}})
        yield StreamChunk(StreamingContentType.GENERATING, "4")

    await channel.send(gen())
    assert ws.frames == [
        {"type": "thinking", "text": "hmm"},
        {"type": "tool", "name": "calc", "arguments": {"x": 2}, "response": None},
        {"type": "token", "text": "4"},
        {"type": "done"},
    ]


@pytest.mark.parametrize("tool_name", sorted(SPAWN_TOOL_NAMES))
async def test_web_channel_send_suppresses_a_spawn_calls_tool_frame_once_its_card_opened(tool_name):
    """The spawn's own `subagent` card already shows its call, run, and answer, so the parent's `tool`
    frame for that call is dropped -- it would otherwise arrive after the card (AIMU emits TOOL_CALLING
    only once the tool returns) and repeat it somewhere else in the transcript."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_subagent({"id": "s-1", "role": "worker", "task": "find it", "status": "running"})

    async def gen():
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": tool_name, "arguments": {"task": "find it"}})
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": "calc", "arguments": {"x": 2}})

    await channel.send(gen())
    assert [frame["type"] for frame in ws.frames] == ["subagent", "tool", "done"]
    assert ws.frames[1]["name"] == "calc"


async def test_web_channel_send_keeps_a_spawn_calls_tool_frame_when_no_card_opened():
    """A refused composition opens no card, so its tool frame is the only record of what was asked."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    refused = {"name": "compose_subagent", "arguments": {"task": "draw"}, "response": "Could not compose 'x'"}

    async def gen():
        yield StreamChunk(StreamingContentType.TOOL_CALLING, refused)

    await channel.send(gen())
    assert ws.frames[0] == {"type": "tool", **refused}


async def test_web_channel_send_pairs_a_nested_card_with_no_top_level_call():
    """A card opened by a worker's own call is paired inside its parent's card, not here, so it must not
    swallow a top-level call that happens to carry the same task."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_subagent({"id": "c", "role": "w", "task": "same", "status": "running", "parent": "p"})

    async def gen():
        yield StreamChunk(
            StreamingContentType.TOOL_CALLING, {"name": "compose_subagent", "arguments": {"task": "same"}}
        )

    await channel.send(gen())
    assert ws.frames[1]["type"] == "tool"


async def test_web_channel_send_relays_an_injected_round_with_the_prompt_that_was_sent():
    """The base channel maps the CONTINUING chunk, and what this pins is that Kokua's ``send`` override
    delegates to that base loop, so the base's mapping reaches the page unchanged. The override wraps
    the chunk iterator for image progress and tool calls only; one that took over more chunk types would
    have to carry this arm forward, which is the drift this test catches. The wrap-up's wording is the
    case that matters: a marker showing the nudge's text here would say the model was told to keep
    working when it was told to stop."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "a")
        yield StreamChunk(
            StreamingContentType.CONTINUING,
            {"kind": "final_answer", "prompt": "You have reached the tool-use limit."},
        )
        yield StreamChunk(StreamingContentType.GENERATING, "b")

    await channel.send(gen())
    assert ws.frames == [
        {"type": "token", "text": "a"},
        {"type": "loop", "reason": "final_answer", "text": "You have reached the tool-use limit."},
        {"type": "token", "text": "b"},
        {"type": "done"},
    ]


async def test_web_channel_send_no_longer_marks_a_bare_iteration_rise():
    """A tool round raises the counter and injects nothing. Replay never drew a marker there, so
    drawing one live made a turn read differently after a reload than it did while it arrived."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "a", iteration=0)
        yield StreamChunk(StreamingContentType.GENERATING, "b", iteration=1)

    await channel.send(gen())
    assert [f["type"] for f in ws.frames] == ["token", "token", "done"]


async def test_web_channel_skips_empty_generating_chunks():
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "")
        yield StreamChunk(StreamingContentType.GENERATING, "hi")
        yield StreamChunk(StreamingContentType.GENERATING, "")

    await channel.send(gen())
    assert ws.frames == [{"type": "token", "text": "hi"}, {"type": "done"}]


async def test_web_channel_send_conversations_emits_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)
    items = [{"id": "a1", "title": "Trip plan", "active": True}]
    await channel.send_conversations(items)
    assert ws.frames == [{"type": "conversations", "items": items}]


async def test_web_channel_send_turn_saved_emits_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_turn_saved("abc123", 4)
    assert ws.frames == [{"type": "turn_saved", "conversation_id": "abc123", "message_index": 4}]


async def test_web_channel_send_turn_saved_echoes_the_token_the_page_sent():
    """The page matches a bubble to its turn by the token it minted for it, so the token has to come
    back on the frame that reports the turn rather than on nothing."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_turn_saved("abc123", 4, token="t-7")
    assert ws.frames == [{"type": "turn_saved", "conversation_id": "abc123", "message_index": 4, "token": "t-7"}]


async def test_web_channel_send_message_frame_carries_the_token_of_the_message_that_landed():
    """The message's other possible fate. A message that joins a running turn normally produces no
    `turn_saved` of its own, so this is the only frame that can tell the page which bubble joined the
    running turn; the exception is one the turn accepts and never reads, which comes back as a
    follow-up turn carrying this same token.

    The frame type is `"inbox"`, AIMU's own name for the chunk the stream sends when the run actually
    reads the message (see the next test): matching it here, rather than keeping Kokua's former
    `"steering"`, is what lets the page hold one handler for both frames instead of two that must be
    kept in step by hand."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_message_frame("use the cache", token="t-8")
    assert ws.frames == [{"type": "inbox", "text": "use the cache", "token": "t-8"}]


async def test_a_message_frame_with_no_token_names_no_bubble():
    """A message no page minted a token for (one typed at another front end, or sent to the socket as
    bare text) has no bubble to name, so the key is absent rather than null: the page claims on the
    token's presence, and a null would be a second spelling of "nothing to claim" for both ends to
    remember. It also leaves the frame identical to the one the stream sends when the run reads the
    message, which is the frame this one sits beside: both are `{"type": "inbox", "text": ...}`,
    whether the stream's side reaches the page through `stream_activity`'s own mapping (a planned
    turn) or through AIMU's un-overridden base `send()` loop (a plain reactive turn) -- see
    `test_the_two_inbox_emitters_agree_on_the_frame_type` below, which pins that identity directly
    rather than leaving it to this docstring."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_message_frame("use the cache")
    assert ws.frames == [{"type": "inbox", "text": "use the cache"}]


async def test_the_two_inbox_emitters_agree_on_the_frame_type():
    """One event, two code paths, and the page holds exactly one handler for it
    (``frame.type === "inbox"`` in ``app.js``): ``send_message_frame``'s accept-time frame, and the
    frame a plain reactive turn's delivery produces through the base ``send()`` loop this subclass
    delegates to for every chunk it does not map itself. Nothing but agreement between the two keeps
    that one handler correct, and that agreement used to live only in a docstring's prose
    (``test_a_message_frame_with_no_token_names_no_bubble``'s "leaves the frame identical...") with no
    test driving the base path at all -- which is exactly how AIMU's floor move broke it silently: the
    base path's own name for the chunk changed out from under Kokua's emitter, the two frame tests of
    the time both called ``send_message_frame`` directly, and nothing noticed.

    Drives both paths for real rather than asserting either string on its own, so a change to either
    emitter alone, not just a simultaneous rename of both, is what this is built to catch. The
    delivery side goes through ``send()``, not ``stream_activity()``: that override maps the chunk
    itself and would prove nothing about the base loop, which is the path that actually broke.
    """
    accept_ws = _FakeWS()
    accept_channel = WebChannel(accept_ws)
    await accept_channel.send_message_frame("use the cache")
    accept_type = accept_ws.frames[0]["type"]

    deliver_ws = _FakeWS()
    deliver_channel = WebChannel(deliver_ws)

    async def gen():
        yield StreamChunk(StreamingContentType.INBOX, {"text": "use the cache"})

    await deliver_channel.send(gen())
    deliver_type = next(f["type"] for f in deliver_ws.frames if f.get("text") == "use the cache")

    assert accept_type == deliver_type == "inbox"


async def test_web_channel_send_settings_emits_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)
    values = {"planning.plan_review": True, "planning.show_reasoning": False}
    await channel.send_settings(values)
    assert ws.frames == [{"type": "settings", "values": values}]


async def test_web_channel_send_models_emits_frame():
    """The record reaches the page as fields, which is what lets the header label be the entry agent's
    model while the tooltip carries every agent that declares its own."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    record = {"agent": "assistant", "model": "ollama:qwen3:8b", "overrides": {"researcher": "ollama:qwen4:35b-a3b"}}
    await channel.send_models(record)
    assert ws.frames == [{"type": "models", **record}]


async def test_web_channel_send_collections_emits_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)
    items = [{"name": "kokua", "documents": 3}]
    await channel.send_collections(items)
    assert ws.frames == [{"type": "collections", "items": items}]


async def test_web_channel_send_ready_emits_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_ready()
    assert ws.frames == [{"type": "ready"}]


async def test_web_channel_send_starting_emits_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_starting("building the assistant's tools")
    assert ws.frames == [{"type": "starting", "step": "building the assistant's tools"}]


async def test_web_channel_stream_activity_shows_an_injected_round_and_withholds_the_answer():
    """`stream_activity` maps chunks itself rather than reusing the base loop, so the branch has to
    exist in both places or a planned turn shows no boundary while an ordinary one does."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.THINKING, "pondering")
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": "calc", "arguments": {"x": 1}})
        yield StreamChunk(StreamingContentType.CONTINUING, {"kind": "continuation", "prompt": "Keep going."})
        yield StreamChunk(StreamingContentType.GENERATING, "the ")
        yield StreamChunk(StreamingContentType.GENERATING, "answer")

    answer = await channel.stream_activity(gen())
    assert answer == "the answer"  # accumulated, not streamed
    assert {"type": "loop", "reason": "continuation", "text": "Keep going."} in ws.frames
    types = [f["type"] for f in ws.frames]
    assert "thinking" in types and "tool" in types
    assert "token" not in types and "done" not in types  # answer withheld, no terminator


async def test_web_channel_stream_activity_types_a_missing_kind_as_a_string():
    """A `loop` frame's `reason` is documented as a string, so a chunk missing `kind` must not put a
    null there. The same default as AIMU's base `send` arm, so the two paths agree on the shape."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.CONTINUING, {"prompt": "Keep going."})

    await channel.stream_activity(gen())
    assert {"type": "loop", "reason": "", "text": "Keep going."} in ws.frames


async def test_an_inbox_chunk_becomes_an_inbox_frame():
    """`stream_activity` maps chunks itself rather than reusing the base loop (see the CONTINUING
    test above), so this branch has to exist here too or a planned turn swallows a mid-turn message
    that an ordinary turn would show. It maps to `"inbox"`, the same type the base loop now carries
    for a plain reactive turn's own delivery, not a type of its own."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.INBOX, {"text": "use the cache"})

    await channel.stream_activity(gen())
    assert {"type": "inbox", "text": "use the cache"} in ws.frames


async def test_web_channel_send_relays_a_mid_turn_message():
    """The base channel already maps INBOX (AIMU 0.34.0, renamed from STEERING), and what this pins is
    what the CONTINUING test above pins: Kokua's ``send`` override delegates to the base loop, so the
    base's mapping reaches the page unchanged, and an override that grew its own per-chunk branches
    would have to carry this arm forward. The base now names the frame ``"inbox"`` rather than
    ``"steering"``, which is the base's own wire vocabulary and not Kokua's: contrast
    ``stream_activity``, which maps chunks itself to Kokua's own ``"inbox"`` frame type and so needs
    an INBOX arm of its own, pinned separately."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "a")
        yield StreamChunk(StreamingContentType.INBOX, {"text": "use the cache"})
        yield StreamChunk(StreamingContentType.GENERATING, "b")

    await channel.send(gen())
    assert ws.frames == [
        {"type": "token", "text": "a"},
        {"type": "inbox", "text": "use the cache"},
        {"type": "token", "text": "b"},
        {"type": "done"},
    ]


async def test_web_channel_stream_activity_show_answer_emits_tokens():
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.THINKING, "hmm")
        yield StreamChunk(StreamingContentType.GENERATING, "the ")
        yield StreamChunk(StreamingContentType.GENERATING, "answer")

    text = await channel.stream_activity(gen(), show_answer=True)
    assert text == "the answer"  # still captured
    types = [f["type"] for f in ws.frames]
    assert types.count("token") == 2 and "thinking" in types  # answer shown live (verbose)
    assert "done" not in types  # no terminator; caller ends the turn


async def test_web_channel_stream_activity_suppresses_a_spawn_calls_tool_frame_once_its_card_opened():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_subagent({"id": "s-1", "role": "worker", "task": "find it", "status": "running"})

    async def gen():
        yield StreamChunk(
            StreamingContentType.TOOL_CALLING, {"name": SPAWN_SUBAGENT_TOOL_NAME, "arguments": {"task": "find it"}}
        )
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": "calc", "arguments": {"x": 2}})

    await channel.stream_activity(gen())
    assert ws.frames[1:] == [{"type": "tool", "name": "calc", "arguments": {"x": 2}, "response": None}]


async def test_web_channel_stream_activity_tool_frame_carries_the_response():
    """`stream_activity` maps chunks to frames itself rather than reusing the base loop, so the result
    has to be carried on this path too or a planned turn's trace shows calls without their output."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": "calc", "arguments": {"x": 2}, "response": "4"})

    await channel.stream_activity(gen())
    assert ws.frames == [{"type": "tool", "name": "calc", "arguments": {"x": 2}, "response": "4"}]


@pytest.mark.parametrize("path", ["send", "stream_activity"])
async def test_web_channel_tool_frame_carries_the_toolset(path):
    """AIMU's own ``tool`` frame has no ``toolset``, so both of Kokua's paths have to map the call
    themselves, and ``send`` must not also pass the chunk on, or the call would be drawn twice."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(
            StreamingContentType.TOOL_CALLING,
            {"name": "calculate", "arguments": {"x": 2}, "response": "4", "toolset": "compute"},
        )

    await getattr(channel, path)(gen())
    tools = [frame for frame in ws.frames if frame["type"] == "tool"]
    assert tools == [
        {"type": "tool", "name": "calculate", "arguments": {"x": 2}, "response": "4", "toolset": "compute"}
    ]


async def test_web_channel_send_withholds_tool_frames_when_tools_are_not_streamed():
    """The base loop's ``stream_tools`` switch still governs a call this subclass now maps itself."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.stream_tools = False

    async def gen():
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": "calc", "arguments": {}, "toolset": "compute"})

    await channel.send(gen())
    assert ws.frames == [{"type": "done"}]


async def test_web_channel_send_phase_and_done():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_phase("Planner", "drafting a plan")
    await channel.send_done()
    assert ws.frames == [
        {"type": "phase", "label": "Planner", "detail": "drafting a plan"},
        {"type": "done"},
    ]


async def test_web_channel_send_subagent_emits_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_subagent({"id": "plan-review-0", "role": "Plan reviewer", "status": "running", "round": 0})
    assert ws.frames == [
        {"type": "subagent", "id": "plan-review-0", "role": "Plan reviewer", "status": "running", "round": 0}
    ]


def test_replay_items_interleaves_subagent_after_user():
    messages = [{"role": "user", "content": "do X"}, {"role": "assistant", "content": "done"}]
    subagent = {"0": [{"role": "Plan reviewer", "status": "rejected", "issues": ["x"], "round": 0}]}
    items = replay_items(messages, subagent=subagent)
    # This test is about the subagent card landing right after the user bubble, not about the
    # bubble's own shape, so it checks type and text rather than the whole dict (which now also
    # carries a message_index this test has no stake in).
    assert items[0]["type"] == "user" and items[0]["text"] == "do X"
    assert items[1]["type"] == "subagent" and items[1]["status"] == "rejected"
    assert items[2]["type"] == "message"


def test_replay_items_threads_message_timestamp():
    messages = [
        {"role": "user", "content": "do X", "timestamp": "2026-07-23T15:45:00"},
        {"role": "assistant", "content": "done", "timestamp": "2026-07-23T15:45:07"},
    ]
    items = replay_items(messages)
    user_item = next(i for i in items if i["type"] == "user")
    message_item = next(i for i in items if i["type"] == "message")
    assert user_item["ts"] == "2026-07-23T15:45:00"
    assert message_item["ts"] == "2026-07-23T15:45:07"


def test_replay_items_omits_ts_when_message_has_no_timestamp():
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
    items = replay_items(messages)
    assert all("ts" not in i for i in items)  # legacy messages (no timestamp) render no caption


def test_replay_items_subagent_inherits_turn_timestamp():
    messages = [
        {"role": "user", "content": "do X", "timestamp": "2026-07-23T15:45:00"},
        {"role": "assistant", "content": "done", "timestamp": "2026-07-23T15:45:07"},
    ]
    subagent = {"0": [{"role": "Plan reviewer", "status": "rejected", "issues": ["x"], "round": 0}]}
    items = replay_items(messages, subagent=subagent)
    subagent_item = next(i for i in items if i["type"] == "subagent")
    assert subagent_item["ts"] == "2026-07-23T15:45:00"  # inherits its turn's user-message timestamp


def test_replay_items_omits_subagent_by_default():
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
    items = replay_items(messages)
    assert not any(i["type"] == "subagent" for i in items)


def test_replay_items_replays_verbose_trace_not_committed_answer():
    # A verbose turn persists its raw trace; reload replays phase + reasoning items and must NOT also
    # emit the committed assistant message (the trace's last Executor phase already holds the answer).
    messages = [{"role": "user", "content": "do X"}, {"role": "assistant", "content": "THE ANSWER"}]
    trace = {
        "0": [
            {"label": "Planner", "detail": "drafting a plan", "text": "THE PLAN"},
            {"label": "Plan reviewer", "detail": "round 1", "text": "looks good"},
            {"label": "Executor", "detail": "carrying out the plan", "text": "THE ANSWER"},
        ]
    }
    items = replay_items(messages, trace=trace)
    assert items == [
        {"type": "user", "text": "do X", "message_index": 0, "turn": 1},
        {"type": "phase", "label": "Planner", "detail": "drafting a plan"},
        {"type": "reasoning", "text": "THE PLAN"},
        {"type": "phase", "label": "Plan reviewer", "detail": "round 1"},
        {"type": "reasoning", "text": "looks good"},
        {"type": "phase", "label": "Executor", "detail": "carrying out the plan"},
        {"type": "reasoning", "text": "THE ANSWER"},
    ]
    # No summary card and no duplicated final-answer message.
    assert not any(i["type"] in ("subagent", "message") for i in items)


def test_a_traced_turn_replays_spawn_cards_but_not_reviewer_cards():
    """A verbose planned turn shows its raw trace instead of verdict cards, but a sub-agent it
    spawned is real work that must still appear."""
    messages = [{"role": "user", "content": "plan something"}]
    items = replay_items(
        messages,
        subagent={
            "0": [
                {"id": "plan-review-0", "role": "reviewer", "status": "done", "issues": ["too vague"]},
                {"id": "r-1", "role": "researcher", "task": "find X", "status": "running"},
                {"id": "r-1", "status": "done", "append": {"kind": "answer", "text": "the answer"}},
            ]
        },
        trace={"0": [{"label": "Planner", "detail": "drafting", "text": "a plan"}]},
    )
    replayed = [item for item in items if item["type"] == "subagent"]
    assert [item["id"] for item in replayed] == ["r-1", "r-1"]


def test_a_traced_turns_spawn_card_keeps_its_closing_status():
    """A spawn whose text streamed closes with a status-only event, carrying neither `task` nor
    `append`. Dropping it leaves the replayed card stuck at "working..." with its answer never
    rendered as markdown, so a lineage's events are kept by id rather than by shape."""
    items = replay_items(
        [{"role": "user", "content": "plan something"}],
        subagent={
            "0": [
                {"id": "plan-review-0", "role": "reviewer", "status": "done", "issues": ["too vague"]},
                {"id": "r-1", "role": "researcher", "task": "find X", "status": "running"},
                {"id": "r-1", "append": {"kind": "answer", "text": "the answer"}},
                {"id": "r-1", "status": "done"},
            ]
        },
        trace={"0": [{"label": "Planner", "detail": "drafting", "text": "a plan"}]},
    )
    replayed = [item for item in items if item["type"] == "subagent"]
    assert [item.get("status") for item in replayed] == ["running", None, "done"]


async def test_web_channel_background_turn_frames_are_muted():
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "hello")

    token = streaming_conversation.set("other")  # a background conversation
    try:
        await channel.send(gen())
        await channel.send_subagent({"id": "r-1", "role": "researcher", "task": "find X", "status": "running"})
    finally:
        streaming_conversation.reset(token)
    assert ws.frames == []  # fully muted, including the "done" terminator and sub-agent cards


async def test_web_channel_foreground_turn_frames_stream():
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "hello")

    token = streaming_conversation.set("viewed")
    try:
        await channel.send(gen())
    finally:
        streaming_conversation.reset(token)
    assert ws.frames == [{"type": "token", "text": "hello"}, {"type": "done"}]


async def test_a_switch_mid_stream_mutes_the_rest_of_the_reply():
    """The muting decision is per frame, not once per send: switching conversations mid-reply must
    not append the rest of that turn's tokens to the conversation now on screen."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "before")
        channel.active_conversation_id = "other"  # the user switches away mid-reply
        yield StreamChunk(StreamingContentType.GENERATING, "after")
        yield StreamChunk(StreamingContentType.THINKING, "thought")

    token = streaming_conversation.set("viewed")
    try:
        await channel.send(gen())
    finally:
        streaming_conversation.reset(token)
    assert ws.frames == [{"type": "token", "text": "before"}]  # no "after", no thinking, no "done"


async def test_a_switch_mid_activity_stream_mutes_the_rest_but_keeps_the_text():
    """Same per-frame rule for the planning path, which still has to return the full text: its
    caller needs the answer regardless of who is watching."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "before")
        channel.active_conversation_id = "other"
        yield StreamChunk(StreamingContentType.GENERATING, "after")

    token = streaming_conversation.set("viewed")
    try:
        text = await channel.stream_activity(gen(), show_answer=True)
    finally:
        streaming_conversation.reset(token)
    assert text == "beforeafter"
    assert ws.frames == [{"type": "token", "text": "before"}]


async def test_switching_back_mid_turn_replays_the_turn_so_far():
    """The whole point of recording a muted turn: a switch-in has to show what the `history` frame it
    rides on cannot, since none of it is in the store until the turn ends."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    channel.begin_catch_up("viewed", "ping")

    async def gen():
        yield StreamChunk(StreamingContentType.THINKING, "hmm")
        yield StreamChunk(StreamingContentType.GENERATING, "seen ")
        channel.active_conversation_id = "other"  # switch away mid-reply
        yield StreamChunk(StreamingContentType.GENERATING, "unseen")

    token = streaming_conversation.set("viewed")
    try:
        await channel.send(gen())
        channel.active_conversation_id = "viewed"  # ...and back, while the turn is still in flight
        await channel.send_history([], {})
    finally:
        streaming_conversation.reset(token)

    items = ws.frames[-1]["items"]
    # The answer replays as a finished `message`: `send` ended with a `done`, which finalizes the bubble
    # here exactly as it does on the page. A turn still mid-answer leaves it an unstamped `partial`.
    assert [item["type"] for item in items] == ["user", "thinking", "message"]
    assert items[0]["text"] == "ping"
    assert items[1]["text"] == "hmm"
    assert items[2]["text"] == "seen unseen"  # both halves: the one the user saw and the muted one


async def test_only_reasoning_still_being_written_is_caught_up_open():
    """`open` tells the page to continue the block with the reasoning that arrives next. It describes the
    moment of the switch, so the same block is caught up closed once anything has followed it."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    channel.begin_catch_up("viewed", "ping")

    token = streaming_conversation.set("viewed")
    try:
        await channel.send_frame({"type": "thinking", "text": "hmm"})
        await channel.send_history([], {})
        during = ws.frames[-1]["items"][-1]
        await channel.send_frame({"type": "token", "text": "answer"})
        await channel.send_history([], {})
        after = ws.frames[-1]["items"][1]
    finally:
        streaming_conversation.reset(token)

    assert (during["type"], during["text"], during["open"]) == ("thinking", "hmm", True)
    assert after["type"] == "thinking"
    assert "open" not in after


async def test_a_catch_up_user_item_carries_the_turns_token():
    """The page registers a replayed bubble by its token, so `turn_saved` can stamp the turn's controls
    on it: the only bubble a retried turn has is this one."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    channel.begin_catch_up("viewed", "ping", token="t-1")

    await channel.send_history([], {})

    [item] = ws.frames[-1]["items"]
    assert (item["type"], item["text"], item["token"]) == ("user", "ping", "t-1")


async def test_a_catch_up_user_item_without_a_token_carries_none():
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    channel.begin_catch_up("viewed", "ping")

    await channel.send_history([], {})

    assert "token" not in ws.frames[-1]["items"][0]


async def test_a_muted_turns_catch_up_keeps_the_tool_output():
    """A background turn's tool frames are recorded verbatim, so the switch-in that replays them shows
    the same output the user would have seen live."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "other"  # the turn below runs out of view
    channel.begin_catch_up("running", "look it up")

    async def gen():
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": "calc", "arguments": {"x": 2}, "response": "4"})

    token = streaming_conversation.set("running")
    try:
        await channel.send(gen())
        channel.active_conversation_id = "running"
        await channel.send_history([], {})
    finally:
        streaming_conversation.reset(token)

    tool = next(item for item in ws.frames[-1]["items"] if item["type"] == "tool")
    assert tool["response"] == "4"


async def test_a_muted_turns_inbox_frame_is_caught_up_not_dropped():
    """`inbox` (AIMU's own name, reaching the page unmapped through the base `send()` loop this
    subclass delegates to for a plain reactive turn) is a turn-scoped marker exactly like `loop`, so it
    has to be muted while the user is looking elsewhere and still recorded, or a redirect sent into a
    background turn would vanish instead of showing up on the switch-in that catches the rest of that
    turn up."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "other"  # the turn below runs out of view
    channel.begin_catch_up("running", "look it up")

    async def gen():
        yield StreamChunk(StreamingContentType.INBOX, {"text": "use the cache"})

    token = streaming_conversation.set("running")
    try:
        await channel.send(gen())
    finally:
        streaming_conversation.reset(token)
    assert ws.frames == []  # muted live, including the "done" terminator

    channel.active_conversation_id = "running"
    await channel.send_history([], {})
    inbox_item = next(item for item in ws.frames[-1]["items"] if item["type"] == "inbox")
    assert inbox_item["text"] == "use the cache"


async def test_the_replayed_answer_keeps_its_place_above_a_later_tool_call():
    """`partial` mirrors the page's own append rule -- a tool call closes the answer segment above it and
    the next tokens open a new bubble below -- so a replay reads in the order a live render produced.

    The closed segment replays as a `message`, not a second `partial`: it is finished prose, so it wants
    the markdown render and the timestamp a finished bubble gets. Only a segment still being written into
    stays a `partial` (see the phase/tool test below, whose turn has no terminator)."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "other"  # background for the whole turn
    channel.begin_catch_up("running", "ping")

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "first ")
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": "search", "arguments": {"q": "x"}})
        yield StreamChunk(StreamingContentType.GENERATING, "second")

    token = streaming_conversation.set("running")
    try:
        await channel.send(gen())
        channel.active_conversation_id = "running"
        await channel.send_history([], {})
    finally:
        streaming_conversation.reset(token)

    items = ws.frames[-1]["items"]
    assert [item["type"] for item in items] == ["user", "message", "tool", "message"]
    assert items[1]["text"] == "first "  # written before the call, and still above it
    assert items[-1]["text"] == "second"


async def test_a_persisted_turn_is_not_replayed_twice():
    """`end_catch_up` is what keeps the record from double-rendering: once the turn is in the store, the
    history frame carries it, and the record must no longer add its own copy."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    channel.begin_catch_up("viewed", "ping")

    async def gen():
        yield StreamChunk(StreamingContentType.GENERATING, "hello")

    token = streaming_conversation.set("viewed")
    try:
        await channel.send(gen())
    finally:
        streaming_conversation.reset(token)
    channel.end_catch_up("viewed")
    channel.end_catch_up("viewed")  # idempotent: the core calls it on persist and again on turn exit

    await channel.send_history([{"role": "user", "content": "ping"}, {"role": "assistant", "content": "hello"}], {})
    items = ws.frames[-1]["items"]
    assert [item["type"] for item in items] == ["user", "message"]  # from the store alone


async def test_a_conversation_with_no_running_turn_replays_only_the_store():
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    await channel.send_history([{"role": "user", "content": "ping"}], {})
    assert [item["type"] for item in ws.frames[-1]["items"]] == ["user"]


async def test_catch_up_records_the_turns_uploaded_images_and_artifacts():
    """A user's upload replays under their bubble and a tool's artifact in the order it arrived; the
    artifact's replay-only `after` never reaches the frame or the record."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "other"
    channel.begin_catch_up("running", "look", ["/tmp/kokua-images/abc.png"])

    token = streaming_conversation.set("running")
    try:
        await channel.send_artifact(
            {"url": "/images/generated.png", "filename": "cat.png", "mime": "image/png", "after": 3}
        )
    finally:
        streaming_conversation.reset(token)
    channel.active_conversation_id = "running"
    await channel.send_history([], {})

    assert [item for item in ws.frames[-1]["items"] if item["type"] in ("image", "artifact")] == [
        {"type": "image", "url": "/images/abc.png", "from": "user", "ts": ANY},
        {"type": "artifact", "url": "/images/generated.png", "filename": "cat.png", "mime": "image/png", "ts": ANY},
    ]


async def test_send_artifact_emits_one_frame_without_after():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_artifact({"url": "/images/a.png", "filename": "a.png", "mime": "image/png", "after": 1})
    assert ws.frames == [{"type": "artifact", "url": "/images/a.png", "filename": "a.png", "mime": "image/png"}]


async def test_send_artifact_on_a_background_turn_sends_nothing():
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    token = streaming_conversation.set("other")
    try:
        await channel.send_artifact({"url": "/images/a.png", "filename": "a.png", "mime": "image/png"})
    finally:
        streaming_conversation.reset(token)
    assert ws.frames == []


async def test_a_final_image_generating_chunk_emits_no_image_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.IMAGE_GENERATING, {"final": True, "result": "A sentence for the model."})

    await channel.send(gen())
    assert [frame for frame in ws.frames if frame["type"] in ("image", "artifact")] == []


async def test_a_background_turns_sidebar_refresh_is_not_muted():
    """`_persist` pushes the conversation list from inside the turn's own task, so a background
    turn's sidebar and history frames carry its conversation in the contextvar. Muting those would
    stop a background turn from ever showing up in the sidebar."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    token = streaming_conversation.set("other")
    try:
        await channel.send_conversations([{"key": "other", "title": "Background"}])
        await channel.send_history([], {})
        await channel.send_settings({"planning.plan_review": True})
    finally:
        streaming_conversation.reset(token)
    assert [frame["type"] for frame in ws.frames] == ["conversations", "history", "settings"]


async def test_web_channel_send_notification_always_sends():
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    await channel.send_notification("Task 'Digest' finished")
    (frame,) = ws.frames
    assert frame["type"] == "notification" and frame["text"] == "Task 'Digest' finished"
    assert frame["conversation_id"] is None and frame["url"] is None
    datetime.fromisoformat(frame["ts"])  # stamped server-side, in the form the page's captions parse


async def test_web_channel_notification_carries_its_link():
    """The card offers a way to act on the alert, so the id and the URL ride the frame rather than
    being dug out of the sentence."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_notification("Authorize access", conversation_id="c7", url="https://example.test/a")
    (frame,) = ws.frames
    assert frame["conversation_id"] == "c7"
    assert frame["url"] == "https://example.test/a"


async def test_web_channel_send_working_emits_frame_regardless_of_foreground():
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    token = streaming_conversation.set("other")  # a background turn's context; must not mute this
    try:
        await channel.send_working(12.5)
    finally:
        streaming_conversation.reset(token)
    assert ws.frames == [{"type": "working", "active": True, "elapsed": 12.5}]


async def test_web_channel_send_working_with_no_elapsed_reports_idle():
    """None is "no turn running", which is the only thing that turns the page's indicator off. The
    wire keeps a boolean because that is what the page branches on; the Python side takes the
    duration alone so "idle, and it has been running 12s" cannot be expressed."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_working(None)
    assert ws.frames == [{"type": "working", "active": False}]


async def test_web_channel_send_approval_request_emits_frame():
    """The conversation rides on the prompt too, for the reason it rides on an auto-approval card:
    the page has to be able to drop a question that raced a switch instead of asking the wrong
    reader about another conversation's call."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_approval_request("add_skill_script", {"skill_name": "x"}, conversation_id="c1")
    assert ws.frames == [
        {
            "type": "approval",
            "name": "add_skill_script",
            "arguments": {"skill_name": "x"},
            "agent": None,
            "conversation_id": "c1",
        }
    ]


async def test_web_approval_frame_carries_the_agent():
    ws = _FakeWS()
    await WebChannel(ws).send_approval_request("run_command", {}, agent="coder")
    assert ws.frames == [
        {"type": "approval", "name": "run_command", "arguments": {}, "agent": "coder", "conversation_id": None}
    ]


async def test_web_channel_sends_a_plan_review_frame_with_its_conversation():
    """The conversation rides on this prompt too, for the reason it rides on an approval: the page
    has to be able to drop a question that raced a switch rather than ask the wrong reader."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_plan_review_request("step 1", "too vague", conversation_id="c1")
    assert ws.frames == [{"type": "plan_review", "plan": "step 1", "critique": "too vague", "conversation_id": "c1"}]


async def test_web_channel_sends_a_prompt_retired_frame():
    """One frame, no payload: the page keeps one outstanding prompt because the core allows one."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_prompt_retired()
    assert ws.frames == [{"type": "prompt_retired"}]


async def test_an_approval_frame_carries_its_prompt_id():
    """Several prompts can be on screen at once, so each frame names the one it is."""
    ws = _FakeWS()
    await WebChannel(ws).send_approval_request("run_command", {}, conversation_id="c1", prompt_id=3)
    assert ws.frames == [
        {"type": "approval", "name": "run_command", "arguments": {}, "agent": None, "conversation_id": "c1", "id": 3}
    ]


async def test_a_prompt_retired_frame_names_the_approval_it_retires():
    ws = _FakeWS()
    await WebChannel(ws).send_prompt_retired(prompt_id=3)
    assert ws.frames == [{"type": "prompt_retired", "id": 3}]


async def test_a_prompt_retired_frame_is_never_muted_by_a_switch():
    """Not a turn frame, deliberately. It is sent as a turn ends, including by the /stop that ended
    it, and muting it would leave live controls on a question nothing is waiting to answer."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "on-screen"
    token = streaming_conversation.set("elsewhere")
    try:
        await channel.send_prompt_retired()
    finally:
        streaming_conversation.reset(token)
    assert ws.frames == [{"type": "prompt_retired"}]


async def test_web_channel_sends_an_auto_approval_frame():
    """The conversation rides on the frame, as it does on a notification: the page files the card
    against the turn the reviewed call belongs to rather than against whatever is on screen."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_auto_approval(
        "run_command", {"command": "ls"}, approved=True, reason="lists files", model="ollama:b", conversation_id="c1"
    )
    assert ws.frames == [
        {
            "type": "auto_approval",
            "name": "run_command",
            "arguments": {"command": "ls"},
            "approved": True,
            "reason": "lists files",
            "model": "ollama:b",
            "conversation_id": "c1",
            "agent": None,
        }
    ]


async def test_web_auto_approval_frame_carries_the_agent():
    ws = _FakeWS()
    await WebChannel(ws).send_auto_approval(
        "run_command", {}, approved=True, reason="", model="ollama:b", agent="coder"
    )
    assert ws.frames[0]["agent"] == "coder"


async def test_an_auto_approval_frame_is_never_muted_by_a_switch():
    """`auto_approval` is not a turn frame, deliberately: muting it would mean a gated tool ran with
    no record the user can see, which is the one outcome this feature must not produce. The core only
    sends it for the conversation in view (`HumanGate.approve` re-checks after the review), and the
    conversation on the frame is what lets the page drop one that raced a switch."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "on-screen"
    token = streaming_conversation.set("elsewhere")
    try:
        await channel.send_auto_approval(
            "run_command",
            {"command": "ls"},
            approved=False,
            reason="cannot be undone",
            model="ollama:b",
            conversation_id="elsewhere",
        )
    finally:
        streaming_conversation.reset(token)
    assert [frame["type"] for frame in ws.frames] == ["auto_approval"]


async def test_web_channel_receive_ends_on_sentinel():
    channel = WebChannel(_FakeWS())
    await channel.feed("hello")
    await channel.feed(None)
    msgs = [m async for m in channel.receive()]
    assert len(msgs) == 1
    assert msgs[0].text == "hello" and msgs[0].channel == "web" and msgs[0].sender == "web"


async def test_web_channel_aclose_idempotent():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.aclose()
    await channel.aclose()
    assert ws.closed == 1


# --- History-on-reload -----------------------------------------------------------------------

_CONVERSATION = [
    {"role": "system", "content": "you are an assistant"},
    {"role": "user", "content": "what's 2+2?"},
    {
        "role": "assistant",
        "content": "4",
        "thinking": "adding the numbers",
        "tool_calls": [{"type": "function", "function": {"name": "calc", "arguments": {"x": 2}}, "id": "1"}],
    },
    {"role": "tool", "name": "calc", "content": "4", "tool_call_id": "1"},
]


def test_replay_items_full_replay():
    items = replay_items(_CONVERSATION)
    # message_index is 1, not 0: _CONVERSATION's leading system message shifts the user message
    # one position later, which is exactly the off-by-one the stamping has to get right.
    assert items == [
        {"type": "user", "text": "what's 2+2?", "message_index": 1, "turn": 1},
        {"type": "thinking", "text": "adding the numbers"},
        {"type": "message", "text": "4", "proactive": False},
        {"type": "tool", "name": "calc", "arguments": {"x": 2}, "response": "4", "id": "1"},
    ]


def _call(name, arguments, call_id):
    return {"type": "function", "function": {"name": name, "arguments": arguments}, "id": call_id}


def _shape(items):
    """Each item as its type, plus the tool name or card id, which is what placement is about."""
    return [(item["type"], item.get("name") or item.get("id")) for item in items]


@pytest.mark.parametrize("tool_name", sorted(SPAWN_TOOL_NAMES))
def test_replay_items_places_a_spawn_card_where_its_call_was_instead_of_the_call(tool_name):
    """Live, the card opens where the call is made, after the reasoning that led to it. Replay used to
    emit every card straight after the user bubble, above that reasoning, and showed a composed call's
    tool block beside its card as well."""
    messages = [
        {"role": "user", "content": "do X"},
        {
            "role": "assistant",
            "thinking": "delegate it",
            "content": "",
            "tool_calls": [_call("calc", {"x": 2}, "1"), _call(tool_name, {"name": "w", "task": "find it"}, "2")],
        },
        {"role": "assistant", "content": "done"},
    ]
    subagent = {"0": [{"id": "s", "role": "w", "task": "find it", "status": "running"}, {"id": "s", "status": "done"}]}
    items = replay_items(messages, subagent=subagent)
    assert _shape(items) == [
        ("user", None),
        ("thinking", None),
        ("tool", "calc"),
        ("subagent", "s"),
        ("subagent", "s"),
        ("message", None),
    ]


def test_replay_items_carries_a_nested_card_with_its_top_level_ancestor():
    messages = [
        {"role": "user", "content": "do X"},
        {"role": "assistant", "content": "", "tool_calls": [_call("compose_subagent", {"task": "outer"}, "1")]},
    ]
    subagent = {
        "0": [
            {"id": "a", "role": "w", "task": "outer", "status": "running"},
            {"id": "b", "role": "w", "task": "inner", "status": "running", "parent": "a"},
            {"id": "b", "status": "done"},
            {"id": "a", "status": "done"},
        ]
    }
    items = replay_items(messages, subagent=subagent)
    assert _shape(items)[1:] == [("subagent", "a"), ("subagent", "b"), ("subagent", "b"), ("subagent", "a")]


def test_replay_items_keeps_a_spawn_calls_tool_block_when_no_card_was_opened():
    """A refused composition, or a transcript stored before cards were recorded: the tool block is then
    the only record of the call."""
    messages = [
        {"role": "user", "content": "do X"},
        {"role": "assistant", "content": "", "tool_calls": [_call(SPAWN_SUBAGENT_TOOL_NAME, {"task": "t"}, "1")]},
    ]
    assert _shape(replay_items(messages)) == [("user", None), ("tool", SPAWN_SUBAGENT_TOOL_NAME)]


def test_replay_items_places_a_card_whose_call_is_missing_at_the_end_of_its_turn():
    """A turn cut short mid-dispatch can hold a card with no stored call. It still replays, after what
    the turn did produce and before the next turn begins."""
    messages = [
        {"role": "user", "content": "do X"},
        {"role": "assistant", "content": "partial"},
        {"role": "user", "content": "next"},
    ]
    subagent = {"0": [{"id": "s", "role": "w", "task": "t", "status": "running"}]}
    assert _shape(replay_items(messages, subagent=subagent)) == [
        ("user", None),
        ("message", None),
        ("subagent", "s"),
        ("user", None),
    ]


def test_replay_items_pairs_two_spawns_of_one_task_in_order():
    messages = [
        {"role": "user", "content": "do X"},
        {"role": "assistant", "content": "", "tool_calls": [_call("compose_subagent", {"task": "t"}, "1")]},
        {"role": "assistant", "content": "", "tool_calls": [_call("compose_subagent", {"task": "t"}, "2")]},
    ]
    subagent = {
        "0": [
            {"id": "first", "role": "w", "task": "t", "status": "running"},
            {"id": "second", "role": "w", "task": "t", "status": "running"},
        ]
    }
    assert _shape(replay_items(messages, subagent=subagent))[1:] == [("subagent", "first"), ("subagent", "second")]


def test_replay_items_attaches_the_tool_result_to_its_call():
    """A stored transcript keeps the call and its result in separate messages, so replay has to rejoin
    them or a reloaded card loses the output a live one showed."""
    items = replay_items(_CONVERSATION)
    tool = next(item for item in items if item["type"] == "tool")
    assert tool["response"] == "4"


def test_replay_items_omits_the_response_when_no_result_message_exists():
    """Conversations stored before results were replayed have the call but no matching result, and a
    turn cut short mid-dispatch never records one. Those cards render as they always did."""
    messages = [
        {"role": "user", "content": "what's 2+2?"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"type": "function", "function": {"name": "calc", "arguments": {"x": 2}}, "id": "1"}],
        },
    ]
    items = replay_items(messages)
    assert items[-1] == {"type": "tool", "name": "calc", "arguments": {"x": 2}, "response": None, "id": "1"}


def test_replay_items_matches_results_to_calls_by_id_not_position():
    """Concurrent dispatch appends results in completion order, so a positional pairing would hand a
    card the wrong call's output."""
    messages = [
        {"role": "user", "content": "look both up"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"type": "function", "function": {"name": "first", "arguments": {}}, "id": "a"},
                {"type": "function", "function": {"name": "second", "arguments": {}}, "id": "b"},
            ],
        },
        {"role": "tool", "name": "second", "content": "B", "tool_call_id": "b"},
        {"role": "tool", "name": "first", "content": "A", "tool_call_id": "a"},
    ]
    items = replay_items(messages)
    assert [(item["name"], item["response"]) for item in items if item["type"] == "tool"] == [
        ("first", "A"),
        ("second", "B"),
    ]


def test_replay_items_extracts_text_from_content_blocks():
    messages = [{"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image", "url": "x"}]}]
    # This is about text extraction from a content-block list, not the item's full shape, so it
    # checks the type and the extracted text rather than pinning message_index too.
    items = replay_items(messages)
    assert len(items) == 1
    assert items[0]["type"] == "user" and items[0]["text"] == "hi"


def test_replay_items_empty():
    assert replay_items([]) == []


def test_replay_items_continuation_user_turn_renders_loop_marker_with_prompt_and_reason():
    messages = [{"role": "user", "content": "Continue working.", PROVENANCE_KEY: PROVENANCE_CONTINUATION}]
    assert replay_items(messages) == [{"type": "loop", "reason": "continuation", "text": "Continue working."}]


def test_replay_items_final_answer_user_turn_is_labelled_as_the_cap_not_a_nudge():
    """The two injections say opposite things, so one item shape carrying no reason made a reload
    unable to tell them apart even though the stored message always could."""
    messages = [{"role": "user", "content": "Give the final answer.", PROVENANCE_KEY: PROVENANCE_FINAL_ANSWER}]
    assert replay_items(messages) == [{"type": "loop", "reason": "final_answer", "text": "Give the final answer."}]


def test_replay_items_marks_proactive_assistant_turn():
    messages = [{"role": "assistant", "content": "Don't forget lunch.", PROVENANCE_KEY: PROVENANCE_PROACTIVE}]
    assert replay_items(messages) == [{"type": "message", "text": "Don't forget lunch.", "proactive": True}]


async def test_web_channel_send_history_emits_single_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_history(_CONVERSATION)
    assert len(ws.frames) == 1
    assert ws.frames[0]["type"] == "history"
    # This test is about the whole history landing in one frame, not the user item's exact shape,
    # so it checks for the bubble's type and text rather than a full dict (which now also carries
    # a message_index this test has no stake in).
    assert any(item.get("type") == "user" and item.get("text") == "what's 2+2?" for item in ws.frames[0]["items"])


async def test_web_channel_send_history_empty_sends_empty_frame():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_history([])  # sent even when empty, so switching clears the page
    assert ws.frames == [{"type": "history", "items": []}]


def _drain_until(ws, type_):
    """Receive frames until one of the given type, returning that frame."""
    while True:
        frame = ws.receive_json()
        if frame["type"] == type_:
            return frame


def test_ws_sends_history_on_connect(tmp_path):
    from starlette.testclient import TestClient

    from kokua.core.assistant import Assistant

    cfg = _config(tmp_path)

    async def seed():
        seeder = await Assistant.create(cfg, WebChannel(_FakeWS()), client=MockAsyncModelClient(["Hi!"]))
        await seeder._handle(ChannelMessage(text="hello", channel="web"), conversation_id=seeder._active_id)
        seeder._store.close()  # flush TinyDB so a new connection restores it

    asyncio.run(seed())

    app = build_app(cfg, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        frame = _drain_until(ws, "history")  # conversations is sent first, then the restored history

    # Items carry an append-time `ts` (stamped through the model client); assert the rest.
    user_item = next(i for i in frame["items"] if i["type"] == "user")
    message_item = next(i for i in frame["items"] if i["type"] == "message")
    assert user_item["text"] == "hello" and "ts" in user_item
    assert message_item["text"] == "Hi!" and message_item["proactive"] is False and "ts" in message_item


# A tab left open across a restart reconnects and resyncs its data but keeps the script it loaded. The
# page is told the version it was served and, first on every connection, the version served now, and
# reloads on a mismatch (app.js's checkPageVersion, covered end to end in the e2e suite).


def test_the_page_is_served_with_its_own_version(tmp_path):
    from starlette.testclient import TestClient

    from kokua.frontends.web import PAGE_VERSION_PLACEHOLDER, _page_version

    html = TestClient(build_app(_config(tmp_path), client=MockAsyncModelClient([]))).get("/").text
    assert PAGE_VERSION_PLACEHOLDER not in html
    assert f'<meta name="kokua-page-version" content="{_page_version()}" />' in html


def test_the_first_frame_on_a_connection_is_the_page_version(tmp_path):
    from starlette.testclient import TestClient

    from kokua.frontends.web import _page_version

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        assert ws.receive_json() == {"type": "page", "version": _page_version()}


def test_the_page_version_follows_every_asset_the_page_is_built_from(monkeypatch):
    from kokua.frontends import web as web_frontend

    before = web_frontend._page_version()
    for name in [None, *web_frontend._STATIC_ASSETS]:
        with monkeypatch.context() as patch:
            if name is None:
                patch.setattr(web_frontend, "_index_html", lambda: "changed page")
            else:
                original = web_frontend._static_text
                patch.setattr(
                    web_frontend, "_static_text", lambda n, name=name: "changed" if n == name else original(n)
                )
            assert web_frontend._page_version() != before, f"a change to {name or 'index.html'} must change it"
    assert web_frontend._page_version() == before, (
        "and an unchanged page must keep it, so a restart alone reloads nothing"
    )


def test_ws_connect_sends_conversations(tmp_path):
    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until(ws, "conversations")
    assert convs["items"]  # at least the fresh active conversation
    assert any(item.get("active") for item in convs["items"])


def test_ws_sends_the_conversation_list_before_connecting_mcp(tmp_path, monkeypatch):
    """The whole point of the split: the sidebar does not wait on a remote handshake.

    `connect_mcp` blocks here until the test has already read the conversation list off the socket, so
    this can only pass if that frame is sent before the connect is attempted. A `threading.Event` and
    not an `asyncio.Event` because TestClient runs the app in its own thread with its own loop, and
    the frames it has already sent are queued for this one to read.
    """
    from starlette.testclient import TestClient

    from kokua.config import MCPServerConfig
    from kokua.mcp import servers

    gate = threading.Event()

    async def fake_connect(url, **kw):
        # A blocking (not async) wait, so it also blocks the test's own event loop thread until it
        # returns; the conversations read below only ever completes once this call does, whether that
        # is because the test's own `gate.set()` unblocks it or because this timeout elapses on its
        # own. It has to stay comfortably under `_RECEIVE_DEADLINE`, or that read fails on the deadline
        # instead of on a real regression.
        gate.wait(timeout=1)
        return _FakeMCPClient(["remote_tool"]), "none"

    monkeypatch.setattr(servers, "connect_mcp", fake_connect)
    cfg = _config(tmp_path, mcp_servers=[MCPServerConfig(url="https://svc/mcp", name="svc")])
    app = build_app(cfg, client=MockAsyncModelClient([]))

    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until_limit(ws, "conversations")
        assert convs["items"]
        gate.set()
        _drain_until_limit(ws, "ready")


def test_ws_connect_ends_with_ready_after_the_sidebar(tmp_path):
    """`ready` is the marker the page hangs its "still starting" state on, so it has to come last."""
    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    seen = []
    with TestClient(app).websocket_connect("/ws") as ws:
        for _ in range(_FRAME_LIMIT):
            seen.append(_receive_json(ws, "ready")["type"])
            if seen[-1] == "ready":
                break

    assert seen[-1] == "ready"
    assert seen.index("conversations") < seen.index("ready")
    assert seen.index("history") < seen.index("ready")
    assert seen.index("settings") < seen.index("ready")
    assert seen.index("models") < seen.index("ready")
    assert seen.index("tasks") < seen.index("ready")


def test_ws_connect_reports_each_startup_step_before_ready(tmp_path, monkeypatch):
    """The page's starting notice names what startup is waiting on, so each step has to arrive before
    `ready` clears it."""
    from starlette.testclient import TestClient

    from kokua.config import MCPServerConfig

    class _Server:
        async def as_tools(self) -> list:
            return []

        async def aclose(self) -> None:
            return None

    async def connect(url, **_):
        return _Server(), "none"

    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", connect)
    config = _config(
        tmp_path,
        agents={"assistant": AgentConfig(available=["slow"])},
        default_confirm=[],
        default_review=[],
        mcp_servers=[MCPServerConfig(url="http://mcp.invalid", name="slow")],
    )
    app = build_app(config, client=MockAsyncModelClient([]))
    frames = []
    with TestClient(app).websocket_connect("/ws") as ws:
        for _ in range(_FRAME_LIMIT):
            frames.append(_receive_json(ws, "ready"))
            if frames[-1]["type"] == "ready":
                break

    steps = [frame["step"] for frame in frames if frame["type"] == "starting"]
    assert steps == ["connecting to MCP servers: slow", "building the assistant's tools"]
    kinds = [frame["type"] for frame in frames]
    assert kinds.index("starting") < kinds.index("ready")


def test_ws_reports_a_start_failure_to_the_browser_and_closes(tmp_path):
    """A gate naming no real tool is a `start()` error now rather than a `create()` one, and it still
    has to arrive as words: a page whose socket merely closed can say only "Disconnected"."""
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    app = build_app(_config(tmp_path, default_confirm=["execute_pythn"]), client=MockAsyncModelClient([]))
    frames = []
    with TestClient(app).websocket_connect("/ws") as ws:
        try:
            while True:
                frames.append(ws.receive_json())
        except WebSocketDisconnect:
            pass

    texts = [f.get("text", "") for f in frames if f["type"] == "notification"]
    assert any("execute_pythn" in text for text in texts)
    assert not any(f["type"] == "ready" for f in frames)


def test_ws_new_then_select_round_trip(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        # Chat in the first conversation.
        ws.send_text("first message")
        _drain_until(ws, "done")
        # The first message sets the title, which pushes a refreshed list; consume it.
        titled = _drain_until(ws, "conversations")
        assert any(i["title"] == "first message" for i in titled["items"])
        # Start a new conversation; expect a refreshed list with both conversations.
        ws.send_text(json.dumps({"type": "new"}))
        convs = _drain_until(ws, "conversations")
        ids = [i["id"] for i in convs["items"]]
        assert len(ids) == 2
        first_id = next(i["id"] for i in convs["items"] if i["title"] == "first message")
        _drain_until(ws, "history")  # the new conversation's (empty) history
        # Select the first conversation; its history should replay "first message".
        ws.send_text(json.dumps({"type": "select", "id": first_id}))
        hist = _drain_until(ws, "history")
    assert any(item["type"] == "user" and item["text"] == "first message" for item in hist["items"])


def test_ws_delete_active_conversation(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        # Two titled conversations.
        ws.send_text("first message")
        _drain_until(ws, "done")
        _drain_until(ws, "conversations")
        ws.send_text(json.dumps({"type": "new"}))
        _drain_until(ws, "history")
        ws.send_text("second message")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        # Delete the active conversation; the list drops it and history switches to the remaining one.
        ws.send_text(json.dumps({"type": "delete", "id": active_id}))
        after = _drain_until(ws, "conversations")
        hist = _drain_until(ws, "history")
    ids = [i["id"] for i in after["items"]]
    assert active_id not in ids
    assert len(ids) == 1
    assert any(item["type"] == "user" and item["text"] == "first message" for item in hist["items"])


def test_ws_branch_forks_the_conversation_at_a_turn(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("first message")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        # The turn's own position, published once its transcript reached the store.
        saved = _drain_until(ws, "turn_saved")
        assert saved["conversation_id"] == active_id

        ws.send_text(json.dumps({"type": "branch", "id": active_id, "message_index": saved["message_index"]}))
        after = _drain_until(ws, "conversations")
        hist = _drain_until(ws, "history")

    titles = [i["title"] for i in after["items"]]
    assert "Branch of first message" in titles
    assert next(i["title"] for i in after["items"] if i["active"]) == "Branch of first message"
    assert any(item["type"] == "user" and item["text"] == "first message" for item in hist["items"])


def test_ws_branch_at_an_unknown_turn_says_so_and_does_not_switch(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        request = json.dumps({"type": "branch", "id": active_id, "message_index": 42})
        ws.send_text(request)
        message = _drain_until(ws, "message")
        # The failure must be the whole of the reply: no `conversations` or `history` frame is allowed
        # to sneak in before it (which would mean a switch happened despite the error) or after it
        # (which would mean one is still coming). Provoking the identical failure a second time and
        # collecting everything in between is what actually exercises "does not switch", since draining
        # only to the first `message` frame passes whether or not `_sync_view` ran.
        ws.send_text(request)
        seen_types = []
        while True:
            frame = ws.receive_json()
            if frame["type"] == "message":
                break
            seen_types.append(frame["type"])

    assert "branch" in message["text"].lower()
    assert "conversations" not in seen_types and "history" not in seen_types


def test_ws_duplicate_copies_the_conversation_and_leaves_the_view_on_the_original(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("first message")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])

        ws.send_text(json.dumps({"type": "duplicate", "id": active_id}))
        after = _drain_until(ws, "conversations")

    titles = [i["title"] for i in after["items"]]
    assert "Copy of first message" in titles
    assert next(i["id"] for i in after["items"] if i["active"]) == active_id


def test_the_duplicate_control_refreshes_the_sidebar_but_not_the_history(tmp_path):
    """The copy has to appear in the list, but the page is still displaying the original, so a history
    replay would be a redraw of what is already on screen.

    A trailing "get_tasks" control is what makes this a real check, for the reason
    ``test_the_export_control_does_not_refresh_the_sidebar_or_history`` gives at length: one queue and
    one applying task means "tasks" cannot arrive until everything the "duplicate" control queued has
    already been sent.
    """
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        # The rest of the connect-time push: history, settings, tasks, ready, and the collections after it.
        _drain_until(ws, "collections")
        ws.send_text(json.dumps({"type": "duplicate", "id": active_id}))
        ws.send_text(json.dumps({"type": "get_tasks"}))
        frames = []
        while True:
            frame = ws.receive_json()
            frames.append(frame)
            if frame["type"] == "tasks":
                break
    assert [f["type"] for f in frames] == ["conversations", "tasks"]


def test_duplicating_an_unknown_conversation_answers_rather_than_closing_the_socket(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text(json.dumps({"type": "duplicate", "id": "no-such-conversation"}))
        frame = _drain_until(ws, "message")
        # The socket is still live: another control still answers.
        ws.send_text(json.dumps({"type": "get_tasks"}))
        _drain_until(ws, "tasks")
    assert "copy" in frame["text"].lower()


def test_ws_rename_gives_the_conversation_the_typed_title(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("first message")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])

        ws.send_text(json.dumps({"type": "rename", "id": active_id, "title": "Kauai", "replacing": "first message"}))
        after = _drain_until(ws, "conversations")

    assert next(i["title"] for i in after["items"] if i["id"] == active_id) == "Kauai"


def test_the_rename_control_refreshes_the_sidebar_but_not_the_history(tmp_path):
    """A title is not part of the transcript, so replaying the history would redraw what is on screen.

    A trailing "get_tasks" control is what makes this a real check, for the reason
    ``test_the_export_control_does_not_refresh_the_sidebar_or_history`` gives at length.
    """
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        # The rest of the connect-time push: history, settings, tasks, ready, and the collections after it.
        _drain_until(ws, "collections")
        ws.send_text(json.dumps({"type": "rename", "id": active_id, "title": "Kauai", "replacing": ""}))
        ws.send_text(json.dumps({"type": "get_tasks"}))
        frames = []
        while True:
            frame = ws.receive_json()
            frames.append(frame)
            if frame["type"] == "tasks":
                break
    assert [f["type"] for f in frames] == ["conversations", "tasks"]


def test_a_rename_against_a_title_that_moved_is_refused_and_the_sidebar_snaps_back(tmp_path):
    """The page is the only thing holding the typed title until the server answers, so a refused
    rename still has to answer with the list: without it the row would sit showing a title nothing
    stored."""
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("first message")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])

        ws.send_text(json.dumps({"type": "rename", "id": active_id, "title": "Kauai", "replacing": "a stale title"}))
        message = _drain_until(ws, "message")
        after = _drain_until(ws, "conversations")

    assert "renamed" in message["text"].lower()
    assert next(i["title"] for i in after["items"] if i["id"] == active_id) == "first message"


def test_ws_retitle_asks_the_model_and_repaints_the_sidebar_when_it_answers(tmp_path, monkeypatch):
    import json

    from starlette.testclient import TestClient

    async def title(model, transcript, **kwargs):
        return "Kauai snorkelling"

    monkeypatch.setattr("kokua.core.titles.summarize_conversation_title", title)

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("first message")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])

        ws.send_text(json.dumps({"type": "retitle", "id": active_id}))
        after = _drain_until(ws, "conversations")

    assert next(i["title"] for i in after["items"] if i["id"] == active_id) == "Kauai snorkelling"


def test_a_retitle_the_model_declines_leaves_the_socket_live(tmp_path):
    """The suite-wide stub answers None, which is the endpoint-is-down path: no repaint, no error,
    and the next control still answers."""
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        ws.send_text(json.dumps({"type": "retitle", "id": active_id}))
        ws.send_text(json.dumps({"type": "get_tasks"}))
        _drain_until(ws, "tasks")


def test_ws_truncate_deletes_the_turn_and_everything_after_it(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one", "reply two"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("first message")
        _drain_until(ws, "done")
        _drain_until(ws, "conversations")
        first_saved = _drain_until(ws, "turn_saved")
        ws.send_text("second message")
        _drain_until(ws, "done")
        _drain_until(ws, "turn_saved")

        # Delete from the *first* turn, so the assertion cannot pass on a page that simply cleared
        # everything: the conversation must survive with neither turn in it.
        ws.send_text(
            json.dumps(
                {
                    "type": "truncate",
                    "id": first_saved["conversation_id"],
                    "message_index": first_saved["message_index"],
                }
            )
        )
        after = _drain_until(ws, "conversations")
        hist = _drain_until(ws, "history")

    assert [i["id"] for i in after["items"]] == [first_saved["conversation_id"]]
    assert not [item for item in hist["items"] if item["type"] == "user"]
    # Emptied, so it reads as a fresh conversation rather than one named after a turn that is gone.
    assert after["items"][0]["title"] == "New conversation"


def test_ws_truncate_keeps_the_turns_before_the_one_it_deletes(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one", "reply two"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("first message")
        _drain_until(ws, "done")
        _drain_until(ws, "conversations")
        _drain_until(ws, "turn_saved")
        ws.send_text("second message")
        _drain_until(ws, "done")
        second_saved = _drain_until(ws, "turn_saved")

        ws.send_text(
            json.dumps(
                {
                    "type": "truncate",
                    "id": second_saved["conversation_id"],
                    "message_index": second_saved["message_index"],
                }
            )
        )
        _drain_until(ws, "conversations")
        hist = _drain_until(ws, "history")

    texts = [item["text"] for item in hist["items"] if item["type"] == "user"]
    assert texts == ["first message"]


def test_ws_truncate_at_an_unknown_turn_says_so_and_changes_nothing(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        # The rest of the connect-time push, through the collections sent after `ready`, so it cannot land
        # among the frames this test collects.
        _drain_until(ws, "collections")
        request = json.dumps({"type": "truncate", "id": active_id, "message_index": 42})
        # Sent twice, and everything between the two replies is collected: draining only to the first
        # `message` frame would pass whether or not a `_sync_view` followed it, which is the half that
        # says "changed nothing".
        ws.send_text(request)
        _drain_until(ws, "message")
        ws.send_text(request)
        seen_types = []
        while True:
            frame = ws.receive_json()
            seen_types.append(frame["type"])
            if frame["type"] == "message":
                break

    assert seen_types == ["message"]


def test_ws_truncate_in_a_conversation_that_is_gone_says_so_and_changes_nothing(tmp_path):
    """A distinct sentence from the unknown-turn one, and no repaint behind it.

    A resync here would be the front end agreeing that something changed, when the deletion never
    happened. Proved the same way as the unknown-turn case: two identical requests, with everything
    between the two replies collected.
    """
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        # The rest of the connect-time push, through the collections sent after `ready`, so it cannot land
        # among the frames this test collects.
        _drain_until(ws, "collections")
        request = json.dumps({"type": "truncate", "id": "deadbeefdeadbeef", "message_index": 1})
        ws.send_text(request)
        refusal = _drain_until(ws, "message")
        ws.send_text(request)
        seen_types = []
        while True:
            frame = ws.receive_json()
            seen_types.append(frame["type"])
            if frame["type"] == "message":
                break

    assert "gone" in refusal["text"].lower()
    assert seen_types == ["message"]


def test_ws_retry_resends_the_turn_and_drops_the_turns_after_it(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one", "reply two"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until_limit(ws, "conversations")
        ws.send_text("first message")
        _drain_until_limit(ws, "done")
        first_saved = _drain_until_limit(ws, "turn_saved")
        ws.send_text("second message")
        _drain_until_limit(ws, "done")
        _drain_until_limit(ws, "turn_saved")

        conversation_id = first_saved["conversation_id"]
        ws.send_text(
            json.dumps(
                {
                    "type": "retry",
                    "id": conversation_id,
                    "message_index": first_saved["message_index"],
                    "token": "t-9",
                }
            )
        )
        # The repaint carries the resent message as the catch-up record's bubble, with its token.
        repaint = _drain_until_limit(ws, "history")
        retried_saved = _drain_until_limit(ws, "turn_saved")
        ws.send_text(json.dumps({"type": "select", "id": conversation_id}))
        stored = _drain_until_limit(ws, "history")

    assert [(i["text"], i.get("token")) for i in repaint["items"] if i["type"] == "user"] == [("first message", "t-9")]
    assert (retried_saved["token"], retried_saved["message_index"]) == ("t-9", first_saved["message_index"])
    assert [i["text"] for i in stored["items"] if i["type"] == "user"] == ["first message"]


def test_ws_retry_at_an_unknown_turn_says_so_and_changes_nothing(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["reply one"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until_limit(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        # The rest of the connect-time push, through the collections sent after `ready`, so it cannot land
        # among the frames this test collects.
        _drain_until_limit(ws, "collections")
        request = json.dumps({"type": "retry", "id": active_id, "message_index": 42, "token": "t-1"})
        # Sent twice, with everything between the two replies collected, so a repaint behind the first
        # refusal (the front end agreeing something changed) would show up.
        ws.send_text(request)
        refusal = _drain_until_limit(ws, "message")
        ws.send_text(request)
        seen_types = []
        while True:
            frame = ws.receive_json()
            seen_types.append(frame["type"])
            if frame["type"] == "message":
                break

    assert refusal["text"] == "That turn isn't in the saved conversation, so there was nothing to retry."
    assert seen_types == ["message"]


def test_ws_retry_of_a_workflow_no_longer_offered_says_so(tmp_path, monkeypatch):
    """The core's refusal is what `test_retry_turn_refuses_a_workflow_no_longer_offered_and_deletes_nothing`
    pins; this pins the sentence the page shows for it, naming the command."""
    import json

    from starlette.testclient import TestClient

    from kokua.core.assistant import Assistant, WorkflowUnavailable

    async def refuse(self, conversation_id, message_index, *, token=None):
        raise WorkflowUnavailable("plan")

    monkeypatch.setattr(Assistant, "retry_turn", refuse)
    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until_limit(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        ws.send_text(json.dumps({"type": "retry", "id": active_id, "message_index": 1}))
        refusal = _drain_until_limit(ws, "message")

    assert refusal["text"] == (
        "That turn ran through /plan, which this assistant no longer offers, so nothing was retried."
    )


@pytest.mark.parametrize(
    ("error", "reply"),
    [
        ("images", "That turn's images are no longer on disk, so nothing was retried."),
        (
            "model",
            "That turn was deleted, but it could not be sent again because the model client could not be "
            "built. Check the model in your config.toml, then send the message again.",
        ),
    ],
)
def test_ws_retry_reports_the_other_refusals(tmp_path, monkeypatch, error, reply):
    import json

    from starlette.testclient import TestClient

    from kokua.core.assistant import Assistant, ImagesUnavailable, ModelClientError

    async def refuse(self, conversation_id, message_index, *, token=None):
        raise ImagesUnavailable() if error == "images" else ModelClientError("no model")

    monkeypatch.setattr(Assistant, "retry_turn", refuse)
    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until_limit(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        ws.send_text(json.dumps({"type": "retry", "id": active_id, "message_index": 1}))
        refusal = _drain_until_limit(ws, "message")

    assert refusal["text"] == reply


@pytest.mark.parametrize(("stopped", "replies"), [(True, []), (False, ["That background task had already ended."])])
def test_the_web_front_end_routes_a_stop_background_control(tmp_path, monkeypatch, stopped, replies):
    """The card's Stop control names its worker by handle; nothing is repainted, since the worker's own outcome
    is what reports the stop."""
    import json

    from starlette.testclient import TestClient

    from kokua.core.assistant import Assistant

    asked = []

    def stop_background(self, handle, conversation_id=None):
        asked.append((handle, conversation_id))
        return stopped

    monkeypatch.setattr(Assistant, "stop_background", stop_background)
    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until_limit(ws, "collections")
        ws.send_text(json.dumps({"type": "stop_background", "handle": "bg-3", "id": "c1"}))
        # A second control whose reply is known, so everything the first one sent is collected before it.
        ws.send_text(json.dumps({"type": "retry", "id": "nope", "message_index": 42}))
        seen = []
        while True:
            frame = ws.receive_json()
            seen.append(frame)
            if frame["type"] == "message" and "retry" in frame["text"]:
                break

    # The card's conversation rides along, so a Stop can never reach another conversation's worker.
    assert asked == [("bg-3", "c1")]
    assert [frame["text"] for frame in seen[:-1] if frame["type"] == "message"] == replies
    assert "history" not in [frame["type"] for frame in seen]


@pytest.mark.parametrize(
    ("control", "outcome"),
    [
        ({"type": "settings", "values": {}}, "those settings were not applied"),
        ({"type": "rename", "title": "New", "replacing": ""}, "that conversation was not renamed"),
        ({"type": "retitle"}, "no new title was written"),
        ({"type": "task", "action": "run", "name": "anything"}, "that task was not run"),
        ({"type": "delete"}, "that conversation was not deleted"),
        ({"type": "delete_task_with_conversations", "name": "anything"}, "nothing was deleted"),
        ({"type": "truncate", "message_index": 0}, "nothing was deleted"),
        ({"type": "retry", "message_index": 0}, "nothing was retried"),
    ],
)
def test_ws_controls_refused_while_a_lifecycle_request_is_pending_say_so(tmp_path, monkeypatch, control, outcome):
    """Each control that would queue behind a reload's drain is answered at once instead, so the socket
    keeps being read: the next control still gets its reply."""
    import json

    from starlette.testclient import TestClient

    from kokua.core.lifecycle import Action, LifecyclePending
    from kokua.core.lifecycle_runner import LifecycleRunner

    def refuse(self):
        raise LifecyclePending(Action.RELOAD)

    monkeypatch.setattr(LifecycleRunner, "refuse_while_pending", refuse)
    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until_limit(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        ws.send_text(json.dumps({"id": active_id, **control}))
        refusal = _drain_until_limit(ws, "message")
        ws.send_text(json.dumps({"type": "get_settings"}))
        _drain_until_limit(ws, "settings")

    assert refusal["text"] == f"A reload is pending, so {outcome}. Try again once the reload is done."


def test_ws_sends_settings_on_connect(tmp_path):
    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        frame = _drain_until(ws, "settings")
    assert "planning.plan_review" in frame["values"] and "planning.show_reasoning" in frame["values"]


def test_ws_get_and_apply_settings(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "settings")  # the connect-time push
        ws.send_text(json.dumps({"type": "get_settings"}))
        _drain_until(ws, "settings")
        # Apply a change to a contributed setting.
        ws.send_text(json.dumps({"type": "settings", "values": {"planning.plan_review": True}}))
        echoed = _drain_until(ws, "settings")
    assert echoed["values"]["planning.plan_review"] is True


def _seed_task(config, name="brief", enabled=True):
    from kokua.config import store

    store.write_task(
        config.config_path,
        name,
        {
            "name": name,
            "prompt": "summarize inbox",
            "schedule": {"type": "interval", "seconds": 3600},
            "max_conversations": 2,
            "created_at": "2026-08-01T00:00:00",
            "enabled": enabled,
        },
    )


def test_ws_sends_tasks_on_connect(tmp_path):
    """The sidebar section is populated without the page having to ask, mirroring the settings push."""
    from starlette.testclient import TestClient

    config = _config(tmp_path)
    _seed_task(config)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        frame = _drain_until(ws, "tasks")
    assert [item["name"] for item in frame["items"]] == ["brief"]
    assert frame["items"][0]["name"] == "brief" and frame["items"][0]["enabled"] is True
    # The wire shape the sidebar reads: a task's retention cap, and no dead conversation key.
    assert frame["items"][0]["max_conversations"] == 2 and "session_id" not in frame["items"][0]


def test_ws_get_tasks_returns_the_registry(tmp_path):
    import json

    from starlette.testclient import TestClient

    config = _config(tmp_path)
    _seed_task(config)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "tasks")  # the connect-time push
        ws.send_text(json.dumps({"type": "get_tasks"}))
        frame = _drain_until(ws, "tasks")
    assert [item["name"] for item in frame["items"]] == ["brief"]


def test_ws_get_tasks_reports_a_broken_config_without_dropping_the_connection(tmp_path):
    """list_tasks raises rather than reading an empty list from an unparseable config.toml, so a
    mid-session hand-edit must reach the browser as a message, not close the socket out from under it."""
    import json

    from starlette.testclient import TestClient

    config = _config(tmp_path)
    _seed_task(config)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "tasks")  # the connect-time push, while config.toml still parses
        # An unclosed table header is the same kind of slip a hand-edit could leave mid-session.
        config.config_path.write_text("[scheduling.task.x\nprompt = 'p'\n", encoding="utf-8")
        ws.send_text(json.dumps({"type": "get_tasks"}))
        message = _drain_until(ws, "message")
        assert "could not" in message["text"].lower()
        # The connection survives: an unrelated control still gets its normal answer afterward.
        ws.send_text(json.dumps({"type": "get_settings"}))
        _drain_until(ws, "settings")


def test_ws_sends_collections_after_ready(tmp_path):
    """After `ready`, so a large or slow folder never holds the page in its starting state."""
    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    seen = []
    with TestClient(app).websocket_connect("/ws") as ws:
        for _ in range(_FRAME_LIMIT):
            frame = _receive_json(ws, "collections")
            seen.append(frame["type"])
            if frame["type"] == "collections":
                break
    assert "ready" in seen and seen.index("ready") < seen.index("collections")
    assert frame["items"][0]["name"] == "kokua"


def test_ws_get_collections_returns_a_fresh_list(tmp_path):
    import json

    from starlette.testclient import TestClient

    config = _config(tmp_path)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        before = _drain_until_limit(ws, "collections")["items"][0]["documents"]
        config.documents_path.mkdir(parents=True, exist_ok=True)
        (config.documents_path / "new.md").write_text("fresh", encoding="utf-8")
        ws.send_text(json.dumps({"type": "get_collections"}))
        after = _drain_until_limit(ws, "collections")["items"][0]["documents"]
    assert after == before + 1


def test_ws_get_collections_failure_keeps_the_connection(tmp_path, monkeypatch):
    import json

    from starlette.testclient import TestClient

    from kokua.core.assistant import Assistant

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until_limit(ws, "collections")

        async def broken(self):
            raise RuntimeError("walk failed")

        monkeypatch.setattr(Assistant, "list_collections", broken)
        ws.send_text(json.dumps({"type": "get_collections"}))
        message = _drain_until_limit(ws, "message")
        assert "could not" in message["text"].lower()
        ws.send_text(json.dumps({"type": "get_tasks"}))
        _drain_until_limit(ws, "tasks")


def _hang_listing(monkeypatch) -> None:
    """Make every collection walk hang, as one over a stale network mount would."""
    from kokua.core.assistant import Assistant

    async def hang(self):
        await asyncio.sleep(3600)

    monkeypatch.setattr(Assistant, "list_collections", hang)


def test_a_hung_collection_walk_on_connect_does_not_hold_up_the_connection(tmp_path, monkeypatch):
    """The page shows itself ready before the walk, so the controls it then sends have to be answered."""
    import json

    from starlette.testclient import TestClient

    _hang_listing(monkeypatch)
    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until_limit(ws, "ready")
        ws.send_text(json.dumps({"type": "get_tasks"}))
        _drain_until_limit(ws, "tasks")


def test_a_hung_collection_refresh_does_not_hold_up_the_frames_behind_it(tmp_path, monkeypatch):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until_limit(ws, "collections")
        _hang_listing(monkeypatch)
        ws.send_text(json.dumps({"type": "get_collections"}))
        ws.send_text(json.dumps({"type": "get_tasks"}))
        _drain_until_limit(ws, "tasks")


def test_ws_task_disable_applies_and_echoes_fresh_tasks(tmp_path):
    import json

    from kokua.config import store
    from starlette.testclient import TestClient

    config = _config(tmp_path)
    _seed_task(config)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "tasks")
        ws.send_text(json.dumps({"type": "task", "action": "disable", "name": "brief"}))
        echoed = _drain_until(ws, "tasks")
    assert echoed["items"][0]["enabled"] is False
    assert store.load_tasks(config.config_path)[0]["enabled"] is False


def test_ws_task_delete_removes_the_record(tmp_path):
    import json

    from kokua.config import store
    from starlette.testclient import TestClient

    config = _config(tmp_path)
    _seed_task(config)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "tasks")
        ws.send_text(json.dumps({"type": "task", "action": "delete", "name": "brief"}))
        echoed = _drain_until(ws, "tasks")
    assert echoed["items"] == []
    assert store.load_tasks(config.config_path) == []


def test_ws_task_rejects_unknown_action_without_touching_the_registry(tmp_path):
    import json

    from kokua.config import store
    from starlette.testclient import TestClient

    config = _config(tmp_path)
    _seed_task(config)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "tasks")
        ws.send_text(json.dumps({"type": "task", "action": "drop_table", "name": "brief"}))
        message = _drain_until(ws, "message")
    assert "could not" in message["text"].lower()
    assert store.load_tasks(config.config_path)[0].get("enabled", True) is True


def test_a_task_control_frame_addresses_the_task_by_name(tmp_path):
    import json

    from kokua.config import store
    from starlette.testclient import TestClient

    config = _config(tmp_path)
    _seed_task(config, name="hourly")
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "tasks")
        ws.send_text(json.dumps({"type": "task", "action": "disable", "name": "hourly"}))
        _drain_until(ws, "tasks")
    assert store.load_tasks(config.config_path)[0]["enabled"] is False


async def test_the_task_frame_carries_names_not_ids(tmp_path):
    from kokua.core.assistant import Assistant

    config = _config(tmp_path)
    _seed_task(config, name="hourly")
    assistant = await Assistant.create(config, WebChannel(_FakeWS()), client=MockAsyncModelClient([]))
    items = assistant.list_tasks()
    assert items[0]["name"] == "hourly"
    assert "id" not in items[0]


def test_ws_conversations_carry_their_task_id(tmp_path):
    """The page nests a task's conversations under it, so the sidebar payload has to say which task
    minted each conversation."""
    from starlette.testclient import TestClient

    config = _config(tmp_path)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        frame = _drain_until(ws, "conversations")
    assert all("task_id" in item for item in frame["items"])


def test_ws_reports_model_client_error_and_releases_busy(tmp_path, monkeypatch, capsys):
    import kokua.core.assistant as assistant_mod
    from starlette.testclient import TestClient

    def boom(*args, **kwargs):
        raise ValueError("No model specified and no default could be resolved.")

    # client=None makes each connection build its own via Assistant.create, so it hits aio.client.
    monkeypatch.setattr(assistant_mod.aio, "client", boom)
    app = build_app(_config(tmp_path))

    def first_message(ws):
        while True:
            frame = ws.receive_json()
            if frame["type"] == "notification":
                return frame["text"]

    with TestClient(app).websocket_connect("/ws") as ws:
        text = first_message(ws)
    assert "no default could be resolved" in text
    # On the terminal too: the file log is the `kokua` logger's only handler, so without this the
    # person who launched the server is told nothing until a page is open.
    assert "ERROR:    No model specified and no default could be resolved." in capsys.readouterr().err

    # The busy guard was released on the failed build, so a second connection is not refused; it
    # reaches the build path again rather than being told the assistant is busy in another tab.
    with TestClient(app).websocket_connect("/ws") as ws:
        text = first_message(ws)
    assert "no default could be resolved" in text


def test_ws_reports_config_error_and_releases_busy(tmp_path, monkeypatch, capsys):
    """A config.toml that stopped resolving (a toolset renamed out from under an [agents.*] table)
    reaches the browser as its own message.

    Only ModelClientError used to be caught here, so a ConfigError escaped into Starlette: the socket
    closed with no frame, leaving the page able to say nothing but "Disconnected.", and the busy guard
    it left set made every reload afterwards claim the assistant was busy in another tab.
    """
    import kokua.frontends.web as web_mod
    from starlette.testclient import TestClient

    from kokua.config import ConfigError

    async def boom(*args, **kwargs):
        raise ConfigError("agent 'report-writer' declares unknown toolset 'pdf'.")

    monkeypatch.setattr(web_mod.Assistant, "create", boom)
    app = build_app(_config(tmp_path))

    def first_message(ws):
        while True:
            frame = ws.receive_json()
            if frame["type"] == "notification":
                return frame["text"]

    with TestClient(app).websocket_connect("/ws") as ws:
        text = first_message(ws)
    assert "unknown toolset 'pdf'" in text
    assert "ERROR:    agent 'report-writer' declares unknown toolset 'pdf'." in capsys.readouterr().err

    with TestClient(app).websocket_connect("/ws") as ws:
        text = first_message(ws)
    assert "unknown toolset 'pdf'" in text


def test_ws_releases_busy_when_the_build_fails_unexpectedly(tmp_path, monkeypatch):
    """Any failure before the serve loop releases the guard, not just the two it can name.

    The guard is set before the assistant is built but was released only by the serve loop's own
    `finally`, so an exception in between leaked it and every later connection was refused as busy --
    a wrong diagnosis of a fault that had nothing to do with another tab.
    """
    import kokua.frontends.web as web_mod
    from starlette.testclient import TestClient

    async def boom(*args, **kwargs):
        raise RuntimeError("something unforeseen")

    monkeypatch.setattr(web_mod.Assistant, "create", boom)
    app = build_app(_config(tmp_path))
    client = TestClient(app)

    for _ in range(2):
        with pytest.raises(RuntimeError):
            with client.websocket_connect("/ws"):
                pass


def test_build_app_rejects_agents_that_cannot_resolve(tmp_path):
    """The web front end builds its assistant per connection, so a broken [agents.*] table would
    otherwise be reported only by a WebSocket that closes: `kokua --frontend web` would sit there
    serving a page and refusing every connection it made. Validating the agents while building the app
    puts the message on the terminal at startup, which is where the CLI front end already reports it.
    """
    from kokua.config import ConfigError

    agents = example_agents()
    agents["assistant"].available = ["memory", "pdf"]
    with pytest.raises(ConfigError, match="pdf"):
        build_app(_config(tmp_path, agents=agents))


def test_ws_new_conversation_reports_model_client_error_without_dropping_connection(tmp_path):
    import json

    from starlette.testclient import TestClient

    from kokua.core.assistant import ModelClientError

    calls = {"n": 0}

    def factory(conversation_id):
        calls["n"] += 1
        if calls["n"] > 1:  # the initial conversation builds fine; a later one fails
            raise ModelClientError("model no longer available")
        return MockAsyncModelClient([])

    app = build_app(_config(tmp_path), client_factory=factory)

    def first_message(ws):
        while True:
            frame = ws.receive_json()
            if frame["type"] == "message":
                return frame["text"]

    # Before the fix, this raised ModelClientError out of pump(), which tore down the websocket via
    # the enclosing TaskGroup; the exception surfaced when the `with` block below was exited.
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text(json.dumps({"type": "new"}))
        text = first_message(ws)
    assert "could not be created" in text


def test_ws_select_conversation_reports_model_client_error_without_dropping_connection(tmp_path):
    import json

    from starlette.testclient import TestClient

    from kokua.core.assistant import ModelClientError

    calls = {"n": 0}

    def factory(conversation_id):
        calls["n"] += 1
        if calls["n"] > 1:  # the initial conversation builds fine; the second (selected) one fails
            raise ModelClientError("model no longer available")
        return MockAsyncModelClient([])

    app = build_app(_config(tmp_path), client_factory=factory)

    def first_message(ws):
        while True:
            frame = ws.receive_json()
            if frame["type"] == "message":
                return frame["text"]

    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text(json.dumps({"type": "select", "id": "does-not-exist-yet"}))
        text = first_message(ws)
    assert "could not be opened" in text


def test_ws_delete_conversation_reports_model_client_error_without_dropping_connection(tmp_path):
    import json

    from starlette.testclient import TestClient

    from kokua.core.assistant import ModelClientError

    calls = {"n": 0}

    def factory(conversation_id):
        calls["n"] += 1
        # The initial conversation builds fine; deleting it forces a fresh replacement conversation,
        # whose build fails.
        if calls["n"] > 1:
            raise ModelClientError("model no longer available")
        return MockAsyncModelClient([])

    app = build_app(_config(tmp_path), client_factory=factory)

    def first_message(ws):
        while True:
            frame = ws.receive_json()
            if frame["type"] == "message":
                return frame["text"]

    with TestClient(app).websocket_connect("/ws") as ws:
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        ws.send_text(json.dumps({"type": "delete", "id": active_id}))
        text = first_message(ws)
    assert "could not be deleted" in text


def test_download_route_serves_documents(tmp_path):
    from starlette.testclient import TestClient

    cfg = _config(tmp_path)
    cfg.downloads_path.mkdir(parents=True, exist_ok=True)
    (cfg.downloads_path / "report.pdf").write_bytes(b"%PDF-1.4 fake")
    client = TestClient(build_app(cfg, client=MockAsyncModelClient([])))

    resp = client.get("/download/report.pdf")
    assert resp.status_code == 200
    assert resp.content == b"%PDF-1.4 fake"
    assert "application/pdf" in resp.headers["content-type"]

    assert client.get("/download/missing.pdf").status_code == 404  # no such file
    # A nested path can't match the single-segment {name} route, so nothing outside the folder is reachable.
    assert client.get("/download/sub/evil.pdf").status_code == 404


def test_ws_plan_autonomous_emits_plan_then_answer(tmp_path):
    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient(["THE PLAN", "THE ANSWER"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text("/plan do the thing")
        plan = _drain_until(ws, "plan")
        frames = []
        while True:
            f = ws.receive_json()
            frames.append(f)
            if f["type"] == "done":
                break
    assert plan["text"] == "THE PLAN"
    assert {"type": "token", "text": "THE ANSWER"} in frames


def test_ws_plan_review_approve_then_executes(tmp_path):
    from starlette.testclient import TestClient

    app = build_app(
        _config(tmp_path, toolset_settings=planning_settings(plan_review=True)),
        client=MockAsyncModelClient(["THE PLAN", "THE ANSWER"]),
    )
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text("/plan do X")
        assert _drain_until(ws, "plan")["text"] == "THE PLAN"
        assert _drain_until(ws, "plan_review")["plan"] == "THE PLAN"  # paused for review
        ws.send_text("approve")
        frames = []
        while True:
            f = ws.receive_json()
            frames.append(f)
            if f["type"] == "done":
                break
    assert {"type": "token", "text": "THE ANSWER"} in frames


def test_ws_plan_review_reject_skips_execution(tmp_path):
    from starlette.testclient import TestClient

    # Only the plan response is queued; if execution ran it would raise (index error), so a clean
    # "(plan rejected)" message proves execution was skipped.
    app = build_app(
        _config(tmp_path, toolset_settings=planning_settings(plan_review=True)),
        client=MockAsyncModelClient(["THE PLAN"]),
    )
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text("/plan do X")
        _drain_until(ws, "plan_review")
        ws.send_text("reject")
        msg = _drain_until(ws, "message")
    assert "rejected" in msg["text"]


def test_ws_plan_review_agent_surfaces_critique_to_human(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from kokua.workflows.critics import Verdict

    async def reject(*a, **k):
        return Verdict(approved=False, issues=["needs a verification step"])

    monkeypatch.setattr("kokua.workflows.planning.critics.review_plan", reject)
    app = build_app(
        _config(
            tmp_path, toolset_settings=planning_settings(plan_review=True, plan_review_agent=True, review_rounds=0)
        ),
        client=MockAsyncModelClient(["THE PLAN"]),
    )
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text("/plan do X")
        frame = _drain_until(ws, "plan_review")
        ws.send_text("reject")
        _drain_until(ws, "message")
    assert frame["critique"] and "verification" in frame["critique"]


def test_ws_subagent_frames_live_and_replayed(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from kokua.workflows.critics import Verdict

    async def reject(*a, **k):
        return Verdict(approved=False, issues=["needs a verification step"])

    monkeypatch.setattr("kokua.workflows.planning.critics.review_plan", reject)
    # review_rounds=0 -> one plan review (rejected), then proceed autonomously and execute.
    app = build_app(
        _config(tmp_path, toolset_settings=planning_settings(plan_review_agent=True, review_rounds=0)),
        client=MockAsyncModelClient(["THE PLAN", "THE ANSWER"]),
    )
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text("/plan do X")
        running = _drain_until(ws, "subagent")
        assert running["status"] == "running" and running["role"] == "Plan reviewer"
        verdict = _drain_until(ws, "subagent")
        assert verdict["status"] == "rejected" and "verification" in verdict["issues"][0]
        _drain_until(ws, "done")

    # A fresh connection replays the recorded reviewer card from history.
    with TestClient(app).websocket_connect("/ws") as ws:
        hist = _drain_until(ws, "history")
    subs = [i for i in hist["items"] if i["type"] == "subagent"]
    assert subs and subs[0]["status"] == "rejected"


def test_ws_slash_plan_triggers_planning(tmp_path):
    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient(["THE PLAN", "THE ANSWER"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text("/plan do X")
        assert _drain_until(ws, "plan")["text"] == "THE PLAN"  # the per-request /plan drafts a plan


# --- Concurrent conversations: active-conversation sync + working indicator ------------------


async def test_assistant_active_id_and_turn_running_accessors(tmp_path):
    from kokua.core.assistant import Assistant

    assistant = await Assistant.create(_config(tmp_path), WebChannel(_FakeWS()), client=MockAsyncModelClient([]))
    assert assistant.active_id == assistant._active_id
    assert assistant.turn_running(assistant.active_id) is False
    assert assistant.turn_running("no-such-conversation") is False


async def test_select_sets_active_conversation_and_streams_from_now(tmp_path):
    # After selecting a conversation, the channel's active_conversation_id matches, so its turn streams
    # (Assistant._sync_channel_active_id, exercised here directly rather than through the pump).
    from kokua.core.assistant import Assistant

    channel = WebChannel(_FakeWS())
    assistant = await Assistant.create(_config(tmp_path), channel, client_factory=lambda cid: MockAsyncModelClient([]))
    first_id = assistant.active_id
    await assistant.new_conversation()
    assert channel.active_conversation_id == assistant.active_id != first_id

    await assistant.select_conversation(first_id)
    assert channel.active_conversation_id == assistant.active_id == first_id


async def test_sync_view_sets_active_conversation_id_and_refreshes_state_without_running_turn(tmp_path):
    from kokua.core.assistant import Assistant
    from kokua.frontends.web import _sync_view

    ws = _FakeWS()
    channel = WebChannel(ws)
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))

    await _sync_view(channel, assistant)

    assert channel.active_conversation_id == assistant.active_id
    types = [f["type"] for f in ws.frames]
    assert "conversations" in types and "history" in types
    assert "working" not in types  # nothing is running, so no working indicator


async def test_switch_into_running_conversation_sends_working_indicator(tmp_path):
    # Selecting (or connecting into) a conversation that has an in-flight turn emits a "working" frame,
    # so the page shows the turn is still going rather than looking idle.
    from aimu.aio import RunHandle
    from kokua.core.assistant import Assistant
    from kokua.frontends.web import _sync_view
    from kokua.core.turn_registry import TurnInfo

    ws = _FakeWS()
    channel = WebChannel(ws)
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))

    async def forever():
        await asyncio.Event().wait()

    handle = RunHandle.start(forever())
    started = time.monotonic() - 30  # a turn already half a minute old when the view switches into it
    assistant._tracker.add(assistant.active_id, TurnInfo(handle=handle, started=started, preview="p"))
    try:
        await _sync_view(channel, assistant)
    finally:
        handle.cancel()
        await asyncio.gather(handle.task, return_exceptions=True)

    working = [f for f in ws.frames if f.get("type") == "working"]
    assert [f["active"] for f in working] == [True]
    # The page counts up from this rather than from the moment of the switch, so a turn already
    # running for a while does not read as one that just started.
    assert working[0]["elapsed"] >= 30


# --- Server round-trip via Starlette TestClient ----------------------------------------------


def test_ws_round_trip(tmp_path):
    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient(["Hello there."]))
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text("hi")
        frames = []
        while True:
            frame = ws.receive_json()
            frames.append(frame)
            if frame["type"] == "done":
                break
    assert {"type": "token", "text": "Hello there."} in frames
    assert frames[-1] == {"type": "done"}


def test_ws_input_frame_thinking_reaches_the_stored_turn(tmp_path):
    """The one seam no unit test reaches on its own: `_parse_input` and `feed_input` are each tested in
    isolation, and the core seam is tested against a hand-built `ChannelMessage`, but nothing joins
    them end to end. A mis-wire in `frontends/web.py`'s `pump` (the line that calls
    `feed_input(text, paths, thinking=thinking)`) would pass every one of those tests and still lose
    the effort on the wire, so this drives a real `{"type": "input", ...}` frame over the socket and
    checks what actually landed in the conversation's stored provenance."""
    import json

    from aimu.sessions import TinyDBSessionStore
    from starlette.testclient import TestClient

    cfg = _config(tmp_path)
    app = build_app(cfg, client=MockAsyncModelClient(["Hello there."]))
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "input", "text": "hi", "thinking": "high"}))
        while True:
            frame = ws.receive_json()
            if frame["type"] == "done":
                break

    store = TinyDBSessionStore(str(cfg.sessions_path))
    (key,) = store.list_keys()
    session = store.get(key)
    assert "high" in session.metadata["thinking"].values()


def test_ws_input_frame_token_rides_back_on_the_turns_own_frame(tmp_path):
    """The whole round trip over a real socket, which no unit test above reaches: the page mints a
    token, the turn made of that message echoes it, and the page matches the two. A mis-wire anywhere
    between `_parse_input` and `_persist` passes every piece-wise test and still leaves the page
    guessing which turn its bubble became."""
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient(["Hello there."]))
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "input", "text": "hi", "token": "b1"}))
        saved = _drain_until(ws, "turn_saved")

    assert saved["token"] == "b1"


def test_index_route_serves_html(tmp_path):
    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    resp = TestClient(app).get("/")
    assert resp.status_code == 200
    assert "<html" in resp.text.lower()


def test_vendored_js_served(tmp_path):
    from starlette.testclient import TestClient

    client = TestClient(build_app(_config(tmp_path), client=MockAsyncModelClient([])))
    for name, marker in [("marked.min.js", "marked"), ("purify.min.js", "DOMPurify")]:
        resp = client.get("/" + name)
        assert resp.status_code == 200
        assert "javascript" in resp.headers["content-type"]
        assert marker in resp.text  # the library's own name appears in its source/header
    assert client.get("/nope.js").status_code == 404


def test_vendored_katex_js_css_and_fonts_served(tmp_path):
    import re

    from starlette.testclient import TestClient

    client = TestClient(build_app(_config(tmp_path), client=MockAsyncModelClient([])))

    js = client.get("/katex.min.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert client.get("/auto-render.min.js").status_code == 200

    css = client.get("/katex.min.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")

    # Every woff2 the CSS references must resolve from the /fonts/ route as a real woff2 file.
    fonts = sorted(set(re.findall(r"fonts/(KaTeX_[A-Za-z0-9-]+\.woff2)", css.text)))
    assert fonts, "expected the KaTeX CSS to reference woff2 fonts"
    for name in fonts:
        resp = client.get(f"/fonts/{name}")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "font/woff2"
        assert resp.content[:4] == b"wOF2"  # woff2 magic bytes

    # The allowlist rejects anything that is not a vendored KaTeX font.
    assert client.get("/fonts/evil.woff2").status_code == 404
    assert client.get("/fonts/KaTeX_Main-Regular.ttf").status_code == 404


def test_page_css_and_js_served(tmp_path):
    """The page's own stylesheet and script are separate files, so they must serve like the vendored
    ones do. The index references them by relative URL; a 404 here is a page with no styling."""
    from starlette.testclient import TestClient

    client = TestClient(build_app(_config(tmp_path), client=MockAsyncModelClient([])))

    css = client.get("/app.css")
    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    assert "--fg" in css.text  # the token layer the whole sheet is built on

    js = client.get("/app.js")
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]
    assert "WebSocket" in js.text

    index = client.get("/").text
    assert 'href="app.css"' in index
    assert 'src="app.js"' in index


def test_the_tab_icon_is_served_and_matches_the_brand_asset(tmp_path):
    from starlette.testclient import TestClient

    client = TestClient(build_app(_config(tmp_path), client=MockAsyncModelClient([])))

    icon = client.get("/favicon.svg")
    assert icon.status_code == 200
    assert icon.headers["content-type"].startswith("image/svg+xml")
    assert 'href="favicon.svg"' in client.get("/").text

    brand_asset = Path(__file__).parents[2] / "docs/assets/kokua-favicon.svg"
    assert icon.text == brand_asset.read_text(encoding="utf-8"), "the packaged copy has drifted from docs/assets"


async def test_a_second_answer_after_a_phase_replays_as_its_own_bubble():
    """A verbose planned turn closes the answer at each phase, so a second one is a second bubble --
    including when both hold the same text, where floating the open one by equality would move the
    wrong item."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "other"
    channel.begin_catch_up("running", "plan it")

    token = streaming_conversation.set("running")
    try:
        await channel.send_frame({"type": "token", "text": "same"})
        await channel.send_frame({"type": "phase", "label": "Reviewer", "detail": ""})
        await channel.send_frame({"type": "token", "text": "same"})
        await channel.send_frame({"type": "tool", "name": "search", "arguments": {}})
        await channel.send_frame({"type": "token", "text": " more"})
    finally:
        streaming_conversation.reset(token)
    channel.active_conversation_id = "running"
    await channel.send_history([], {})

    items = ws.frames[-1]["items"]
    assert [item["type"] for item in items] == ["user", "message", "phase", "message", "tool", "partial"]
    assert items[1]["text"] == "same"  # the first answer stayed where the phase closed it
    assert items[3]["text"] == "same"  # the second stayed where the tool call closed it
    assert items[5]["text"] == " more"


def test_replay_items_replays_an_answer_above_the_calls_it_preceded():
    """A stored assistant message holds its prose and the calls it went on to make, and the prose came
    first: the model wrote it, then called the tools. Replay has to keep that order, or a reload
    rearranges a turn the user watched arrive the other way round."""
    messages = [
        {"role": "user", "content": "change both tasks"},
        {
            "role": "assistant",
            "content": "I see both tasks.",
            "thinking": "which two?",
            "tool_calls": [{"id": "1", "function": {"name": "update_scheduled_task", "arguments": {"name": "news"}}}],
        },
        {"role": "tool", "tool_call_id": "1", "content": "updated"},
        {"role": "assistant", "content": "Both are changed."},
    ]

    items = replay_items(messages)

    assert [item["type"] for item in items] == ["user", "thinking", "message", "tool", "message"]
    assert items[2]["text"] == "I see both tasks."


def test_replay_items_closes_a_failed_turn_with_its_reason():
    """A failed turn ends mid-exchange, so without the notice the replay just stops with no account of
    why -- the ``_report`` line that explained it went to whichever conversation the user was viewing.
    Placed after the turn's own output, where a reader looking for the end of the turn will find it."""
    messages = [{"role": "user", "content": "scan them"}, {"role": "assistant", "content": "starting"}]
    items = replay_items(messages, failure={"0": "failed: out of context"})
    assert items[-1] == {"type": "notice", "text": "failed: out of context"}


def test_replay_items_keeps_a_failed_turns_reason_inside_that_turn():
    """The user can carry on in a conversation whose earlier turn failed, so the notice belongs at the
    end of the turn it describes rather than at the end of the transcript."""
    messages = [
        {"role": "user", "content": "scan them"},
        {"role": "assistant", "content": "starting"},
        {"role": "user", "content": "try again"},
        {"role": "assistant", "content": "done"},
    ]
    items = replay_items(messages, failure={"0": "failed: out of context"})
    kinds = [(i["type"], i.get("text")) for i in items]
    assert kinds == [
        ("user", "scan them"),
        ("message", "starting"),
        ("notice", "failed: out of context"),
        ("user", "try again"),
        ("message", "done"),
    ]


def test_replay_items_inherits_the_turn_timestamp_for_a_failure_notice():
    messages = [
        {"role": "user", "content": "scan them", "timestamp": "2026-08-19T06:43:56"},
        {"role": "assistant", "content": "starting", "timestamp": "2026-08-19T06:44:10"},
    ]
    items = replay_items(messages, failure={"0": "failed: boom"})
    assert next(i for i in items if i["type"] == "notice")["ts"] == "2026-08-19T06:43:56"


def test_replay_items_omits_the_notice_by_default():
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
    items = replay_items(messages)
    assert not any(i["type"] == "notice" for i in items)


def test_ws_task_stop_also_refreshes_the_conversation_list(tmp_path):
    """The panel decides whether to offer Stop from the running marker on a task's conversations, so a
    stop has to refresh that list too -- unlike the other task actions, which only touch the registry."""
    import json

    from starlette.testclient import TestClient

    config = _config(tmp_path)
    _seed_task(config)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "tasks")
        ws.send_text(json.dumps({"type": "task", "action": "stop", "name": "brief"}))
        _drain_until(ws, "conversations")
        echoed = _drain_until(ws, "tasks")
    assert [item["name"] for item in echoed["items"]] == ["brief"]  # a stop leaves the task in place


def test_ws_conversations_carry_whether_a_turn_is_running(tmp_path):
    """The flag the page reads for its spinner and for the task panel's Stop button."""
    from starlette.testclient import TestClient

    config = _config(tmp_path)
    app = build_app(config, client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        frame = _drain_until(ws, "conversations")
    assert frame["items"] and frame["items"][0]["running"] is False


# --- the input frame: images, a per-turn effort, or both -----------------------------------------


def test_parse_input_reads_an_effort_off_a_frame_with_no_images():
    """The frame is no longer image-only. A text message with a chosen effort has exactly this shape,
    and rejecting it here would drop its text back to the plain-string path, feeding the model the raw
    JSON as if the user had typed it."""
    from kokua.frontends.web import _parse_input

    parsed = _parse_input('{"type": "input", "text": "hello", "thinking": "high"}')

    assert parsed == ("hello", [], "high", None, [])


def test_parse_input_reads_images_and_an_effort_together():
    from kokua.frontends.web import _parse_input

    parsed = _parse_input('{"type": "input", "text": "what is this?", "images": ["data:x"], "thinking": "off"}')

    assert parsed == ("what is this?", ["data:x"], "off", None, [])


def test_parse_input_returns_no_effort_when_the_frame_carries_none():
    from kokua.frontends.web import _parse_input

    assert _parse_input('{"type": "input", "text": "hi", "images": ["data:x"]}') == ("hi", ["data:x"], None, None, [])


def test_parse_input_ignores_a_non_string_effort():
    """The page cannot send this, but the socket is not the page. The core would drop it anyway; dropping
    it here keeps a malformed frame from reaching the core at all."""
    from kokua.frontends.web import _parse_input

    assert _parse_input('{"type": "input", "text": "hi", "thinking": 3}') == ("hi", [], None, None, [])


def test_parse_input_reads_the_pages_bubble_token_off_a_frame():
    """The page mints one per message it draws a bubble for, and matches the bubble to whichever frame
    comes back carrying it."""
    from kokua.frontends.web import _parse_input

    assert _parse_input('{"type": "input", "text": "hi", "token": "b7"}') == ("hi", [], None, "b7", [])


def test_parse_input_ignores_a_non_string_token():
    """Same guard as the effort beside it: the socket is not the page, and a malformed token would
    otherwise travel as far as the frame that echoes it."""
    from kokua.frontends.web import _parse_input

    assert _parse_input('{"type": "input", "text": "hi", "token": 7}') == ("hi", [], None, None, [])


def test_parse_input_declines_anything_that_is_not_an_input_frame():
    from kokua.frontends.web import _parse_input

    assert _parse_input("just a message") is None
    assert _parse_input('{"type": "select", "id": "abc"}') is None


def test_web_channel_feed_input_puts_the_effort_on_the_message_metadata():
    async def run():
        channel = WebChannel(_FakeWS())
        await channel.feed_input("think hard", [], thinking="high")
        await channel.feed(None)
        return [m async for m in channel.receive()]

    received = asyncio.run(run())
    assert len(received) == 1
    assert received[0].text == "think hard"
    assert received[0].images is None
    assert received[0].metadata["thinking"] == "high"


def test_web_channel_feed_input_puts_the_bubble_token_on_the_message_metadata():
    """The token rides the message so the turn it starts can echo it back, which is how the page
    matches the bubble it drew to the turn that was made of it."""

    async def run():
        channel = WebChannel(_FakeWS())
        await channel.feed_input("hello", [], token="b3")
        await channel.feed(None)
        return [m async for m in channel.receive()]

    received = asyncio.run(run())
    assert received[0].metadata["token"] == "b3"


def test_web_channel_feed_input_leaves_metadata_empty_without_an_effort():
    """Absence has to stay absent: the core reads a missing key as "use the configured effort"."""

    async def run():
        channel = WebChannel(_FakeWS())
        await channel.feed_input("what is this?", ["/tmp/a.png"])
        await channel.feed(None)
        return [m async for m in channel.receive()]

    received = asyncio.run(run())
    assert received[0].images == ["/tmp/a.png"]
    assert "thinking" not in received[0].metadata
    assert "token" not in received[0].metadata


class _AsgiSocket:
    """Drives the ``/ws`` endpoint the way a real server does: queued inbound messages, captured sends.

    ``TestClient`` cannot stand in here. It delivers a disconnect by cancelling the task the app runs in,
    which papers over exactly the failure below: uvicorn cancels nothing, it hands the app a
    ``websocket.disconnect`` message and expects the app to notice. An app that has stopped reading never
    does.
    """

    def __init__(self, inbound: list[dict]):
        self._inbound: asyncio.Queue = asyncio.Queue()
        for message in inbound:
            self._inbound.put_nowait(message)
        self.sent: list[dict] = []

    async def receive(self) -> dict:
        return await self._inbound.get()

    async def send(self, message: dict) -> None:
        self.sent.append(message)

    def feed(self, message: dict) -> None:
        self._inbound.put_nowait(message)

    def frames(self) -> list[dict]:
        import json

        return [json.loads(m["text"]) for m in self.sent if m.get("type") == "websocket.send" and "text" in m]


async def _collections_sent(sock: _AsgiSocket) -> None:
    """Wait for the connect-time collections frame, which a task of its own sends after ``ready``.

    A test that marks the frames so far and then asserts exactly which ones follow has to wait it out first,
    or it can land among them.
    """
    for _ in range(500):
        if any(frame["type"] == "collections" for frame in sock.frames()):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("no collections frame after connecting")


def _ws_scope(query: bytes = b"", headers: dict[str, str] | None = None) -> dict:
    return {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "scheme": "ws",
        "path": "/ws",
        "raw_path": b"/ws",
        "root_path": "",
        "query_string": query,
        "headers": [(name.encode(), value.encode()) for name, value in (headers or {}).items()],
        "client": ("test", 1),
        "server": ("test", 8000),
        "subprotocols": [],
        "state": {},
    }


async def test_a_blocked_control_still_releases_the_connection_on_disconnect(tmp_path):
    """A control that blocks must not cost the user their way back into the UI.

    The socket reader used to handle every control inline, so a control waiting on the turn gate (a
    settings apply drains every in-flight turn) stopped the reader entirely. The disconnect that followed
    was never read, the one-connection guard was never released, and reloading the page was refused as
    "busy in another tab": the only way out was killing the process.
    """
    import json

    blocking = BlockingModelClient()
    app = build_app(_config(tmp_path), client=blocking)

    first = _AsgiSocket([{"type": "websocket.connect"}, {"type": "websocket.receive", "text": "a long job"}])
    serving = asyncio.create_task(app(_ws_scope(), first.receive, first.send))
    try:
        await asyncio.wait_for(blocking.started.wait(), timeout=5)  # the turn now holds the gate
        first.feed({"type": "websocket.receive", "text": json.dumps({"type": "settings", "values": {}})})
        first.feed({"type": "websocket.disconnect", "code": 1000})

        done, _ = await asyncio.wait({serving}, timeout=5)  # wait(), not wait_for(): must not cancel it
        assert serving in done, "the connection never noticed the disconnect while a control was blocked"

        second = _AsgiSocket([{"type": "websocket.connect"}, {"type": "websocket.disconnect", "code": 1000}])
        await asyncio.wait_for(app(_ws_scope(), second.receive, second.send), timeout=5)
        assert _close_code(second) != CLOSE_IN_USE, "a reload after the disconnect was refused as busy"
    finally:
        blocking.release.set()
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


class _VanishingSocket(_AsgiSocket):
    """A socket whose sends start failing the way a closed tab's do, from the moment `vanish()` is called."""

    def __init__(self, inbound: list[dict]):
        super().__init__(inbound)
        self.vanished = False
        self.failed_send = asyncio.Event()

    def vanish(self) -> None:
        self.vanished = True

    async def send(self, message: dict) -> None:
        if self.vanished:
            self.failed_send.set()
            raise OSError("connection reset by peer")
        await super().send(message)


async def test_a_send_to_a_vanished_tab_ends_the_connection_quietly(tmp_path):
    """A tab that goes away mid-send is an ordinary disconnect, not an unhandled error.

    Starlette answers a failed send by marking the socket disconnected without telling the reader, and its
    `receive_text` then raises `RuntimeError` instead of `WebSocketDisconnect`. The reader caught only the
    latter, so the connection tore down through an exception: uvicorn printed an `ExceptionGroup` trace for
    a closed tab, and the task group cancelled `assistant.run()` rather than letting the sentinel end it.
    """
    sock = _VanishingSocket([{"type": "websocket.connect"}])
    app = build_app(_config(tmp_path), client=MockAsyncModelClient(["hello", "a title"]))
    serving = asyncio.create_task(app(_ws_scope(), sock.receive, sock.send))
    try:
        await _until(lambda: _ready(sock))
        sock.vanish()
        sock.feed({"type": "websocket.receive", "text": "hi"})
        await asyncio.wait_for(sock.failed_send.wait(), timeout=5)
        sock.feed({"type": "websocket.receive", "text": "still there?"})

        done, _ = await asyncio.wait({serving}, timeout=5)  # wait(), not wait_for(): must not cancel it
        assert serving in done, "the connection never ended after its socket died"
        assert serving.exception() is None
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


async def _until(predicate, timeout: float = 5) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def _ready(sock: _AsgiSocket) -> bool:
    return any(frame["type"] == "ready" for frame in sock.frames())


def _close_code(sock: _AsgiSocket) -> int | None:
    """The code the server closed ``sock`` with, or None if it has not closed it."""
    return next((message["code"] for message in sock.sent if message["type"] == "websocket.close"), None)


def _slow_teardown(monkeypatch) -> asyncio.Event:
    """Hold every connection's teardown open until the returned event is set.

    Stands in for the slow part of a real one: closing each remote MCP session is a network round trip,
    so a reloaded page reconnects while the connection it replaced is still shutting down.
    """
    import kokua.frontends.web as web_mod

    finished = asyncio.Event()

    class SlowTeardown(web_mod.Assistant):
        async def run(self) -> None:
            try:
                await super().run()
            finally:
                await finished.wait()

    monkeypatch.setattr(web_mod, "Assistant", SlowTeardown)
    return finished


async def test_a_reload_waits_out_the_previous_connections_teardown(tmp_path, monkeypatch):
    """Reloading the page reconnects on the first try, not the second.

    The reloaded page connects while the connection it replaced is still closing its MCP sessions. That
    connection's socket is already gone, so no other tab is involved, and refusing as "busy in another
    tab" was a wrong diagnosis that a second reload, landing after the teardown, appeared to fix.
    """
    finished = _slow_teardown(monkeypatch)
    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))

    first = _AsgiSocket([{"type": "websocket.connect"}])
    serving = asyncio.create_task(app(_ws_scope(), first.receive, first.send))
    second = _AsgiSocket([{"type": "websocket.connect"}])
    reloading = None
    try:
        await _until(lambda: _ready(first))
        first.feed({"type": "websocket.disconnect", "code": 1001})  # the page navigating away
        await asyncio.sleep(0.05)  # the disconnect is read; the teardown is now holding the guard
        assert not serving.done()

        reloading = asyncio.create_task(app(_ws_scope(), second.receive, second.send))
        await asyncio.sleep(0.05)
        assert _close_code(second) is None, "the reload was refused while the previous connection closed"
        assert not _ready(second), "the reload started before the previous connection finished closing"

        finished.set()
        await _until(lambda: _ready(second))
        assert _close_code(second) is None
    finally:
        finished.set()
        second.feed({"type": "websocket.disconnect", "code": 1000})
        tasks = [task for task in (serving, reloading) if task is not None]
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5)


@pytest.mark.parametrize(
    "headers, allowed",
    [
        ({"host": "localhost:8000", "origin": "http://localhost:8000"}, []),
        ({"host": "kokua.example.com", "origin": "https://Kokua.example.com"}, []),  # TLS ended at a proxy
        ({"host": "127.0.0.1:8000", "origin": "https://kokua.example.com"}, ["https://kokua.example.com"]),
        ({"host": "localhost:8000"}, []),  # not a browser
    ],
)
async def test_a_connection_from_the_pages_own_origin_is_served(tmp_path, headers, allowed):
    config = _config(tmp_path)
    config.allowed_origins = allowed
    app = build_app(config, client=MockAsyncModelClient([]))
    sock = _AsgiSocket([{"type": "websocket.connect"}])
    serving = asyncio.create_task(app(_ws_scope(headers=headers), sock.receive, sock.send))
    try:
        await _until(lambda: _ready(sock))
    finally:
        sock.feed({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(asyncio.gather(serving, return_exceptions=True), timeout=5)


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost:9999", "null", ""])
async def test_a_connection_from_another_website_is_refused(tmp_path, origin):
    """Any page can open a socket to localhost, and nothing else stands between it and the assistant. It is told
    why and nothing more: no conversation list, no history."""
    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    sock = _AsgiSocket([{"type": "websocket.connect"}])
    headers = {"host": "localhost:8000", "origin": origin}
    await asyncio.wait_for(app(_ws_scope(headers=headers), sock.receive, sock.send), timeout=1)
    (frame,) = sock.frames()
    assert frame["type"] == "notification" and "[web].allowed_origins" in frame["text"]
    assert sock.sent[-1]["type"] == "websocket.close" and sock.sent[-1]["code"] == 1008


async def test_a_second_tab_is_still_refused_while_the_first_is_open(tmp_path):
    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))

    first = _AsgiSocket([{"type": "websocket.connect"}])
    serving = asyncio.create_task(app(_ws_scope(), first.receive, first.send))
    try:
        await _until(lambda: _ready(first))
        second = _AsgiSocket([{"type": "websocket.connect"}])
        await asyncio.wait_for(app(_ws_scope(), second.receive, second.send), timeout=1)
        assert _close_code(second) == CLOSE_IN_USE and not second.frames()
        assert _close_code(first) is None
    finally:
        first.feed({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(asyncio.gather(serving, return_exceptions=True), timeout=5)


TAKEOVER = b"takeover=1"


class _Connections:
    """Opens sockets on one app, and ends them all when the test does."""

    def __init__(self, app):
        self._app = app
        self._serving: list[tuple[_AsgiSocket, asyncio.Task]] = []

    def open(self, query: bytes = b"", sock: _AsgiSocket | None = None) -> tuple[_AsgiSocket, asyncio.Task]:
        sock = sock or _AsgiSocket([{"type": "websocket.connect"}])
        serving = asyncio.create_task(self._app(_ws_scope(query), sock.receive, sock.send))
        self._serving.append((sock, serving))
        return sock, serving

    async def __aenter__(self) -> _Connections:
        return self

    async def __aexit__(self, *exc_info) -> None:
        for sock, _ in self._serving:
            sock.feed({"type": "websocket.disconnect", "code": 1000})
        tasks = [serving for _, serving in self._serving]
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5)


async def test_a_takeover_ends_the_first_connection_and_serves_the_second(tmp_path):
    """A reply running in the first one is stopped and what it had said is kept, as when its page is reloaded."""
    midway = asyncio.Event()

    class StopsMidReply(MockAsyncModelClient):
        async def _chat_streamed(self, *args, **kwargs):
            async for chunk in super()._chat_streamed(*args, **kwargs):
                yield chunk
                midway.set()
                await asyncio.Event().wait()

    app = build_app(_config(tmp_path), client=StopsMidReply(["partial answer"]))
    async with _Connections(app) as connections:
        first, first_serving = connections.open()
        first.feed({"type": "websocket.receive", "text": "a long job"})
        await asyncio.wait_for(midway.wait(), timeout=5)

        second, _ = connections.open(TAKEOVER)
        await _until(lambda: _ready(second))
        assert _close_code(first) == CLOSE_TAKEN_OVER
        await asyncio.wait({first_serving}, timeout=5)
        assert first_serving.done() and first_serving.exception() is None
        history = next(frame["items"] for frame in second.frames() if frame["type"] == "history")
        assert [item["text"] for item in history if "text" in item] == ["a long job", "partial answer"]

        # The guard is the second one's now, so a third without the request is refused.
        third, _ = connections.open()
        await _until(lambda: _close_code(third) == CLOSE_IN_USE)
        assert _close_code(second) is None


async def test_a_takeover_waits_for_the_first_connections_teardown(tmp_path, monkeypatch):
    """Two assistants would share one session store. The first page is told at once all the same, and a second
    takeover arriving meanwhile waits too, since ending a teardown would cut short what it is saving."""
    finished = _slow_teardown(monkeypatch)
    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    async with _Connections(app) as connections:
        first, first_serving = connections.open()
        await _until(lambda: _ready(first))
        others = [connections.open(TAKEOVER)[0] for _ in range(2)]
        await _until(lambda: _close_code(first) == CLOSE_TAKEN_OVER)
        await asyncio.sleep(0.05)
        assert not first_serving.done() and not any(sock.frames() for sock in others)

        finished.set()
        await _until(lambda: any(_ready(sock) for sock in others))


async def test_a_takeover_ends_a_connection_still_starting(tmp_path, monkeypatch):
    """Nothing reads the first socket until its assistant has started, so closing it would not be noticed."""
    import kokua.frontends.web as web_mod

    starting = asyncio.Event()
    closed = []

    class StuckOnce(web_mod.Assistant):
        async def start(self, **kwargs) -> None:
            if not starting.is_set():
                starting.set()
                await asyncio.Event().wait()
            await super().start(**kwargs)

        async def aclose(self) -> None:
            closed.append(self)
            await super().aclose()

    monkeypatch.setattr(web_mod, "Assistant", StuckOnce)
    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    async with _Connections(app) as connections:
        first, _ = connections.open()
        await asyncio.wait_for(starting.wait(), timeout=5)
        second, _ = connections.open(TAKEOVER)
        await _until(lambda: _ready(second))
        assert _close_code(first) == CLOSE_TAKEN_OVER
        assert len(closed) == 1, "the first assistant was left holding the session store"


async def test_a_takeover_does_not_wait_for_a_browser_that_never_answers(tmp_path):
    """A laptop asleep with the page open cannot complete the closing handshake, and is a likely reason to take over."""
    answered = asyncio.Event()

    class Asleep(_AsgiSocket):
        async def send(self, message: dict) -> None:
            if message["type"] == "websocket.close":
                await answered.wait()
            await super().send(message)

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    async with _Connections(app) as connections:
        first, _ = connections.open(sock=Asleep([{"type": "websocket.connect"}]))
        try:
            await _until(lambda: _ready(first))
            second, _ = connections.open(TAKEOVER)
            await _until(lambda: _ready(second))
        finally:
            answered.set()


async def test_a_reload_behind_a_teardown_that_never_ends_is_told_so(tmp_path, monkeypatch):
    """The wait is bounded, and its refusal names the real cause rather than another tab."""
    import kokua.frontends.web as web_mod

    monkeypatch.setattr(web_mod, "TEARDOWN_WAIT_SECONDS", 0.1)
    finished = _slow_teardown(monkeypatch)
    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))

    first = _AsgiSocket([{"type": "websocket.connect"}])
    serving = asyncio.create_task(app(_ws_scope(), first.receive, first.send))
    try:
        await _until(lambda: _ready(first))
        first.feed({"type": "websocket.disconnect", "code": 1001})
        await asyncio.sleep(0.05)

        second = _AsgiSocket([{"type": "websocket.connect"}])
        await asyncio.wait_for(app(_ws_scope(), second.receive, second.send), timeout=1)
        assert _close_code(second) == CLOSE_STILL_CLOSING
    finally:
        finished.set()
        await asyncio.wait_for(asyncio.gather(serving, return_exceptions=True), timeout=5)


async def test_ws_truncate_while_a_turn_runs_says_so_and_changes_nothing(tmp_path):
    """The refusal has to reach the page, and nothing may repaint behind it.

    A resync would replace the transcript of the very turn still streaming into it, and would tell the
    user something changed when nothing was deleted. Driven through ``_AsgiSocket`` rather than
    ``TestClient`` because the turn has to still be in flight while the control is applied, which needs
    the two fed to one live connection.
    """
    import json

    blocking = BlockingModelClient()
    app = build_app(_config(tmp_path), client=blocking)
    sock = _AsgiSocket([{"type": "websocket.connect"}, {"type": "websocket.receive", "text": "a long job"}])
    serving = asyncio.create_task(app(_ws_scope(), sock.receive, sock.send))
    try:
        await asyncio.wait_for(blocking.started.wait(), timeout=5)  # the turn is now really in flight
        await _collections_sent(sock)
        conversation_id = next(
            item["id"]
            for frame in sock.frames()
            if frame["type"] == "conversations"
            for item in frame["items"]
            if item["active"]
        )
        mark = len(sock.frames())
        # Sent twice, and everything between the two replies is collected: draining to the first
        # `message` alone would pass whether or not a `_sync_view` followed it.
        request = json.dumps({"type": "truncate", "id": conversation_id, "message_index": 1})
        sock.feed({"type": "websocket.receive", "text": request})
        sock.feed({"type": "websocket.receive", "text": request})
        for _ in range(500):
            after = sock.frames()[mark:]
            if len([f for f in after if f["type"] == "message"]) == 2:
                break
            await asyncio.sleep(0.01)

        assert [f["type"] for f in after] == ["message", "message"], after
        assert "still running" in after[0]["text"].lower()
    finally:
        blocking.release.set()
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


async def test_ws_retry_while_a_turn_runs_says_so_and_changes_nothing(tmp_path):
    """Mirrors the truncate case: a resync here would replace the transcript still streaming into it."""
    import json

    blocking = BlockingModelClient()
    app = build_app(_config(tmp_path), client=blocking)
    sock = _AsgiSocket([{"type": "websocket.connect"}, {"type": "websocket.receive", "text": "a long job"}])
    serving = asyncio.create_task(app(_ws_scope(), sock.receive, sock.send))
    try:
        await asyncio.wait_for(blocking.started.wait(), timeout=5)
        await _collections_sent(sock)
        conversation_id = next(
            item["id"]
            for frame in sock.frames()
            if frame["type"] == "conversations"
            for item in frame["items"]
            if item["active"]
        )
        mark = len(sock.frames())
        request = json.dumps({"type": "retry", "id": conversation_id, "message_index": 1, "token": "t-1"})
        sock.feed({"type": "websocket.receive", "text": request})
        sock.feed({"type": "websocket.receive", "text": request})
        for _ in range(500):
            after = sock.frames()[mark:]
            if len([f for f in after if f["type"] == "message"]) == 2:
                break
            await asyncio.sleep(0.01)

        assert [f["type"] for f in after] == ["message", "message"], after
        assert after[0]["text"] == (
            "A turn is still running in that conversation, so nothing was retried. Stop the turn first, then try again."
        )
    finally:
        blocking.release.set()
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


async def test_a_control_that_raises_tears_the_connection_down(tmp_path):
    """The other direction of the same rule: the reader must not outlive whatever applies frames.

    Applying frames in its own task is what stops a slow control wedging the socket, but it also means an
    unexpected error there can kill that task alone. A reader left running past it would go on queueing
    frames into something nobody drains, which is the wedge again with the halves swapped.
    """
    import json

    calls: list[str] = []

    def factory(conversation_id):
        calls.append(conversation_id)
        if len(calls) > 1:
            raise RuntimeError("agent build exploded")
        return MockAsyncModelClient(["ok"])

    app = build_app(_config(tmp_path), client_factory=factory)
    sock = _AsgiSocket(
        [{"type": "websocket.connect"}, {"type": "websocket.receive", "text": json.dumps({"type": "new"})}]
    )
    serving = asyncio.create_task(app(_ws_scope(), sock.receive, sock.send))

    done, _ = await asyncio.wait({serving}, timeout=5)
    assert serving in done, "a control that raised left the socket being read with nothing applying frames"
    assert serving.exception() is not None, "the error was swallowed instead of ending the connection"


def test_the_export_control_writes_a_file_and_sends_a_download_frame(tmp_path):
    """The page needs a name to fetch, and /download/{name} already serves downloads_path."""
    import json

    from starlette.testclient import TestClient

    config = _config(tmp_path)
    app = build_app(config, client_factory=lambda cid: MockAsyncModelClient(["the reply"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("a question")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        ws.send_text(json.dumps({"type": "export", "id": active_id}))
        frame = _drain_until(ws, "download")
    assert frame["url"] == f"/download/{frame['name']}"
    written = (config.downloads_path / frame["name"]).read_text(encoding="utf-8")
    assert written.startswith("# ")
    assert "a question" in written


def test_the_exported_name_is_a_bare_filename_the_download_route_will_serve(tmp_path):
    """The route rejects anything where name != Path(name).name, so a title with a slash in it
    would otherwise produce a file the page is told to fetch and cannot."""
    import json
    from pathlib import Path

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("re: a/b/c and ../.. slashes")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        ws.send_text(json.dumps({"type": "export", "id": active_id}))
        frame = _drain_until(ws, "download")
    assert frame["name"] == Path(frame["name"]).name


def test_the_exported_file_is_actually_fetchable_over_the_download_route(tmp_path):
    """The two halves have to agree: the frame's url and the route's guard."""
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    client = TestClient(app)
    with client.websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("a question")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        ws.send_text(json.dumps({"type": "export", "id": active_id}))
        frame = _drain_until(ws, "download")
    response = client.get(frame["url"])
    assert response.status_code == 200
    assert response.text.startswith("# ")


def test_exporting_an_unknown_conversation_answers_rather_than_closing_the_socket(tmp_path):
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text(json.dumps({"type": "export", "id": "no-such-conversation"}))
        frame = _drain_until(ws, "message")
        # The socket is still live: another control still answers.
        ws.send_text(json.dumps({"type": "get_tasks"}))
        _drain_until(ws, "tasks")
    assert "export" in frame["text"].lower()


def test_the_export_control_does_not_refresh_the_sidebar_or_history(tmp_path):
    """An export reads a conversation; it must not also push a fresh conversation list or a history
    replay, since neither the active conversation nor what the page is displaying has changed.

    A trailing "get_tasks" control (which always answers with exactly one "tasks" frame) is what makes
    this a real check rather than a tautology: the socket is served by one queue and one applying task,
    so "get_tasks" cannot be answered until everything the "export" control queued has already been
    sent, and collecting every frame up to "tasks" (instead of draining straight to "download" with
    _drain_until, which would silently step over an unwanted "conversations"/"history" frame on the
    way) is what lets the two frames in between be asserted as none at all.
    """
    import json

    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        # The rest of the connect-time push, through the collections sent after `ready`, so it cannot land
        # among the frames this test collects.
        _drain_until(ws, "collections")
        ws.send_text("a question")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        _drain_until(ws, "turn_saved")  # the turn just answered publishes its own start position
        ws.send_text(json.dumps({"type": "export", "id": active_id}))
        ws.send_text(json.dumps({"type": "get_tasks"}))
        frames = []
        while True:
            frame = ws.receive_json()
            frames.append(frame)
            if frame["type"] == "tasks":
                break
    assert [f["type"] for f in frames] == ["download", "tasks"]


async def test_web_channel_notification_carries_its_group():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_notification("Task 'Digest' finished", group="Digest")
    assert ws.frames[0]["group"] == "Digest"


async def test_an_alert_retired_frame_is_never_muted_by_a_switch():
    """The card was raised over whatever was on screen, so its retirement must reach the page
    whatever is on screen now, including while a background turn streams elsewhere."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "on-screen"
    token = streaming_conversation.set("elsewhere")
    try:
        await channel.send_alert_retired("mcp-auth:https://svc/mcp")
    finally:
        streaming_conversation.reset(token)
    assert ws.frames == [{"type": "alert_retired", "group": "mcp-auth:https://svc/mcp"}]


async def test_send_history_replays_a_stored_turns_mid_turn_messages_as_inbox_items():
    """The conversation's own record of which messages were sent into a running turn reaches the
    replay, so a reload draws them the way the live frame marked them rather than as turns of their
    own (see `replay_items`, where the index a turn's controls act on is the stake)."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    messages = [
        {"role": "user", "content": "summarize the log"},
        {"role": "user", "content": "use the cache"},
        {"role": "assistant", "content": "done"},
    ]

    await channel.send_history(messages, {"messages": {"0": [1]}})

    items = ws.frames[-1]["items"]
    assert [item["type"] for item in items] == ["user", "inbox", "message"]
    assert items[1]["text"] == "use the cache"


async def test_send_history_tags_an_agent_sent_inbox_item_so_the_page_can_tell_it_apart():
    """The frame is the only place the page learns which of the three states an `inbox` item is in:
    deleting the `undelivered=`/metadata pass-through this history frame builds from would leave
    every one of them reading as the user's own words, a regression the default suite would not
    catch without this. One of the turn's own agents sent this message, tagged `PROVENANCE_AGENT` on
    the stored message, and the frame has to carry that as `from: "agent"` or the page draws the
    undimmed user row for words nobody typed."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    messages = [
        {"role": "user", "content": "summarize the log"},
        {"role": "user", "content": "look at the index", PROVENANCE_KEY: PROVENANCE_AGENT},
        {"role": "assistant", "content": "done"},
    ]

    await channel.send_history(messages, {})

    inbox_items = [item for item in ws.frames[-1]["items"] if item["type"] == "inbox"]
    assert inbox_items == [{"type": "inbox", "text": "look at the index", "from": "agent"}]


async def test_send_history_tags_a_mixed_inbox_item_so_the_page_can_tell_it_apart():
    """The third state: a delivery that joined the user's own words with an agent's into one message,
    tagged `PROVENANCE_MIXED`. Distinct from `"agent"` because this one is not entirely a machine's
    words -- carried through so the page keeps its undimmed treatment rather than dimming a message
    that is still partly the user's own."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    messages = [
        {"role": "user", "content": "summarize the log"},
        {
            "role": "user",
            "content": "use the cache\n\n[message from researcher#1] and the index",
            PROVENANCE_KEY: PROVENANCE_MIXED,
        },
        {"role": "assistant", "content": "done"},
    ]

    await channel.send_history(messages, {})

    inbox_items = [item for item in ws.frames[-1]["items"] if item["type"] == "inbox"]
    assert inbox_items == [
        {
            "type": "inbox",
            "text": "use the cache\n\n[message from researcher#1] and the index",
            "from": "mixed",
        }
    ]


async def test_send_history_replays_an_undelivered_report():
    """`undelivered=meta.get("undelivered")` is the one pass-through line in `send_history` with no
    test of its own before this: deleting it left 550 other tests green, because nothing else in the
    default suite calls `send_history` with that key set. This message never became a stored message
    at all (nobody read it), so it has no provenance tag to carry it the way the two tests above do --
    the frame is the only route it has."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    messages = [{"role": "user", "content": "summarize the log"}, {"role": "assistant", "content": "done"}]

    await channel.send_history(
        messages, {"undelivered": {"0": [{"sender": "researcher#1", "to": "assistant", "text": "look at the index"}]}}
    )

    reports = [item for item in ws.frames[-1]["items"] if item["type"] == "undelivered"]
    assert reports == [
        {"type": "undelivered", "sender": "researcher#1", "to": "assistant", "text": "look at the index"}
    ]


async def test_an_accepted_mid_turn_message_is_caught_up_once_rather_than_twice():
    """Two frames report one mid-turn message, and only one of them belongs in the record.

    The accept-time frame is sent from the serve loop, outside any turn, so there is no running
    conversation for it to be recorded against; the drain-time frame is the only evidence AIMU
    actually delivered the message, and it arrives inside the turn. A switch-in therefore sees the
    redirection, and sees it once.

    Both frames carry the *same* type now (``"inbox"``: the accept-time one is Kokua's own
    ``send_message_frame``, the drain-time one reaches the page through the base ``send()`` loop this
    subclass delegates to, carrying AIMU's own name for the chunk), which is exactly why "only one
    belongs in the record" is the thing worth pinning here: a filter on type alone could no longer
    tell the two apart, so the dedup has to come from the turn-context gate (no catch-up record keyed
    under "no conversation") rather than from the frames looking different.
    """
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "running"
    channel.begin_catch_up("running", "summarize the log")

    await channel.send_message_frame("use the cache", token="b1")  # accepted, on the serve loop's own task

    async def gen():
        yield StreamChunk(StreamingContentType.INBOX, {"text": "use the cache"})

    token = streaming_conversation.set("running")
    try:
        await channel.send(gen())
    finally:
        streaming_conversation.reset(token)
    await channel.send_history([], {})

    assert [item["type"] for item in ws.frames[-1]["items"] if item["type"] == "inbox"] == ["inbox"]


async def test_web_channel_sends_entry_requests_and_endings_and_drops_sub_agent_ones():
    ws = _FakeWS()
    channel = WebChannel(ws)
    await channel.send_request({"run_id": "lead-1", "parent_run_id": None, "round": 0, "payload_ref": "/payloads/ab"})
    await channel.send_request({"run_id": "kid-1", "parent_run_id": "lead-1", "round": 0})
    await channel.send_ending({"run_id": "lead-1", "parent_run_id": None, "ended_by": "answered"})
    await channel.send_ending({"run_id": "kid-1", "parent_run_id": "lead-1", "ended_by": "answered"})

    assert [f["type"] for f in ws.frames] == ["request", "ending"]
    assert ws.frames[0]["payload_ref"] == "/payloads/ab"


async def test_a_background_turns_request_frame_is_muted_and_caught_up():
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    channel.begin_catch_up("other", "ping")

    token = streaming_conversation.set("other")
    try:
        await channel.send_request({"run_id": "lead-1", "parent_run_id": None, "round": 0})
        await channel.send_ending({"run_id": "lead-1", "parent_run_id": None, "ended_by": "answered"})
        assert ws.frames == []
        channel.active_conversation_id = "other"
        await channel.send_history([], {})
    finally:
        streaming_conversation.reset(token)

    items = ws.frames[-1]["items"]
    assert [item["type"] for item in items] == ["user", "request", "ending"]


def _entry_call(round_, **extra):
    return {"run_id": "e", "parent_run_id": None, "round": round_, "endpoint": "m", **extra}


def _two_round_messages():
    return [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "function": {"name": "f", "arguments": {}}}]},
        {"role": "tool", "tool_call_id": "1", "content": "out"},
        {"role": "assistant", "content": "done"},
    ]


def _types(items):
    return [item["type"] for item in items]


def test_replay_items_user_item_carries_its_turn_number():
    messages = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "mid"},
        {"role": "user", "content": "two"},
    ]
    items = replay_items(messages, mid_turn={"0": [2]})
    assert [(i["text"], i["turn"]) for i in items if i["type"] == "user"] == [("one", 1), ("two", 2)]


def test_replay_items_places_each_entry_round_after_its_assistant_message_and_the_ending_last():
    requests = {
        "0": {
            "entry_run_id": "e",
            "calls": [_entry_call(0), _entry_call(1), {**_entry_call(0), "run_id": "w", "parent_run_id": "e"}],
            "endings": [
                {"run_id": "e", "parent_run_id": None, "agent": "assistant", "ended_by": "answered", "round": 1},
                {"run_id": "w", "parent_run_id": "e", "agent": "worker", "ended_by": "answered", "round": 0},
            ],
        }
    }
    items = replay_items(_two_round_messages(), requests=requests, failure={"0": "boom"})
    assert _types(items) == ["user", "tool", "request", "message", "request", "ending", "notice"]
    assert [i["round"] for i in items if i["type"] == "request"] == [0, 1]
    assert items[-2]["agent"] == "assistant"


def test_replay_items_stamps_each_call_with_the_round_that_made_it():
    """On reload a round's calls land before its record, so by position alone the page cannot tell the next
    round's first call from one more call of this round, and moved this round's button onto it. The round
    number is what tells them apart (see adoptRoundButton), as a live call's announcement carries it."""
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [_call("f", {}, "1")]},
        {"role": "tool", "tool_call_id": "1", "content": "out"},
        {"role": "assistant", "content": "", "tool_calls": [_call("g", {}, "2")]},
        {"role": "tool", "tool_call_id": "2", "content": "out"},
        {"role": "assistant", "content": "done"},
    ]
    requests = {"0": {"entry_run_id": "e", "calls": [_entry_call(0), _entry_call(1), _entry_call(2)], "endings": []}}
    items = replay_items(messages, requests=requests)
    assert [(i["name"], i["round"]) for i in items if i["type"] == "tool"] == [("f", 0), ("g", 1)]


def test_replay_items_leaves_a_call_unstamped_without_a_recorded_round():
    tool = next(item for item in replay_items(_two_round_messages()) if item["type"] == "tool")
    assert "round" not in tool


def test_replay_items_stamps_a_spawn_card_with_the_round_that_made_it():
    messages = [
        {"role": "user", "content": "do X"},
        {"role": "assistant", "content": "", "tool_calls": [_call("spawn_subagent", {"task": "find it"}, "1")]},
        {"role": "tool", "tool_call_id": "1", "content": "found"},
        {"role": "assistant", "content": "done"},
    ]
    subagent = {"0": [{"id": "s", "role": "w", "task": "find it", "status": "running"}, {"id": "s", "status": "done"}]}
    requests = {"0": {"entry_run_id": "e", "calls": [_entry_call(0), _entry_call(1)], "endings": []}}
    cards = [
        item for item in replay_items(messages, subagent=subagent, requests=requests) if item["type"] == "subagent"
    ]
    assert cards[0]["round"] == 0  # the event that creates the card
    assert "round" not in cards[1]


def test_replay_items_puts_a_leftover_round_at_the_turn_end():
    messages = _two_round_messages()[:3]  # the second round failed before any assistant message
    requests = {"0": {"entry_run_id": "e", "calls": [_entry_call(0), _entry_call(1)], "endings": []}}
    items = replay_items(messages, requests=requests)
    assert _types(items) == ["user", "tool", "request", "request"]


def test_replay_items_gives_a_workflow_turn_no_top_level_requests_or_endings():
    requests = {
        "0": {
            "entry_run_id": None,
            "calls": [_entry_call(0)],
            "endings": [{"run_id": "e", "parent_run_id": None, "agent": "a", "ended_by": "answered", "round": 0}],
        }
    }
    items = replay_items(_two_round_messages(), requests=requests)
    assert "request" not in _types(items) and "ending" not in _types(items)


def test_replay_items_requests_are_per_turn():
    messages = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "two"},
        {"role": "assistant", "content": "b"},
    ]
    requests = {"2": {"entry_run_id": "e", "calls": [_entry_call(0)], "endings": []}}
    assert _types(replay_items(messages, requests=requests)) == ["user", "message", "user", "message", "request"]


async def test_web_channel_show_turn_sends_nothing_and_turn_saved_carries_the_number():
    from kokua.channels.ui import ChannelUI

    ws = _FakeWS()
    channel = WebChannel(ws)
    await ChannelUI(channel).show_turn(3)
    assert ws.frames == []
    await channel.send_turn_saved("c1", 4, turn=2)
    assert ws.frames == [{"type": "turn_saved", "conversation_id": "c1", "message_index": 4, "turn": 2}]


def _payload_client(tmp_path):
    from starlette.testclient import TestClient

    from kokua import payloads

    config = _config(tmp_path)
    reference = payloads.save_text(config.payloads_path, '{"a": 1}')
    return TestClient(build_app(config, client=MockAsyncModelClient([]))), reference


def test_a_payload_downloads_as_an_attachment_when_asked(tmp_path):
    client, reference = _payload_client(tmp_path)
    response = client.get(reference + "?download=turn-1-round-1.json")
    assert response.headers["content-disposition"] == 'attachment; filename="turn-1-round-1.json"'
    assert response.headers["content-type"].startswith("application/json")
    assert response.text == '{"a": 1}'


def test_a_payload_without_a_download_name_stays_inline(tmp_path):
    client, reference = _payload_client(tmp_path)
    response = client.get(reference)
    assert "content-disposition" not in response.headers
    assert response.headers["content-type"].startswith("text/plain")


@pytest.mark.parametrize("name", ["../../etc/passwd", 'a"b.json', "a/b.json", "", "x" * 101 + ".json", "a.json\n"])
def test_an_unsafe_download_name_is_ignored(tmp_path, name):
    from urllib.parse import quote

    client, reference = _payload_client(tmp_path)
    response = client.get(reference + "?download=" + quote(name, safe=""))
    assert response.status_code == 200
    assert "content-disposition" not in response.headers
    assert response.headers["content-type"].startswith("text/plain")


def test_the_web_export_includes_each_agents_system_prompt(tmp_path):
    """The download renders the same document `kokua export` does, system prompts included."""
    import json

    from aimu.sessions import TinyDBSessionStore
    from starlette.testclient import TestClient

    from kokua import payloads

    config = _config(tmp_path)
    app = build_app(config, client_factory=lambda cid: MockAsyncModelClient(["the reply"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until(ws, "conversations")
        ws.send_text("a question")
        _drain_until(ws, "done")
        convs = _drain_until(ws, "conversations")
        active_id = next(i["id"] for i in convs["items"] if i["active"])
        store = TinyDBSessionStore(str(config.sessions_path))
        session = store.get(active_id)
        reference = payloads.save_text(config.payloads_path, json.dumps({"system": "be exact", "messages": []}))
        session.metadata["requests"] = {
            "0": {
                "entry_run_id": "e",
                "calls": [{"run_id": "e", "agent": "assistant", "round": 0, "payload_ref": reference}],
                "endings": [],
            }
        }
        store.save(session)
        ws.send_text(json.dumps({"type": "export", "id": active_id}))
        frame = _drain_until(ws, "download")
    written = (config.downloads_path / frame["name"]).read_text(encoding="utf-8")
    assert "**System prompt (assistant):**" in written
    assert "be exact" in written


# --- a tool call announced before it returns ----------------------------------------------------------

_REQUESTED = {"name": "generate_image", "arguments": {"prompt": "a giraffe"}, "id": "call-1", "toolset": "image"}
_RETURNED = {**_REQUESTED, "response": "Generated image, shown to the user."}


@pytest.mark.parametrize("path", ["send", "stream_activity"])
async def test_web_channel_announces_a_tool_call_before_it_returns(path):
    """AIMU's TOOL_REQUESTED arrives before the tool runs, so the page can draw the call while a slow
    tool works; the result's `tool` frame carries the same id so the page fills that card in place."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(StreamingContentType.TOOL_REQUESTED, _REQUESTED, iteration=2)
        yield StreamChunk(StreamingContentType.TOOL_CALLING, _RETURNED, iteration=2)

    await getattr(channel, path)(gen())
    tools = [frame for frame in ws.frames if frame["type"] in ("tool_requested", "tool")]
    # `round` says which round's request button belongs on the card, since arrival order cannot.
    assert tools == [{"type": "tool_requested", **_REQUESTED, "round": 2}, {"type": "tool", **_RETURNED}]


@pytest.mark.parametrize("path", ["send", "stream_activity"])
@pytest.mark.parametrize("tool_name", sorted(SPAWN_TOOL_NAMES))
async def test_web_channel_never_announces_a_spawn_call(path, tool_name):
    """A spawn's own card stands in for its call, and opens only after the announcement would have, so
    an announced spawn would be a pending card nothing ever fills."""
    ws = _FakeWS()
    channel = WebChannel(ws)

    async def gen():
        yield StreamChunk(
            StreamingContentType.TOOL_REQUESTED, {"name": tool_name, "arguments": {"task": "t"}, "id": "s"}
        )

    await getattr(channel, path)(gen())
    assert not [frame for frame in ws.frames if frame["type"] == "tool_requested"]


async def test_web_channel_does_not_announce_a_call_with_no_id():
    """Its result could not find the card, so announcing it would leave a card that never completes."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    anonymous = {key: value for key, value in _REQUESTED.items() if key != "id"}

    async def gen():
        yield StreamChunk(StreamingContentType.TOOL_REQUESTED, anonymous)

    await channel.send(gen())
    assert ws.frames == [{"type": "done"}]


async def test_web_channel_withholds_announcements_when_tools_are_not_streamed():
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.stream_tools = False

    async def gen():
        yield StreamChunk(StreamingContentType.TOOL_REQUESTED, _REQUESTED)

    await channel.send(gen())
    assert ws.frames == [{"type": "done"}]


async def test_a_muted_turns_catch_up_shows_a_running_call_and_then_its_result():
    """Switching into a turn whose tool is still running shows that call as pending, and once it has
    returned, as one card carrying its result rather than an announcement and a result side by side."""
    from kokua.channels.web import streaming_conversation

    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "other"
    channel.begin_catch_up("running", "draw a giraffe")

    async def announce():
        yield StreamChunk(StreamingContentType.TOOL_REQUESTED, _REQUESTED)

    async def finish():
        yield StreamChunk(StreamingContentType.TOOL_CALLING, _RETURNED)

    token = streaming_conversation.set("running")
    try:
        await channel.stream_activity(announce())
        channel.active_conversation_id = "running"
        await channel.send_history([], {})
        running = [item for item in ws.frames[-1]["items"] if item["type"] == "tool"]
        channel.active_conversation_id = "other"
        await channel.stream_activity(finish())
        channel.active_conversation_id = "running"
        await channel.send_history([], {})
        returned = [item for item in ws.frames[-1]["items"] if item["type"] == "tool"]
    finally:
        streaming_conversation.reset(token)

    assert running == [{"type": "tool", **_REQUESTED, "round": 0, "pending": True, "ts": ANY}]
    assert returned == [{"type": "tool", **_RETURNED, "round": 0, "ts": ANY}]


_DECISION = {
    "type": "approval_record",
    "by": "reviewer",
    "outcome": "allowed",
    "agent": "assistant",
    "tool": "compute.run_command",
    "model": "ollama:b",
    "reason": "harmless",
    "ts": "2026-12-10T09:00:00",
    "call_id": "toolu_1",
    "name": "run_command",
    "arguments": {"command": "ls"},
}


async def test_a_background_decision_reaches_the_catch_up_record():
    """A decision made while the user looked elsewhere is part of the turn they come back to, so it is
    recorded where a switch-in mid-turn replays from, and sends nothing to the page it is not on."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "other"
    channel.begin_catch_up("running", "list the files")

    channel.record_decision("running", dict(_DECISION))
    assert ws.frames == []

    channel.active_conversation_id = "running"
    await channel.send_history([], {})
    assert ws.frames[-1]["items"][-1] == _DECISION


async def test_a_stored_decision_replays_in_the_history_frame():
    """Once the turn persists, the store is what replays a decision, so the history frame reads it."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    call = {"id": "toolu_1", "function": {"name": "run_command", "arguments": '{"command": "ls"}'}}
    messages = [
        {"role": "user", "content": "list the files"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
    ]
    event = {key: _DECISION[key] for key in ("by", "outcome", "agent", "tool", "model", "reason", "ts")}
    await channel.send_history(messages, {"approvals": {"0": {"toolu_1": [event]}}})
    assert ws.frames[-1]["items"][-1] == _DECISION


def test_a_decision_for_a_conversation_with_no_running_turn_is_dropped():
    """No record means the turn has persisted (or never caught up), so the store holds what replays."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.record_decision("idle", dict(_DECISION))
    assert ws.frames == [] and "idle" not in channel._catch_up


def test_an_approval_reply_reaches_the_serve_loop_with_its_id():
    """The page's Allow and Deny name the prompt they answer, which is what lets several be on screen."""

    async def run():
        channel = WebChannel(_FakeWS())
        await channel.feed_approval(4, True)
        await channel.feed_approval(5, False)
        await channel.feed(None)
        return [m async for m in channel.receive()]

    received = asyncio.run(run())
    assert [(m.text, m.metadata["approval"]) for m in received] == [("y", 4), ("n", 5)]


@pytest.mark.parametrize(
    "raw, expected",
    [
        ('{"type": "approval_reply", "id": 4, "allow": true}', (4, True)),
        ('{"type": "approval_reply", "id": 4, "allow": false}', (4, False)),
        ('{"type": "approval_reply", "id": "4", "allow": true}', None),
        ('{"type": "approval_reply", "id": true, "allow": true}', None),
        ('{"type": "approval_reply", "id": 4}', None),
        ('{"type": "approval_reply", "id": 4, "allow": "yes"}', None),
        ('{"type": "input", "text": "y"}', None),
        ("y", None),
    ],
)
def test_parse_approval_reply(raw, expected):
    from kokua.frontends.web import _parse_approval_reply

    assert _parse_approval_reply(raw) == expected


def test_a_malformed_approval_reply_starts_no_turn(tmp_path):
    """A reply frame that fails validation is dropped, never fed on as text: as text it would reach the
    model as a turn made of raw JSON."""
    import json

    from aimu.sessions import TinyDBSessionStore
    from starlette.testclient import TestClient

    cfg = _config(tmp_path)
    app = build_app(cfg, client=MockAsyncModelClient(["Hello there."]))
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "approval_reply", "id": "4", "allow": True}))
        ws.send_text(json.dumps({"type": "input", "text": "hi"}))
        _drain_until(ws, "done")

    store = TinyDBSessionStore(str(cfg.sessions_path))
    (key,) = store.list_keys()
    assert [m["content"] for m in store.get(key).messages if m.get("role") == "user"] == ["hi"]


# --- /reload and /restart: the app-level request, the config holder, and the server exit -------------


class _WatchedSocket(_AsgiSocket):
    """An ``_AsgiSocket`` a test can wait on: every send wakes ``until``, so nothing polls."""

    def __init__(self):
        super().__init__([{"type": "websocket.connect"}])
        self._sent = asyncio.Event()

    async def send(self, message: dict) -> None:
        await super().send(message)
        self._sent.set()

    async def until(self, predicate) -> None:
        async with asyncio.timeout(_RECEIVE_DEADLINE):
            while not predicate(self):
                self._sent.clear()
                await self._sent.wait()

    def type(self, text: str) -> None:
        self.feed({"type": "websocket.receive", "text": text})

    def disconnect(self) -> None:
        self.feed({"type": "websocket.disconnect", "code": 1000})

    def texts(self) -> list[str]:
        return [frame["text"] for frame in self.frames() if frame["type"] == "message"]

    def reports(self) -> list[str]:
        """The cards about a reload or restart."""
        return [f["text"] for f in self.frames() if f["type"] == "notification" and f["group"] == "lifecycle"]

    @property
    def closed_by_server(self) -> bool:
        return any(message.get("type") == "websocket.close" for message in self.sent)


def _reports(fragment: str):
    return lambda sock: any(fragment in text for text in sock.reports())


def _edit_shipped_config(old: str, new: str) -> None:
    from kokua.config.paths import config_path

    path = config_path()
    text = path.read_text(encoding="utf-8")
    assert old in text, f"the shipped config no longer has {old!r}; this edit would change nothing"
    path.write_text(text.replace(old, new), encoding="utf-8")


def _lifecycle_app(
    monkeypatch, *, fail_starts=(), raise_on=None, client_factory=None, on_restart=None, stopping=lambda: False
):
    """The app as the web front end's ``run`` builds it, on the shipped config, recording every build.

    The ``n``th build's ``start`` fails, the way an unresolvable model does, when ``n`` is in ``fail_starts``,
    and its ``create`` raises ``raise_on[n]``, a failure no config describes, when ``n`` is a key there.
    Returns the app, the config it started on, each build's config, and each assistant ``create`` returned.
    """
    import functools

    from kokua.cli import build_arg_parser, resolve_config
    from kokua.config.store import read_text
    from kokua.core import lifecycle
    from kokua.frontends import web as web_frontend

    args = build_arg_parser().parse_args([])
    config = resolve_config(args)
    builds: list[AssistantConfig] = []
    assistants: list = []
    real_create = web_frontend.Assistant.create

    def unresolvable(conversation_id):
        raise web_frontend.ModelClientError("the new model does not resolve")

    async def create(config_, channel, **kwargs):
        builds.append(config_)
        if len(builds) in (raise_on or {}):
            raise raise_on[len(builds)]
        if len(builds) in fail_starts:
            kwargs["client_factory"] = unresolvable
        assistant = await real_create(config_, channel, **kwargs)
        assistants.append(assistant)
        return assistant

    monkeypatch.setattr(web_frontend.Assistant, "create", create)
    monkeypatch.setattr(lifecycle, "_restart_requested", False)
    app = build_app(
        config,
        client_factory=client_factory or (lambda conversation_id: MockAsyncModelClient([])),
        resolve=functools.partial(resolve_config, args),
        startup_text=read_text(config.config_path),
        flag_keys=frozenset(),
        on_restart=on_restart,
        stopping=stopping,
    )
    return app, config, builds, assistants


async def _serve(app, sock: _WatchedSocket) -> asyncio.Task:
    """Connect ``sock`` and return the connection's task once its connect sequence has finished."""
    serving = asyncio.create_task(app(_ws_scope(), sock.receive, sock.send))
    await sock.until(_ready)
    return serving


async def _ended(serving: asyncio.Task) -> None:
    done, _ = await asyncio.wait({serving}, timeout=_RECEIVE_DEADLINE)  # wait(), not wait_for(): never cancel it
    assert serving in done, "the connection never ended"
    assert serving.exception() is None


async def _connect_once(app, *, until=_ready) -> _WatchedSocket:
    """Make one connection, wait for ``until``, then disconnect and let its teardown finish."""
    sock = _WatchedSocket()
    serving = asyncio.create_task(app(_ws_scope(), sock.receive, sock.send))
    try:
        await sock.until(until)
        sock.disconnect()
        await _ended(serving)
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)
    return sock


def _blocking_first_conversation() -> tuple[BlockingModelClient, object]:
    """A client factory whose first client holds its turn until released, and every later one answers at once."""
    blocking = BlockingModelClient()
    clients = [blocking]

    def factory(conversation_id):
        return clients.pop(0) if clients else MockAsyncModelClient([])

    return blocking, factory


async def test_web_reload_next_connection_uses_new_config(monkeypatch):
    app, _, builds, _ = _lifecycle_app(monkeypatch)
    first = _WatchedSocket()
    serving = await _serve(app, first)
    _edit_shipped_config("agent_cache_cap = 8", "agent_cache_cap = 3")
    first.type("/reload")

    # The server ends the connection itself, and that close is what makes the page reconnect.
    await _ended(serving)
    assert first.closed_by_server
    assert any(text.startswith("A reload is scheduled") for text in first.reports())

    second = await _connect_once(app, until=_reports("Reloaded:"))
    assert [build.agent_cache_cap for build in builds] == [8, 3]
    (note,) = [text for text in second.reports() if text.startswith("Reloaded:")]
    assert "assistant.agent_cache_cap" in note


async def test_web_reload_falls_back_when_new_config_fails_to_build(monkeypatch):
    from kokua.core import lifecycle_commands

    app, _, builds, assistants = _lifecycle_app(monkeypatch, fail_starts={2})
    first = _WatchedSocket()
    serving = await _serve(app, first)
    _edit_shipped_config("agent_cache_cap = 8", "agent_cache_cap = 3")
    first.type("/reload")
    await _ended(serving)

    failed = lifecycle_commands.reload_failed("the new model does not resolve")
    second = await _connect_once(app, until=lambda sock: _ready(sock) and failed in sock.reports())
    # Built on the new config, which failed to start, then on the previous one, which is what serves.
    assert [build.agent_cache_cap for build in builds] == [8, 3, 8]
    assert not any(text.startswith("Reloaded:") for text in second.reports())
    # Released before the fallback opened its own handle on the same sessions file.
    assert assistants[1]._store._db._opened is False

    # The failed config is dropped: the next connection builds on the previous one directly. The outcome was
    # an alert, so the conversation that asked replays without it.
    third = await _connect_once(app)
    assert [build.agent_cache_cap for build in builds] == [8, 3, 8, 8]
    history = next(frame for frame in third.frames() if frame["type"] == "history")
    assert failed not in [item.get("text") for item in history["items"]]


async def test_web_pending_request_survives_disconnect(monkeypatch):
    """The page closes during the drain, so the assistant's own check never ran: the app carries the request
    out once that connection has torn down, and the next connection builds on the new config.

    The reload is asked from a second conversation while the first is still running, and the rebuilt
    assistant opens on the first, the one its cancelled turn saved last. So the outcome arrives as an alert
    linked to the conversation that asked, not as a line in the one on screen."""
    import json

    blocking, factory = _blocking_first_conversation()
    app, _, builds, assistants = _lifecycle_app(monkeypatch, client_factory=factory)
    first = _WatchedSocket()
    serving = await _serve(app, first)
    try:
        first.type("a long job")
        await asyncio.wait_for(blocking.started.wait(), timeout=_RECEIVE_DEADLINE)
        mark = len(first.frames())
        first.type(json.dumps({"type": "new"}))
        await first.until(lambda sock: any(frame["type"] == "history" for frame in sock.frames()[mark:]))
        asker = assistants[0].active_id
        _edit_shipped_config("agent_cache_cap = 8", "agent_cache_cap = 3")
        first.type("/reload")
        await first.until(_reports("Waiting for turns or background tasks still running in"))

        first.disconnect()
        await _ended(serving)
    finally:
        blocking.release.set()
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)

    def reloaded_alert(sock):
        return [
            frame
            for frame in sock.frames()
            if frame["type"] == "notification" and frame["text"].startswith("Reloaded:")
        ]

    second = await _connect_once(app, until=lambda sock: bool(reloaded_alert(sock)))
    assert [build.agent_cache_cap for build in builds] == [8, 3]
    assert assistants[1].active_id != asker
    assert [frame["conversation_id"] for frame in reloaded_alert(second)] == [asker]
    assert not any(text.startswith("Reloaded:") for text in second.texts())


async def test_web_restart_calls_on_restart_and_writes_note(monkeypatch):
    from kokua.core import lifecycle

    restarts = []
    app, config, builds, _ = _lifecycle_app(monkeypatch, on_restart=lambda: restarts.append(None))
    first = _WatchedSocket()
    serving = await _serve(app, first)
    first.type("/restart")

    await _ended(serving)
    assert restarts == [None]
    assert lifecycle.restart_requested()
    assert first.closed_by_server
    # Left for the new process's first connection to deliver; this process builds nothing more.
    note = lifecycle.consume_note(config.lifecycle_note_path)
    assert note is not None and note.text.startswith("Restarted, and config.toml loaded.")
    assert len(builds) == 1


async def test_web_withdraw_clears_app_level_request(monkeypatch):
    blocking, factory = _blocking_first_conversation()
    app, config, builds, _ = _lifecycle_app(monkeypatch, client_factory=factory)
    first = _WatchedSocket()
    serving = await _serve(app, first)
    try:
        first.type("a long job")
        await asyncio.wait_for(blocking.started.wait(), timeout=_RECEIVE_DEADLINE)
        _edit_shipped_config("agent_cache_cap = 8", "agent_cache_cap = 3")
        first.type("/reload")
        await first.until(_reports("A reload is scheduled"))
        first.type("/reload cancel")
        await first.until(_reports("The pending reload was called off."))

        first.disconnect()
        await _ended(serving)
    finally:
        blocking.release.set()
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)

    second = await _connect_once(app)
    # Nothing was carried out: the edit is still unapplied, and no outcome is reported.
    assert [build.agent_cache_cap for build in builds] == [8, 8]
    assert not any(text.startswith("Reloaded:") for text in second.reports())
    assert not config.lifecycle_note_path.exists()


def _held_teardown(monkeypatch, hold: asyncio.Event) -> asyncio.Event:
    """Hold every assistant's teardown open after it has closed, until ``hold`` is set.

    Returns the event set once an assistant's ``aclose`` has finished. Between the two, the assistant's
    store is closed and its ``run`` has not returned, so the pump is still applying frames: the window a
    control the page sends while waiting on a reload lands in.
    """
    from kokua.core.assistant import Assistant

    closed = asyncio.Event()
    real_aclose = Assistant.aclose

    async def aclose(self):
        await real_aclose(self)
        closed.set()
        await hold.wait()

    monkeypatch.setattr(Assistant, "aclose", aclose)
    return closed


def _pump_ended(monkeypatch) -> asyncio.Event:
    """Return an event set when a connection's pump has finished: the sentinel it feeds last is its end."""
    ended = asyncio.Event()
    real_feed = WebChannel.feed

    async def feed(self, text):
        await real_feed(self, text)
        if text is None:
            ended.set()

    monkeypatch.setattr(WebChannel, "feed", feed)
    return ended


def _count_carry_outs(monkeypatch) -> list:
    from kokua.frontends import web as web_frontend

    calls = []
    real_carry_out = web_frontend.carry_out

    def carry_out(*args, **kwargs):
        calls.append(args[0])
        return real_carry_out(*args, **kwargs)

    monkeypatch.setattr(web_frontend, "carry_out", carry_out)
    return calls


async def test_web_a_control_in_flight_as_the_assistant_ends_ends_the_connection_quietly(monkeypatch):
    """A control already being applied when the drain finished, which then fails against the closed
    assistant, used to end the connection with an exception group and a server traceback."""
    import json

    from kokua.core.assistant import Assistant
    from kokua.core.lifecycle import Action

    started = asyncio.Event()
    # Held until the pump has seen the failure, which is the order the bug needs: released any sooner,
    # `run` returns and cancels the pump before it wakes to the failed control, masking it.
    closed = _held_teardown(monkeypatch, _pump_ended(monkeypatch))

    async def select(self, conversation_id):
        started.set()
        await closed.wait()
        raise ValueError("I/O operation on closed file.")

    # `select` catches only a model client failure, so anything else it raises escapes the applier.
    monkeypatch.setattr(Assistant, "select_conversation", select)
    carried = _count_carry_outs(monkeypatch)
    app, _, builds, assistants = _lifecycle_app(monkeypatch)
    first = _WatchedSocket()
    serving = await _serve(app, first)
    _edit_shipped_config("agent_cache_cap = 8", "agent_cache_cap = 3")
    first.type(json.dumps({"type": "select", "id": "anything"}))
    await asyncio.wait_for(started.wait(), timeout=_RECEIVE_DEADLINE)
    # Asked for directly: a typed /reload would queue behind the control the applier is still inside.
    await assistants[0].request_lifecycle(Action.RELOAD, source="command", conversation_id=None)

    await _ended(serving)
    assert len(carried) == 1
    await _connect_once(app, until=_reports("Reloaded:"))
    assert [build.agent_cache_cap for build in builds] == [8, 3]


async def test_web_a_control_sent_as_the_assistant_ends_is_dropped(monkeypatch):
    """A control the page sends once the drain has finished is not applied to the assistant tearing down."""
    import json
    import logging

    from kokua.core.assistant import Assistant
    from kokua.core.lifecycle import Action

    started, settled = asyncio.Event(), asyncio.Event()
    closed = _held_teardown(monkeypatch, settled)
    applied = []

    async def apply_settings(self, incoming):
        started.set()
        await closed.wait()

    async def new_conversation(self):
        applied.append(None)
        settled.set()
        raise ValueError("I/O operation on closed file.")

    class _Dropped(logging.Handler):
        def emit(self, record):
            if record.getMessage().startswith("Dropped a frame"):
                settled.set()

    handler = _Dropped(level=logging.DEBUG)
    web_logger = logging.getLogger("kokua.frontends.web")
    # `setLevel` rather than assigning `level`: it clears the logger's cached answer to `isEnabledFor`.
    level = web_logger.level
    web_logger.setLevel(logging.DEBUG)
    web_logger.addHandler(handler)
    monkeypatch.setattr(Assistant, "apply_settings", apply_settings)
    monkeypatch.setattr(Assistant, "new_conversation", new_conversation)
    carried = _count_carry_outs(monkeypatch)
    app, _, _, assistants = _lifecycle_app(monkeypatch)
    first = _WatchedSocket()
    serving = await _serve(app, first)
    try:
        first.type(json.dumps({"type": "settings", "values": {}}))
        await asyncio.wait_for(started.wait(), timeout=_RECEIVE_DEADLINE)
        # Queued behind the control the applier is inside, so it is taken up only once the store has closed.
        first.type(json.dumps({"type": "new"}))
        await assistants[0].request_lifecycle(Action.RELOAD, source="command", conversation_id=None)

        await _ended(serving)
    finally:
        web_logger.removeHandler(handler)
        web_logger.setLevel(level)
    assert applied == []
    assert len(carried) == 1


async def test_web_a_restart_pending_as_the_server_stops_is_not_carried_out(monkeypatch):
    """Ctrl-C or a termination signal closes the socket during the drain the way a page closing does. The
    user wants out, so the restart is dropped: no exec, and no note for a restart that never happened."""
    from kokua.core import lifecycle

    blocking, factory = _blocking_first_conversation()
    restarts, stopping = [], []
    app, config, _, _ = _lifecycle_app(
        monkeypatch, client_factory=factory, on_restart=lambda: restarts.append(None), stopping=lambda: bool(stopping)
    )
    first = _WatchedSocket()
    serving = await _serve(app, first)
    try:
        first.type("a long job")
        await asyncio.wait_for(blocking.started.wait(), timeout=_RECEIVE_DEADLINE)
        first.type("/restart")
        await first.until(_reports("A restart is scheduled"))

        # What uvicorn does on a signal: it marks itself exiting, then closes every connection.
        stopping.append(True)
        first.disconnect()
        await _ended(serving)
    finally:
        blocking.release.set()
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)

    assert restarts == []
    assert not lifecycle.restart_requested()
    assert not config.lifecycle_note_path.exists()


async def test_web_a_connection_waiting_out_a_restart_builds_nothing_and_leaves_the_note(monkeypatch):
    """A refreshed page connects into the teardown of the connection it replaced, and waits on the guard.
    When that teardown carries out a restart, the waiting connection must not build an assistant on the old
    config, whose `start()` would consume the note meant for the new process. It closes without a frame, so
    the page retries rather than reading the close as a refusal."""
    from kokua.core import lifecycle
    from kokua.frontends import web as web_frontend

    torn_down, finished = asyncio.Event(), asyncio.Event()

    class SlowTeardown(web_frontend.Assistant):
        async def run(self) -> None:
            try:
                await super().run()
            finally:
                torn_down.set()
                await finished.wait()

    monkeypatch.setattr(web_frontend, "Assistant", SlowTeardown)
    blocking, factory = _blocking_first_conversation()
    stopping = []
    app, config, builds, _ = _lifecycle_app(
        monkeypatch, client_factory=factory, on_restart=lambda: stopping.append(True), stopping=lambda: bool(stopping)
    )
    first = _WatchedSocket()
    serving = await _serve(app, first)
    second = _WatchedSocket()
    waiting = None
    try:
        first.type("a long job")
        await asyncio.wait_for(blocking.started.wait(), timeout=_RECEIVE_DEADLINE)
        first.type("/restart")
        await first.until(_reports("A restart is scheduled"))
        first.disconnect()  # the page refreshing during the drain
        await asyncio.wait_for(torn_down.wait(), timeout=_RECEIVE_DEADLINE)

        waiting = asyncio.create_task(app(_ws_scope(), second.receive, second.send))
        # Accepted, then parked on the guard with nothing in between that yields.
        await second.until(lambda sock: any(message["type"] == "websocket.accept" for message in sock.sent))
        assert not waiting.done()

        finished.set()
        await _ended(serving)
        await _ended(waiting)
    finally:
        finished.set()
        blocking.release.set()
        for task in (serving, waiting):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (serving, waiting) if task is not None), return_exceptions=True)

    assert stopping == [True]
    assert len(builds) == 1
    assert second.frames() == []
    assert [message.get("code") for message in second.sent if message["type"] == "websocket.close"] == [1012]
    note = lifecycle.consume_note(config.lifecycle_note_path)
    assert note is not None and note.text.startswith("Restarted")


@pytest.mark.parametrize(
    ("fail_starts", "raise_on", "caps", "note"),
    [
        # The reloaded config's own build fails for a reason no config describes.
        ((), {2: RuntimeError("the page closed mid-connect")}, [8, 3, 3], "Reloaded:"),
        # The reloaded config fails to start, then the fallback's build fails for such a reason.
        ({2}, {3: RuntimeError("the page closed mid-connect")}, [8, 3, 8, 8], "The reload failed"),
    ],
)
async def test_web_a_note_survives_a_build_that_fails_for_another_reason(
    monkeypatch, fail_starts, raise_on, caps, note
):
    """A connection that fails while connecting, for a reason the outcome does not describe, leaves the
    outcome for the next connection to deliver rather than losing it."""
    app, _, builds, _ = _lifecycle_app(monkeypatch, fail_starts=fail_starts, raise_on=raise_on)
    first = _WatchedSocket()
    serving = await _serve(app, first)
    _edit_shipped_config("agent_cache_cap = 8", "agent_cache_cap = 3")
    first.type("/reload")
    await _ended(serving)

    failing = _WatchedSocket()
    failing.disconnect()
    with pytest.raises(RuntimeError, match="mid-connect"):
        await asyncio.wait_for(app(_ws_scope(), failing.receive, failing.send), timeout=_RECEIVE_DEADLINE)

    await _connect_once(app, until=_reports(note))
    assert [build.agent_cache_cap for build in builds] == caps


def _unwritable_note(config) -> None:
    """Make every note write under ``config`` fail, the way a full or read-only disk does."""
    path = config.lifecycle_note_path
    path.with_name(path.name + ".tmp").mkdir(parents=True)


async def test_web_a_note_that_cannot_be_written_is_dropped_not_retried(monkeypatch, caplog):
    """A note is a courtesy. A write that raised failed the connection building on it, and since the note is
    held again for the next connection, every reconnect after it, so a disk problem refused the page for good."""
    app, config, builds, _ = _lifecycle_app(monkeypatch)
    first = _WatchedSocket()
    serving = await _serve(app, first)
    _edit_shipped_config("agent_cache_cap = 8", "agent_cache_cap = 3")
    _unwritable_note(config)
    first.type("/reload")
    await _ended(serving)

    with caplog.at_level("WARNING", logger="kokua.core.lifecycle"):
        second = await _connect_once(app)
    third = await _connect_once(app)

    assert [build.agent_cache_cap for build in builds] == [8, 3, 3]
    assert not any(text.startswith("Reloaded:") for text in second.reports() + third.reports())
    assert any("Dropped the lifecycle note" in record.getMessage() for record in caplog.records)


async def test_web_a_restart_whose_note_cannot_be_written_still_restarts(monkeypatch):
    from kokua.core import lifecycle

    restarts = []
    app, config, builds, _ = _lifecycle_app(monkeypatch, on_restart=lambda: restarts.append(None))
    _unwritable_note(config)
    first = _WatchedSocket()
    serving = await _serve(app, first)
    first.type("/restart")
    await _ended(serving)

    assert restarts == [None]
    assert lifecycle.restart_requested()
    assert not config.lifecycle_note_path.exists()


async def test_web_a_carry_out_that_raises_keeps_serving_the_running_config(monkeypatch):
    from kokua.frontends import web as web_frontend

    def carry_out(*args, **kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(web_frontend, "carry_out", carry_out)
    app, _, builds, _ = _lifecycle_app(monkeypatch)
    first = _WatchedSocket()
    serving = await _serve(app, first)
    _edit_shipped_config("agent_cache_cap = 8", "agent_cache_cap = 3")
    first.type("/reload")

    await _ended(serving)
    second = await _connect_once(app, until=_reports("No space left on device"))
    assert [build.agent_cache_cap for build in builds] == [8, 8]
    assert any(text.startswith("The config check failed") for text in second.reports())


async def test_web_a_start_cancelled_part_way_releases_what_the_assistant_opened(tmp_path, monkeypatch):
    """A page closing mid-connect cancels the build, which a release on `Exception` alone never saw: the
    session store and every MCP connection `start` had reached stayed open for the life of the process."""
    from kokua.frontends import web as web_frontend

    starting, started = [], asyncio.Event()

    async def start_that_hangs(self, progress=None):
        starting.append(self)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(web_frontend.Assistant, "start", start_that_hangs)
    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    sock = _WatchedSocket()
    serving = asyncio.create_task(app(_ws_scope(), sock.receive, sock.send))
    await asyncio.wait_for(started.wait(), timeout=_RECEIVE_DEADLINE)
    serving.cancel()
    await asyncio.gather(serving, return_exceptions=True)

    (assistant,) = starting
    assert assistant._closed
    assert assistant._store._db._opened is False


def test_web_app_built_without_a_resolver_cannot_reload(tmp_path):
    from starlette.testclient import TestClient

    app = build_app(_config(tmp_path), client=MockAsyncModelClient([]))
    with TestClient(app).websocket_connect("/ws") as ws:
        _drain_until_limit(ws, "ready")
        ws.send_text("/reload")
        reply = _drain_until_limit(ws, "notification")

    assert reply["text"] == "This front end cannot reload, so nothing was scheduled."


async def test_an_opening_catch_up_user_item_is_marked_as_kokuas():
    """A conversation Kokua opened has no bubble the page drew itself, so this record is the only one the
    running turn has, and it must say whose words they are."""
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    channel.begin_catch_up("viewed", "Use the `about-you` skill to begin.", opening=True)

    await channel.send_history([], {})

    [item] = ws.frames[-1]["items"]
    assert (item["type"], item["from"]) == ("user", "kokua")


async def test_a_completion_turns_catch_up_item_is_labeled_as_the_workers():
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    record = {"handle": "bg-1", "label": "r", "outcome": "answer", "request": "research X"}
    channel.begin_catch_up("viewed", '[Background task bg-1 "r" finished]\nX.', background=record)

    await channel.send_history([], {})

    [item] = ws.frames[-1]["items"]
    # The outcome too, so the page can say how the task ended; the request is the reviewer's, not the page's.
    assert item == {
        "type": "user",
        "text": '[Background task bg-1 "r" finished]\nX.',
        "ts": item["ts"],
        "from": "background",
        "handle": "bg-1",
        "label": "r",
        "outcome": "answer",
    }


async def _web_assistant(tmp_path):
    from kokua.core.assistant import Assistant

    ws = _FakeWS()
    channel = WebChannel(ws)
    clients: dict = {}
    assistant = await Assistant.create(
        _config(tmp_path),
        channel,
        client_factory=lambda cid: clients.setdefault(cid, MockAsyncModelClient(["Noted."])),
    )
    channel.active_conversation_id = assistant.active_id
    return assistant, ws


async def test_a_completion_turn_on_the_viewed_conversation_appends_its_marker_without_repainting(tmp_path):
    """Nothing else draws the input of a turn the server started, and a repaint would wipe what the page holds that
    no record does (a running worker's latest frames, a bubble just typed), so the marker is appended live."""
    from kokua.core.background import BackgroundOutcome
    from tests.helpers import settle_background

    assistant, ws = await _web_assistant(tmp_path)
    viewed = assistant.active_id
    outcome = BackgroundOutcome(viewed, "bg-1", "r", "answer", "X is fine.", "research X")

    assistant._deliver_background(outcome)
    await settle_background(assistant)

    types = [frame["type"] for frame in ws.frames]
    assert "history" not in types
    marker = ws.frames[types.index("background_result")]["item"]
    assert marker == {
        "text": outcome.text(),
        "ts": marker["ts"],
        "token": outcome.token,
        "from": "background",
        "handle": "bg-1",
        "label": "r",
        "outcome": "answer",
        "source": "worker",
    }
    # Before the reply, which streams below it; the turn's save names the marker, so its controls land on it.
    assert types.index("background_result") < types.index("done")
    assert ws.frames[types.index("turn_saved")]["token"] == outcome.token


async def test_a_completion_turn_off_screen_sends_no_marker(tmp_path):
    """Its catch-up record is what a switch into the conversation draws."""
    from kokua.core.background import BackgroundOutcome
    from tests.helpers import settle_background

    assistant, ws = await _web_assistant(tmp_path)
    first = assistant.active_id
    await assistant.new_conversation()

    assistant._deliver_background(BackgroundOutcome(first, "bg-1", "r", "answer", "X is fine.", "research X"))
    await settle_background(assistant)

    assert not [frame for frame in ws.frames if frame["type"] in ("background_result", "history")]


async def test_a_repaint_draws_a_running_background_workers_card_at_its_spawning_turn(tmp_path):
    """A running worker's events are in no record until it finishes, so a switch back would otherwise draw nothing
    of its card, and with the card its Stop."""
    from kokua.core.background import TurnSpawns, current_turn_spawns
    from kokua.core.subagents import subagent_events
    from tests.helpers import settle_background

    assistant, ws = await _web_assistant(tmp_path)
    viewed = assistant.active_id
    session = assistant._book.get(viewed)
    session.messages = [
        {"role": "user", "content": "research X in the background"},
        {"role": "assistant", "content": "Started bg-1."},
    ]
    assistant._book.save(session)
    release = asyncio.Event()

    async def run(handle):
        create = {"id": "s1", "role": "researcher", "task": "look into X", "status": "running"}
        subagent_events.get().append({**create, "arguments": {"task": "look into X", "background": handle}})
        await release.wait()
        return "X is fine."

    # As if started by the turn at index 0, which has since recorded.
    token = current_turn_spawns.set(TurnSpawns(events=[], user_index=0, recorded=True))
    try:
        assistant._background.start(viewed, "r", "look into X", "research X", run)
    finally:
        current_turn_spawns.reset(token)
    await asyncio.sleep(0)

    await assistant._ui.show_history(*assistant.history_view())
    history = ws.frames[-1]
    stored = assistant._book.get(viewed).metadata.get("subagent")
    release.set()
    await settle_background(assistant)

    [card] = [item for item in history["items"] if item["type"] == "subagent"]
    assert (card["id"], card["status"], card["arguments"]["background"]) == ("s1", "running", "bg-1")
    assert stored is None  # added to the view only; the store gets the card when the worker finishes


async def test_an_ordinary_catch_up_user_item_has_no_sender():
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.active_conversation_id = "viewed"
    channel.begin_catch_up("viewed", "ping")

    await channel.send_history([], {})

    assert "from" not in ws.frames[-1]["items"][0]


def test_console_lines_match_uvicorns_and_do_not_stack(tmp_path, capsys):
    """Kokua's terminal lines read as uvicorn's do (``INFO:     ...``), and every app built replaces the
    console handler rather than adding one, or a second build would print each line twice."""
    import logging

    build_app(_config(tmp_path))
    build_app(_config(tmp_path))
    logging.getLogger("kokua.frontends.web.console").info("Kokua is ready (started in 2.9 s).")

    assert capsys.readouterr().err == "INFO:     Kokua is ready (started in 2.9 s).\n"


def test_the_debug_access_summary_matches_uvicorns_lines(tmp_path, capsys):
    """At DEBUG the web front end prints each agent's access summary through its console logger, before
    uvicorn's own startup lines, so the summary reads in their format rather than as bare lines."""
    from kokua.cli import build_arg_parser
    from kokua.frontends.web import _server

    _server(_config(tmp_path, log_level="DEBUG"), build_arg_parser("kokua-web").parse_args([]))

    lines = capsys.readouterr().err.splitlines()
    assert any(line.startswith("INFO:     assistant: ") for line in lines)
    assert not any(line.startswith("assistant: ") for line in lines)


# --- attached documents: the frame, the pump, the channel, and the route ----------------------------


def _data_url(raw: bytes, mime: str = "application/octet-stream") -> str:
    import base64

    return f"data:{mime};base64," + base64.b64encode(raw).decode()


def test_parse_input_reads_documents_beside_images():
    import json

    from kokua.frontends.web import _parse_input

    frame = {
        "type": "input",
        "text": "read",
        "images": ["data:x"],
        "documents": [{"name": "r.pdf", "dataUrl": "data:application/pdf;base64,eA=="}, {"name": 3}, "nope"],
    }

    assert _parse_input(json.dumps(frame)) == (
        "read",
        ["data:x"],
        None,
        None,
        [("r.pdf", "data:application/pdf;base64,eA==")],
    )


def test_web_channel_feed_input_puts_documents_on_the_message_metadata():
    from kokua.attachments import Attachment

    document = Attachment(name="n.md", src="/attachments/" + "a" * 64 + ".md", text="hi", total_chars=2)

    async def run():
        channel = WebChannel(_FakeWS())
        await channel.feed_input("look", [], documents=[document])
        await channel.feed_input("plain", [])
        await channel.feed(None)
        return [m async for m in channel.receive()]

    with_documents, without = asyncio.run(run())

    assert with_documents.metadata["documents"] == [document]
    assert "documents" not in without.metadata


def _capture_documents(monkeypatch) -> list:
    """Every `documents` list the pump hands the channel, recorded on the way through."""
    captured: list = []
    original = WebChannel.feed_input

    async def recording(self, text, image_paths, thinking=None, token=None, documents=None):
        captured.append(documents)
        await original(self, text, image_paths, thinking=thinking, token=token, documents=documents)

    monkeypatch.setattr(WebChannel, "feed_input", recording)
    return captured


def _send_and_collect(app, frame: dict) -> list[dict]:
    import json

    from starlette.testclient import TestClient

    frames = []
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(frame))
        while True:
            received = ws.receive_json()
            frames.append(received)
            if received["type"] == "done":
                return frames


def test_a_documents_frame_reaches_the_channel_as_attachment_records(tmp_path, monkeypatch):
    captured = _capture_documents(monkeypatch)
    cfg = _config(tmp_path)
    app = build_app(cfg, client=MockAsyncModelClient(["ok"]))

    _send_and_collect(
        app, {"type": "input", "text": "hi", "documents": [{"name": "n.txt", "dataUrl": _data_url(b"plain words")}]}
    )

    (documents,) = captured
    assert documents[0].text == "plain words"
    assert documents[0].src.startswith("/attachments/")
    assert (cfg.attachments_path / documents[0].src.removeprefix("/attachments/")).read_bytes() == b"plain words"


def test_a_document_over_the_message_limit_is_dropped_with_a_notice(tmp_path, monkeypatch):
    import json

    from kokua import attachments

    monkeypatch.setattr(attachments, "MAX_MESSAGE_BYTES", 10)
    captured = _capture_documents(monkeypatch)
    app = build_app(_config(tmp_path), client=MockAsyncModelClient(["ok"]))
    frame = {
        "type": "input",
        "text": "hi",
        "documents": [
            {"name": "small.txt", "dataUrl": _data_url(b"12345")},
            {"name": "big.txt", "dataUrl": _data_url(b"123456")},
        ],
    }

    frames = _send_and_collect(app, frame)

    assert [document.name for document in captured[0]] == ["small.txt"]
    assert any("big.txt" in json.dumps(f) and "10 MB" in json.dumps(f) for f in frames)


def test_a_document_with_an_unlisted_suffix_is_dropped_with_a_notice(tmp_path, monkeypatch):
    import json

    captured = _capture_documents(monkeypatch)
    cfg = _config(tmp_path)
    app = build_app(cfg, client=MockAsyncModelClient(["ok"]))

    frames = _send_and_collect(
        app, {"type": "input", "text": "hi", "documents": [{"name": "x.html", "dataUrl": _data_url(b"<script>")}]}
    )

    assert captured == [None]
    assert not cfg.attachments_path.exists() or not any(cfg.attachments_path.iterdir())
    assert any("x.html" in json.dumps(f) and ".md" in json.dumps(f) for f in frames)


def test_a_truncated_documents_notice_reaches_the_page(tmp_path):
    import json

    app = build_app(_config(tmp_path), client=MockAsyncModelClient(["ok"]))

    frames = _send_and_collect(
        app, {"type": "input", "text": "hi", "documents": [{"name": "long.txt", "dataUrl": _data_url(b"a" * 50_000)}]}
    )

    assert any("long.txt" in json.dumps(f) and "40,000" in json.dumps(f) for f in frames)


def test_attachments_route_serves_an_allowed_file_with_its_type_and_nosniff(tmp_path):
    from starlette.testclient import TestClient

    from kokua import attachments

    cfg = _config(tmp_path)
    reference = attachments.save(cfg.attachments_path, "r.pdf", b"%PDF-1.4 fake")

    response = TestClient(build_app(cfg, client=MockAsyncModelClient([]))).get(reference)

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content == b"%PDF-1.4 fake"


def test_attachments_route_refuses_traversal_and_unlisted_names(tmp_path):
    from starlette.testclient import TestClient

    cfg = _config(tmp_path)
    cfg.attachments_path.mkdir(parents=True)
    planted = "b" * 64 + ".html"
    (cfg.attachments_path / planted).write_text("<script>alert(1)</script>")
    client = TestClient(build_app(cfg, client=MockAsyncModelClient([])))

    assert client.get("/attachments/" + planted).status_code == 404
    assert client.get("/attachments/..%2Fsessions.json").status_code == 404
    assert client.get("/attachments/" + "c" * 64 + ".pdf").status_code == 404


async def test_catch_up_records_typed_text_and_document_items():
    from kokua.attachments import Attachment, compose

    document = Attachment(name="r.pdf", src="/attachments/" + "e" * 64 + ".pdf", text="secretword", total_chars=10)
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.begin_catch_up("running", compose("hi", [document]), [])
    channel.active_conversation_id = "running"
    await channel.send_history([], {})

    items = [item for item in ws.frames[-1]["items"] if item["type"] in ("user", "document")]
    assert [(item["type"], item.get("text") or item.get("name")) for item in items] == [
        ("user", "hi"),
        ("document", "r.pdf"),
    ]
    assert items[1]["url"] == document.src and items[1]["from"] == "user"
    assert "secretword" not in str(ws.frames[-1])


async def test_send_notice_emits_a_notice_frame_not_a_proactive_message():
    ws = _FakeWS()
    channel = WebChannel(ws)

    await channel.send_notice("long.txt is longer than one message can carry")

    assert ws.frames == [{"type": "notice", "text": "long.txt is longer than one message can carry"}]


async def test_catch_up_document_items_say_whether_they_were_cut():
    from kokua.attachments import Attachment, compose

    document = Attachment(name="long.pdf", src="/attachments/" + "e" * 64 + ".pdf", text="x", total_chars=9)
    ws = _FakeWS()
    channel = WebChannel(ws)
    channel.begin_catch_up("running", compose("hi", [document]), [])
    channel.active_conversation_id = "running"
    await channel.send_history([], {})

    (item,) = [item for item in ws.frames[-1]["items"] if item["type"] == "document"]
    assert item["truncated"] is True and item["unreadable"] is None


def test_a_message_whose_documents_all_drop_runs_no_turn(tmp_path, monkeypatch):
    import json

    from starlette.testclient import TestClient

    captured = _capture_documents(monkeypatch)
    app = build_app(_config(tmp_path), client=MockAsyncModelClient(["ok"]))
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "input", "text": "", "documents": [{"name": "a.txt", "dataUrl": "garbage"}]}))
        ws.send_text(json.dumps({"type": "input", "text": "hi"}))
        while ws.receive_json()["type"] != "done":
            pass

    assert captured == [None]


# --- a backgrounded turn's gated call waits for the user --------------------------------------------


def _gated_app(tmp_path, *, then=lambda conversation_id: MockAsyncModelClient([])):
    """The app on a config gating ``config.update_config``, whose first conversation's turn calls it.

    Every later conversation's client comes from ``then``.
    """
    from tests.fakes import _StreamsToolRequestOnce

    clients = [_StreamsToolRequestOnce("update_config", {"section": "planning", "key": "plan_review", "value": "true"})]

    def factory(conversation_id):
        return clients.pop(0) if clients else then(conversation_id)

    return build_app(
        _config(tmp_path, default_confirm=["config.update_config"], generate_titles=False), client_factory=factory
    )


def _frames_of(sock: _AsgiSocket, kind: str, *, after: int = 0) -> list[dict]:
    return [frame for frame in sock.frames()[after:] if frame["type"] == kind]


async def _start_the_gated_turn(sock: _WatchedSocket) -> str:
    """Send the message whose turn makes the gated call, and wait for its prompt. Returns its conversation."""
    sock.type("turn planning review on")
    await sock.until(lambda s: _frames_of(s, "approval"))
    return _frames_of(sock, "approval")[0]["conversation_id"]


async def _leave_a_waiting_call(sock: _WatchedSocket) -> str:
    """Start the gated turn, then move to a new conversation. Returns the conversation left waiting."""
    import json

    waiting = await _start_the_gated_turn(sock)
    sock.type(json.dumps({"type": "new"}))
    await sock.until(lambda s: _frames_of(s, "notification"))  # the card saying a call waits there
    return waiting


async def test_switching_in_draws_a_waiting_prompt_after_the_history_frame(tmp_path):
    """The history frame replaces the whole transcript, so a prompt sent ahead of it is wiped unseen and
    the call waits with nothing on screen. The page's select asks after its repaint."""
    import json

    sock = _WatchedSocket()
    serving = await _serve(_gated_app(tmp_path), sock)
    try:
        waiting = await _leave_a_waiting_call(sock)
        mark = len(sock.frames())

        sock.type(json.dumps({"type": "select", "id": waiting}))
        await sock.until(lambda s: _frames_of(s, "approval", after=mark))

        kinds = [frame["type"] for frame in sock.frames()[mark:]]
        assert kinds.index("history") < kinds.index("approval")
        assert _frames_of(sock, "approval", after=mark)[0]["conversation_id"] == waiting
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


async def test_a_select_that_fails_to_build_asks_again_where_the_user_stayed(tmp_path):
    """The select withdrew the prompt before the build failed, and the pointer reverted to the
    conversation the user was on. Nothing repaints it, so the call is asked again there at once."""
    import json

    from kokua.core.assistant import ModelClientError

    def unbuildable(conversation_id):
        raise ModelClientError("model no longer available")

    sock = _WatchedSocket()
    serving = await _serve(_gated_app(tmp_path, then=unbuildable), sock)
    try:
        waiting = await _start_the_gated_turn(sock)
        mark = len(sock.frames())

        sock.type(json.dumps({"type": "select", "id": "no-such-conversation-yet"}))
        await sock.until(lambda s: _frames_of(s, "approval", after=mark))

        assert _frames_of(sock, "prompt_retired", after=mark)  # the switch took the first prompt down
        assert any("could not be opened" in text for text in sock.texts())
        assert _frames_of(sock, "approval", after=mark)[0]["conversation_id"] == waiting
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


async def test_a_typed_y_in_another_conversation_starts_a_turn_there(tmp_path):
    """A typed answer names no call, so it answers only a call in the conversation in view: a "y" meant
    for what the user is reading starts a turn there, and the call waiting elsewhere still waits."""
    import json

    sock = _WatchedSocket()
    serving = await _serve(_gated_app(tmp_path, then=lambda conversation_id: MockAsyncModelClient(["sure"])), sock)
    try:
        waiting = await _leave_a_waiting_call(sock)
        mark = len(sock.frames())

        sock.type("y")
        await sock.until(lambda s: _frames_of(s, "done", after=mark))
        assert {"type": "token", "text": "sure"} in sock.frames()[mark:]
        assert not _frames_of(sock, "approval", after=mark)

        mark = len(sock.frames())
        sock.type(json.dumps({"type": "select", "id": waiting}))
        await sock.until(lambda s: _frames_of(s, "approval", after=mark))  # still waiting, so asked again
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


def test_a_settings_refusal_naming_several_conversations_asks_to_answer_them():
    from kokua.core.interaction import DecisionWaiting
    from kokua.frontends.web import _waiting_refusal

    assert _waiting_refusal(DecisionWaiting(["Release notes", "Taxes"])) == (
        "Those settings were not applied: 'Release notes', 'Taxes' are waiting for your answer. "
        "Answer them, then save again."
    )
    assert _waiting_refusal(DecisionWaiting(["Taxes"])).endswith("Answer it, then save again.")


async def test_a_settings_save_while_a_call_waits_is_refused_and_puts_the_controls_back(tmp_path):
    """Answered at once rather than queued behind the call, whose answer would arrive on this same
    socket, and followed by the settings frame so the page's controls return to what is in force."""
    import json

    sock = _WatchedSocket()
    serving = await _serve(_gated_app(tmp_path), sock)
    try:
        await _start_the_gated_turn(sock)
        mark = len(sock.frames())

        sock.type(json.dumps({"type": "settings", "values": {"planning.plan_review": True}}))
        await sock.until(lambda s: _frames_of(s, "settings", after=mark))

        (refusal,) = [frame["text"] for frame in _frames_of(sock, "message", after=mark)]
        assert refusal == (
            "Those settings were not applied: 'New conversation' is waiting for your answer. "
            "Answer it, then save again."
        )
        assert _frames_of(sock, "settings", after=mark)[0]["values"]["planning.plan_review"] is False
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


def test_a_pasted_oauth_callback_is_delivered_or_refused_with_its_reason(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from kokua.frontends import web

    delivered = []

    async def deliver(pasted: str) -> None:
        if "state=" not in pasted:
            raise web.CallbackNotAccepted("not the address")
        delivered.append(pasted)

    monkeypatch.setattr(web, "deliver_callback", deliver)
    page = TestClient(build_app(_config(tmp_path), client=MockAsyncModelClient([])))

    accepted = page.post("/oauth-callback", content="http://localhost/callback?code=c&state=s")
    refused = page.post("/oauth-callback", content="nonsense")

    assert accepted.status_code == 204 and delivered == ["http://localhost/callback?code=c&state=s"]
    assert (refused.status_code, refused.text) == (409, "not the address")
