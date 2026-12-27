"""The optional rich-frame surface a channel may offer beyond AIMU's base ``Channel``.

This Protocol is documentation and a static-typing target; nothing does ``isinstance`` against it.
The runtime contract lives in :class:`kokua.channels.ui.ChannelUI`, which probes each capability once
and resolves it to a documented fallback, so the core never asks "does this channel have X?".

A new transport implements ``aimu.aio.Channel`` and works. Implementing members of this Protocol
makes it richer: the sidebar, verbose planning traces, and in-page approval prompts all light up as
their frames become available. ``WebChannel`` implements all of it; ``CLIChannel`` implements none.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Optional, Protocol, runtime_checkable

from aimu.models import StreamChunk


@runtime_checkable
class RichChannel(Protocol):
    """A channel that can render more than a stream of text."""

    #: The conversation this transport is currently displaying. The core mirrors the active
    #: conversation onto it so the channel can mute a background turn's frames.
    active_conversation_id: Optional[str]

    async def send_conversations(self, items: list[dict]) -> None:
        """Render the conversation list (a sidebar). Supporting this also enables scheduled tasks to
        run in their own conversation rather than the one being viewed."""

    async def send_tasks(self, items: list[dict]) -> None:
        """Render the scheduled tasks (a sidebar section), each as the fields ``TaskService.list``
        returns. The core pushes it after every task write, so a task the model schedules mid-chat
        appears without the user asking for a refresh."""

    async def send_collections(self, items: list[dict]) -> None:
        """Render the document collections (a sidebar section), each as the fields
        ``Assistant.list_collections`` returns. The core pushes it after the assistant adds a collection,
        so one added mid-chat appears without the user asking for a refresh."""

    async def send_history(self, messages: list[dict], metadata: Optional[dict] = None) -> None:
        """Replay one whole conversation, replacing whatever is displayed. Offering this is what lets a
        conversation command typed at the composer repaint the view the core just moved."""

    async def send_working(self, elapsed: Optional[float]) -> None:
        """Show a "turn already running" indicator for the conversation now in view, counting up from
        `elapsed` seconds, or clear it when None.

        A duration rather than a flag plus a duration, so "idle, and it has been going 12 seconds"
        cannot be expressed."""

    async def send_turn_saved(
        self, conversation_id: str, message_index: int, *, token: Optional[str] = None, turn: Optional[int] = None
    ) -> None:
        """Say that a turn's transcript has reached the store, and where that turn starts.

        The index is the position of the turn's user message, which is what identifies a turn to
        anything that acts on one (branching it, replaying its recorded cards). Sent after the write,
        so a front end offering an action on the turn is never offering one the store cannot serve.

        ``token`` is whatever the front end sent with the message this turn was made of, echoed back
        so it can match the two. None for a turn no front end started, which is why a front end that
        mints tokens must treat an absent one as "not mine" rather than as the next one waiting.

        ``turn`` is the turn's 1-based ordinal in its conversation, for a front end that captions turns."""

    async def send_message_frame(self, text: str, *, token: Optional[str] = None) -> None:
        """Say that a message has joined the turn already running instead of starting one of its own.

        The counterpart to ``send_turn_saved`` and the reason it carries a token: a front end that
        drew the message cannot tell, at send time, which fate it is about to meet. A message joining a
        running turn normally gets no ``turn_saved`` at all, so without this frame nothing would ever
        name it. The exception is a message a turn accepts and then ends before reading, which the core
        re-runs as a follow-up turn of its own, carrying this same token on *that* turn's
        ``turn_saved``."""

    async def send_notification(
        self,
        text: str,
        *,
        conversation_id: Optional[str] = None,
        url: Optional[str] = None,
        group: Optional[str] = None,
    ) -> None:
        """Raise an alert about something outside the conversation in view, without stealing it.

        ``text`` always stands on its own, because ``ChannelUI.alert`` falls back to printing it. The
        three optional fields are what a front end able to draw a control makes one from: the
        conversation to open, the URL to follow, and the group whose next card supersedes this one.
        """

    async def send_alert_retired(self, group: str) -> None:
        """Take down the alert card raised under ``group``, because nothing is waiting on it any more.

        Only a channel that keeps cards up needs it, which is the same channel that offers
        ``send_notification``: a card that outlives what it pointed at (an authorization the user has
        already approved) is one the user has to dismiss by hand for no reason.
        """

    async def send_approval_request(
        self,
        name: str,
        arguments: Any,
        *,
        agent: Optional[str] = None,
        conversation_id: Optional[str] = None,
        prompt_id: Optional[int] = None,
    ) -> None:
        """Prompt for tool-call approval. The reply arrives through the ordinary inbound path.

        ``agent`` is the name of the agent asking, or None when unknown. ``conversation_id`` is the
        turn's, so a front end drawing the prompt into a transcript can tell whether it is still the
        transcript on screen, exactly as ``send_auto_approval`` does. ``prompt_id`` names this call
        among the others that may be waiting at the same time; a reply carrying it answers this call
        alone, and a reply without one answers the oldest.
        """

    async def send_prompt_retired(self, prompt_id: Optional[int] = None) -> None:
        """Say that a prompt is closed, so its controls must stop being usable: the approval
        ``prompt_id`` names, or the plan review when it is None.

        Only a channel whose prompt is a control needs it, which is the same channel that offers
        ``send_approval_request`` and ``send_plan_review_request``: a button that outlives its
        question sends a reply nothing is waiting for.
        """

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
        """Report that a reviewer answered for a gated tool call, whichever way it answered.

        Both directions ride one frame, because the user is owed the same record either way: an
        approval they did not have to give, and an escalation that arrived with a reason attached.

        ``conversation_id`` is the turn the reviewed call belongs to, carried for the reason
        ``send_notification`` carries it: a front end with more than one conversation can file the card
        against that turn instead of against whatever is being viewed when it arrives.

        ``approved``, ``reason``, ``model``, and ``conversation_id`` are keyword-only, matching
        ``send_notification``'s trailing fields: a bare positional bool next to two bare strings is
        exactly the shape an outside implementer transposes without either call raising, so this frame
        protects it the same way that one does.
        """

    async def send_plan_review_request(
        self, plan: str, critique: Optional[str] = None, *, conversation_id: Optional[str] = None
    ) -> None:
        """Prompt for plan approve/edit/reject. The reply arrives through the ordinary inbound path.

        ``conversation_id`` is the turn's, carried for the reason ``send_approval_request`` carries
        it: a front end drawing the prompt into a transcript can tell whether it is still the
        transcript on screen.
        """

    async def send_plan(self, plan: str) -> None:
        """Render a plan as its own bubble rather than as chat text."""

    async def send_phase(self, label: str, detail: str = "") -> None:
        """Open a labeled phase block. Supporting this is what enables the verbose planning trace."""

    async def send_done(self) -> None:
        """Terminate a streamed sequence that is not followed by a message frame."""

    async def send_subagent(self, event: dict) -> None:
        """Render a sub-agent (reviewer) activity card, updated in place by its ``id``."""

    async def send_artifact(self, record: dict) -> None:
        """Show a file a tool made for the user (``url``, ``filename``, ``mime``)."""

    async def send_request(self, record: dict) -> None:
        """Mark one completed model call of the entry agent's run (round, endpoint, stop reason, and a
        ``payload_ref`` to the exact request). Optional: a channel without it shows no markers."""

    async def send_ending(self, ending: dict) -> None:
        """Say how an agent's tool loop ended (``ended_by``, ``round``, ``max_iterations``, and
        ``truncated`` when the output limit cut the reply off). May receive a
        sub-agent's ending as well as the entry agent's (``parent_run_id`` tells them apart; the web
        channel drops the sub-agent's, since its card shows it). Optional: a channel without it gets one
        plain ``send()`` line for a ``wrap_up``, ``error``, or truncated ending only."""

    async def send_turn(self, number: int) -> None:
        """Announce which turn is starting. Optional: a channel without it says nothing."""

    async def stream_activity(self, chunks: AsyncIterator[StreamChunk], *, show_answer: bool = False) -> str:
        """Stream an agentic loop live without terminating it, returning the generated text."""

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

        Synchronous, and paired with ``end_catch_up``: both are bookkeeping calls from the core rather
        than frames. Only a channel that can replay a conversation has any use for them. ``token`` is the
        front end's id for the turn's opening bubble, passed only when the turn has one. ``opening`` is
        passed only for a turn whose first message Kokua wrote, and ``background`` (the worker's outcome record,
        whose ``label`` and ``outcome`` a page shows) only for a turn whose input is a background worker's result."""

    async def send_background_result(self, conversation_id: str, text: str, record: dict, *, token: str) -> None:
        """Append a marker for a completion turn's input (a background task's result) to ``conversation_id`` if it is
        the conversation in view: the item its catch-up record replays, so a live marker and a replayed one match."""

    def end_catch_up(self, conversation_id: str) -> None:
        """Stop recording: the turn's output is in the store, or the turn ended without getting there."""

    def record_decision(self, conversation_id: str, item: dict) -> None:
        """Add an approval decision (an ``approval_record`` replay item) to the conversation's running
        turn's catch-up record. Bookkeeping like ``begin_catch_up``, never a frame; a conversation with
        no running turn has no record, and the item is dropped."""
