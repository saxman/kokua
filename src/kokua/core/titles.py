"""A conversation title written by the model: from the message that opened it, or from the whole of it.

Two titles, written the same way and arriving at different moments. The first is automatic, and its
input is the opening message alone (``summarize_title``). The second is asked for, by the sidebar's
rename-with-AI control or by the assistant's own ``rename_conversation`` tool, and its input is the
whole conversation condensed (``summarize_conversation_title``): a conversation renamed later has
usually gone somewhere its first message did not predict, and re-reading only that message would hand
back a title barely different from the one already showing.

The fallback this replaces is still there and still runs first: ``messages.derive_title`` truncates
the first user message to 40 characters, which is what the sidebar shows the moment a conversation
gets one. This module is the upgrade that arrives a second later, and everything here is shaped by
that ordering. The call is best-effort by construction: a failure, a refusal, or an endpoint that is
simply not there returns None and the placeholder stands, because a conversation whose title is a
little blunt is not a conversation the user should be told about.

The client is fresh and context-free, the same choice ``workflows/critics.py`` makes and for a
related reason: this is not the conversation talking to itself. It holds one system prompt and one
user message, so nothing the assistant said can steer the title, and no tool can run. That holds for
both calls: the second one is *shown* the conversation as text rather than resumed inside it, so the
transcript is data the model reads and not instructions it inherits.

``TitleWriter`` is where those calls run for the assistant: in background tasks nobody awaits, so a title
costs a turn nothing and a failure shows nowhere, and outside every turn's gate hold, so the write can take
the conversation's slot (invariant 1 in ``core/turns.py``).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Awaitable, Callable, Coroutine, Optional

from aimu import aio

from kokua.core.keep_alive import apply_keep_alive
from kokua.core.messages import TITLE_MAX, first_user_text, normalized_title
from kokua.core.transcripts import flatten_transcript, truncate_lines

if TYPE_CHECKING:
    from kokua.config import AssistantConfig
    from kokua.core.conversations import ConversationBook

logger = logging.getLogger(__name__)

# How much of the first message the model is shown. A title needs the opening, not the whole of a
# pasted log, and this is the one place a first message's length turns into tokens spent.
MAX_INPUT = 2000

TITLE_SYSTEM_MESSAGE = (
    "You write short titles for conversations, the way a chat sidebar labels them. "
    "Answer with the title alone: at most six words, no quotation marks, no trailing period, "
    "no preamble, and no explanation."
)

TITLE_PROMPT_PREFIX = "Write the title for a conversation that opens with this message:\n\n"


def _sanitize(answer: str) -> Optional[str]:
    """The usable title in a model's answer, or None.

    Written against what small local models actually return rather than what the prompt asked for:
    a preamble line ("Here is a title:"), the title in quotes, a trailing period, or several lines
    where one was requested. The *last* non-empty line is the title in every one of those shapes,
    which is why this reads from the end.
    """
    lines = [line.strip() for line in answer.splitlines()]
    candidate = next((line for line in reversed(lines) if line), "")
    # One strip set rather than a sequence of them, so the order the model happened to nest its
    # decorations in ("Kauai trip". vs "Kauai trip.") cannot leave half of one behind.
    candidate = " ".join(candidate.strip(" \t\"'`*.:").split())
    if not candidate:
        return None
    if len(candidate) > TITLE_MAX:
        cut = candidate[:TITLE_MAX]
        # A word boundary if there is one to cut on, so the sidebar does not show half a word. Only
        # when it leaves most of the title: a first "word" longer than the bound has no boundary to
        # find, and a hard cut is better than a title reduced to nothing.
        space = cut.rfind(" ")
        candidate = cut[:space].rstrip() if space > TITLE_MAX // 2 else cut.rstrip()
    return candidate or None


async def summarize_title(
    model: str,
    first_message: str,
    *,
    request_timeout_seconds: Optional[float] = None,
    model_keep_alive_seconds: Optional[int] = None,
) -> Optional[str]:
    """Ask *model* for a title for a conversation opening with *first_message*, or None.

    None covers every way this can fail to produce something worth showing, because the caller's
    response to all of them is the same: keep the placeholder. That includes a client that will not
    build (a model string naming nothing reachable) and an endpoint that is down, both of which are
    ordinary on a workstation where the model server is not always running.

    ``CancelledError`` is deliberately not caught. Shutdown cancels this call rather than waiting on
    it, so the cancellation has to reach the task that is being torn down.
    """
    try:
        client = aio.client(model, system=TITLE_SYSTEM_MESSAGE, timeout=request_timeout_seconds)
        apply_keep_alive(client, model_keep_alive_seconds)
        answer = await client.chat(
            TITLE_PROMPT_PREFIX + first_message[:MAX_INPUT],
            use_tools=False,
            # A title is not worth a reasoning trace, and on a local server it is the difference
            # between one second and thirty. Silent on a model with no reasoning to disable.
            thinking=False,
        )
    except Exception:
        logger.warning("Could not generate a conversation title; keeping the derived one", exc_info=True)
        return None
    return _sanitize(answer or "")


# --- renaming a whole conversation ---------------------------------------------------------------

# How much of a whole conversation the model is shown when it is asked to rename one. Larger than
# ``MAX_INPUT`` because this is many messages rather than one, and still small: a title needs the
# shape of a conversation, not its detail.
MAX_TRANSCRIPT_INPUT = 4000

RETITLE_SYSTEM_MESSAGE = (
    "You write short titles for conversations, the way a chat sidebar labels them. "
    "You are shown a whole conversation, and you name what it turned out to be about rather than "
    "only how it opened. Answer with the title alone: at most six words, no quotation marks, "
    "no trailing period, no preamble, and no explanation."
)

RETITLE_PROMPT_PREFIX = "Write the title for this conversation:\n\n"

OMITTED_MARKER = "[... earlier messages omitted ...]"


def condense_transcript(messages: list[dict], budget: int = MAX_TRANSCRIPT_INPUT) -> str:
    """*messages* as the plain transcript a rename is written from, trimmed to *budget* characters.

    Both ends are kept on purpose. ``truncate_lines`` drops the oldest entries, which is right for a
    tool reading a conversation and wrong here: the opening message is what the conversation was for,
    and a title that loses it names the tangent the conversation ended on. So the first entry is
    always carried, the newest entries fill what budget remains, and ``OMITTED_MARKER`` sits between
    them wherever something was dropped.

    The budget is a target rather than a hard bound: ``readable_messages`` has already capped each
    message at its own ``MAX_MESSAGE_CHARS``, and ``truncate_lines`` always keeps one entry, so a
    conversation of two pasted documents overshoots by the length of one of them. That is the same
    trade the tool transcripts make, and it is bounded.
    """
    lines = flatten_transcript(messages)
    if not lines:
        return ""
    opening, rest = lines[0], lines[1:]
    if not rest:
        return opening
    kept, dropped = truncate_lines(rest, max(budget - len(opening), 0))
    middle = [OMITTED_MARKER] if dropped else []
    return "\n".join([opening, *middle, *kept])


async def summarize_conversation_title(
    model: str,
    transcript: str,
    *,
    request_timeout_seconds: Optional[float] = None,
    model_keep_alive_seconds: Optional[int] = None,
) -> Optional[str]:
    """Ask *model* for a title for the conversation in *transcript*, or None.

    None on every failure, for the reason ``summarize_title`` documents, plus one this call has that
    the automatic one does not: an empty transcript is answered without a model call at all. A rename
    can be asked for on a conversation holding nothing readable yet, and there is no title to be
    written from nothing.
    """
    if not transcript.strip():
        return None
    try:
        client = aio.client(model, system=RETITLE_SYSTEM_MESSAGE, timeout=request_timeout_seconds)
        apply_keep_alive(client, model_keep_alive_seconds)
        answer = await client.chat(
            RETITLE_PROMPT_PREFIX + transcript[:MAX_TRANSCRIPT_INPUT],
            use_tools=False,
            thinking=False,
        )
    except Exception:
        logger.warning("Could not generate a conversation title; keeping the current one", exc_info=True)
        return None
    return _sanitize(answer or "")


class TitleWriter:
    """Writes conversation titles, generated or asked for, and keeps the sidebar showing them.

    Every write runs in a task held in ``_tasks``, so it is not collected mid-flight and ``cancel`` can end it
    at shutdown rather than await it: an unresponsive model endpoint must not hold up shutdown, and a write
    that outlives the session store writes to a closed file (invariant 7 in ``core/turns.py``).
    """

    def __init__(
        self,
        config: AssistantConfig,
        book: ConversationBook,
        *,
        push_conversations: Callable[[], Awaitable[None]],
    ):
        self._config = config
        self._book = book
        self._push_conversations = push_conversations
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, conversation_id: str) -> None:
        """Start writing a generated title for a conversation that just derived a placeholder one.

        ``[assistant] generate_titles`` is read per call, which is what makes it apply without a restart.
        """
        if not self._config.generate_titles:
            return
        self._track(self._write(conversation_id))

    def regenerate(self, conversation_id: str) -> None:
        """Start rewriting a conversation's title from the whole of what it now holds.

        Ignores ``generate_titles``, which governs titles nobody asked for. Returns at once, since awaiting a
        model would queue every web control behind it, ``/stop`` included; the title reaches the page by a
        sidebar repaint when it lands.
        """
        self._track(self._rewrite(conversation_id))

    async def rename(self, conversation_id: str, title: str, *, replacing: Optional[str]) -> bool:
        """Give a conversation a title someone asked for. Returns whether it wrote.

        *replacing* is the title the caller was showing, so a rename typed against a stale sidebar row does
        not overwrite a generated title that landed in between; None skips that comparison
        (``ConversationBook.retitle`` documents it and its other guards). An empty title writes nothing,
        since a cleared input reads as a cancelled rename.
        """
        title = normalized_title(title)
        if not title:
            return False
        written = await self._book.retitle(conversation_id, title, replacing=replacing)
        if written:
            await self._push_conversations()
        return written

    def schedule_rename(self, conversation_id: str, title: str) -> None:
        """Queue a rename to be written after the calling turn releases its gate hold.

        What the ``rename_conversation`` tool calls. Awaiting :meth:`rename` from inside the turn would
        deadlock: ``ConversationBook.retitle`` takes the turn slot the calling turn holds (invariant 1). So the
        write lands after the turn, and a ``read_conversation`` later in the same turn still shows the old title.

        Written with ``replacing=None``, because the only title readable now predates the turn's own
        ``persist`` (on a first turn, the placeholder it is about to derive). A rename asked for during a
        turn therefore wins over the title that turn produced.
        """
        self._track(self._deferred_rename(conversation_id, title))

    async def cancel(self) -> None:
        """Cancel every write still running, and let each settle."""
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _track(self, coroutine: Coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _write(self, conversation_id: str) -> None:
        """Ask the model for a title from the opening message and, if it answers, show it.

        Nothing awaits this, so nothing escapes it (the rule invariant 6 states for unattended turns).
        ``summarize_title`` handles its own failures; this catches everything around it, such as a
        ``model_for`` that resolves to nothing on a machine with no model configured.
        """
        try:
            session = self._book.get(conversation_id)
            placeholder = session.metadata.get("title") or ""
            opening = first_user_text(session.messages)
            if not placeholder or not opening:
                return
            title = await summarize_title(
                self._config.model_for(self._config.entry_agent),
                opening,
                request_timeout_seconds=self._config.request_timeout_seconds,
                model_keep_alive_seconds=self._config.model_keep_alive_seconds,
            )
            if title and title != placeholder:
                if await self._book.retitle(conversation_id, title, replacing=placeholder):
                    await self._push_conversations()
        except Exception:
            logger.warning(
                "Could not title a conversation; keeping the one derived from its first message", exc_info=True
            )

    async def _rewrite(self, conversation_id: str) -> None:
        """Ask the model to retitle a conversation from its whole transcript, and show the answer.

        Catches everything, as :meth:`_write` does. A deleted conversation needs no branch: it reads as an
        empty session, which ``summarize_conversation_title`` declines without a model call.

        The sidebar is pushed however this ends (the nested ``finally``), because the page holds the button
        that asked for this disabled until a conversation list arrives.
        """
        try:
            try:
                session = self._book.get(conversation_id)
                current = session.metadata.get("title") or ""
                transcript = condense_transcript(session.messages)
                title = await summarize_conversation_title(
                    self._config.model_for(self._config.entry_agent),
                    transcript,
                    request_timeout_seconds=self._config.request_timeout_seconds,
                    model_keep_alive_seconds=self._config.model_keep_alive_seconds,
                )
                if title and title != current:
                    await self._book.retitle(conversation_id, title, replacing=current)
            finally:
                await self._push_conversations()
        except Exception:
            logger.warning("Could not rewrite a conversation's title; keeping the current one", exc_info=True)

    async def _deferred_rename(self, conversation_id: str, title: str) -> None:
        """Write a queued rename. Catches everything, for the reason :meth:`_write` documents."""
        try:
            await self.rename(conversation_id, title, replacing=None)
        except Exception:
            logger.warning("Could not rename a conversation; keeping its current title", exc_info=True)
