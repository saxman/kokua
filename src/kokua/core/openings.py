"""A conversation Kokua opens on the model's request, and the first message it begins with.

What is asked for and what is stored are here; when it happens is ``Assistant``'s (``schedule_opening`` records
the request, ``_open_pending`` creates the conversation, ``_start_opening`` runs its first turn).
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional

from aimu.aio.channels.base import ChannelMessage

# The metadata keys on a conversation that still owes its opening turn: the skill to begin with, and the message the
# model wrote for it. Popped as that turn is submitted, so it never runs twice.
OPENING_SKILL = "opening_skill"
OPENING_MESSAGE = "opening_message"


@dataclass(frozen=True)
class PendingOpening:
    """A conversation a turn asked Kokua to open once that turn has ended (see ``Assistant.schedule_opening``)."""

    title: str
    skill: str = ""
    message: str = ""

    def owed(self) -> dict:
        """The metadata recording what the new conversation begins with; empty when it opens with no turn."""
        keys = {OPENING_SKILL: self.skill, OPENING_MESSAGE: self.message}
        return {key: value for key, value in keys.items() if value}


@dataclass
class OpeningSlot:
    """Where one reactive turn's request to open a conversation waits for that turn to end.

    One per ``Assistant._handle`` call, not per conversation: two turns on one conversation can overlap,
    and a per-conversation slot would let the one finishing first open the other's request early. It is
    reached through ``opening_slot``, which the turn's task, its child tasks, and its worker threads all
    copy, so every tool in the turn shares this one mutable object.
    """

    conversation_id: str
    opening: Optional[PendingOpening] = None


opening_slot: ContextVar[Optional[OpeningSlot]] = ContextVar("kokua_opening_slot", default=None)


def owed_message(metadata: dict) -> Optional[ChannelMessage]:
    """The first message a conversation still owes, or None. Marked ``opening`` so no reader signs it as the
    user's, and ``model_written`` when any of its words are the model's (``ReviewContext.model_written``)."""
    skill, message = metadata.get(OPENING_SKILL), metadata.get(OPENING_MESSAGE)
    parts = [f"Use the `{skill}` skill to begin."] if skill else []
    if message:
        parts.append(message)
    if not parts:
        return None
    return ChannelMessage(text="\n\n".join(parts), metadata={"opening": True, "model_written": bool(message)})


def clear_owed(metadata: dict) -> None:
    """Forget the opening turn, as it is submitted."""
    metadata.pop(OPENING_SKILL, None)
    metadata.pop(OPENING_MESSAGE, None)
