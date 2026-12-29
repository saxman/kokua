"""The terminal channel's own commands: `/think`, and its interaction with `/attach`.

`/attach` has its own coverage in `tests/test_images.py`, where it belongs with the rest of the image
path; what is here is the reasoning-effort command and the two commands sharing one receive loop, plus
the one AIMU default this channel is built on rather than around.
"""

from __future__ import annotations

import asyncio
import io
import os

from aimu.models import StreamChunk, StreamingContentType

from kokua.channels.cli import _THINK_CHOICES, CLIChannel
from kokua.config.file import thinking_request


def _messages(stdin: str, monkeypatch) -> list:
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))

    async def run():
        return [m async for m in CLIChannel().receive()]

    return asyncio.run(run())


def test_think_puts_the_level_on_every_message_that_follows(monkeypatch):
    """Sticky, unlike `/attach`: the web composer's picker holds until it is changed, and a terminal that
    made the user retype the level every message would be a different feature wearing the same name."""
    messages = _messages("/think high\nfirst\nsecond\n", monkeypatch)

    assert [m.text for m in messages] == ["first", "second"]
    assert [m.metadata["thinking"] for m in messages] == ["high", "high"]


def test_think_default_puts_the_configured_effort_back(monkeypatch):
    messages = _messages("/think high\nfirst\n/think default\nsecond\n", monkeypatch)

    assert messages[0].metadata["thinking"] == "high"
    assert "thinking" not in messages[1].metadata


def test_a_message_carries_no_effort_until_one_is_asked_for(monkeypatch):
    messages = _messages("hello\n", monkeypatch)

    assert "thinking" not in messages[0].metadata


def test_an_unrecognized_level_changes_nothing_and_says_so(monkeypatch, capsys):
    messages = _messages("/think high\n/think xhigh\nfirst\n", monkeypatch)

    assert messages[0].metadata["thinking"] == "high", "a rejected level must not clear the good one"
    assert "xhigh" in capsys.readouterr().err


def test_a_bare_think_reports_the_current_level(monkeypatch, capsys):
    messages = _messages("/think medium\n/think\nfirst\n", monkeypatch)

    assert messages[0].metadata["thinking"] == "medium"
    assert "medium" in capsys.readouterr().out


def test_think_and_attach_both_apply_to_the_same_message(tmp_path, monkeypatch):
    image = tmp_path / "photo.png"
    image.write_bytes(b"\x89PNG fake")

    messages = _messages(f"/think low\n/attach {image}\nwhat is this?\n", monkeypatch)

    assert len(messages) == 1
    assert messages[0].images == [str(image)]
    assert messages[0].metadata["thinking"] == "low"


def test_every_offered_level_but_default_is_a_word_the_core_accepts():
    """`_THINK_CHOICES` is its own list on purpose (`/think` offers "default", a word `thinking_request`
    has no case for), but that means nothing here catches the two drifting apart otherwise: a level
    added to one vocabulary and not the other would offer a `/think` choice that silently falls back to
    the configured effort instead of the one just picked."""
    for level in _THINK_CHOICES:
        if level == "default":
            continue
        assert thinking_request(level) is not None


def test_a_bare_channel_streams_reasoning_and_tool_calls():
    """Kokua has no display settings: the terminal shows the loop because AIMU's channel relays those two
    phases unless told not to. Nothing in Kokua passes the flags, so this default is load-bearing, and an
    AIMU that flipped it back would silently reduce Kokua to answers only (see `kokua.aimu_compat`)."""
    channel = CLIChannel()
    assert channel.stream_thinking is True
    assert channel.stream_tools is True


async def test_a_mid_turn_chunk_prints_its_own_marker(capsys):
    """Kokua's `CLIChannel.send` only renames tool calls before handing the stream to AIMU's base
    channel, so a message typed mid-turn reaches the terminal only because that base already prints one.
    This pins that inherited behaviour: an override that took over more of the loop without carrying
    this arm forward would make a redirect typed mid-turn vanish on the one channel with no bubble to
    confirm it landed.

    The marker text is AIMU's own choice, not Kokua's: AIMU renamed the chunk from `STEERING` to
    `INBOX` and relabelled the line it prints from `[steering]` to `[message]` in the same release.
    """

    async def gen():
        yield StreamChunk(StreamingContentType.INBOX, {"text": "use the cache"})

    await CLIChannel().send(gen())
    assert "[message] use the cache" in capsys.readouterr().out


async def test_a_tool_call_prints_as_toolset_dot_tool(capsys):
    async def gen():
        yield StreamChunk(
            StreamingContentType.TOOL_CALLING, {"name": "calculate", "arguments": {}, "toolset": "compute"}
        )
        yield StreamChunk(StreamingContentType.TOOL_CALLING, {"name": "mystery", "arguments": {}})

    await CLIChannel().send(gen())
    out = capsys.readouterr().out
    assert "[tool] compute.calculate()" in out
    assert "[tool] mystery()" in out


async def test_the_terminal_prints_the_turn_line_and_every_ending(capsys):
    from kokua.channels.ui import ChannelUI

    ui = ChannelUI(CLIChannel())
    await ui.show_turn(3)
    await ui.show_ending(
        {"agent": "assistant", "ended_by": "answered", "round": 0, "max_iterations": 10, "error": None}
    )
    await ui.show_ending(
        {"agent": "assistant", "ended_by": "wrap_up", "round": 10, "max_iterations": 10, "error": None}
    )
    assert capsys.readouterr().out.splitlines() == [
        "[turn 3]",
        "[assistant] ended: answered at round 1 of 10",
        "[assistant] ended: tool-use limit of 10 rounds reached; answered on a forced wrap-up call",
    ]


async def test_a_receive_loop_cancelled_mid_read_loses_no_line(monkeypatch):
    """A reload tears one assistant down while its serve loop waits on stdin, then serves the next on the
    same channel. A blocked read cannot be cancelled, so a read per loop would leave the first loop's read
    holding the next line typed, and the second loop would never see it."""
    read_end, write_end = os.pipe()
    monkeypatch.setattr("sys.stdin", os.fdopen(read_end, "r"))
    channel = CLIChannel()
    try:
        first = channel.receive()
        os.write(write_end, b"one\n")
        assert (await anext(first)).text == "one"
        waiting = asyncio.ensure_future(anext(first))
        await asyncio.sleep(0)  # let it reach the read, which is where a reload's teardown cancels it
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)

        os.write(write_end, b"two\n")
        # Bounded, since the failure this guards against is a read that never returns.
        assert (await asyncio.wait_for(anext(channel.receive()), timeout=5)).text == "two"
        assert not channel.at_eof
    finally:
        os.close(write_end)
    assert [message async for message in channel.receive()] == []
    assert channel.at_eof


async def test_an_effort_and_a_staged_file_outlive_the_receive_loop_a_reload_ends(tmp_path, monkeypatch):
    """The terminal front end serves each assistant a reload builds on this one channel, each with a receive
    loop of its own, so what the user typed before the reload has to hold after it."""
    image = tmp_path / "cat.png"
    image.write_bytes(b"png")
    staged = asyncio.Event()

    def printed(*args, **kwargs):
        if args and str(args[0]).startswith("[attached]"):
            staged.set()

    monkeypatch.setattr("kokua.channels.cli.print", printed, raising=False)
    read_end, write_end = os.pipe()
    monkeypatch.setattr("sys.stdin", os.fdopen(read_end, "r"))
    channel = CLIChannel()
    try:
        before = channel.receive()
        os.write(write_end, b"/think high\nfirst\n")
        assert (await anext(before)).metadata["thinking"] == "high"
        waiting = asyncio.ensure_future(anext(before))
        os.write(write_end, f"/attach {image}\n".encode())
        await asyncio.wait_for(staged.wait(), timeout=5)
        waiting.cancel()  # what the reload's teardown does to the old assistant's loop
        await asyncio.gather(waiting, return_exceptions=True)

        os.write(write_end, b"second\n")
        after = await asyncio.wait_for(anext(channel.receive()), timeout=5)
        assert after.text == "second"
        assert after.metadata["thinking"] == "high"
        assert after.images == [str(image)]
    finally:
        os.close(write_end)


# --- /attach takes documents too -------------------------------------------------------------------


def _attach(stdin: str, monkeypatch, attachments_path):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))

    async def run():
        return [m async for m in CLIChannel(attachments_path=attachments_path).receive()]

    return asyncio.run(run())


def test_attach_stages_a_document_onto_the_next_message(tmp_path, monkeypatch, capsys):
    notes = tmp_path / "notes.md"
    notes.write_text("# Notes\nremember the milk")

    messages = _attach(f"/attach {notes}\nsummarize\n", monkeypatch, tmp_path / "attachments")

    (message,) = messages
    assert message.text == "summarize"
    assert message.images is None
    (document,) = message.metadata["documents"]
    assert document.name == "notes.md"
    assert document.text == "# Notes\nremember the milk"
    assert "notes.md" in capsys.readouterr().out


def test_attach_stages_an_image_and_a_document_onto_one_message(tmp_path, monkeypatch):
    image = tmp_path / "photo.png"
    image.write_bytes(b"\x89PNG fake")
    notes = tmp_path / "notes.txt"
    notes.write_text("words")

    (message,) = _attach(f"/attach {image}\n/attach {notes}\nboth\n", monkeypatch, tmp_path / "attachments")

    assert message.images == [str(image)]
    assert [d.name for d in message.metadata["documents"]] == ["notes.txt"]


def test_a_documents_notice_is_printed_when_it_is_cut(tmp_path, monkeypatch, capsys):
    long = tmp_path / "long.txt"
    long.write_text("a" * 50_000)

    (message,) = _attach(f"/attach {long}\nread\n", monkeypatch, tmp_path / "attachments")

    assert message.metadata["documents"][0].truncated
    assert "40,000" in capsys.readouterr().out


def test_a_staged_document_is_consumed_by_the_message_it_rides(tmp_path, monkeypatch):
    notes = tmp_path / "notes.md"
    notes.write_text("x")

    first, second = _attach(f"/attach {notes}\none\ntwo\n", monkeypatch, tmp_path / "attachments")

    assert first.metadata["documents"]
    assert "documents" not in second.metadata


async def test_authorize_is_acted_on_before_anything_receives_and_never_becomes_a_message(monkeypatch, capsys):
    """The address holds an authorization code, so it must not reach the model, and a server connecting at
    startup needs it before the assistant has a receive loop."""
    delivered = asyncio.Queue()
    monkeypatch.setattr("kokua.channels.cli.deliver_callback", delivered.put)
    monkeypatch.setattr(
        "sys.stdin", io.StringIO("first\n/authorize http://localhost/callback?code=c&state=s\nsecond\n")
    )
    channel = CLIChannel()

    channel.start_reading()

    assert await asyncio.wait_for(delivered.get(), 5) == "http://localhost/callback?code=c&state=s"
    assert [message.text async for message in channel.receive()] == ["first", "second"]
    assert "[authorize] received" in capsys.readouterr().out


async def test_authorize_says_why_an_address_was_refused(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("/authorize nonsense\n"))

    assert [message async for message in CLIChannel().receive()] == []
    await asyncio.sleep(0)
    assert "[authorize] That is not the address" in capsys.readouterr().err
