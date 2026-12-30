"""The core's view of a channel: the base contract plus every optional frame, degradation resolved.

``Assistant`` and ``PlanRunner`` talk to a ``ChannelUI``, never to a channel directly. Each optional
frame in :class:`kokua.channels.protocol.RichChannel` has exactly one documented degradation here (a
plain ``send()`` line, or a no-op), decided once at construction rather than at each of the seventeen
call sites that used to ask ``getattr(channel, "send_x", None)`` for themselves.

Five capabilities are exposed as named booleans rather than hidden behind a fallback, because they
are not "call it if present" -- they change what the core *does*:

``supports_conversations``
    Whether a scheduled task may run in its own conversation. A channel that pushes no conversation
    list has no way to show one appearing, so such a task runs in the viewed conversation instead.
    (It used to be that a user could not *reach* one either; the terminal's ``/conversations`` and
    ``/switch`` ended that, and finishing the job is GitHub issue #9.)
``supports_phases``
    Whether a planned turn can show its work as a verbose trace, or must fall back to summary cards.
``supports_streamed_activity``
    Whether an intermediate agent call can stream live, or must run non-streaming.
``mutes_background_turns``
    Whether a turn on a conversation other than the one in view is silenced. What a conversation
    command says became of the turn you just switched away from depends on it.
``replays_decisions``
    Whether a conversation's repaint draws the approval decisions recorded while its turn ran. The
    approval gate leaves an escalation made off screen to that repaint rather than drawing it twice.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional, Union

from aimu.aio import Channel
from aimu.aio.channels.base import ChannelMessage
from aimu.models import StreamChunk, StreamingContentType

logger = logging.getLogger(__name__)

_TOOL_PHASES = (StreamingContentType.TOOL_REQUESTED, StreamingContentType.TOOL_CALLING)


def ending_line(ending: dict) -> str:
    """One line saying how an agent's tool loop ended. Every surface counts rounds from 1 (AIMU's own
    counter starts at 0, hence the ``+ 1``), and a forced wrap-up names the cap instead of a round."""
    limit = ending["max_iterations"]
    of_limit = f" of {limit}" if limit is not None else ""
    position = f"round {ending['round'] + 1}{of_limit}"
    if ending["ended_by"] == "answered":
        rule = f"answered at {position}"
    elif ending["ended_by"] == "wrap_up":
        cap = f"limit of {limit} rounds" if limit is not None else "limit"
        rule = f"tool-use {cap} reached; answered on a forced wrap-up call"
    elif ending["ended_by"] == "error":
        rule = f"error ({ending['error']}) at {position}" if ending["error"] else f"error at {position}"
    else:
        return f"[{ending['agent']}] ended at {position}"
    cut_off = "; the reply was cut off at the output limit" if ending.get("truncated") else ""
    return f"[{ending['agent']}] ended: {rule}{cut_off}"


def _bullets(issues: list[str]) -> str:
    return "\n".join(f"- {issue}" for issue in issues)


class ChannelUI:
    """Adapts any ``aimu.aio.Channel`` to the full surface the core wants to use."""

    def __init__(self, channel: Channel, *, toolset_of: Optional[Callable[[str], Optional[str]]] = None):
        self._channel = channel
        # Names the toolset a streamed tool call came from, written into the chunk as ``toolset`` so a
        # channel can show the call as ``toolset.tool``. None, or a None answer, streams the call bare.
        self._toolset_of = toolset_of
        self._conversations = getattr(channel, "send_conversations", None)
        self._tasks = getattr(channel, "send_tasks", None)
        self._collections = getattr(channel, "send_collections", None)
        self._notification = getattr(channel, "send_notification", None)
        self._alert_retired = getattr(channel, "send_alert_retired", None)
        self._url_alert_hint = getattr(channel, "url_alert_hint", None)
        self._approval_request = getattr(channel, "send_approval_request", None)
        self._prompt_retired = getattr(channel, "send_prompt_retired", None)
        self._auto_approval = getattr(channel, "send_auto_approval", None)
        self._plan_review_request = getattr(channel, "send_plan_review_request", None)
        self._plan = getattr(channel, "send_plan", None)
        self._phase = getattr(channel, "send_phase", None)
        self._done = getattr(channel, "send_done", None)
        self._subagent = getattr(channel, "send_subagent", None)
        self._artifact = getattr(channel, "send_artifact", None)
        self._request = getattr(channel, "send_request", None)
        self._ending = getattr(channel, "send_ending", None)
        self._stream_activity = getattr(channel, "stream_activity", None)
        self._begin_catch_up = getattr(channel, "begin_catch_up", None)
        self._end_catch_up = getattr(channel, "end_catch_up", None)
        self._record_decision = getattr(channel, "record_decision", None)
        self._history = getattr(channel, "send_history", None)
        self._working = getattr(channel, "send_working", None)
        self._turn_saved = getattr(channel, "send_turn_saved", None)
        self._background_result = getattr(channel, "send_background_result", None)
        self._turn = getattr(channel, "send_turn", None)
        self._message_frame = getattr(channel, "send_message_frame", None)

    @property
    def channel(self) -> Channel:
        """The underlying channel, for the front end that constructed it and knows its real type."""
        return self._channel

    # --- capabilities that change what the core does ------------------------------------------

    @property
    def supports_conversations(self) -> bool:
        return self._conversations is not None

    @property
    def supports_phases(self) -> bool:
        return self._phase is not None

    @property
    def supports_streamed_activity(self) -> bool:
        return self._stream_activity is not None

    @property
    def mutes_background_turns(self) -> bool:
        """Whether this channel silences a turn running on a conversation other than the viewed one.

        True for a channel that tracks the viewed conversation, which is the same attribute
        :meth:`set_active_conversation` mirrors onto. A channel without it (the terminal) prints every
        turn's output wherever the user has since moved, so a switch away from a running turn has a
        consequence worth saying out loud.
        """
        return hasattr(self._channel, "active_conversation_id")

    @property
    def replays_decisions(self) -> bool:
        """Whether a switch into a conversation redraws the approval decisions its running turn recorded.

        True for a channel with ``record_decision``: what :meth:`note_decision` hands it rides the turn's
        catch-up record into the history frame a switch-in sends. A channel without it (the terminal)
        never redraws a conversation, so the only place a decision is shown there is live.
        """
        return self._record_decision is not None

    # --- the base contract ---------------------------------------------------------------------

    async def send(
        self,
        content: Union[str, AsyncIterator[StreamChunk]],
        *,
        reply_to: Optional[ChannelMessage] = None,
    ) -> None:
        if not isinstance(content, str):
            content = self._with_toolsets(content)
        await self._channel.send(content, reply_to=reply_to)

    async def _with_toolsets(self, chunks: AsyncIterator[StreamChunk]) -> AsyncIterator[StreamChunk]:
        """Yield ``chunks``, each tool call carrying the ``toolset`` it came from where one is known.

        Added here, once, rather than by each channel, because naming a toolset takes the live registry,
        which the core holds and a channel must not reach for. The key rides AIMU's own chunk, so a
        channel that does not read it renders the call exactly as before. Both of a call's chunks get
        it: the announcement made before the tool runs, and the result after.
        """
        async for chunk in chunks:
            if self._toolset_of is not None and chunk.phase in _TOOL_PHASES and isinstance(chunk.content, dict):
                toolset = self._toolset_of(chunk.content.get("name") or "")
                if toolset:
                    chunk = chunk._replace(content={**chunk.content, "toolset": toolset})
            yield chunk

    def receive(self) -> AsyncIterator[ChannelMessage]:
        return self._channel.receive()

    # --- optional frames, each with one documented degradation ---------------------------------

    async def push_conversations(self, items: list[dict]) -> None:
        """Refresh the conversation list. Silently skipped by a channel with no sidebar."""
        if self._conversations is not None:
            await self._conversations(items)

    async def push_tasks(self, items: list[dict]) -> None:
        """Refresh the scheduled-task list. Silently skipped by a channel with no sidebar: a terminal
        asks for its tasks with a tool call, and the answer is current when it is given."""
        if self._tasks is not None:
            await self._tasks(items)

    async def push_collections(self, items: list[dict]) -> None:
        """Refresh the document-collection list. Silently skipped by a channel with no sidebar: a terminal
        asks for its collections with a tool call, and the answer is current when it is given."""
        if self._collections is not None:
            await self._collections(items)

    async def show_history(self, messages: list[dict], metadata: Optional[dict] = None) -> None:
        """Replace what the channel is displaying with one whole conversation.

        Sent when the *core* changes the viewed conversation (a ``/switch`` or ``/new`` typed at any
        front end), which is the case a front end driving its own sidebar cannot repaint for itself. A
        channel that prints as it goes has no view to replace and offers no such frame, so this is a
        no-op there and the terminal simply carries on below what it already printed.
        """
        if self._history is not None:
            await self._history(messages, metadata)

    async def background_result(self, conversation_id: str, text: str, record: dict, *, token: str) -> None:
        """Show a completion turn's input as it starts: a background task's result, which no front end drew.

        A channel with the frame appends a marker for it (``record`` names the task and how it ended; ``token``
        lets the turn's ``turn_saved`` find the marker) to the conversation, if it is the one in view. Appended
        rather than repainted, since a repaint wipes what the page holds that no record does. Any other channel
        prints the marker's words as a line, or the reply that follows would arrive from nowhere.
        """
        if self._background_result is not None:
            await self._background_result(conversation_id, text, record, token=token)
            return
        source, label = record.get("source"), record.get("label")
        if source == "timer":
            await self.send(f"Wake-up: {label}")
            return
        verb = {"answer": "finished", "failed": "failed", "skipped": "did not run"}.get(
            record.get("outcome"), "stopped"
        )
        await self.send(f'{"Scheduled" if source == "task" else "Background"} task "{label}" {verb}.')

    async def offer_welcome(self, note: dict) -> None:
        """Say the first-run welcome in words, then list its suggestions as lines to type.

        A channel that offers a history frame already carries the note in the replay it draws on
        connect, with the suggestions as controls, so this is a no-op there. The terminal offers no
        history frame (it prints as it goes and never replays), which is why that probe is the right
        predicate: it is exactly the channel the replay never reaches. Each suggestion is a plain
        "  > " line because a terminal has nothing to click; typing the words is the same act.
        """
        if self._history is not None:
            return
        await self.send(note["text"])
        for suggestion in note.get("suggestions", []):
            await self.send(f"  > {suggestion}")

    async def show_working(self, elapsed: Optional[float]) -> None:
        """Say whether the conversation now in view has a turn already running behind it, and for how
        long (None when none is).

        Paired with :meth:`show_history`, which resets the indicator as it repaints: without this
        call right behind it, a switch into a conversation with a live turn leaves the page looking
        idle until that turn's next frame lands. A channel that draws no such indicator has nothing
        to reset either, so the pair is a no-op together.
        """
        if self._working is not None:
            await self._working(elapsed)

    async def turn_saved(
        self, conversation_id: str, message_index: int, *, token: Optional[str] = None, turn: Optional[int] = None
    ) -> None:
        """Publish the position of a turn whose transcript has just been stored.

        A front end uses it to offer an action on the turn that only makes sense once the store has
        it, which today is branching. A channel that offers no such action never asked for the index,
        so this is a no-op there.

        ``token`` is whatever the front end sent with the message this turn was made of, so it can
        match the message it drew to the turn that was made of it. None whenever no front end sent
        one, which is every turn nobody typed.

        ``turn`` is the turn's ordinal in the conversation (``conversations.turn_numbers``), so a page
        that drew the turn live can caption it with the same number a reload will.
        """
        if self._turn_saved is not None:
            await self._turn_saved(conversation_id, message_index, token=token, turn=turn)

    @property
    def shows_saved_turn(self) -> bool:
        """Whether the channel takes a saved-turn frame, so a caller can skip the store read that builds it."""
        return self._turn_saved is not None

    @property
    def shows_turn(self) -> bool:
        """Whether the channel renders a turn number, so a caller can skip the store read that computes it
        for a channel that would discard it."""
        return self._turn is not None

    async def show_turn(self, number: int) -> None:
        """Announce which turn of the conversation is starting, before its reply streams. A no-op for a
        channel with no ``send_turn``: the terminal channel defines one that prints ``[turn N]``, and a
        page learns the number from ``turn_saved`` and history instead."""
        if self._turn is not None:
            await self._turn(number)

    async def message_taken(self, text: str, *, token: Optional[str] = None) -> None:
        """Report that this message joined the turn already running instead of starting one.

        Paired with :meth:`turn_saved`: a front end that drew the message before sending it cannot
        know, at send time, which of the two it is about to get. Most messages joining a running turn
        never reach ``turn_saved`` at all, so without this call the front end would wait on one
        forever; the exception is a message accepted here and then never drained before its turn
        ends, which ``TurnRunner._resubmit_messages`` re-runs as a follow-up turn of its own, carrying
        this same token on *that* turn's ``turn_saved``. A front end has to be able to tell the two
        apart by the frames alone, since the entry agent's run is the only place that would otherwise
        know.

        A channel that draws nothing it would go back and mark has nothing to do with this, so it is
        a no-op there, and the terminal already prints the message's words as the run reads them.
        """
        if self._message_frame is not None:
            await self._message_frame(text, token=token)

    async def notify(self, text: str, *, conversation_id: Optional[str] = None) -> None:
        """Report a background turn's completion. Skipped by a channel that cannot background a turn.

        ``conversation_id`` is the conversation that finished, so a front end can offer a way into it
        rather than leaving the user to find it by title. It doubles as the card's group: one turn runs
        per conversation at a time, so a second completion notice for the same conversation supersedes
        the first rather than stacking beside it.
        """
        if self._notification is not None:
            await self._notification(text, conversation_id=conversation_id, url=None, group=conversation_id)

    async def alert(
        self,
        text: str,
        *,
        conversation_id: Optional[str] = None,
        url: Optional[str] = None,
        group: Optional[str] = None,
    ) -> None:
        """Raise something the user has to deal with, outside whatever conversation they are reading.

        Shares :meth:`notify`'s frame and differs in its fallback, which is the whole reason the two
        are separate methods. A background turn's completion is worth nothing on a channel that never
        backgrounds one, so ``notify`` there is silence; an alert is raised by work the user is *not*
        watching (a scheduled task, an authorization the connect call is waiting on), so it has to land
        somewhere, and a channel with no card surface prints the sentence instead.

        That fallback is what makes ``text`` self-contained: it carries the URL, or names the
        conversation, in words. ``conversation_id`` and ``url`` only let a richer front end turn those
        words into a control.

        ``group`` names what the alert is *about* (a task, a conversation), so that a repeating source
        supersedes its own last card instead of stacking one per occurrence. Left None, the card stands
        on its own and nothing ever replaces it.

        A channel with no cards may set ``url_alert_hint``, the command it offers in place of the field a
        page draws on a card with a ``url``; it is printed after the text.
        """
        if self._notification is not None:
            await self._notification(text, conversation_id=conversation_id, url=url, group=group)
        else:
            await self._channel.send(f"{text}\n{self._url_alert_hint}" if url and self._url_alert_hint else text)

    async def retire_alert(self, group: str) -> None:
        """Take down the card :meth:`alert` raised under ``group``, once nothing is waiting on it.

        Silence on a channel without the frame: what :meth:`alert`'s fallback printed is already in
        the scrollback, and a line saying the earlier line no longer applies tells the user nothing
        the next thing they see will not.
        """
        if self._alert_retired is not None:
            await self._alert_retired(group)

    async def ask_approval(
        self,
        name: str,
        arguments: Any,
        *,
        agent: Optional[str] = None,
        conversation_id: Optional[str] = None,
        prompt_id: Optional[int] = None,
    ) -> None:
        """Prompt for tool approval, as a frame or as a plain-text question.

        ``agent`` names who is asking, since a delegated worker's call reaches the same prompt as the
        entry agent's and the user is deciding whether *that* agent may act. The frame method always
        receives ``agent`` and ``conversation_id`` (None when unknown), so a channel written against an
        older signature raises ``TypeError`` rather than being half-served: the frame change is a
        breaking one.

        ``conversation_id`` rides along for a front end that files a frame against a transcript, and
        is dropped by the plain-text fallback, which has one place to print and no way to be looking
        somewhere else.

        ``name`` is the label to show, ``toolset.tool`` where the toolset is known (``HumanGate`` composes
        it), not an identifier to match on. ``prompt_id`` is the identifier: several calls can wait at
        once, so a front end drawing controls sends it back with the answer and closes the prompt it
        names. The plain-text fallback drops it, and a typed answer there takes the oldest waiting call.
        """
        if self._approval_request is not None:
            await self._approval_request(
                name, arguments, agent=agent, conversation_id=conversation_id, prompt_id=prompt_id
            )
        elif agent is None:
            await self._channel.send(f"[approve] Allow {name}({arguments})? [y/N]")
        else:
            await self._channel.send(f"[approve] Allow {agent} to run {name}({arguments})? [y/N]")

    async def retire_prompt(self, prompt_id: Optional[int] = None) -> None:
        """Say that the outstanding question is closed, however it closed: answered here, answered by
        a typed reply, withdrawn by a switch (its call waits to be asked again), or cancelled with its turn.

        For a channel whose prompt is a *control* (the web page's Allow/Deny, a plan review's
        Approve/Edit/Reject), which is the only kind that can still be used after the question is
        gone: a click on a closed prompt sends a reply that matches no pending request, which the
        serve loop can only read as an ordinary message, so the user's "y" becomes a turn saying "y".
        A channel that prompts by printing a line has nothing to take back and no way to be clicked,
        so this is silence there, as it is for a channel with no prompt frame at all.

        ``prompt_id`` names the approval prompt to close; None is the plan review, of which there is
        only ever one.
        """
        if self._prompt_retired is not None:
            await self._prompt_retired(prompt_id=prompt_id)

    async def show_auto_approval(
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
        """Report a reviewer's answer about a gated tool call, as a card or as a plain-text line.

        The fallback is self-contained for the reason :meth:`alert`'s is: a channel with no card
        surface has nothing for the user to click, so the sentence has to carry the decision, the call,
        the reason, and who decided. Several frames here degrade to silence because what they carry is
        worth nothing on a channel that cannot use it; this one cannot take that shape, because it
        reports something the user was never asked about. Silence here would mean a gated tool ran on
        their machine with no record anywhere they can see, which is the one outcome this feature must
        not produce.

        The two directions read differently on purpose. An approval is a record of something that
        already happened; an escalation is not a refusal, it is the preface to the ordinary approval
        prompt arriving right behind it, so its sentence says the call is coming to the user rather than
        that it was turned down.

        ``conversation_id`` names the turn the call belongs to, as it does on :meth:`alert`, so a front
        end drawing this as a card can file it against that turn rather than against whatever is on
        screen when it arrives. The text fallback drops it: a channel with one conversation in view has
        nowhere else it could have landed.

        ``agent`` names whose call was reviewed, for the reason :meth:`ask_approval` names it: a worker's
        gated call and the entry agent's land in the same log.

        The reason is appended only when there is one. A reviewer that answered with an empty sentence
        is unlikely and not impossible, and this line is what a user reads about a gated call that was
        waved through, so it should not trail a bare colon.
        """
        if self._auto_approval is not None:
            await self._auto_approval(
                name,
                arguments,
                approved=approved,
                reason=reason,
                model=model,
                conversation_id=conversation_id,
                agent=agent,
            )
            return
        because = f": {reason}" if reason else ""
        call = f"{agent}'s {name}({arguments})" if agent else f"{name}({arguments})"
        if approved:
            await self._channel.send(f"[auto-approval] {model} auto-approved {call}{because}")
        else:
            await self._channel.send(f"[auto-approval] {model} is asking you to approve {call}{because}")

    async def ask_plan_review(
        self, plan: str, critique: Optional[list[str]] = None, *, conversation_id: Optional[str] = None
    ) -> None:
        """Prompt for plan approve/edit/reject, surfacing any reviewer critique for the user to weigh.

        ``conversation_id`` rides along as it does for :meth:`ask_approval`, and is dropped by the
        same fallback for the same reason: a printed question has one place to appear."""
        concerns = _bullets(critique) if critique else None
        if self._plan_review_request is not None:
            await self._plan_review_request(plan, concerns, conversation_id=conversation_id)
        else:
            note = ("\nReviewer's concerns:\n" + concerns) if concerns else ""
            await self._channel.send("[plan] Reply 'approve', 'reject', or 'edit: <revised plan>'." + note)

    async def show_plan(self, plan: str) -> None:
        """Show a plan as its own bubble, or as a labeled chat message."""
        if self._plan is not None:
            await self._plan(plan)
        else:
            await self._channel.send(f"Plan:\n\n{plan}")

    async def show_phase(self, label: str, detail: str = "") -> None:
        """Open a labeled phase block. A no-op where phases aren't rendered."""
        if self._phase is not None:
            await self._phase(label, detail)

    async def finish_stream(self) -> None:
        """Terminate a streamed sequence not followed by a message. A no-op where it isn't needed."""
        if self._done is not None:
            await self._done()

    async def show_subagent(self, event: dict) -> None:
        """Show one foldable card's worth of activity, updated in place by ``event["id"]``.

        Two independent producers share this one frame type and its ``id``-keyed card: a planning
        reviewer's verdict (``role``/``status``/``issues``) and a delegated sub-agent's nested trace
        (``role``/``task``/``status``, built up from ``append`` entries). ``task`` on the create event
        (and ``append`` on every later one) is the discriminator a renderer uses to tell them apart --
        a reviewer card never carries either.

        A card opens with a create event carrying ``id``, ``role`` (plus ``task`` for a spawn) and
        ``status: "running"``, and for a spawn made by another spawn, ``parent``, that spawn's ``id``,
        which a renderer uses to place the card inside its parent's; grows with zero or more ``{"id", "append": {"kind": ..., ...}}`` entries
        (``append.kind`` is ``"reasoning"``, ``"tool"``, ``"answer"``, ``"loop"``, or ``"error"`` for a
        spawn; a ``"tool"`` entry carries ``name``/``arguments``/``response``, the last being what the
        call returned, plus ``toolset`` where the toolset that gave the worker the tool is known; a
        ``"loop"`` entry carries ``reason`` (``"continuation"`` or ``"final_answer"``,
        naming which prompt the loop injected) and ``text`` (the prompt itself); a reviewer instead sends
        its verdict as ``issues`` alongside a terminal ``status`` and no ``append``); and closes with a
        terminal ``status``: ``"done"``, ``"stopped"``, or ``"error"`` for a spawn, ``"approved"`` or
        ``"rejected"`` for a reviewer. A no-op where cards aren't rendered.

        A spawn's reasoning and generated text stream one chunk per event, each chunk carrying only its
        own text; a renderer concatenates consecutive chunks of one kind into one block, and anything
        else in between closes that block, including a ``"loop"`` entry. The terminal event therefore
        carries no ``answer`` text once text has streamed (repeating it would show the answer twice), and
        does carry it when nothing streamed at all.
        """
        if self._subagent is not None:
            await self._subagent(event)

    async def show_artifact(self, record: dict, path: Path) -> None:
        """Show a file a tool made for the user, or say where it was saved.

        ``record`` is what the turn persists (``url``, ``filename``, ``mime``, ``after``). ``path`` is
        the file on disk and is never persisted: it is only what a channel with no way to show the
        file can still tell its reader.
        """
        if self._artifact is not None:
            await self._artifact(record)
            return
        kind = "Image" if record.get("mime", "").startswith("image/") else "File"
        await self._channel.send(f"{kind} saved: {path}")

    async def show_request(self, record: dict) -> None:
        """Mark one model call of the entry agent's run: its round, endpoint, stop reason, and a
        reference to the exact request that was sent. A no-op where requests aren't rendered: the
        terminal shows them only through ``kokua export --turn``."""
        if self._request is not None:
            await self._request(record)

    async def show_ending(self, ending: dict) -> None:
        """Say how an agent's tool loop ended (``ended_by``: ``"answered"``, ``"wrap_up"``, or
        ``"error"``). A channel with no ``send_ending`` still gets one plain line for the endings that are
        not routine (``"wrap_up"``, ``"error"``, or a reply cut off at the output limit), so a limit being
        hit is never silent; any other ``"answered"`` ending is the ordinary case and says nothing there."""
        if self._ending is not None:
            await self._ending(ending)
        elif ending["ended_by"] in ("wrap_up", "error") or ending.get("truncated"):
            await self._channel.send(ending_line(ending))

    async def stream_activity(self, chunks: AsyncIterator[StreamChunk], *, show_answer: bool = False) -> str:
        """Stream an agentic loop live and return its generated text.

        Where live streaming isn't available this still drains ``chunks``, so the agent run completes,
        and returns "". A caller that needs the text (rather than just the completion) must check
        ``supports_streamed_activity`` and run non-streaming instead.
        """
        chunks = self._with_toolsets(chunks)
        if self._stream_activity is not None:
            return await self._stream_activity(chunks, show_answer=show_answer)
        async for _ in chunks:
            pass
        return ""

    # --- mirrored attributes -------------------------------------------------------------------

    def set_active_conversation(self, conversation_id: str) -> None:
        """Mirror the viewed conversation onto a channel that tracks one, so its muting of background
        frames and the core's background-completion notification agree on what is in view."""
        if self.mutes_background_turns:
            self._channel.active_conversation_id = conversation_id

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
        """Tell a channel that can replay a conversation that a turn is starting on this one, so it can
        record the turn's output for a user who switches in mid-turn.

        Only the core knows a turn's boundaries and which conversation it binds to, hence the call. A
        channel that shows one conversation at a time has nothing to catch up on and offers neither this
        nor its ``end`` half, so both are no-ops there.

        ``token`` (the front end's id for the turn's opening bubble) is passed only when there is one, so
        a channel whose ``begin_catch_up`` predates the keyword still works for every turn no page is
        waiting on. ``opening`` is passed on the same terms, only for a turn whose first message Kokua wrote, and
        ``background`` (a worker's outcome record) only for a completion turn.
        """
        if self._begin_catch_up is None:
            return
        extra = {}
        if token is not None:
            extra["token"] = token
        if opening:
            extra["opening"] = True
        if background is not None:
            extra["background"] = background
        self._begin_catch_up(conversation_id, text, image_paths, **extra)

    def end_catch_up(self, conversation_id: str) -> None:
        """Tell the channel the turn's output no longer needs standing in for: it is in the store (or the
        turn ended without getting there). Called on both, so it must tolerate being called twice."""
        if self._end_catch_up is not None:
            self._end_catch_up(conversation_id)

    async def note_decision(self, conversation_id: Optional[str], item: dict) -> bool:
        """Add an approval decision to the running turn's catch-up record, so a switch-in mid-turn shows it.

        ``item`` is the replay item (``approval_record``) as a stored turn will replay it. A bookkeeping
        call rather than a frame: what the user sees live is the prompt or the card the gate already sent,
        and this only keeps the stand-in for the unsaved turn in step with what its store will hold. Silence
        on a channel without catch-up, which has nothing to stand in for, and for a call with no
        conversation, which has no record to add it to. The channel's half is synchronous, like
        ``begin_catch_up``, so the gate's await here never yields, which is what lets it run inside the
        gate's handling of a cancellation without being cut short.

        Returns whether the channel took the item. A channel that raises is logged and answered False
        rather than let through: the gate calls this inside its handling of a cancellation, where a raise
        would replace the cancellation, and before returning an allowed call, which a raise would fail.
        The store's copy is already filed by then, so only the stand-in's copy is lost.
        """
        if self._record_decision is None or conversation_id is None:
            return False
        try:
            self._record_decision(conversation_id, item)
        except Exception:
            logger.warning("Could not add an approval decision to the catch-up record", exc_info=True)
            return False
        return True
