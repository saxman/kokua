"""What Kokua remembers about the user: AIMU's topic memory tools over one folder of Markdown files.

Defines no tools of its own. An agent declaring ``memory`` gets AIMU's ``make_topic_memory_tools`` bound to the
store over ``data/topics``: one file per topic, one dated section per fact, which the user can open and edit.

That store is a lazy singleton on ``LiveState``, not something built here, because two agents declaring this
toolset must share one store and one index over the folder. It is also why declaring the toolset is what opens
the store at all: no agent naming ``memory`` means no store, with no flag able to disagree.

The guidance is computed, not constant, because it names the topics there are. A model that sees "travel" in
its system message knows to look there; one told only that memory exists has to guess that a question is worth
a search. The list is read when an agent is built, so a topic made mid-conversation reaches others later.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aimu.memory import DocumentStore, list_topics
from aimu.tools.builtin import make_topic_memory_tools

from kokua.registry import Toolset

if TYPE_CHECKING:
    from kokua.config.schema import AssistantConfig

#: How many topic names the system message carries. It is sent on every turn, so it stays bounded.
MAX_LISTED_TOPICS = 40

GUIDANCE = (
    " You have a persistent memory across conversations: facts about the user, kept in topic files they can read "
    "and edit. When the user shares a lasting fact or preference, save it with `remember`, naming its subject in "
    "the fact itself. Before you answer from what you know about the user, or say you do not know something about "
    "them, check with `search_topics`, or `read_topic` for everything on one subject. When a fact changes, correct "
    "the old entry with `edit_topic` so the two do not disagree. Do not store transient chit-chat. Essentials you "
    "need on every turn (name, timezone, how they like answers) belong in the profile if you hold "
    "`update_profile`, and the user's own files and long reference material belong in documents."
)


def memory_guidance(config: AssistantConfig) -> str:
    """How to use memory, and which topics exist. Opens no topic, and does not create a missing folder."""
    # Checked first because a store creates its folder, and a missing one is how the import of old memories
    # knows it has not run (see `core/memory_import.py`).
    if not config.topics_path.is_dir():
        return GUIDANCE
    topics = list_topics(DocumentStore(persist_path=str(config.topics_path), extensions=(".md",)))
    if not topics:
        return GUIDANCE
    more = len(topics) - MAX_LISTED_TOPICS
    listed = ", ".join(topics[:MAX_LISTED_TOPICS]) + (f", and {more} more" if more > 0 else "")
    return f"{GUIDANCE} Topics so far: {listed}."


TOOLSET = Toolset(
    name="memory",
    description="Facts about the user, kept in topic files they can read and edit.",
    build=lambda ctx: make_topic_memory_tools(ctx.state.memory_store),
    compute_guidance=memory_guidance,
    cross_cutting=True,
)
