"""Transcript helpers: message text/title derivation and image-block url rewriting.

Pure functions with no `Assistant` coupling, split out of the assistant core. The image helpers
bridge AIMU's inline base64 message content and Kokua's on-disk `/images/<name>` store (see
`images.py`): compact on persist, expand before `agent.restore`.
"""

from __future__ import annotations

from typing import Optional

from aimu.models import PROVENANCE_CONTINUATION, PROVENANCE_FINAL_ANSWER, PROVENANCE_KEY

from kokua import attachments, images


# How much title a sidebar has room for: the placeholder is truncated to it and a generated title
# (``core/titles.py``, which imports it) is bounded by it, so the two cannot disagree.
TITLE_MAX = 40


def normalized_title(title: str) -> str:
    """A title as the sidebar holds one: a single line with no runs of whitespace, cut at ``TITLE_MAX``."""
    return " ".join(title.split())[:TITLE_MAX]


# The user-role messages the agent loop injects between tool-calling iterations. They are not
# something a user sent, so a transcript leaves them out and a turn does not end at one.
LOOP_INJECTED_PROVENANCE = frozenset({PROVENANCE_CONTINUATION, PROVENANCE_FINAL_ANSWER})

# Kokua's own provenance, written onto a message one of a turn's agents sent to another run on the
# same turn (``core/messaging.py``), which the recipient's loop appends in the same ``user`` shape the
# user's own words arrive in. Machine-authored, so it is not a turn the user took: it joins the set
# below, and every reader of :func:`is_user_turn` gets that exclusion without being told, which is
# what keeps a worker's note from ending a turn at a branch or a truncation.
#
# The tag means "nothing in this message came from the user", not "some of it came from an agent".
# One appended message can carry a whole round's delivery, so a round that carried both the user's
# words and an agent's stays untagged and relies on the per-turn index instead; the decision and its
# reason live in ``MessageBus.tag_for_delivery``.
PROVENANCE_AGENT = "agent_message"

# Every ``user``-role message the user did not type: the loop's own nudges, and an agent's message to
# another agent. Both are excluded from what was said and from where a turn ends, which is what this
# set answers. It is deliberately wider than LOOP_INJECTED_PROVENANCE, because one question still has
# to be asked of that narrower set alone: ``core/transcripts.py``'s replay renders a *loop injection*
# as a loop marker naming which injection it was, and an agent's message is not one of them.
INJECTED_USER_PROVENANCE = LOOP_INJECTED_PROVENANCE | {PROVENANCE_AGENT}

# Written onto a mid-turn message whose one appended text joined the user's own words with an agent's,
# the delivery ``MessageBus.tag_for_delivery`` leaves untagged on purpose: that function's other tag,
# ``PROVENANCE_AGENT``, means "nothing in this message came from the user", which would be false here,
# so reusing it would misreport what the message actually is. This tag makes the honest claim instead
# -- some of it is the user's and some is not -- for the one reader that needs to know that rather than
# just "is this a turn the user took": a transcript export or a cross-conversation search must not sign
# or count an agent's contributed words as the user's, which it would if it read this message the way
# it reads an ordinary untagged one.
#
# Deliberately **not** added to :data:`INJECTED_USER_PROVENANCE`. That set is what :func:`is_user_turn`
# and :func:`resolve_message_indices` exclude from, and both must keep answering for this message
# exactly as they do for any other mid-turn message: it is not a turn boundary (the per-turn mid-turn
# index already answers that, independently of any tag -- see ``core/conversations.py``'s
# ``turn_end``), and it is not the user's own turn-starting message either way. Widening that set would
# make ``is_user_turn`` claim the user said nothing here, which is exactly as false as ``PROVENANCE_AGENT``
# would be, for the reason the mixed case has always stayed untagged there.
PROVENANCE_MIXED = "agent_mixed_message"

# Written onto the first message of a conversation Kokua opened on the user's request (see
# ``Assistant.schedule_opening``): a ``user``-role message whose words Kokua wrote, asking the model to
# begin with a skill. A tag for readers, on the ``PROVENANCE_MIXED`` precedent, so a replay or an export
# can say who wrote it instead of signing it as the user's.
#
# Deliberately **not** added to :data:`INJECTED_USER_PROVENANCE`, so :func:`is_user_turn` stays true for
# it. The message opens a turn the user asked for, and everything keyed by a turn's user message (its
# provenance, metrics, and sub-agent cards, and the retry and branch controls) needs it to count as one.
# Excluding it would leave the opening turn's records with no turn to attach to.
PROVENANCE_OPENING = "kokua_opening"

# The same message when the model wrote part of it: the text the ``start_conversation`` tool was given to begin
# with. A tag of its own because a retry has to know: no reviewer may judge a call against words the model wrote
# (``ReviewContext.model_written``), while a skill opening's fixed sentence carries none.
PROVENANCE_OPENING_MESSAGE = "kokua_opening_message"

# Either kind of opening, for the readers that only ask whether Kokua sent the message.
OPENING_PROVENANCE = frozenset({PROVENANCE_OPENING, PROVENANCE_OPENING_MESSAGE})

# Written onto the user-role message of a completion turn: a background worker's outcome, framed by
# ``core/background.py`` and run as a turn of its own (invariant 14 in ``core/turns.py``). A tag for readers,
# as ``PROVENANCE_OPENING`` is, and for the same reason **not** in :data:`INJECTED_USER_PROVENANCE`: the turn's
# provenance, cards, and ``session.metadata["background"]`` record are keyed by this message.
PROVENANCE_BACKGROUND = "kokua_background_result"


def background_attribution(record: dict) -> dict:
    """The keys marking a turn-opening user item as a background task's result rather than the user's words:
    ``from``, and the task's ``handle``, ``label``, ``outcome``, and ``source`` from its stored record (any it
    lacks are left out). Shared by the stored replay, the live catch-up item, and the live marker, so a page draws all three alike.
    ``request`` is never copied: it is what a reviewer judges against, not anything a reader is shown."""
    return {
        "from": "background",
        **{key: record[key] for key in ("handle", "label", "outcome", "source") if key in record},
    }


class OpeningRefused(Exception):
    """A conversation could not be scheduled to open, because no reactive turn on the caller is running.

    Typed so the ``start_conversation`` tool can say so in its own words: a scheduled firing has no slot
    to wait in, since it never moves the user's view (invariant 4 in ``core/turns.py``).
    """


def is_user_turn(message: dict) -> bool:
    """Whether *message* is one the user actually sent, rather than one a machine put in their place.

    Two kinds are not, and they arrive in the identical ``user`` shape: a nudge the agent loop injects
    between tool-calling iterations, and a message one of the turn's own agents sent to another run
    (``core/messaging.py``). Both carry a provenance tag; a message the user typed mid-turn carries
    none, deliberately, because it genuinely is the user speaking.

    Lives here rather than in either caller because two of them need the same answer for opposite
    reasons: a transcript drops an injected turn from what was said, and a branch must not treat one
    as the end of the turn it is copying, which would cut a turn off in the middle of its own tool
    loop and lose the answer being branched from.
    """
    return message.get("role") == "user" and message.get(PROVENANCE_KEY) not in INJECTED_USER_PROVENANCE


def message_text(content) -> str:
    """Plain text of a message's content (a string, or the text blocks of a multimodal list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def first_user_text(messages: list[dict]) -> Optional[str]:
    """The text of the message that opened the conversation, or None if it had none.

    Split out from :func:`derive_title` rather than inlined there because the two callers want
    different amounts of it: the placeholder is a truncation of this, while the generated title
    (``core/titles.py``) is written from the whole message.
    """
    for message in messages:
        if message.get("role") == "user":
            # Described, so an attached document is named in a title and its text never is.
            text = attachments.describe(message_text(message.get("content")))
            if text:
                return text
    return None


def derive_title(messages: list[dict]) -> Optional[str]:
    """A conversation title from the first user message (stripped, truncated), or None.

    The immediate placeholder, shown while ``core/titles.py`` writes the real one, and the fallback
    that stands if that call fails.
    """
    text = first_user_text(messages)
    return text[:TITLE_MAX] if text else None


def last_assistant_index(messages: list[dict]) -> int:
    """Where the newest assistant message sits, or -1 if there is none.

    A scan rather than "the last message", because AIMU runs a message's streaming tool calls one at
    a time and appends each result before the next call starts, so while the second call runs the
    last message is the first call's result, not the message that asked for both.
    """
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "assistant":
            return index
    return -1


def answer_stranded_tool_calls(messages: list[dict]) -> list[str]:
    """Append a result for every tool call the newest assistant message made and nothing answered.
    Returns the names of the calls it answered.

    A turn stopped during tool dispatch leaves that message's calls without results, and no provider
    accepts the transcript afterwards: Anthropic rejects it with ``tool_use ids were found without
    tool_result blocks``, and OpenAI-shaped APIs need every call answered, so each later message in
    the conversation would fail. AIMU's ``_settle_pending_tools`` answers calls for the same reason
    at its round cap, and this matches its shape; a cancelled run never reaches that code.

    The result does not claim the call did not run. A call awaiting approval did not, but a call already
    running when the stop landed may have finished, and concurrent dispatch appends no result until
    every call in the round returns. A model told "not run" could repeat a write that happened.

    Only the round at the very end is checked: the trailing run of tool results and the assistant
    message just before it, which is the shape a dispatch interrupted at any point leaves (some results
    may already be appended). A result has to sit directly after its call, so calls stranded further
    back (an older conversation where the user kept writing after a stop) are out of reach: answering
    them would mean inserting mid-transcript, which would shift every later index the stored turn
    metadata is keyed by.
    """
    answered: set[str] = set()
    tool_calls: list[dict] = []
    for message in reversed(messages):
        if message.get("role") == "tool":
            answered.add(message.get("tool_call_id"))
            continue
        if message.get("role") == "assistant":
            tool_calls = message.get("tool_calls") or []
        break
    stranded = [call for call in tool_calls if call["id"] not in answered]
    for call in stranded:
        name = call["function"]["name"]
        messages.append(
            {
                "role": "tool",
                "name": name,
                "content": (
                    f"Tool '{name}' returned no result: the turn was stopped while this call was pending, "
                    "so it may or may not have run."
                ),
                "tool_call_id": call["id"],
            }
        )
    return [call["function"]["name"] for call in stranded]


def resolve_user_index(messages: list[dict], base_len: int) -> int:
    """Where a turn's user message sits in ``messages``, or -1 if the turn committed none.

    ``base_len`` is the transcript length before the turn ran, so the turn's own user message is the
    first ``user`` entry at or after it. Resolved by scanning rather than assumed to be ``base_len``
    itself, because AIMU appends the system message as part of a conversation's *first* turn (see
    ``_append_user_turn``), which puts that turn's user message one position later than the pre-run
    length. The index is the key ``core.transcripts.replay_items`` replays a turn's sub-agent cards and
    verbose trace under, so an index that misses by one lands on another message and the replay is
    silently dropped.

    Every caller shares this so the reactive, planned, and unattended paths cannot drift apart; -1 is
    the sentinel the recording no-op guards already understand.
    """
    for index in range(max(base_len, 0), len(messages)):
        if messages[index].get("role") == "user":
            return index
    return -1


def resolve_message_indices(messages: list[dict], user_index: int) -> list[int]:
    """Where a turn's mid-turn messages sit, given where its own user message sits.

    Every later ``user`` entry that is not a loop nudge is a message that reached the turn while it
    was running, from the user or from one of the turn's own agents: the loop appends nothing else
    with that role.

    **Both kinds belong here, which is why this cannot share :func:`is_user_turn`.** That predicate
    answers "did the user take this turn", and an agent's message is excluded from it deliberately;
    this answers "did this message arrive into a turn already running", which an agent's message did.
    Asking the narrower question here would drop an agent's message out of a record whose whole claim
    is where this turn's mid-turn messages landed, leaving it silently untrue about the turn, and it
    would couple the index to the tag: a turn resolves the index and then writes the tag from it
    (``TurnRunner._tag_agent_messages``), so a predicate that read the tag would make the two steps
    order-dependent, where this one leaves them in either order. The stake on this side is the one
    :func:`kokua.core.conversations.turn_end` names: a message sent into a turn is not a turn
    boundary, and a reader that treats one as a boundary cuts a turn off mid tool loop.

    Resolved after the run rather than recorded as the bus delivers, because only the message list
    says where a message ended up. ``user_index`` is
    ``resolve_user_index``'s answer, so ``-1`` means the turn committed no user message and there is no
    turn here to attribute anything to.
    """
    if user_index < 0:
        return []
    return [
        index
        for index in range(user_index + 1, len(messages))
        if messages[index].get("role") == "user" and messages[index].get(PROVENANCE_KEY) not in LOOP_INJECTED_PROVENANCE
    ]


def _map_image_block_urls(messages: list[dict], transform) -> list[dict]:
    """Return a copy of *messages* with each ``image_url`` block's url passed through *transform*.

    ``transform`` returns a replacement url, or ``None`` to leave the block unchanged. Only messages that
    actually contain an image_url block are copied; the rest are shared by reference (cheap, safe: the
    caller never mutates in place)."""
    out: list[dict] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list) or not any(
            isinstance(b, dict) and b.get("type") == "image_url" for b in content
        ):
            out.append(message)
            continue
        new_content = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "image_url":
                url = block.get("image_url", {}).get("url", "")
                replacement = transform(url)
                if replacement is not None:
                    block = {**block, "image_url": {**block["image_url"], "url": replacement}}
            new_content.append(block)
        out.append({**message, "content": new_content})
    return out


def compact_message_images(messages: list[dict], images_path) -> list[dict]:
    """Rewrite inline base64 image data URLs to on-disk ``/images/<hash>`` references (for persistence).

    Keeps ``sessions.json`` small: the bytes are written under ``images_path`` (content-addressed) and the
    stored message keeps only the short reference. A url that is already a reference or an http URL is left
    as-is."""

    def to_reference(url: str):
        if url.startswith("data:"):
            return images.save_data_url(images_path, url)
        return None

    return _map_image_block_urls(messages, to_reference)


def expand_message_images(messages: list[dict], images_path) -> list[dict]:
    """Rewrite ``/images/<name>`` references back to base64 data URLs (before restoring into the agent).

    The model request must carry pixels (a localhost /images URL is not fetchable by the provider), so a
    reference is re-read from disk here. A reference whose file is missing is left unchanged rather than
    crashing the restore."""

    def to_data_url(url: str):
        if images.is_reference(url):
            return images.reference_to_data_url(images_path, url)
        return None

    return _map_image_block_urls(messages, to_data_url)
