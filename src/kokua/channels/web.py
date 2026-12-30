"""Kokua's browser WebSocket channel: AIMU's ``WebChannel`` plus app-specific frame types.

The generic transport (queue-bridged ``receive()``, streamed ``send()``, the token/thinking/tool/done
frame protocol, and the ``send_frame`` seam) lives in :class:`aimu.aio.channels.web.WebChannel`. This
subclass adds the frames Kokua's richer page needs: a conversation-list sidebar, conversation-history
replay, and tool-call approval prompts. Each is sent through the inherited public ``send_frame``.

Turns on different conversations run concurrently, but only the conversation the user is
currently viewing should stream token/thinking/tool frames; a background turn runs silently and posts a
``notification`` frame on completion instead. The module-level :data:`streaming_conversation` contextvar
carries the running turn's conversation id (set by ``Assistant._handle``/``_proactive`` for the task
running that turn); :meth:`WebChannel._foreground` compares it against
:attr:`WebChannel.active_conversation_id` (the viewed conversation) to decide whether to emit. ``None``
means "no turn context" (e.g. a direct push, or the CLI channel, which has no muting at all) and is
always treated as foreground. ``HumanGate.approve`` reads the same contextvar (against
``Assistant._active_id`` rather than this channel's ``active_conversation_id``) to decide where a gated
tool call is asked: a background turn's call waits, behind an alert card, until the user opens its
conversation, since a prompt drawn into a transcript nobody is reading would ask the wrong reader.

**That decision is made per frame, in :meth:`WebChannel.send_frame`, not once per send.** The viewed
conversation changes mid-turn -- that is the whole point of backgrounding one -- so a check hoisted out
of a streaming loop keeps emitting for a turn the user has already switched away from, and the page
appends the rest of that reply to the conversation now on screen. Muting a frame is therefore keyed off
its *type* (:data:`_TURN_FRAMES`) rather than off when the send started.

Muting a turn is not losing it. Every turn frame is also folded into that conversation's
:class:`_CatchUpRecord`, and a switch-in replays the record on the end of the ``history`` frame, so a
conversation whose turn is still running shows the turn so far and then streams the rest live. The core
opens and drops those records (``begin_catch_up`` / ``end_catch_up``), because only it knows when a turn
starts and when its state reaches the store.
"""

from __future__ import annotations

from collections import Counter
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Optional, Union

from aimu.aio.channels.base import ChannelMessage
from aimu.aio.channels.web import WebChannel as BaseWebChannel
from aimu.models import StreamChunk, StreamingContentType

from kokua.attachments import Attachment, DocumentRef, split
from kokua.images import ROUTE_PREFIX

# The conversation id of the turn currently running in this task (and its awaited children), set by
# Assistant._handle for the duration of the turn and unset (default None) outside any turn. WebChannel
# instances read it to decide whether a turn's frames belong to the conversation being viewed.
streaming_conversation: ContextVar[Optional[str]] = ContextVar("streaming_conversation", default=None)

# True while a proactive/scheduled turn runs in this task (set by Assistant._proactive /
# _run_in_new_session). Unlike streaming_conversation, this does not depend on which conversation is
# viewed: a firing on a channel with no conversation list runs in the viewed conversation and would
# otherwise look foreground, so HumanGate.approve reads this to deny a gated tool for any proactive
# turn (nobody will ever come to confirm an unattended full-access call, so waiting would never end).
proactive_turn: ContextVar[bool] = ContextVar("proactive_turn", default=False)

# Frames that belong to a running turn, and so are muted when that turn is not the conversation being
# viewed. Every other frame type describes the channel's own state -- the sidebar, replayed history,
# settings, a background turn's completion notification, a human-decision prompt -- and is sent no
# matter which turn's task emits it. That distinction has to be drawn by frame type rather than by task
# context: `TurnRunner._persist` pushes the conversation list from inside the turn's own task, so a
# background turn's sidebar refresh carries a muted conversation in the contextvar and would be dropped.
# `inbox` belongs here for the same reason `loop` does: it is a turn-scoped marker, not the channel's
# own state, so a background turn that receives a message mid-turn must stay muted and catch up on
# switch-in exactly like every other live frame that turn produces. It is AIMU's own name for the
# chunk (renamed from `STEERING`), and both of Kokua's emitters converge on it now: AIMU's
# un-overridden `send()` loop (reused via `super().send()` below for every chunk this subclass does
# not map itself) carries it unchanged for a plain reactive turn, and `stream_activity`'s own override
# maps the same chunk to the same string for a planned one, so one wire type reaches the page either
# way. The name also matches what `core/transcripts.py` now emits for the same message on the
# *replay* side, which this set does not govern but which no longer needs a separate name either.
_TURN_FRAMES = frozenset(
    {
        "token",
        "thinking",
        "tool_requested",
        "tool",
        "message",
        "done",
        "loop",
        "inbox",
        "artifact",
        "plan",
        "phase",
        "subagent",
        "request",
        "ending",
    }
)


def _now() -> str:
    """Now, in the ISO form the page's timestamp captions parse (the same form persisted messages use)."""
    return datetime.now().isoformat()


def _tool_frame(call: Any) -> dict:
    """A ``tool`` frame for one TOOL_CALLING chunk's content: AIMU's frame plus two keys its own mapping
    would drop. ``toolset`` is the toolset the call came from, which ``ChannelUI`` adds to the chunk;
    ``id`` is the provider's tool-call id, which pairs the result with the ``tool_requested`` frame that
    announced the call, so the page fills that card in rather than drawing a second one. Each is absent,
    not ``None``, when unknown, so the page tells "unknown" from a value by the key alone."""
    call = call if isinstance(call, dict) else {}
    frame = {
        "type": "tool",
        "name": call.get("name"),
        "arguments": call.get("arguments"),
        "response": call.get("response"),
    }
    return _with_call_keys(frame, call)


def _tool_requested_frame(chunk: StreamChunk) -> dict:
    """A ``tool_requested`` frame for one TOOL_REQUESTED chunk: a call the model asked for, sent before
    the tool runs so a slow one is on screen while it works. Its ``tool`` frame follows with the same
    ``id`` once the call returns (see :func:`_tool_frame`).

    ``round`` is the loop round whose model call asked for it, the same count a ``request`` frame's
    ``round`` uses, and it is how the page puts that round's button on this card. Order cannot say:
    the ``request`` frame is scheduled from AIMU's synchronous event sink (``TurnRunner._notify_request``)
    while this one is sent from the stream, so either can reach the page first."""
    call = chunk.content if isinstance(chunk.content, dict) else {}
    frame = {
        "type": "tool_requested",
        "name": call.get("name"),
        "arguments": call.get("arguments"),
        "round": chunk.iteration,
    }
    return _with_call_keys(frame, call)


def _with_call_keys(frame: dict, call: dict) -> dict:
    for key in ("id", "toolset"):
        if call.get(key):
            frame[key] = call[key]
    return frame


class _CatchUpRecord:
    """One in-flight turn's output, kept as the display items a conversation replay would express it as.

    A ``history`` frame replaces the page's whole transcript, so switching into a conversation whose turn
    is still running would otherwise show that turn as though it had never started: its messages are not
    in the store yet (``TurnRunner._persist`` runs at the end of the turn), and the frames that carried
    them either went to a view that has since been replaced or were muted while the user looked
    elsewhere. This is the stand-in, appended to that conversation's history items so the switch-in
    catches up, after which live frames stream into the same bubble.

    Items follow the page's own append rules, so the replay reads like the render it stands in for:
    consecutive thinking text collects into one foldable, caught up ``open`` while it is still being
    written so the page continues it; answer text collects into a still-open
    ``partial`` bubble that any other block closes, so the prose keeps the place it arrived in and the
    tokens after that block open a new bubble below it (matching what the page renders); anything else
    closes the thinking block; and ``phase``, ``done``, and ``message`` close the answer too, as
    ``finalizeStreaming()`` does on the page.
    """

    def __init__(self):
        self._items: list[dict] = []
        self._thinking: Optional[dict] = None
        self._partial: Optional[dict] = None
        # Announced tool calls whose result has not arrived, by tool-call id: the item each result completes.
        self._pending_tools: dict[str, dict] = {}

    def record_user(
        self,
        text: str,
        image_references: list[str],
        ts: str,
        token: Optional[str] = None,
        opening: bool = False,
        documents: Optional[list[DocumentRef]] = None,
        background: Optional[dict] = None,
    ) -> None:
        """Open the record with the turn's own user bubble, which the page renders locally on send and
        so is the one item no frame ever carries.

        ``token`` rides the first item, the bubble the page would have drawn first itself, so a page
        replaying this record can register that bubble the way it registers one it sent and let
        ``turn_saved`` stamp the turn's controls on it. A retried turn depends on that: the server
        starts it, so this replayed bubble is the only one it has.

        ``opening`` marks words Kokua wrote (a conversation it opened), so the page labels the bubble the
        way a stored replay does; this record is the only bubble such a turn has while it runs. ``background``
        (a worker's outcome record) marks a background worker's result the same way, carrying its ``label`` and
        ``outcome`` as a stored replay's item does."""
        if text:
            item = {"type": "user", "text": text, "ts": ts}
            if opening:
                item["from"] = "kokua"
            if background is not None:
                # Imported here for send_frame's reason: a module-level import of kokua.core runs its
                # __init__, which imports assistant.py, which imports this module before it has loaded.
                from kokua.core.messages import background_attribution

                item.update(background_attribution(background))
            self._items.append(item)
        for document in documents or []:
            self._items.append(
                {
                    "type": "document",
                    "name": document.name,
                    "url": document.src,
                    "truncated": document.truncated,
                    "unreadable": document.unreadable,
                    "from": "user",
                    "ts": ts,
                }
            )
        for reference in image_references:
            self._items.append({"type": "image", "url": reference, "from": "user", "ts": ts})
        if token is not None and self._items:
            self._items[0]["token"] = token

    def record(self, frame: dict, ts: str) -> None:
        """Fold one outgoing display frame into the items, muted or not.

        A muted frame has to be recorded because the user never saw it; a sent one has to be recorded
        too, because the ``history`` frame that arrives on the next switch-in wipes it from the page.
        """
        kind = frame.get("type")
        if kind == "thinking":
            if self._thinking is None:
                self._thinking = {"type": "thinking", "text": "", "ts": ts}
                self._items.append(self._thinking)
            self._thinking["text"] += frame.get("text", "")
            return
        self._thinking = None
        if kind == "token":
            # Anything else the turn emitted since the last token ends the answer segment it interrupted
            # (`self._items[-1]` is that block, not the open bubble): what follows is a new answer below
            # it. Compared by identity, not equality, since two segments can hold the same text.
            if self._partial is not None and self._items[-1] is not self._partial:
                self._close_partial(ts)
            if self._partial is None:
                self._partial = {"type": "partial", "text": ""}  # unstamped: it is still being written
                self._items.append(self._partial)
            self._partial["text"] += frame.get("text", "")
            return
        if kind in ("phase", "done", "message"):
            self._close_partial(ts)
        if kind == "done":
            return  # a terminator has no rendered form to replay
        if kind == "tool_requested":
            # Replayed as the pending tool card the page drew for it, which the result fills in.
            item = {**frame, "type": "tool", "pending": True, "ts": ts}
            self._items.append(item)
            if frame.get("id"):
                self._pending_tools[frame["id"]] = item
            return
        pending = self._pending_tools.pop(frame.get("id"), None) if kind == "tool" else None
        if pending is not None:
            # One item for the call, where it was announced, as the page has one card for it.
            del pending["pending"]
            pending.update({key: value for key, value in frame.items() if key != "type"})
            return
        item = {**frame, "ts": ts}
        self._items.append(item)

    def add_item(self, item: dict) -> None:
        """Append an item the core built itself rather than one folded from a frame (an approval decision,
        which no frame carries). It closes the thinking block as any non-thinking item does, and leaves
        the answer bubble open, as a tool card does."""
        self._thinking = None
        self._items.append(item)

    def _close_partial(self, ts: str) -> None:
        """Finish the open answer segment, in place, as the finished bubble it now is.

        A closed segment replays as a ``message`` rather than staying a ``partial``: it wants the markdown
        render and the timestamp the page gives a bubble at ``finalizeStreaming()``, and leaving it a
        ``partial`` would also make the replay re-open it as the bubble live tokens stream into, so the
        next segment's text would land in the wrong one.
        """
        if self._partial is None:
            return
        self._partial["type"] = "message"
        self._partial["ts"] = ts
        self._partial = None

    def items(self) -> list[dict]:
        """The recorded items, copied so a replay cannot be mutated by the turn still running."""
        return [{**item, "open": True} if item is self._thinking else dict(item) for item in self._items]


class WebChannel(BaseWebChannel):
    """AIMU's ``WebChannel`` plus Kokua's conversation-sidebar, history-replay, and approval frames."""

    def __init__(self, websocket: Any):
        super().__init__(websocket)
        # The conversation this socket is currently viewing (set by the front end). None until then,
        # which _foreground() treats as "always foreground" (nothing to compare against).
        self.active_conversation_id: Optional[str] = None
        # Per-conversation catch-up records for the turns in flight right now, opened and dropped by the
        # core (begin_catch_up / end_catch_up). A conversation with no running turn has no entry.
        self._catch_up: dict[str, _CatchUpRecord] = {}
        # Tasks of top-level spawn cards opened whose call's tool frame has not arrived yet, counted
        # because two spawns can be given the same task. A card opens when its worker starts and AIMU
        # sends the call's tool frame only once it returns, so the card is always counted first.
        self._cards_awaiting_call: Counter[str] = Counter()

    def begin_catch_up(
        self,
        conversation_id: str,
        text: str,
        image_paths: Optional[list[str]] = None,
        *,
        token: Optional[str] = None,
        opening: bool = False,
        background: Optional[dict] = None,
    ) -> None:
        """Start recording a turn's output, so switching into its conversation mid-turn shows the turn.

        Replaces any previous record for the conversation: one turn runs per conversation at a time, so
        an older record can only be a leftover from a turn that failed before it persisted.
        """
        record = _CatchUpRecord()
        # Split here, where the bubble is drawn: the core hands over the message as the model reads it,
        # and only the typed words and a chip per document belong on screen.
        typed, documents = split(text)
        record.record_user(
            typed,
            [ROUTE_PREFIX + Path(path).name for path in image_paths or []],
            _now(),
            token,
            opening,
            documents,
            background,
        )
        self._catch_up[conversation_id] = record

    def end_catch_up(self, conversation_id: str) -> None:
        """Drop a conversation's record, once the store holds what it stood in for (or the turn is over
        without ever getting there). Idempotent, since the core calls it on both of those events."""
        self._catch_up.pop(conversation_id, None)

    def record_decision(self, conversation_id: str, item: dict) -> None:
        """Add an approval decision to a running turn's catch-up record, sending nothing.

        No frame, because what the user sees live is the prompt or card the gate sent; this keeps the
        stand-in for the unsaved turn in step with what the store will replay. A conversation with no
        record has no running turn to stand in for (or its turn has already persisted), so the item is
        dropped.
        """
        record = self._catch_up.get(conversation_id)
        if record is not None:
            record.add_item(item)

    def _foreground(self) -> bool:
        """Whether the running turn's frames belong to the conversation this socket is viewing.

        ``streaming_conversation`` is None outside any turn context (a direct push, or a proactive send
        that isn't wrapped by ``Assistant._handle``), which is always foreground. ``active_conversation_id``
        is None until the front end starts tracking the viewed conversation; until then there is nothing
        to mute against, so every turn is foreground -- correct for the one connection Kokua allows at a
        time."""
        if self.active_conversation_id is None:
            return True
        viewing = streaming_conversation.get()
        return viewing is None or viewing == self.active_conversation_id

    async def send_frame(self, frame: dict) -> None:
        """Send ``frame`` unless it belongs to a turn the user isn't watching, or stands in for a card.

        Every live frame passes through here -- the base class's ``send()`` and this class's own
        ``stream_activity()`` both map chunks to frames by calling this inherited method -- which is
        what makes it the one place both the muting rule (:data:`_TURN_FRAMES`, re-evaluated per frame
        so a switch mid-reply takes effect immediately) and the spawn-call suppression (see
        SPAWN_TOOL_NAMES) can live without duplicating the chunk-to-frame mapping. Replay is
        handled separately, by :func:`kokua.core.transcripts.replay_items`, since a stored turn's tool
        calls reach the browser batched inside one ``history`` frame rather than through here.
        """
        # Imported here, not at module level: kokua.core's __init__ imports assistant.py, which
        # imports this module (for streaming_conversation/proactive_turn, above) before this module
        # has finished loading, so a top-level `from kokua.core.transcripts import ...` back from here
        # would be circular whenever this module is what starts the import chain.
        from kokua.core.transcripts import spawn_task

        frame_type = frame.get("type")
        if frame_type == "subagent" and "task" in frame and "parent" not in frame:
            self._cards_awaiting_call[frame["task"]] += 1
        elif frame_type == "tool_requested":
            # Never announced: a spawn call, whose card opens only once its worker starts, after this
            # frame, so there is no card yet to count against, and the card stands in for the call anyway;
            # and a call with no id, whose result could not find the card and would draw a second one.
            if not frame.get("id") or spawn_task(frame.get("name"), frame.get("arguments")) is not None:
                return
        elif frame_type == "tool":
            task = spawn_task(frame.get("name"), frame.get("arguments"))
            if task is not None and self._cards_awaiting_call[task] > 0:
                self._cards_awaiting_call[task] -= 1
                if not self._cards_awaiting_call[task]:
                    del self._cards_awaiting_call[task]
                return
        if frame_type in _TURN_FRAMES:
            record = self._catch_up.get(streaming_conversation.get())
            if record is not None:
                record.record(frame, _now())
            if not self._foreground():
                return
        await super().send_frame(frame)

    async def send_notification(
        self,
        text: str,
        *,
        conversation_id: Optional[str] = None,
        url: Optional[str] = None,
        group: Optional[str] = None,
    ) -> None:
        """Raise an alert card: something happened outside the conversation being read.

        Never muted (``notification`` is not in ``_TURN_FRAMES``), because that is the whole point of
        it: every producer is work the user is not watching.

        ``conversation_id`` and ``url`` are what the card turns into a control, and both are optional
        because not every alert has one to offer. The timestamp is stamped here rather than on the
        page, so a card says when the thing happened rather than when the browser drew it, which are
        different times for an alert that arrives while the tab is in the background.

        ``group`` is what a later card supersedes: same group, one card, the newest.
        """
        await self.send_frame(
            {
                "type": "notification",
                "text": text,
                "ts": _now(),
                "conversation_id": conversation_id,
                "url": url,
                "group": group,
            }
        )

    async def send_alert_retired(self, group: str) -> None:
        """Take down the alert card raised under ``group``.

        Never muted, for :meth:`send_notification`'s reason: the card it retires was raised over
        whichever conversation was on screen, so it has to reach the page whichever one that is now.
        """
        await self.send_frame({"type": "alert_retired", "group": group})

    async def send_working(self, elapsed: Optional[float]) -> None:
        """Tell the page whether the conversation it is now viewing has a turn already running in
        the background (started before this switch), and how many seconds it has been running.

        Never muted (``working`` is not in ``_TURN_FRAMES``): this describes the viewed conversation's
        own state, not a running turn's streamed content, so it is sent regardless of what
        ``streaming_conversation`` names.

        The frame keeps a boolean because that is what the page branches on; ``elapsed`` rides along
        only when there is a turn to time, and the page's indicator counts up from it."""
        frame: dict[str, Any] = {"type": "working", "active": elapsed is not None}
        if elapsed is not None:
            frame["elapsed"] = elapsed
        await self.send_frame(frame)

    async def send_turn_saved(
        self, conversation_id: str, message_index: int, *, token: Optional[str] = None, turn: Optional[int] = None
    ) -> None:
        """Tell the page a turn has reached the store, and where in the transcript it starts.

        Never muted (``turn_saved`` is not in ``_TURN_FRAMES``): it carries the conversation it is
        about, so the page can file it against the right transcript or ignore it, which is exactly
        what a background turn's completion needs. Muting it by view would instead lose it, and the
        page would keep an unbranchable turn until the next reload.

        ``token`` is the page's own id for the message bubble this turn was made of, echoed back so
        the page can match the two. Omitted from the frame when there is none, which is the case for
        every turn no page started (a scheduled firing, a terminal's own message), so such a turn is
        on the wire exactly as it was before matching existed."""
        frame: dict[str, Any] = {
            "type": "turn_saved",
            "conversation_id": conversation_id,
            "message_index": message_index,
        }
        if token is not None:
            frame["token"] = token
        if turn is not None:
            frame["turn"] = turn
        await self.send_frame(frame)

    async def send_turn(self, number: int) -> None:
        """Nothing: the page gets a turn's number from ``turn_saved`` and from history, so the plain-line
        fallback ``ChannelUI.show_turn`` would otherwise print is suppressed by defining this."""

    async def send_message_frame(self, text: str, *, token: Optional[str] = None) -> None:
        """Tell the page a message it drew has joined the turn already running rather than starting one.

        The other fate a message can meet, and the reason the page matches a bubble to a frame rather
        than counting bubbles off against turns: a message that joins a running turn is normally
        folded into the turn already under way and produces no ``turn_saved`` of its own, so nothing
        else would ever name it again. The exception is a message the turn accepts and never reads,
        which runs as a follow-up turn carrying this same token, so a later ``turn_saved`` naming a
        bubble this frame already marked is a supersession the page expects rather than a mis-stamp.

        Sent when the message is accepted, which is also why it is a frame of Kokua's own rather than
        the ``inbox`` frame the stream already carries: that one is mapped from AIMU's own chunk
        when the run *drains* the message, and a reader's ``drain`` (``MessageBus.reader``)
        hands AIMU the text alone, never the token, since text is all AIMU's own loop takes as a
        prompt. The bus keeps the token (see ``Message``) only as far as that drain; AIMU
        never sees it, so the chunk built from AIMU's side has none to carry. Both frames carry the
        same ``"type"`` (``"inbox"``, AIMU's own name for the chunk, matched here so a plain reactive
        turn's base-path delivery and this acceptance frame stay one wire type for one page handler),
        and the page tells them apart by exactly the thing it needs: the one carrying a token names a
        bubble.
        """
        frame: dict[str, Any] = {"type": "inbox", "text": text}
        if token is not None:
            frame["token"] = token
        await self.send_frame(frame)

    async def feed_input(
        self,
        text: str,
        image_paths: list[str],
        thinking: Optional[str] = None,
        token: Optional[str] = None,
        documents: Optional[list[Attachment]] = None,
    ) -> None:
        """Enqueue a user turn carrying attached image file paths, a per-turn reasoning effort, the
        page's own id for the bubble it drew, attached documents already read, or any combination (the
        web pump's ``input`` frame). Documents ride ``ChannelMessage.metadata["documents"]``, since AIMU's
        ``ChannelMessage`` has no field for them; the serve loop composes them into the message's text.

        ``/stop`` still arrives through the base string ``feed`` and an approval reply through
        ``feed_approval``; only a message the page composed uses this richer path, so ``receive`` can
        populate ``ChannelMessage.images`` and ``ChannelMessage.metadata``."""
        await self._inbound.put(
            {"text": text, "images": image_paths, "thinking": thinking, "token": token, "documents": documents or None}
        )

    async def feed_approval(self, prompt_id: int, allowed: bool) -> None:
        """Enqueue the page's answer to one approval prompt (the web pump's ``approval_reply`` frame).

        It travels as the "y" or "n" a terminal user would type, so the serve loop reads both the same
        way, with the prompt's id in ``ChannelMessage.metadata["approval"]``: several prompts can be on
        screen at once, and the id is what makes a click answer the call it was drawn for rather than
        the oldest one waiting."""
        await self._inbound.put({"text": "y" if allowed else "n", "approval": prompt_id})

    async def receive(self) -> AsyncIterator[ChannelMessage]:
        """Yield inbound turns; a dict item carries attached image paths, a per-turn reasoning effort, a
        bubble token, or any combination, or is an approval reply naming its prompt; a string is a plain
        text turn.

        Overrides the base (string-only) receive so uploaded images reach the agent. ``None`` remains the
        socket-closed sentinel."""
        while True:
            item = await self._inbound.get()
            if item is None:
                return
            if isinstance(item, dict):
                # An absent effort or token leaves the key out of `metadata` rather than carrying a
                # None: the core reads a missing effort as "use the configured one" and a missing token
                # as "no bubble is waiting on this", and a present-but-None key would be a second
                # spelling of the same thing for every reader to remember.
                metadata = {
                    key: item[key]
                    for key in ("thinking", "token", "approval", "documents")
                    if item.get(key) is not None
                }
                yield ChannelMessage(
                    text=item.get("text", ""),
                    images=item.get("images") or None,
                    sender="web",
                    channel=self.name,
                    metadata=metadata,
                )
            else:
                yield ChannelMessage(text=item, sender="web", channel=self.name)

    async def send(
        self,
        content: Union[str, AsyncIterator[StreamChunk]],
        *,
        reply_to: Optional[ChannelMessage] = None,
    ) -> None:
        """Stream a reply, sending the frames this subclass maps itself along the way.

        Wraps the chunk iterator so the base ``send`` loop is reused unchanged (it has no per-chunk
        hook); strings (including proactive pushes) pass straight through. A
        background turn needs no special path here: the base loop drains the whole stream either way
        (so the agent run completes and its state persists), and each frame it produces is muted or not
        on its own, as the view stands when that frame is sent (see the module docstring).
        """
        if isinstance(content, str):
            await super().send(content, reply_to=reply_to)
            return
        await super().send(self._forward_own_frames(content), reply_to=reply_to)

    async def stream_activity(self, chunks: AsyncIterator[StreamChunk], *, show_answer: bool = False) -> str:
        """Stream the agentic loop live and return the accumulated GENERATING text.

        Mirrors the base ``send()`` per-chunk mapping (thinking / tool / loop-boundary frames) but emits
        no ``done`` terminator, so the turn keeps its processing state (``/stop`` still works) until the
        caller sends the final frame. ``GENERATING`` is withheld by default (the caller shows the returned text once it's ready -- a reviewed answer or a
        plan bubble); with ``show_answer=True`` it is also streamed as ``token`` frames (verbose trace,
        where every version and each reviewer's prose is shown live).

        Muted for a background turn, per frame as it is sent (see the module docstring), so a switch
        mid-stream stops the rest. ``chunks`` is fully drained and the accumulated text returned either
        way: the caller needs it regardless of who's watching.
        """
        parts: list[str] = []
        async for chunk in chunks:
            if chunk.phase == StreamingContentType.GENERATING:
                if isinstance(chunk.content, str):
                    parts.append(chunk.content)
                    if show_answer and chunk.content:
                        await self.send_frame({"type": "token", "text": chunk.content})
            elif chunk.phase == StreamingContentType.THINKING and chunk.content:
                await self.send_frame({"type": "thinking", "text": chunk.content})
            elif chunk.phase == StreamingContentType.TOOL_REQUESTED:
                await self.send_frame(_tool_requested_frame(chunk))
            elif chunk.phase == StreamingContentType.TOOL_CALLING:
                await self.send_frame(_tool_frame(chunk.content))
            elif chunk.phase == StreamingContentType.CONTINUING:
                call = chunk.content if isinstance(chunk.content, dict) else {}
                await self.send_frame({"type": "loop", "reason": call.get("kind", ""), "text": call.get("prompt", "")})
            elif chunk.phase == StreamingContentType.INBOX:
                # A separate frame from `loop`, not a third `reason` on it: `loop` says the loop
                # injected a prompt of its own, and these are somebody else's words, the user's or one
                # of the turn's own agents' (`core/messaging.py`). One frame that meant either would
                # have the page attribute the message to the assistant.
                # `"inbox"`, matching the base path's own name for this chunk (see `send_message_frame`),
                # so a planned turn's delivery frame and a plain turn's are one type for one handler.
                sent = chunk.content if isinstance(chunk.content, dict) else {}
                await self.send_frame({"type": "inbox", "text": sent.get("text", "")})
        return "".join(parts)

    async def _forward_own_frames(self, chunks: AsyncIterator[StreamChunk]) -> AsyncIterator[StreamChunk]:
        """Pass ``chunks`` on to the base ``send`` loop, sending the frames that loop cannot produce.

        A tool call is sent here instead and *not* passed on, because the base loop's ``tool`` frame has no
        ``toolset`` or ``id`` (see :func:`_tool_frame`) and sending both would draw the call twice; the
        base loop has no frame at all for a call's announcement. An image a tool generates is not spotted
        here: the tool publishes it to the turn (``core/artifacts.py``), which reaches the page as an
        ``artifact`` frame from any agent, a worker included.
        """
        async for chunk in chunks:
            if chunk.phase == StreamingContentType.TOOL_REQUESTED:
                if self.stream_tools:
                    await self.send_frame(_tool_requested_frame(chunk))
                continue
            if chunk.phase == StreamingContentType.TOOL_CALLING:
                if self.stream_tools:
                    await self.send_frame(_tool_frame(chunk.content))
                continue
            yield chunk

    async def send_conversations(self, items: list[dict]) -> None:
        """Send the conversation list so the page can render the sidebar."""
        await self.send_frame({"type": "conversations", "items": items})

    async def send_history(self, messages: list[dict], metadata: Optional[dict] = None) -> None:
        """Send a conversation as one batched frame the page replays (replacing the current view).

        Always sent, even when empty, so switching to a new/empty conversation clears the page.
        ``metadata`` is the active session's metadata; its ``subagent`` map interleaves reviewer cards
        (non-verbose turns), its ``trace`` map replays the raw verbose trace (verbose turns), its
        ``failure`` map closes a turn that ended in an error with the reason, its ``messages`` map says
        which of a turn's messages the user sent into it while it ran rather than as turns of their
        own, its ``undelivered`` map says what one of a turn's own agents sent that nobody read,
        which never became a stored message at all and so has no other route to this frame, and its
        ``approvals`` map says who allowed or denied each gated call, drawn beside the call.

        A turn in flight on this conversation contributes its catch-up items (see
        :class:`_CatchUpRecord`) on the end of the same frame. One frame rather than a replay of separate
        frames is what makes that safe: a live frame from the running turn can land between two awaits,
        which would both misorder the catch-up and duplicate the frame it interleaved with.
        """
        # Imported here, not at module level: the same cycle as send_frame's spawn_task
        # import above applies to any top-level import back from kokua.core.transcripts.
        from kokua.core.transcripts import replay_items

        meta = metadata or {}
        items = replay_items(
            messages,
            subagent=meta.get("subagent"),
            trace=meta.get("trace"),
            failure=meta.get("failure"),
            mid_turn=meta.get("messages"),
            undelivered=meta.get("undelivered"),
            requests=meta.get("requests"),
            toolsets=meta.get("toolsets"),
            artifacts=meta.get("artifacts"),
            lifecycle=meta.get("lifecycle"),
            welcome=meta.get("welcome"),
            approvals=meta.get("approvals"),
            background=meta.get("background"),
        )
        record = self._catch_up.get(self.active_conversation_id)
        if record is not None:
            items.extend(record.items())
        await self.send_frame({"type": "history", "items": items})

    async def send_background_result(self, conversation_id: str, text: str, record: dict, *, token: str) -> None:
        """Append a completion turn's marker to the page, if its conversation is the one in view.

        The item its catch-up record replays, token included, so a repaint landing either side of this frame draws
        one marker, not two: the page skips a marker whose token it already holds. Appended rather than repainted,
        because a repaint wipes what the page holds that no record does (a bubble just typed, a prompt on screen). A
        conversation out of view gets nothing; its catch-up record is what a switch into it draws.
        """
        if self.active_conversation_id is not None and conversation_id != self.active_conversation_id:
            return
        from kokua.core.messages import background_attribution  # at call time, for the cycle in record_user

        item = {"text": text, "ts": _now(), "token": token, **background_attribution(record)}
        await self.send_frame({"type": "background_result", "item": item})

    async def send_notice(self, text: str) -> None:
        """Tell the user something about what they just sent, as a notice rather than as a message.

        A front-end concern like ``send_settings``: the web pump says why an attachment was refused or cut
        before the turn that carries it starts. ``send`` would deliver it as an unprompted assistant
        message, which the page labels proactive, the label for a scheduled task's push."""
        await self.send_frame({"type": "notice", "text": text})

    async def send_settings(self, values: dict) -> None:
        """Send the current runtime settings, for a client that renders them.

        Kokua's own page does not: it has no settings window, and its theme button is a per-browser
        preference that never reaches the server. The frame stays part of the transport's contract.
        """
        await self.send_frame({"type": "settings", "values": values})

    async def send_models(self, models: dict) -> None:
        """Say which models this session runs on, so the page can show the one answering and its effort.

        One frame per connection, sent once the assistant has started, because the answer is
        startup-only: ``[assistant].model`` and each ``[agents.<name>].model`` are read as the agents
        are built, so nothing during the session can change it and nothing has to refresh it. That is
        exactly why the page needs telling at all: a running session otherwise cannot say which model
        it is talking to, which is the question ``/diag`` answers in the terminal.

        ``models`` reaches the wire as the fields ``build.model_record`` returned, not as a sentence:
        the page writes its own words for them (a header label from ``model``, every model in its
        tooltip, the effort picker's starting level from ``thinking``), the way the sidebar words a task's status for a person.

        Like ``send_settings``, a front-end concern rather than part of
        ``RichChannel``: the core never sends it, so there is no capability for ``ChannelUI`` to
        degrade. A terminal asks the same question with ``/diag`` and gets prose back.
        """
        await self.send_frame({"type": "models", **models})

    async def send_collections(self, items: list[dict]) -> None:
        """Send the document collections so the page can show what the assistant can read.

        ``items`` are ``Assistant.list_collections`` records, worded by the page. Part of ``RichChannel``,
        as ``send_tasks`` is, because the core sends it too: the assistant can add a collection mid-chat,
        outside the page's own controls. The page also asks for it on connect and from the section's refresh
        button, which is what a count drifting as the assistant saves a document needs. A terminal has no
        sidebar to put it in.
        """
        await self.send_frame({"type": "collections", "items": items})

    async def send_tasks(self, items: list[dict]) -> None:
        """Send the scheduled tasks so the page can populate its sidebar task section.

        Part of ``RichChannel``, unlike ``send_settings``: the front end sends it on connect and after
        the page's own task controls, and the core pushes it after every task write, which is the only
        way a task the model schedules mid-chat reaches the sidebar.
        """
        await self.send_frame({"type": "tasks", "items": items})

    async def send_page_version(self, version: str) -> None:
        """Tell the page which version of itself this server serves, so a tab still running an older
        one reloads (see ``frontends/web.py``'s ``_page_version``).

        Sent first on every connection, ahead of anything the connect sequence would otherwise paint
        with the old script. Like ``send_ready``, a front-end concern rather than part of
        ``RichChannel``: only a page loads code it can fall behind on.
        """
        await self.send_frame({"type": "page", "version": version})

    async def send_ready(self) -> None:
        """Say that this connection's assistant has finished starting.

        Sent once, after ``Assistant.start()``, and it is what makes the early sidebar honest: the page
        renders its conversation list before there is an agent to act on it, so until this lands
        it shows that state rather than offering rows that cannot act yet.

        Like ``send_settings``, a front-end concern rather than part of
        ``RichChannel``: the core never sends it, so there is no capability for ``ChannelUI`` to
        degrade. A terminal has no half-loaded view to correct, so there would be nothing to degrade
        it to either.
        """
        await self.send_frame({"type": "ready"})

    async def send_starting(self, step: str) -> None:
        """Say which step this connection's assistant is starting on, which the page shows until ``ready``.

        A front-end concern for ``send_ready``'s reason: the web front end sends it from the ``progress``
        it hands ``Assistant.start``, and the core never does. ``step`` is already worded
        (``startup_notice.describe``), so the page and the terminal say the same thing.
        """
        await self.send_frame({"type": "starting", "step": step})

    async def send_download(self, name: str, url: str) -> None:
        """Point the page at a file to download.

        Like ``send_settings``, a front-end concern rather than part of
        ``RichChannel``: the core never sends it, so there is no capability for ``ChannelUI`` to
        degrade. The file is already written under ``downloads_path``, which the front end's
        existing ``/download/{name}`` route serves with its own traversal guard, so this frame
        carries a name and not bytes.
        """
        await self.send_frame({"type": "download", "name": name, "url": url})

    async def send_approval_request(
        self,
        name: str,
        arguments: Any,
        *,
        agent: Optional[str] = None,
        conversation_id: Optional[str] = None,
        prompt_id: Optional[int] = None,
    ) -> None:
        """Ask the browser to approve a tool call; the page replies with an ``approval_reply`` frame.

        The reply flows back through the ordinary inbound path (receive()), so the Assistant's serve
        loop routes it to the pending approval -- no interception is needed here.

        Never muted (``approval`` is not in ``_TURN_FRAMES``), and it carries its conversation
        instead, for the reasons ``send_auto_approval`` below carries one: the core only prompts for
        the conversation being viewed, and muting the question a turn is blocked on would hang that
        turn on a prompt nobody could see. The conversation id is what lets the page drop a prompt that
        raced a switch, rather than asking one conversation's reader about another conversation's call.
        """
        frame: dict[str, Any] = {
            "type": "approval",
            "name": name,
            "arguments": arguments,
            "agent": agent,
            "conversation_id": conversation_id,
        }
        if prompt_id is not None:
            frame["id"] = prompt_id
        await self.send_frame(frame)

    async def send_prompt_retired(self, prompt_id: Optional[int] = None) -> None:
        """Tell the page a question it is showing is closed, whichever way it closed.

        Never muted (``prompt_retired`` is not in ``_TURN_FRAMES``) and carrying no conversation,
        unlike the prompt it retires: a switch has already replaced the whole transcript by the time
        anything could arrive for the wrong one. ``id`` names the approval prompt it closes, since
        several can be on screen at once; a frame without one closes the plan review, of which the
        core allows one.
        """
        frame: dict[str, Any] = {"type": "prompt_retired"}
        if prompt_id is not None:
            frame["id"] = prompt_id
        await self.send_frame(frame)

    async def send_auto_approval(
        self,
        name: str,
        arguments: Any,
        *,
        approved: bool,
        reason: str,
        model: str,
        conversation_id: Optional[str] = None,
        agent: Optional[str] = None,
    ) -> None:
        """Show the page a reviewer's answer about a gated tool call. Nothing replies to this frame.

        Unlike ``send_approval_request``, this is a report rather than a prompt: the page renders it
        and moves on, whichever way the reviewer answered.

        Never muted (``auto_approval`` is not in ``_TURN_FRAMES``), and it carries its conversation
        instead, as ``notification`` does. Muting it would be wrong twice over: the core only sends it
        for the conversation being viewed (``HumanGate.approve`` re-checks that after the review, which
        takes a model call), and this is the one frame whose loss would mean a gated tool ran with no
        record the user can see. The id is what lets the page drop a card that raced a switch anyway,
        rather than drawing one turn's decision into another turn's transcript.
        """
        await self.send_frame(
            {
                "type": "auto_approval",
                "name": name,
                "arguments": arguments,
                "approved": approved,
                "reason": reason,
                "model": model,
                "conversation_id": conversation_id,
                "agent": agent,
            }
        )

    async def send_plan(self, plan: str) -> None:
        """Show a deep-planning plan as its own bubble (rendered as markdown by the page).

        Muted for a background turn (see the module docstring)."""
        await self.send_frame({"type": "plan", "text": plan})

    async def send_done(self) -> None:
        """Emit a terminal ``done`` frame (verbose trace): finalize the last streamed bubble and clear the
        page's processing state, since the streamed answer isn't followed by a ``message``.

        Muted for a background turn (see the module docstring)."""
        await self.send_frame({"type": "done"})

    async def send_phase(self, label: str, detail: str = "") -> None:
        """Mark the start of a labeled phase in a verbose planned turn (planner / reviewer / executor).

        The page finalizes any open streaming bubble and starts a fresh one under this header, so each
        LLM call's streamed output reads as its own labeled block. Muted for a background turn (see the
        module docstring)."""
        await self.send_frame({"type": "phase", "label": label, "detail": detail})

    async def send_subagent(self, event: dict) -> None:
        """Show one ``id``-keyed foldable card of sub-agent-style activity, updated in place.

        Two producers share this frame type, told apart by ``task`` (present on a spawn's create
        event, and on every later event of its lineage) versus its absence (a planning reviewer's
        verdict card): a spawn's create event carries ``id``/``role``/``task``/``status: "running"``
        and grows with ``{"id", "append": {"kind": "reasoning" | "tool" | "answer" | "error", ...}}``
        entries (a ``"tool"`` entry carrying ``name``/``arguments``/``response``, the last being what the
        call returned, and ``toolset`` when it is known), closing with a terminal ``status`` of ``"done"``, ``"stopped"``, or ``"error"``; a
        reviewer's card carries ``id``/``role``/``status``/``issues`` instead, sent once per round with
        no ``append``, closing with a terminal ``status`` of ``"approved"`` or ``"rejected"``.

        ``reasoning`` and ``answer`` entries each carry one chunk of streamed text; the page appends
        each into the block currently open for that kind, and an entry of another kind closes it. The
        terminal event repeats no already-streamed text, and carries the answer only when a provider
        streamed none.

        Muted for a background turn (see the module docstring)."""
        await self.send_frame({"type": "subagent", **event})

    async def send_artifact(self, record: dict) -> None:
        """Show a file a tool made for the user. ``after`` stays behind: it is how replay places a
        stored artifact, and a live frame is already in place by arriving when it does.

        Muted for a background turn (see the module docstring)."""
        frame = {key: record[key] for key in ("url", "filename", "mime")}
        await self.send_frame({"type": "artifact", **frame})

    async def send_request(self, record: dict) -> None:
        """Mark one completed model call. Only the entry agent's run (no ``parent_run_id``) is sent; a
        sub-agent's calls appear in its own card instead. ``TurnRunner`` decides which records reach here.
        Muted for a background turn."""
        if record.get("parent_run_id") is None:
            await self.send_frame({"type": "request", **record})

    async def send_ending(self, ending: dict) -> None:
        """Say how the entry agent's tool loop ended; a sub-agent's ending appears in its card.
        ``TurnRunner`` decides which records reach here. Muted for a background turn."""
        if ending.get("parent_run_id") is None:
            await self.send_frame({"type": "ending", **ending})

    async def send_plan_review_request(
        self, plan: str, critique: Optional[str] = None, *, conversation_id: Optional[str] = None
    ) -> None:
        """Ask the browser to review a plan; the page replies with a normal 'approve'/'reject'/'edit:'
        frame that the serve loop routes to the pending plan (same path as approval). ``critique`` carries
        any adversarial-reviewer concerns for the user to weigh.

        Never muted, and carrying its conversation, for the reasons ``send_approval_request`` above
        does: the core only asks for the conversation being viewed, and the id is what lets the page
        drop a question that raced a switch."""
        await self.send_frame(
            {"type": "plan_review", "plan": plan, "critique": critique, "conversation_id": conversation_id}
        )
