"""Kokua's terminal channel: AIMU's ``CLIChannel`` plus the commands a terminal needs of its own.

Only three, and that is the point of the boundary. ``/stop``, ``/diag``, and the conversation commands
(``/new``, ``/conversations``, ``/switch``) are typed here but handled in ``Assistant._serve_channel``,
because what they act on is core state a channel has no route to. What is left for this module is
what belongs to the terminal: making up for what it cannot draw, and offering by typing what the web
page offers as a control.

The terminal can't render images, so ``/attach <path>`` stages a local image file onto the next message
(``ChannelMessage.images``), which the model then reads. A PDF, ``.txt``, or ``.md`` path is staged as a
document instead and read into ``ChannelMessage.metadata["documents"]`` the way the web UI reads one (see
``kokua/attachments.py``), so the serve loop composes it into the message the same way for both. A generated image is published to the turn, and
``ChannelUI.show_artifact`` falls back here to an "Image saved: <path>" line naming the file under
``$KOKUA_HOME/data/images``.

``/think <level>`` is the terminal's half of the per-turn reasoning effort the web composer offers as a
picker. It rides ``ChannelMessage.metadata``, which is the transport-neutral seam the core reads, so
neither channel is a special case there.

``/authorize <address>`` hands back the address a browser on another machine was sent to after approving
an MCP server, as the web page's authorization card does with a field. It is acted on as the line is read,
not in ``receive``, so the credential it holds never becomes a message, and a link posted while the assistant
is still starting can be answered then.

``/attach`` and ``/think`` stage differently on purpose. An attachment is consumed by the message it
rides, since sending the same image again is almost never what someone meant. An effort holds until it is changed,
matching the composer's picker: "think hard for a while" is the request people actually have, and a
one-shot version would mean retyping the level on every message.

One more difference from AIMU's channel is about reading rather than commands. AIMU reads each line with
``asyncio.to_thread(sys.stdin.readline)``, a fresh blocked read per line, and a blocked read cannot be
cancelled. The terminal front end tears an assistant down for a reload while its serve loop sits in that
read, then serves the next assistant on this same channel, so the read left behind would take the next
line typed and the new assistant would never see it. The thread would also sit in the event loop's
default executor, which ``asyncio.run`` joins on its way out, so a restart would wait for a keypress
before it could exec. This channel instead reads stdin with one daemon thread for its whole life
(:class:`_StdinLines`), which neither loses a line to a cancelled wait nor holds up an exit.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from typing import AsyncIterator, Optional, Union

from aimu.aio import CLIChannel as BaseCLIChannel
from aimu.aio.channels.base import ChannelMessage
from aimu.models import StreamChunk, StreamingContentType

from kokua import attachments
from kokua.channels.ui import ending_line
from kokua.mcp.auth import CallbackNotAccepted, deliver_callback

_ATTACH_PREFIX = "/attach "
_AUTHORIZE_COMMAND = "/authorize"
_THINK_COMMAND = "/think"
# The words `/think` takes, in the order they are offered. "default" is the one that is not a level: it
# clears the request, leaving whatever config.toml declares in force.
_THINK_CHOICES = ("default", "off", "low", "medium", "high")


async def _toolset_names(chunks: AsyncIterator[StreamChunk]) -> AsyncIterator[StreamChunk]:
    """Yield ``chunks`` with each tool call renamed ``toolset.tool`` where its toolset is known.

    AIMU's terminal line prints a call's ``name`` and nothing else from the chunk, so the rename is the
    whole of what it takes to show the ``toolset`` key ``ChannelUI`` added. Safe only because nothing
    downstream of this channel reads the name back.
    """
    async for chunk in chunks:
        call = chunk.content
        if chunk.phase == StreamingContentType.TOOL_CALLING and isinstance(call, dict) and call.get("toolset"):
            chunk = chunk._replace(content={**call, "name": f"{call['toolset']}.{call.get('name')}"})
        yield chunk


def _apply_think(argument: str, current: Optional[str]) -> Optional[str]:
    """Read one ``/think`` argument and report what it did; return the effort to carry from here on.

    ``argument`` arrives already stripped, so a bare ``/think`` and a ``/think`` with trailing spaces are
    the same query rather than one query and one rejected empty level.

    Returns ``current`` unchanged for that query and for an unrecognized word, so a typo costs a message
    of feedback rather than the effort the user had already set.
    """
    if not argument:
        print(f"[think] {current or 'default'}", flush=True)
        return current
    choice = argument.lower()
    if choice == "default":
        print("[think] default (the effort your config declares)", flush=True)
        return None
    if choice in _THINK_CHOICES:
        print(f"[think] {choice} (every message from here, until /think default)", flush=True)
        return choice
    print(f"[think] not a level: {argument!r}. Try: {', '.join(_THINK_CHOICES)}", file=sys.stderr, flush=True)
    return current


async def _authorize(address: str) -> None:
    try:
        await deliver_callback(address)
    except CallbackNotAccepted as error:
        print(f"[authorize] {error}", file=sys.stderr, flush=True)
    else:
        print("[authorize] received", flush=True)


class _StdinLines:
    """Lines from ``stream``, read by one daemon thread that outlives every receive loop reading them.

    A wait cancelled here loses nothing, since the line lands in the queue for whoever reads next, and a
    daemon thread is not joined when the process exits or execs. End of input is sticky: once the thread
    reads it, every later ``readline`` returns ``""`` at once, as a file at its end does.

    An ``/authorize`` line is acted on here and never queued, so it works while nobody is reading.
    """

    def __init__(self, stream):
        self._stream = stream
        self._lines: asyncio.Queue[str] = asyncio.Queue()
        self._thread: Optional[threading.Thread] = None
        self._authorizing: set[asyncio.Task] = set()
        self.at_eof = False

    async def readline(self) -> str:
        if self.at_eof:
            return ""
        self.start()
        line = await self._lines.get()
        if line == "":
            self.at_eof = True
        return line

    def start(self) -> None:
        """Begin reading, if nothing has yet. Lines queue until someone asks for them."""
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._read, args=(asyncio.get_running_loop(),), name="kokua-stdin", daemon=True
            )
            self._thread.start()

    def _accept(self, line: str) -> None:
        command, _, argument = line.strip().partition(" ")
        if command != _AUTHORIZE_COMMAND:
            self._lines.put_nowait(line)
            return
        task = asyncio.get_running_loop().create_task(_authorize(argument))
        self._authorizing.add(task)  # the loop keeps only a weak reference to a task
        task.add_done_callback(self._authorizing.discard)

    def _read(self, loop: asyncio.AbstractEventLoop) -> None:
        while True:
            line = self._stream.readline()
            try:
                loop.call_soon_threadsafe(self._accept, line)
            except RuntimeError:  # the loop has closed, so nobody is left to read the line
                return
            if line == "":
                return


class CLIChannel(BaseCLIChannel):
    """AIMU's ``CLIChannel`` with ``/attach``, ``/think``, and ``/authorize``, the two plain lines a
    terminal needs to follow a turn (its number and how each tool loop ended), and each tool call shown
    as ``toolset.tool``."""

    url_alert_hint = "To paste it back here, type: /authorize <address>"

    def __init__(self, *, attachments_path: Optional[Path] = None, **kwargs):
        super().__init__(**kwargs)
        self._stdin = _StdinLines(sys.stdin)
        # Where an attached document is stored, as the web UI stores one; None refuses documents.
        self._attachments_path = attachments_path
        # What `/attach` has staged and the effort `/think` set. On the channel rather than in `receive`,
        # because the terminal front end serves every assistant a reload builds on this one channel, each
        # with a receive loop of its own, and a setting the user typed must not end with the assistant.
        self._staged: list[str] = []
        self._staged_documents: list[Path] = []
        self._thinking: Optional[str] = None

    def start_reading(self) -> None:
        """Read stdin from now on, before any receive loop, so ``/authorize`` works during startup."""
        self._stdin.start()

    @property
    def at_eof(self) -> bool:
        """Whether stdin has ended (Ctrl-D, or a closed pipe), which no later receive loop can undo."""
        return self._stdin.at_eof

    async def _messages(self) -> AsyncIterator[ChannelMessage]:
        """AIMU's receive loop, reading through :class:`_StdinLines` instead of a read per line."""
        while True:
            sys.stdout.write(self.prompt)
            sys.stdout.flush()
            line = await self._stdin.readline()
            if line == "":
                return
            text = line.strip()
            if text:
                yield ChannelMessage(text=text, sender="cli", channel=self.name)

    async def send(
        self,
        content: Union[str, AsyncIterator[StreamChunk]],
        *,
        reply_to: Optional[ChannelMessage] = None,
    ) -> None:
        if not isinstance(content, str):
            content = _toolset_names(content)
        await super().send(content, reply_to=reply_to)

    async def send_turn(self, number: int) -> None:
        await self.send(f"[turn {number}]")

    async def send_ending(self, ending: dict) -> None:
        await self.send(ending_line(ending))

    async def _read_documents(self) -> list[attachments.Attachment]:
        """Read the staged documents for the message they ride, printing why any will not reach the model
        whole, as the web UI shows a notice. Off the event loop: a PDF can take seconds to extract."""
        paths, self._staged_documents = self._staged_documents, []
        files = []
        for path in paths:
            try:
                files.append((path.name, path.read_bytes()))
            except OSError as error:
                print(f"[attach] could not read {path.name}: {error}", file=sys.stderr, flush=True)
        if not files:
            return []
        documents, notices = await asyncio.to_thread(attachments.prepare, self._attachments_path, files)
        for notice in notices:
            print(f"[attach] {notice}", flush=True)
        return documents

    async def receive(self) -> AsyncIterator[ChannelMessage]:
        async for message in self._messages():
            text = message.text
            if text.startswith(_ATTACH_PREFIX):
                path = Path(text[len(_ATTACH_PREFIX) :].strip()).expanduser()
                if not path.is_file():
                    print(f"[attach] no such file: {path}", file=sys.stderr, flush=True)
                elif attachments.allowed(path.name) and self._attachments_path is None:
                    print(f"[attach] documents cannot be attached here: {path.name}", file=sys.stderr, flush=True)
                else:
                    if attachments.allowed(path.name):
                        self._staged_documents.append(path)
                    else:
                        self._staged.append(str(path))
                    print(f"[attached] {path.name} (sent with your next message)", flush=True)
                continue
            stripped = text.strip()
            if stripped == _THINK_COMMAND or stripped.startswith(_THINK_COMMAND + " "):
                self._thinking = _apply_think(stripped[len(_THINK_COMMAND) :].strip(), self._thinking)
                continue
            if self._staged:
                message.images, self._staged = self._staged, []
            if self._staged_documents:
                documents = await self._read_documents()
                if documents:
                    message.metadata = {**(message.metadata or {}), "documents": documents}
            if self._thinking is not None:
                # A fresh dict rather than a mutation, so nothing this channel does can be seen by a
                # message object its caller still holds.
                message.metadata = {**(message.metadata or {}), "thinking": self._thinking}
            yield message
