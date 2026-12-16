"""Reading a stored conversation as text: what was said, flattened, truncated, and searched.

This is the presentation-free half of cross-conversation reading. It turns AIMU's stored message dicts
into plain lines and finds text in them; it does not decide how many lines a caller may have, what a
missing conversation should be told, or how a match should be introduced. Those are the ``conversations``
toolset's, in ``toolsets/conversations.py``.

Every function here takes messages or sessions and returns data, so a front end that wanted to show a
transcript could use the same ones the agent tools do.

Two readings live here. ``readable_messages`` and ``flatten_transcript`` give the plain what-was-said
view the agent's conversation tools read. ``replay_items`` gives the full one: reasoning, tool calls
paired with their results, sub-agent cards, phase segments, and the notice closing a turn that failed.
The web channel renders it as display frames and the Markdown export renders it as prose, which is why
it sits here rather than in either of them.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from aimu.models import PROVENANCE_KEY, PROVENANCE_PROACTIVE
from aimu.sessions import Session

from kokua import attachments
from kokua.core.conversations import turn_numbers
from kokua.core.messages import (
    INJECTED_USER_PROVENANCE,
    LOOP_INJECTED_PROVENANCE,
    PROVENANCE_AGENT,
    PROVENANCE_BACKGROUND,
    PROVENANCE_MIXED,
    PROVENANCE_OPENING,
    message_text,
)

logger = logging.getLogger(__name__)

# Cut one message on its own, before any whole-transcript budget, so a single pasted document cannot
# consume a read and hide every message around it.
MAX_MESSAGE_CHARS = 2_000

# The system message is the agent's own guidance, and a ``tool`` message is trace rather than conversation.
_SKIPPED_ROLES = frozenset({"system", "tool"})


def short_time(timestamp) -> str:
    """An ISO timestamp as ``YYYY-MM-DD HH:MM``, or ``""`` when there isn't one.

    Never converted or reformatted beyond truncation, so the times here match what the web UI shows
    (both read the same local, naive ``datetime.now().isoformat()`` strings).
    """
    if not isinstance(timestamp, str) or len(timestamp) < 16:
        return ""
    return timestamp[:16].replace("T", " ")


def _image_placeholders(content) -> str:
    """``" [image]"`` per image block, so an image-only turn does not read as an empty message.

    The stored url is a content-addressed ``/images/<hash>`` reference, which means nothing to a model,
    so it is deliberately not included.
    """
    if not isinstance(content, list):
        return ""
    images = sum(1 for block in content if isinstance(block, dict) and block.get("type") == "image_url")
    return " [image]" * images


def readable_messages(messages: list[dict]) -> list[tuple[str, object, str]]:
    """The ``(label, timestamp, text)`` of each message that carries something the user or the assistant
    actually said, in order.

    Skips the system message, tool results, every user-role message the user did not type (the loop's
    injected turns, and a message one of a turn's agents sent to another, which is neither the user
    nor the assistant speaking), a mid-turn message that mixed the two into one appended text
    (``messages.PROVENANCE_MIXED``, which cannot be split back into its two halves, so the whole
    message is left out rather than counted as the user's), and any message left with no
    text -- which drops an assistant message whose only content was ``tool_calls``. The cost is that a
    turn whose visible work was all delegation shows only its final answer; that is acceptable because
    the loop ends every turn with a text answer, and the web UI is where the full trace is inspectable.
    ``thinking`` is never read.
    """
    readable: list[tuple[str, object, str]] = []
    for message in messages:
        role = message.get("role")
        if role in _SKIPPED_ROLES:
            continue
        provenance = message.get(PROVENANCE_KEY)
        if role == "user" and (provenance in INJECTED_USER_PROVENANCE or provenance == PROVENANCE_MIXED):
            continue
        content = message.get("content")
        # A document's text never reaches a read, a search, or a title: only its name does.
        text = (attachments.describe(message_text(content)) + _image_placeholders(content)).strip()
        if not text:
            continue
        if len(text) > MAX_MESSAGE_CHARS:
            text = f"{text[:MAX_MESSAGE_CHARS]}... [message truncated, {len(text)} chars total]"
        label = "assistant (proactive)" if role == "assistant" and provenance == PROVENANCE_PROACTIVE else str(role)
        readable.append((label, message.get("timestamp"), text))
    return readable


def flatten_transcript(messages: list[dict]) -> list[str]:
    """One ``[time] role: text`` entry per readable message, oldest first.

    The time bracket is omitted when the message has no ``timestamp`` (transcripts persisted before
    AIMU's inert timestamping shipped). Internal newlines are kept, so an entry may wrap over several
    display lines; search collapses whitespace in its snippets instead.
    """
    lines = []
    for label, timestamp, text in readable_messages(messages):
        when = short_time(timestamp)
        lines.append(f"[{when}] {label}: {text}" if when else f"{label}: {text}")
    return lines


def truncate_lines(lines: list[str], budget: int) -> tuple[list[str], int]:
    """The newest entries that fit in ``budget`` characters, plus how many older ones were dropped.

    Trims from the oldest end so the newest content is last and the result still reads in order. Always
    keeps at least one entry, so a single over-budget message returns something rather than nothing.
    """
    kept: list[str] = []
    spent = 0
    for line in reversed(lines):
        cost = len(line) + 1
        if kept and spent + cost > budget:
            break
        kept.append(line)
        spent += cost
    kept.reverse()
    return kept, len(lines) - len(kept)


def _snippet(text: str, start: int, end: int, context_chars: int) -> str:
    """``text[start:end]`` with surrounding context, whitespace collapsed, ellipsed only where cut."""
    left = max(0, start - context_chars)
    right = min(len(text), end + context_chars)
    body = " ".join(text[left:right].split())
    return f"{'...' if left > 0 else ''}{body}{'...' if right < len(text) else ''}"


def phrase_matches(messages: list[dict], needle: str, *, context_chars: int, limit: int) -> list[str]:
    """``role: ...snippet...`` for each message containing ``needle``, case-insensitively.

    At most one snippet per message, so one repetitive message cannot crowd out the others. Scans exactly
    the text ``flatten_transcript`` shows, so anything found here is findable in a read.
    """
    lowered = needle.lower()
    snippets = []
    for label, _timestamp, text in readable_messages(messages):
        position = text.lower().find(lowered)
        if position < 0:
            continue
        snippets.append(f"{label}: {_snippet(text, position, position + len(needle), context_chars)}")
        if len(snippets) >= limit:
            break
    return snippets


def term_matches(messages: list[dict], terms: list[str], *, context_chars: int, limit: int) -> list[str]:
    """``role: ...snippet...`` for each message containing every one of ``terms``, case-insensitively.

    All the terms must appear in the *same* message: a conversation that mentions one term early and
    another much later is almost never the one being looked for. The snippet is anchored on whichever
    term appears earliest.
    """
    lowered = [term.lower() for term in terms]
    snippets = []
    for label, _timestamp, text in readable_messages(messages):
        haystack = text.lower()
        if not all(term in haystack for term in lowered):
            continue
        position, length = min((haystack.find(term), len(term)) for term in lowered)
        snippets.append(f"{label}: {_snippet(text, position, position + length, context_chars)}")
        if len(snippets) >= limit:
            break
    return snippets


def search(
    sessions: list[Session],
    query: str,
    *,
    context_chars: int,
    snippets_per_conversation: int,
) -> tuple[list[tuple[Session, list[str]]], bool]:
    """Matching sessions with their snippets, and whether the term fallback produced them.

    Phrase first. If nothing contains the phrase and the query is several words, retry requiring every
    word in one message: a caller tends to pass a natural phrase no message contains verbatim ("dentist
    appointment tuesday"), where "nothing matches" is actively misleading.

    The flag is returned rather than folded into a message because which semantics produced a hit is
    something the caller must be able to say. A caller told "these mention all of its words" reads the
    results correctly; one told nothing reads a loose match as an exact one.
    """
    needle = query.strip()

    def hits(matcher) -> list[tuple[Session, list[str]]]:
        found = []
        for session in sessions:
            snippets = matcher(session.messages)
            if snippets:
                found.append((session, snippets))
        return found

    found = hits(
        lambda messages: phrase_matches(messages, needle, context_chars=context_chars, limit=snippets_per_conversation)
    )
    if found:
        return found, False
    terms = needle.split()
    if len(terms) < 2:
        return [], False
    fallback = hits(
        lambda messages: term_matches(messages, terms, context_chars=context_chars, limit=snippets_per_conversation)
    )
    # The flag says these results came from the fallback, so an empty fallback reports False: there is
    # nothing for the caller to qualify.
    return fallback, bool(fallback)


# --- replay --------------------------------------------------------------------------------------

# User-role turns the agent loop injects between tool-calling iterations. They are byte-for-byte
# ordinary user messages except for this provenance tag, so display keys off the tag alone.
#
# A *subset* of messages.INJECTED_USER_PROVENANCE, and the difference matters: that set is every
# user-role message the user did not type, which now includes a message one of the turn's agents sent
# to another (messages.PROVENANCE_AGENT). Both are "not real user input", so both are filtered out of
# what counts as user input there, but only a loop injection renders as a loop marker here. Keying
# this on the wider set would draw an agent's message as a `loop` item carrying a `reason` the page
# has no marker for, instead of the `inbox` row it belongs in.
_LOOP_PROVENANCE = LOOP_INJECTED_PROVENANCE

# AIMU's make_async_subagent_tool (aimu/aio/tools/builtin.py) defaults its built tool's name to this
# literal; kokua never overrides it. `core/build.py` imports it to find and replace the tool on a
# runtime rebuild.
SPAWN_SUBAGENT_TOOL_NAME = "spawn_subagent"

# The `capabilities` toolset's tool that builds a worker and runs it through the same spawn path. Named
# here rather than imported from `toolsets/capabilities.py` because core does not import toolsets;
# `tests/toolsets/test_capabilities.py` pins the two together.
COMPOSE_SUBAGENT_TOOL_NAME = "compose_subagent"

# Every tool whose call opens a sub-agent card. The card shows the call's arguments, the worker's run,
# and its answer, so the call's own `tool` block would only repeat it, and in a different place: live,
# the card opens when the worker starts and the tool block lands when it returns. So a card stands in
# for its call wherever a tool call becomes a display item (`WebChannel.send_frame` live,
# `replay_items` below on reload, `SubagentReporter` inside a parent card), and all three pair a card
# with its call the same way, by `spawn_task`. A call that opened no card (a refused composition, an
# unknown role) keeps its tool block, since it is then the only record of what was asked.
SPAWN_TOOL_NAMES = frozenset({SPAWN_SUBAGENT_TOOL_NAME, COMPOSE_SUBAGENT_TOOL_NAME})


def spawn_task(name: Optional[str], arguments: Any) -> Optional[str]:
    """The task a spawn tool call handed its worker, or None for any other call.

    This is what pairs a card with the call that opened it. AIMU's observer is told a spawn's task but
    not the tool call id, and both spawn tools pass the task through to it unchanged, so the task string
    is the one value the card and the call are guaranteed to share. Arguments arrive as a dict from a
    live chunk and may be a JSON string in an older stored message.
    """
    if name not in SPAWN_TOOL_NAMES:
        return None
    arguments = _parsed_arguments(arguments)
    task = arguments.get("task") if isinstance(arguments, dict) else None
    return task if isinstance(task, str) else None


def _parsed_arguments(arguments: Any) -> Any:
    """A tool call's arguments as the dict a live chunk carries, decoding an older stored message's JSON
    string, and otherwise exactly as given (a string that is not JSON is still what the call was sent)."""
    if isinstance(arguments, str):
        try:
            return json.loads(arguments)
        except ValueError:
            return arguments
    return arguments


def _spawn_lineages(events: list[dict]) -> tuple[list[list[dict]], list[dict]]:
    """Split one turn's recorded card events into one list per top-level spawn, holding that spawn's
    events and every nested spawn's beneath it in recorded order, and the rest (reviewer verdicts).

    A nested spawn's card renders inside its parent's, so it travels with its top-level ancestor: that
    ancestor is the one whose call appears in the conversation's own messages and so the one a position
    can be found for.
    """
    creates = {event["id"]: event for event in events if "task" in event and "id" in event}

    def root(spawn_id: str) -> str:
        seen = {spawn_id}
        while (parent := creates[spawn_id].get("parent")) in creates and parent not in seen:
            seen.add(parent)
            spawn_id = parent
        return spawn_id

    lineages: dict[str, list[dict]] = {}
    rest: list[dict] = []
    for event in events:
        if event.get("id") in creates:
            lineages.setdefault(root(event["id"]), []).append(event)
        else:
            rest.append(event)
    return list(lineages.values()), rest


# A stored image reference: our own /images/<name> route, the compacted form persisted in place of inline
# base64 (see images.py / messages.compact_message_images). A tool result is mostly other people's text, and
# web pages are full of /images/ paths, so the match is held to the two names Kokua ever stored an image
# under: a sha256 content address, or the timestamp name AIMU gave a generated image before images.adopt_file
# moved it to one. The lookbehind refuses a reference that is the tail of a longer URL or path.
_IMAGE_REF_RE = re.compile(r"(?<![\w/.:%~-])/images/(?:[0-9a-f]{64}|\d{8}-\d{6}-[0-9a-f]{8})\.[A-Za-z0-9]+")


def image_refs_of(content: Any) -> list[str]:
    """Return the image references in a message's content: image_url block urls plus any /images/ refs in text."""
    refs: list[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "image_url":
                url = block.get("image_url", {}).get("url")
                if url:
                    refs.append(url)
    # The typed words only: an attached document is someone else's text, and a path in it is not an upload.
    refs.extend(_IMAGE_REF_RE.findall(attachments.split(message_text(content))[0]))
    return list(dict.fromkeys(refs))  # de-dupe, preserving order


def tool_results_by_call_id(messages: list[dict]) -> dict[str, str]:
    """Map each tool result in ``messages`` to the id of the call it answers.

    A live ``tool`` frame carries the call and its result together (AIMU emits ``TOOL_CALLING`` only once
    the call has returned, after the ``TOOL_REQUESTED`` that announced it), but a stored transcript splits them across an assistant message's
    ``tool_calls`` and a later ``role: "tool"`` message, joined by id. Concurrent dispatch appends those
    results in completion order, so the join has to be by id and not by position.
    """
    return {
        # message_text, not str(): a tool result carrying an image is a content-block list, and its image
        # is shown as an artifact of its own rather than as base64 inside the card.
        message["tool_call_id"]: message_text(message.get("content", ""))
        for message in messages
        if message.get("role") == "tool" and message.get("tool_call_id")
    }


def replay_items(
    messages: list[dict],
    *,
    subagent: Optional[dict] = None,
    trace: Optional[dict] = None,
    failure: Optional[dict] = None,
    mid_turn: Optional[dict] = None,
    undelivered: Optional[dict] = None,
    requests: Optional[dict] = None,
    toolsets: Optional[dict] = None,
    artifacts: Optional[dict] = None,
    lifecycle: Optional[list[dict]] = None,
    welcome: Optional[dict] = None,
    approvals: Optional[dict] = None,
    background: Optional[dict] = None,
) -> list[dict]:
    """Flatten stored conversation messages into ordered display items the page replays on reload.

    Mirrors the live stream order per assistant message: reasoning, then the answer, then the tool calls.
    That is the order the message was written in -- a model emits its prose and then the calls it decided
    to make -- so a reload leaves a turn where the user watched it arrive instead of sinking its prose
    below the cards. The system message is omitted (live chat shows none).

    A ``role: "tool"`` message is not replayed as an item of its own, but its content is rejoined to the
    call it answers (see :func:`tool_results_by_call_id`) and rides that call's item as ``response``, so
    a replayed tool card carries the output a live one showed. ``response`` is ``None`` where no result
    message exists -- a transcript stored before results were replayed, or a turn cut short mid-dispatch
    -- and the page then renders the card exactly as it always did. A tool item also carries its call's
    ``id``, as a running turn's catch-up item does, which is what joins it to the call's
    ``approval_record`` items: two calls of one name are otherwise indistinguishable. Where the turn
    recorded its rounds (``requests``), a tool item and a spawn card's create event also carry the
    ``round`` that made the call, which is what keeps a round's details button on its own call when the
    next round's call lands straight after it (see ``next_round`` below).

    Two per-turn maps key a user-message index (as a string) to that turn's recorded reviewer activity:
      - ``subagent``: summary verdict cards (non-verbose turns), right after the user bubble, and the
        turn's spawn cards. A spawn card replaces the tool call that opened it, at that call's place
        among the assistant's tool calls (see ``SPAWN_TOOL_NAMES``), with any spawn nested under it
        carried along to render inside it; one whose call is missing is placed at the turn's end. A
        verbose turn's plan reviewers show up in ``trace`` instead, but its executor can still spawn
        its own sub-agents, and those cards (identified by ``task`` on the create event or ``append``
        on later ones) replay regardless.
      - ``trace``: the full raw verbose trace as ``phase`` + ``reasoning`` items. A traced turn shows
        the raw output instead of reviewer cards, and its trace already ends with the final answer, so
        the committed assistant message for that turn is skipped to avoid showing the answer twice.

    ``failure`` is keyed the same way, but replays at the *end* of its turn rather than after the user
    bubble: it says why the turn stopped, which only reads correctly after whatever the turn managed to
    produce. It matters most for a scheduled run, whose error never reached this conversation live -- the
    status line for a firing goes to whichever conversation the user was viewing at the time.

    ``mid_turn`` is keyed the same way and holds the *message* indices of what was sent into that turn
    while it ran (``record_turn_provenance``'s ``messages`` map). What the *user* sent is an ordinary
    untagged ``user`` entry in the transcript, so nothing in the message itself distinguishes one from
    a message that started a turn, and position cannot: for those, this record is the only thing that
    can say. (What one of the turn's *agents* sent carries ``messages.PROVENANCE_AGENT``, and a
    delivery that mixed the user's words with an agent's carries ``messages.PROVENANCE_MIXED``, so
    both have a second answer that survives without the record; see the branch below.)
    Without it a mid-turn message replays as a turn of its own, which is destructive rather
    than untidy, because a renderer stamps a turn's branch and delete-from-here controls on the first
    item carrying a ``message_index`` and the index of a message sent mid-turn cuts its *host* turn in
    half. A transcript stored before turns recorded this has no entry and still replays the old way,
    which is the best a reader can do with a record that was never written.

    What this emits for a mid-turn message, an ``"inbox"`` item with no ``message_index``, is not
    what the live page shows for the same message: there it is a ``user`` bubble marked ``mid-turn``,
    carrying the user's own styling, where here it is a collapsed row rendered the way a tool call or
    a loop marker is. That divergence was a deliberate choice rather than an oversight. The live mark
    is a CSS class on a bubble the page already drew for the message as it was typed; replay draws no
    such bubble; there is no earlier draw for this function to find and re-mark. Reusing the row
    renderer costs nothing new on the page (it already exists, for the live case where a turn is still
    open when a reload or switch-in lands on it), where matching the live bubble would mean teaching
    ``app.js`` a second way to draw a mid-turn item: a ``user`` item carrying a ``mid-turn`` flag beside
    its absent ``message_index``, read by a branch neither ``stampTurnStart`` nor any existing replay
    code has. That branch has no default-suite coverage were it added (the page's own tests are the
    opt-in end-to-end suite), which is the cost weighed against it here. The row is not wrong where it
    differs: a mid-turn message's words are no less readable collapsed than expanded, only slower to
    read, and nothing about the fix this record exists for (the truncate control) depends on which
    presentation the page chooses.

    ``message_index`` (the user message's own position in ``messages``, what ``record_turn_provenance``
    keys a turn's model/effort/usage under) is stamped on every item this function emits for a user
    message, not only its text: a message sent with an image and no text yields no ``"user"`` item at
    all, and the Markdown export opens a turn's heading at whichever item carries this key first, so an
    image-only turn still needs one somewhere to anchor to.

    ``undelivered`` is keyed the same way as ``failure`` (``str(user_index)``) and holds what
    ``MessageBus.close()``'s second list reported for that turn: one of the turn's own agents sent a
    message no reader took. It never became a message in ``messages`` at all -- that is the whole of
    what "undelivered" means -- so unlike a mid-turn ``inbox`` item there is no stored message to read
    this off; the record this function reads it from is the only place it exists. Rendered as its own
    item type rather than folded into ``inbox``, because the two answer different questions a reader
    asks ("did this reach anyone" rather than "did the user or an agent say this"), and flushed at the
    same point ``failure`` is (the next turn, or the end of the transcript), since both are discovered
    only when a turn ends and neither has anywhere earlier to attach to.

    ``artifacts`` is keyed the same way and holds the files the turn's tools published for the user
    (``core/artifacts.py``). Each is placed after the tool items of the message it records as
    ``after``, which for a worker's image is the call that opened the worker's card, and after that
    round's ``request`` marker as well as the call's tool items; one whose
    ``after`` names no assistant message with tool calls in its turn is placed at the turn's end.
    A direct call's image therefore replays just below its tool row, which is where it lands live too,
    since the row is drawn when the call is announced and the image arrives while the tool runs.
    A turn with no record still has its tool results
    scanned for ``/images/`` references, which is how a transcript stored before this record existed
    keeps its images.

    ``requests`` is keyed the same way and holds what ``TurnRequests`` recorded for the turn: its
    ``entry_run_id``, every model ``calls`` record, and every loop's ``endings``. Only the entry
    agent's records become top-level items (a call or ending whose ``run_id`` is the record's
    ``entry_run_id``; a workflow turn records None and so gets none, and a sub-agent's records already
    live in its card). Each round's ``request`` item goes immediately *after* the j-th assistant
    message of the turn, the order the live marker arrives in (it is sent when the call completes, so
    it follows that round's output); rounds with no assistant message to follow (a turn that failed
    before answering) go at the turn's end. The entry agent's ``ending`` goes last, before any
    ``notice``. Both carry the shape a live frame folds into on a catch-up record, so the page treats a
    replayed one and a watched one alike.

    ``toolsets`` is keyed the same way and maps each of the entry agent's tool call ids to the toolset
    that served it, which rides that call's item as ``toolset``, as it rides a live ``tool`` frame. A
    call with no entry (a transcript stored before toolsets were recorded) gets no key and replays bare.

    ``lifecycle`` is a list rather than a turn-keyed dict, because a reload's outcome belongs to no turn:
    each record is ``{"after": n, "text": ..., "ts": ...}`` and its item sits before message ``n``, which
    is where the conversation stood when it was written. It is display-only (never a message, so the
    model never reads it). An ``after`` past the end of the transcript, which a truncation can leave
    behind, is clamped to the end rather than dropped: the outcome still happened, and the end is the
    nearest place a reader can still see it.

    ``background`` is keyed the same way and holds a completion turn's outcome record (``core/background.py``):
    a turn whose opening message is a background worker's result rather than anything the user typed. Its user
    item carries ``from: "background"`` and, from the record, the worker's ``label`` and ``outcome``, so a
    renderer can say whose words these are and how the task ended. A message tagged as a result whose record is
    missing still carries the ``from``: the tag rides the message, and it alone says the words are not the user's.

    ``welcome`` is the first-run note (``metadata["welcome"]``: ``text``, ``suggestions``, ``ts``), which is
    display-only like ``lifecycle`` and emitted first as a ``welcome`` item. Its ``suggestions`` are dropped
    once the conversation holds a user message: they are offers to a user who has not yet said anything, and
    a chip still sitting there after they replied would read as a question nobody answered.

    ``approvals`` is keyed the same way, then by tool call id, and holds what the approval gate decided
    about each of the turn's gated calls (``core/approval_log.py``): an ordered list of events per call,
    since a reviewer can escalate before the user answers. Each event becomes one ``approval_record``
    item, in stored order, shaped as the catch-up record's copy of a decision made while the turn ran
    (``HumanGate``), so the page draws a replayed decision and a caught-up one alike: the event, its
    ``call_id``, and the call's ``name`` and ``arguments``. The *last* event is the call's outcome, which
    matters when a ``stopped`` event follows an ``allowed`` one: the stop landed after the approval, and
    the call never ran. An entry-agent call's decisions go right after that call's ``tool`` item. A spawn
    call's own go just before the card standing in for it, since the worker only started once the call
    was allowed. A worker's go right after its spawn's card (found by the ``call_id`` on the card's
    ``append`` events) rather than inside it, because live a worker's prompt is drawn as its own bubble
    outside the card. A call found in neither (a turn stopped before its call was stored) goes at the
    turn's end, before its ending and any ``notice``, with no ``name`` or ``arguments`` to show, since
    the event keeps only the ``toolset.tool`` label. Each item keeps its event's own ``ts``, the time the
    decision was made.

    Every item opening a turn carries ``turn``, its ordinal from
    :func:`kokua.core.conversations.turn_numbers`.
    """
    subagent = subagent or {}
    artifacts = artifacts or {}
    approvals = approvals or {}
    trace = trace or {}
    failure = failure or {}
    undelivered = undelivered or {}
    requests = requests or {}
    background = background or {}
    lifecycle_by_position: dict[int, list[dict]] = {}
    for record in lifecycle or []:
        # A record is display-only, so one malformed by a hand edit or an older writer is skipped rather than
        # allowed to break the replay of the whole conversation it sits in.
        try:
            position = min(max(int(record.get("after", 0)), 0), len(messages))
        except AttributeError, TypeError, ValueError:
            logger.warning("Skipped a malformed lifecycle record: %.200r", record)
            continue
        lifecycle_by_position.setdefault(position, []).append(record)
    turns = turn_numbers(messages, {"messages": mid_turn or {}})
    # Flattened across turns: the question asked per message is "was this one mid-turn", and a
    # message belongs to at most one turn, so which turn recorded it adds nothing here.
    mid_turn_set = {index for indices in (mid_turn or {}).values() for index in indices}
    items: list[dict] = []
    if welcome:
        replied = any(message.get("role") == "user" for message in messages)
        items.append(
            {
                "type": "welcome",
                "text": welcome.get("text", ""),
                "suggestions": [] if replied else list(welcome.get("suggestions", [])),
                "ts": welcome.get("ts"),
            }
        )
    results = tool_results_by_call_id(messages)
    # Flattened across turns for `mid_turn_set`'s reason: a call id belongs to one turn.
    call_toolsets = {call_id: toolset for calls in (toolsets or {}).values() for call_id, toolset in calls.items()}
    pending_failure: Optional[tuple[str, object]] = None  # (reason, the turn's timestamp)
    pending_undelivered: Optional[tuple[list[dict], object]] = None  # (the turn's reports, its timestamp)
    # The turn's spawn cards not yet placed, each a lineage from `_spawn_lineages` with its turn's
    # timestamp. Each is placed where its call sits among the assistant's tool calls, which is where it
    # opened live; one whose call is not in the transcript (a turn cut short mid-dispatch, or a verbose
    # turn whose assistant message is skipped) is placed when the turn ends instead.
    pending_cards: list[tuple[list[dict], object]] = []
    # The turn's recorded artifacts not yet placed, each with its turn's timestamp, and whether the
    # turn has a record at all: a turn stored before artifacts were recorded falls back to finding
    # `/images/` references in its tool results, and a turn that has one must not do both.
    pending_artifacts: list[tuple[dict, object]] = []
    turn_has_record = False
    # The turn's entry-agent round markers not yet placed, one list per round in order, and its entry
    # endings; placed by `emit_request_group` and `flush_turn_end` with the turn's timestamp.
    pending_request_groups: list[list[dict]] = []
    pending_endings: list[dict] = []
    # The turn's approval decisions not yet placed, by call id, in the order the calls were first decided.
    pending_decisions: dict[str, list[dict]] = {}
    current_turn_ts: object = None

    def add(item: dict, timestamp) -> None:
        # Attach the source message's append-time timestamp (AIMU's inert ``timestamp`` key) so the page
        # can caption the bubble. Omitted when absent (messages persisted before timestamping shipped),
        # so those simply render no caption. Metadata-derived items (phase/reasoning/subagent) pass the
        # turn's user-message timestamp, since they have no timestamp of their own.
        if timestamp:
            item["ts"] = timestamp
        items.append(item)

    def add_decisions(call_id: Optional[str], call: Optional[dict]) -> None:
        """Place every pending decision about ``call_id``; ``call`` (a ``name`` and ``arguments``) is
        None when the transcript holds no such call."""
        for event in pending_decisions.pop(call_id, []) if call_id else []:
            item = {"type": "approval_record", **event, "call_id": call_id}
            if call is not None:
                item["name"] = call.get("name")
                item["arguments"] = _parsed_arguments(call.get("arguments"))
            add(item, None)  # None keeps the event's own ts: when it was decided, not when its turn began

    def add_lineage(lineage: list[dict], timestamp, round_: Optional[int] = None) -> None:
        worker_calls: dict[str, dict] = {}
        for position, event in enumerate(lineage):
            item = {"type": "subagent", **event}
            if position == 0 and round_ is not None:
                item["round"] = round_  # on the event that creates the card, as on a tool item
            add(item, timestamp)
            append = event.get("append")
            if isinstance(append, dict) and append.get("call_id"):
                worker_calls.setdefault(append["call_id"], append)
        for call_id in [call_id for call_id in pending_decisions if call_id in worker_calls]:
            add_decisions(call_id, worker_calls[call_id])

    def add_artifact(record: dict, timestamp) -> None:
        add({"type": "artifact", **{key: record.get(key) for key in ("url", "filename", "mime")}}, timestamp)

    def place_card_for(call: dict, timestamp, round_: Optional[int]) -> bool:
        """Place the first pending card a spawn ``call`` opened, if there is one, and say whether one was.
        First, so two spawns given the same task pair with their calls in the order they were made."""
        function = call.get("function", {})
        task = spawn_task(function.get("name"), function.get("arguments"))
        if task is None:
            return False
        for position, (lineage, _) in enumerate(pending_cards):
            if lineage[0].get("task") == task:
                del pending_cards[position]
                add_decisions(call.get("id"), function)
                add_lineage(lineage, timestamp, round_)
                return True
        return False

    def next_round() -> Optional[int]:
        """The round of the request group the next assistant message is followed by, which is the round
        that made its calls. Stamped on each call's item because a reload places a round's calls ahead of
        its record: by position alone the page cannot tell the next round's first call from one more call
        of this round, and moved this round's button onto it (see adoptRoundButton in app.js). None when
        the turn recorded no rounds."""
        if pending_request_groups and pending_request_groups[0]:
            round_ = pending_request_groups[0][0].get("round")
            return round_ if isinstance(round_, int) else None
        return None

    def emit_request_group(timestamp) -> None:
        if pending_request_groups:
            for call in pending_request_groups.pop(0):
                add({"type": "request", **call}, timestamp)

    def flush_turn_end() -> None:
        """Close the turn in progress with its recorded failure and whatever it reported as
        undelivered, if either survived to the end of the turn.

        Held until the turn ends rather than emitted where each is read, because both belong after the
        output they are about. A turn ends at the next user message or at the end of the transcript,
        so this is called from both places; a conversation the user carried on in after a failed or
        incomplete turn therefore keeps both notices inside that turn instead of trailing them off the
        bottom. Failure first, undelivered second, which is the order the live turn itself produces
        them in (``TurnRunner.reactive`` sends the failure from inside its own ``except`` branch, before
        its ``finally`` closes the bus that ``_report_undeliverable`` reads afterwards), so a replay
        reads in the order it was watched in.
        """
        nonlocal pending_failure, pending_undelivered
        # Cards first: they are output the turn produced, which the failure is about.
        for lineage, turn_ts in pending_cards:
            add_lineage(lineage, turn_ts)
        pending_cards.clear()
        for artifact, turn_ts in pending_artifacts:
            add_artifact(artifact, turn_ts)
        pending_artifacts.clear()
        while pending_request_groups:
            emit_request_group(current_turn_ts)
        for call_id in list(pending_decisions):
            add_decisions(call_id, None)
        for ending in pending_endings:
            add({"type": "ending", **ending}, current_turn_ts)
        pending_endings.clear()
        if pending_failure is not None:
            reason, turn_ts = pending_failure
            pending_failure = None
            add({"type": "notice", "text": reason}, turn_ts)
        if pending_undelivered is not None:
            reports, turn_ts = pending_undelivered
            pending_undelivered = None
            for report in reports:
                add(
                    {
                        "type": "undelivered",
                        "sender": report.get("sender", ""),
                        "to": report.get("to", ""),
                        "text": report.get("text", ""),
                    },
                    turn_ts,
                )

    def add_lifecycle(position: int) -> None:
        for record in lifecycle_by_position.get(position, []):
            add({"type": "lifecycle", "text": record.get("text", "")}, record.get("ts"))

    for index, message in enumerate(messages):
        role = message.get("role")
        provenance = message.get(PROVENANCE_KEY)
        ts = message.get("timestamp")
        opens_turn = (
            role == "user"
            and provenance not in _LOOP_PROVENANCE
            and index not in mid_turn_set
            and provenance not in (PROVENANCE_AGENT, PROVENANCE_MIXED)
        )
        # A record belongs after everything the messages before it produced. A message that opens a turn
        # closes the previous one, whose deferred trailing items (failure, ending, undelivered) are only
        # emitted by `flush_turn_end` below, so its record waits for that. Any other message continues
        # the turn in progress, whose trailing items come after it, so the record goes first.
        if not opens_turn:
            add_lifecycle(index)
        if role == "user":
            if provenance in _LOOP_PROVENANCE:
                # A framework-injected continuation/final-answer turn, not user input. Show a loop
                # marker carrying the injected prompt text (for inspection) and which injection it was,
                # not a user bubble. `reason` is the provenance itself, which is the same value the live
                # channel reads off AIMU's CONTINUING chunk, so a replayed turn and a watched one render
                # identically. It continues the turn already in progress rather than starting a new one,
                # so it must not close that turn's failure notice either.
                add({"type": "loop", "reason": provenance, "text": message_text(message.get("content"))}, ts)
                continue
            if index in mid_turn_set or provenance in (PROVENANCE_AGENT, PROVENANCE_MIXED):
                # A message sent into the turn already running, by the user, by one of the turn's own
                # agents, or by both at once (one delivery can join the two into a single appended
                # text). Deliberately carries no `message_index`: it has no turn of its own, so a
                # renderer must neither open one here nor offer the controls that act on one. It
                # continues the turn in progress, so like a loop marker it must not close that turn's
                # failure notice either.
                #
                # Either test is enough on its own, and the tag is the one that does not depend on a
                # record surviving: the index comes from this turn's metadata, while the tag rides the
                # message itself, so an agent's message, mixed or not, is kept out of a plain user
                # bubble even by a reader holding the messages and not the record. The user's own
                # mid-turn message has no such second route, deliberately (it is untagged because it
                # really is the user speaking), which is why the index is still what answers for it.
                #
                # `from` says which of the three it was, and only a reader that attributes the words
                # in so many letters needs it: the Markdown export writes "User (mid-turn)" over an
                # inbox item with none, which would be a worker's note (or half of one) signed by the
                # user. A flag on the item rather than an item type of its own, because a renderer that
                # has not learned the flag still draws the message (the web page's replay keys on
                # `inbox` and ignores keys it does not know, where an unknown *type* would be dropped
                # in silence).
                item = {"type": "inbox", "text": message_text(message.get("content"))}
                if provenance == PROVENANCE_AGENT:
                    item["from"] = "agent"
                elif provenance == PROVENANCE_MIXED:
                    item["from"] = "mixed"
                add(item, ts)
                continue
            flush_turn_end()  # whatever turn was in progress ends where this one begins
            add_lifecycle(index)
            current_turn_ts = ts
            record = requests.get(str(index)) or {}
            entry_run_id = record.get("entry_run_id")
            if entry_run_id is not None:
                rounds: dict[int, list[dict]] = {}
                for call in record.get("calls") or []:
                    if call.get("run_id") == entry_run_id:
                        rounds.setdefault(call.get("round", 0), []).append(call)
                pending_request_groups.extend(rounds[round_] for round_ in sorted(rounds))
                pending_endings.extend(e for e in record.get("endings") or [] if e.get("run_id") == entry_run_id)
            if str(index) in failure:
                pending_failure = (failure[str(index)], ts)
            if str(index) in undelivered:
                pending_undelivered = (undelivered[str(index)], ts)
            turn_has_record = str(index) in artifacts
            pending_artifacts.extend((artifact, ts) for artifact in artifacts.get(str(index), []))
            pending_decisions.update(approvals.get(str(index)) or {})
            text, documents = attachments.split(message_text(message.get("content")))
            if text:
                # Stamped with this message's position in the transcript, the key record_turn_provenance
                # writes a turn's model, effort, usage, and failure under. A caller (the Markdown export)
                # joins on this instead of deriving the index itself, which is how the off-by-one
                # resolve_user_index's docstring warns about would come back in a second place.
                item = {"type": "user", "text": text, "message_index": index, "turn": turns[index]}
                if provenance == PROVENANCE_OPENING:
                    # Kokua wrote these words, so a renderer must not present them as the user's. Still a
                    # turn-opening user item: the tag is for attribution, not for dropping the turn.
                    item["from"] = "kokua"
                elif provenance == PROVENANCE_BACKGROUND:
                    item["from"] = "background"
                    result = background.get(str(index)) or {}
                    item.update({key: result[key] for key in ("label", "outcome") if key in result})
                add(item, ts)
            for document in documents:  # attached documents, a chip each under the bubble, never their text
                # Opens the turn when the message carried no typed words, as an uploaded image does below.
                add(
                    {
                        "type": "document",
                        "name": document.name,
                        "url": document.src,
                        "truncated": document.truncated,
                        "unreadable": document.unreadable,
                        "from": "user",
                        "message_index": index,
                        "turn": turns[index],
                    },
                    ts,
                )
            for url in image_refs_of(message.get("content")):  # uploaded images, replayed under the bubble
                # Carries the same message_index as the text item above (or is the only item to carry
                # it, when the user sent an image with no text): the renderer opens a turn at the first
                # item bearing this index, and an image-only user message must still open one.
                add({"type": "image", "url": url, "from": "user", "message_index": index, "turn": turns[index]}, ts)
            events = subagent.get(str(index), [])
            if str(index) in trace:  # verbose turn: replay the raw trace, not the verdict cards
                for segment in trace[str(index)]:
                    add({"type": "phase", "label": segment.get("label", ""), "detail": segment.get("detail", "")}, ts)
                    if segment.get("text"):
                        add({"type": "reasoning", "text": segment["text"]}, ts)
                # A reviewer's verdict is already in the trace, but a sub-agent the turn spawned is
                # not, so those cards are replayed on their own. A spawn is identified by the `task` on
                # its create event and the rest of its lineage by that event's id: shape alone is not
                # enough, since a spawn whose text streamed closes with a status-only event that looks
                # exactly like a reviewer's, and dropping it strands the card at "working...".
                spawned = {event["id"] for event in events if "task" in event and "id" in event}
                events = [event for event in events if event.get("id") in spawned]
            lineages, verdicts = _spawn_lineages(events)
            for event in verdicts:
                add({"type": "subagent", **event}, ts)
            pending_cards.extend((lineage, ts) for lineage in lineages)
        elif role == "assistant":
            if str(index - 1) in trace:
                # The preceding user turn was verbose; its trace already contains this final answer
                # (in its last Executor phase), so don't emit it again as a separate message.
                continue
            if message.get("thinking"):
                add({"type": "thinking", "text": message["thinking"]}, ts)
            text = message_text(message.get("content"))
            if text:
                add({"type": "message", "text": text, "proactive": provenance == PROVENANCE_PROACTIVE}, ts)
            round_ = next_round()
            for call in message.get("tool_calls") or []:
                fn = call.get("function", {})
                name = fn.get("name")
                if place_card_for(call, ts, round_):
                    continue  # the card stands in for its call; see SPAWN_TOOL_NAMES
                item = {
                    "type": "tool",
                    "name": name,
                    "arguments": fn.get("arguments"),
                    "response": results.get(call.get("id")),
                }
                # The call id, as a running turn's catch-up item carries it, so a reader can join the
                # call to its decisions; absent rather than None when the stored call has none.
                if call.get("id"):
                    item["id"] = call["id"]
                if call.get("id") in call_toolsets:
                    item["toolset"] = call_toolsets[call["id"]]
                if round_ is not None:
                    item["round"] = round_
                add(item, ts)
                add_decisions(call.get("id"), fn)
            emit_request_group(ts)
            # After the round's request marker: live, the marker is sent when the model call returns,
            # and a file is published later, while the tool that round asked for runs.
            if message.get("tool_calls"):
                for artifact, _ in [entry for entry in pending_artifacts if entry[0].get("after") == index]:
                    add_artifact(artifact, ts)
                pending_artifacts[:] = [entry for entry in pending_artifacts if entry[0].get("after") != index]
        elif role == "tool" and not turn_has_record:
            # Serves a transcript stored before artifacts were recorded: its generate_image result
            # carries an /images/ reference the user asked to see, so surface it as an image of its own.
            # A turn with a record places its files from that instead (see ``artifacts`` above).
            for url in image_refs_of(message.get("content")):
                add({"type": "image", "url": url, "from": "assistant"}, ts)
    flush_turn_end()  # the last turn ends at the end of the transcript
    add_lifecycle(len(messages))
    return items
