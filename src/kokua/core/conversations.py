"""Conversations: the session store, the per-conversation agent cache, and the active pointer.

``ConversationBook`` owns the three things that must move together when the user switches
conversations: the persisted ``Session`` records, the ``AgentRegistry`` entry backing each one, and
which conversation is currently being viewed. Keeping them in one object is what makes the
set-pointer/build/revert rule below expressible once instead of three times.

It has no channel dependency. The active-pointer change is published through an injected
``on_active_change`` callback (the assistant passes ``ChannelUI.set_active_conversation``), so this
module stays about state and the transport concern stays in ``channels/``.
"""

from __future__ import annotations

import copy
import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Callable, Optional, Union

from aimu import aio
from aimu.models import PROVENANCE_KEY
from aimu.sessions import Session, SessionSummary, TinyDBSessionStore

from kokua.core.agent_registry import AgentRegistry
from kokua.config import AssistantConfig
from kokua.core.messages import (
    PROVENANCE_MIXED,
    TITLE_MAX,
    compact_message_images,
    derive_title,
    is_user_turn,
)
from kokua.core.turn_gate import TurnGate

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from kokua.core.background import BackgroundOutcome
    from kokua.core.welcome import WelcomeNote


# Shortest leading fragment of a conversation id that ``resolve`` will accept. Long enough that a
# prefix hit is not a coincidence among 32-hex ids.
ID_PREFIX_MIN = 6

WELCOME_TITLE = "Welcome to Kokua"

# What a conversation with no title yet is called wherever one is named to a user, so the sidebar and
# the /switch reply cannot drift apart on it.
UNTITLED = "New conversation"

# What a forked conversation is called, so a branch is never mistaken for its parent in a sidebar
# that would otherwise show the same title twice (both derive from the same first user message).
BRANCH_TITLE_PREFIX = "Branch of "

# What a whole-conversation copy is called, for the same reason a branch is prefixed: two rows deriving
# their title from the same first user message are otherwise indistinguishable in a sidebar.
COPY_TITLE_PREFIX = "Copy of "

# The session-metadata maps keyed by a turn's user-message index. Branching and truncation keep a *prefix* of the
# transcript, so surviving indices do not move and these maps are filtered rather than remapped; anything that changes
# what index 0 is has to revisit this. `messages` also holds message indices as values, all below the next turn's user
# message, so a kept key never points past the cut. `artifacts` records carry an index (`after`) that a reviewed
# `/plan` turn can leave naming nothing, since its executor messages are replaced; replay tolerates that.
TURN_KEYED_METADATA = (
    "subagent",
    "trace",
    "model",
    "thinking",
    "failure",
    "usage",
    "requests",
    "messages",
    "undelivered",
    "toolsets",
    "artifacts",
    "workflow",
    "approvals",
    "background",
)


class TurnNotFound(Exception):
    """An operation named a turn the stored transcript does not have.

    Raised rather than acting on a nearby turn, because silently operating on a different exchange than the one asked
    for is a failure the user cannot see. Usually the turn's ``persist`` has not landed yet; otherwise the caller
    holds an index from before an earlier truncation.
    """


class ConversationNotFound(Exception):
    """An operation named a conversation the store does not have.

    Distinct from :class:`TurnNotFound` because a conversation that is gone is nothing the user can act on, while a
    turn not yet stored becomes actionable a moment later. Telling them apart needs ``exists``: ``store.get`` answers
    a missing key with a fresh empty ``Session``, which would otherwise read as an unsaved turn.
    """


class TurnInFlight(Exception):
    """A destructive edit was asked for on a conversation whose turn is still running.

    Raised by ``Assistant.truncate_conversation``, which owns the tracker of in-flight turns, and by
    :meth:`ConversationBook.truncate` only through the predicate that method injects, since the book holds just the
    gate, which can wait for a turn but cannot report one. Declared beside the other refusals of the same operation.
    """


def mid_turn_indices(metadata: dict) -> frozenset[int]:
    """Every message index a session recorded as a message sent into a turn while it ran.

    Flattened across turns, as ``core.transcripts.replay_items`` flattens the same map: a message belongs to at most
    one turn, so which turn recorded it adds nothing. Keys are never read, so a hand-edited one costs nothing, but a
    record of the wrong shape (a ``messages`` that is not a mapping, an unhashable index) raises. That matches
    ``core/transcripts.py`` over the same map; hardening only one reader would just move the failure.
    """
    return frozenset(index for indices in metadata.get("messages", {}).values() for index in indices)


def turn_numbers(messages: list[dict], metadata: dict) -> dict[int, int]:
    """Each turn's user-message index mapped to its 1-based ordinal in the conversation.

    One count for every surface that shows a turn number (the live marker, the page's history, the
    Markdown export), so they cannot disagree. A turn is opened by a message the user sent to start
    it: not a loop nudge or an agent's message (:func:`kokua.core.messages.is_user_turn`), not a
    delivery that mixed the two (it carries ``PROVENANCE_MIXED`` and is untagged by ``is_user_turn``
    on purpose), and not a message the user typed into a turn already running
    (:func:`mid_turn_indices`).
    """
    mid_turn = mid_turn_indices(metadata)
    opening = (
        index
        for index, message in enumerate(messages)
        if is_user_turn(message) and message.get(PROVENANCE_KEY) != PROVENANCE_MIXED and index not in mid_turn
    )
    return {index: ordinal for ordinal, index in enumerate(opening, start=1)}


def turn_end(messages: list[dict], user_index: int, *, mid_turn: frozenset[int] = frozenset()) -> Optional[int]:
    """The exclusive end of the turn opened at ``user_index``, or None if no turn starts there.

    The end is the next message the user sent to *start* a turn, or the end of the transcript. Four kinds of
    ``user``-role message sit inside a turn and do not end it:

    - a nudge the agent loop injects between iterations, tagged so :func:`kokua.core.messages.is_user_turn`
      rejects it;
    - a message one of the turn's agents sent another run (``core/messaging.py``), tagged
      ``messages.PROVENANCE_AGENT`` and rejected the same way;
    - a message the user typed while the turn ran, untagged because it genuinely is user input; and
    - one delivery joining the two, tagged ``messages.PROVENANCE_MIXED``, which ``is_user_turn`` deliberately
      accepts because part of it is the user's own words.

    Nothing in the last two distinguishes them, so ``mid_turn`` (from :func:`mid_turn_indices`, the only record) is
    what keeps a cut out of them. It names agent messages too, redundantly with their tag, so a reader without the
    record still cannot split a turn there. Ending at any of the four would cut the turn off before the answer it
    produced; a mid-turn index is refused as a turn start for the same reason. With ``mid_turn`` empty (a transcript
    with no record) every untagged ``user`` message is a boundary.

    A turn boundary is also the only cut a transcript survives. Anywhere else can fall between an assistant message
    holding ``tool_calls`` and the ``tool`` messages answering them, which a provider rejects on the next request
    rather than here, where it could still be reported.
    """
    if not 0 <= user_index < len(messages) or not is_user_turn(messages[user_index]) or user_index in mid_turn:
        return None
    for index in range(user_index + 1, len(messages)):
        if is_user_turn(messages[index]) and index not in mid_turn:
            return index
    return len(messages)


def _metadata_before(metadata: dict, key: str, cut: int) -> dict:
    """The entries of a turn-keyed metadata map whose index survives a prefix cut at ``cut``.

    Shared by :meth:`ConversationBook.branch` and :meth:`ConversationBook.truncate`, which both keep
    ``messages[:cut]``; ``TURN_KEYED_METADATA`` says why a filter, not a remap, is correct. Real keys are
    ``str(user_index)``, so ``isdigit`` only excludes a key from a hand-edited or foreign session file, which would
    otherwise raise when compared to ``cut``.
    """
    return {index: value for index, value in metadata.get(key, {}).items() if index.isdigit() and int(index) < cut}


def _holds_only_untouched_welcome(summaries: list[SessionSummary]) -> bool:
    """Whether a store is empty, or holds one welcome conversation nobody has written in.

    The test that lets ``ConversationBook.adopt_most_recent`` delete what is stored, so anything else (a
    welcome with a message in it, a second conversation beside it, even an empty one) answers no.
    """
    if not summaries:
        return True
    only = summaries[0]
    return len(summaries) == 1 and "welcome" in only.metadata and only.message_count == 0


def _now() -> str:
    return datetime.now().isoformat()


def _fragment(conversation_id: str) -> str:
    """The comparable form of a typed id. A user copying one out of a listing often brings quotes."""
    return (conversation_id or "").strip().strip("'\"`")


def _merge_subagent_events(session: Session, user_index: int, events: list[dict]) -> None:
    """Append a turn's sub-agent cards under its user-message index.

    Extends rather than assigns: one turn can produce both reviewer verdict cards (a workflow turn)
    and spawn cards, recorded by different callers.
    """
    session.metadata.setdefault("subagent", {}).setdefault(str(user_index), []).extend(events)


class ConversationBook:
    def __init__(
        self,
        store: TinyDBSessionStore,
        gate: TurnGate,
        config: AssistantConfig,
        *,
        on_active_change: Callable[[str], None],
    ):
        self._store = store
        self._gate = gate
        self._config = config
        self._on_active_change = on_active_change
        self._registry: Optional[AgentRegistry] = None
        self._active_id: str = ""

    def bind_registry(self, registry: AgentRegistry) -> None:
        """Attach the agent cache, once it exists.

        Two-phase because the registry's agent builder needs callbacks bound to the assistant, which needs this
        book. The store and the active pointer are usable before any agent can be built (``adopt_most_recent``
        builds none), so the cycle breaks here.
        """
        self._registry = registry

    # --- the active conversation ------------------------------------------------------------

    @property
    def active_id(self) -> str:
        return self._active_id

    @property
    def agent(self) -> aio.SkillAgent:
        """The active conversation's agent (built on demand by the registry)."""
        return self._registry.get(self._active_id)

    @property
    def session(self) -> Session:
        """The active conversation's persisted session (fetched fresh each access)."""
        return self._store.get(self._active_id)

    def adopt_most_recent(self, welcome: Optional[Callable[[], WelcomeNote]] = None) -> str:
        """Point at the most-recently-updated conversation, minting one if the store is empty.

        Used at startup, before any agent exists to build; the caller builds it afterwards.

        ``welcome`` builds the first-run note, or is ``None`` for no note. It is a callable because building a note
        reads config, the registry, and the filesystem, which a start with conversations on file must not pay for.
        It is called only when the store is empty or holds one welcome conversation nobody has written in (what a
        failed first start leaves behind), which is then rebuilt so the facts it states are current.
        """
        # One read serves the predicate, the deletion, and the pick: a web connection runs this on every connect.
        summaries = self.summaries()
        note = welcome() if welcome is not None and _holds_only_untouched_welcome(summaries) else None
        if note is not None:
            for summary in summaries:
                self._store.delete(summary.key)
            self._active_id = self._mint_welcome(note).key
        elif summaries:
            self._active_id = summaries[0].key
        else:
            self._active_id = self.new_session().key
        self._on_active_change(self._active_id)
        return self._active_id

    def _mint_welcome(self, note: WelcomeNote) -> Session:
        """The welcome conversation, its note held in metadata rather than as a message.

        Display-only for the reason :meth:`record_lifecycle` is: see ``core/welcome.py`` for why the
        model must not be handed it as a turn.
        """
        record = {"text": note.text, "suggestions": list(note.suggestions), "ts": _now()}
        return self.new_session(title=WELCOME_TITLE, extra={"welcome": record})

    def most_recent_or_new(self) -> Session:
        """The most-recently-updated session, creating a fresh empty one if the store is empty.

        Reads summaries to pick the winner and fetches only that one, so choosing among many
        conversations does not cost a read of each.
        """
        summaries = self.summaries()
        return self.get(summaries[0].key) if summaries else self.new_session()

    def new_session(
        self, title: Optional[str] = None, task_id: Optional[str] = None, extra: Optional[dict] = None
    ) -> Session:
        """Mint and persist an empty session, optionally pre-titled and attributed to a task.

        ``task_id`` marks a conversation a scheduled task minted, which is how the sidebar nests it
        under that task. A task's name is its id, so a rename re-points its conversations through
        :meth:`retag_task`.

        ``extra`` is merged into the metadata as given, for a key the caller owns (the skill an opened
        conversation still owes its opening turn, for one), so it is written in the same save.
        """
        now = _now()
        metadata = {"created_at": now, "updated_at": now}
        if title:
            metadata["title"] = title
        if task_id:
            metadata["task_id"] = task_id
        if extra:
            metadata.update(extra)
        session = Session(key=uuid.uuid4().hex, metadata=metadata)
        self._store.save(session)
        return session

    # --- agents -------------------------------------------------------------------------------

    def agent_for(self, conversation_id: str) -> aio.SkillAgent:
        """Any conversation's agent, built on demand. No active-pointer swap: the registry looks up
        by id, which is what lets a proactive run work on a conversation nobody is viewing."""
        return self._registry.get(conversation_id)

    def pin(self, conversation_id: str) -> None:
        """Hold a conversation's agent in the cache for the duration of a turn.

        The registry evicts LRU. Without this, another conversation's turn can evict this one's agent
        mid-run, and persisting afterwards would rebuild a stale agent from the store and silently
        lose the turn's output.
        """
        self._registry.pin(conversation_id)

    def unpin(self, conversation_id: str) -> None:
        self._registry.unpin(conversation_id)

    def _activate(self, conversation_id: str, *, revert_to: str) -> None:
        """Point the active pointer at ``conversation_id`` and build its agent eagerly.

        If the build fails the pointer reverts to ``revert_to`` before re-raising, so a caller is
        never left active on a conversation whose agent doesn't work. Building eagerly is the point:
        it forces the failure to surface here, where it can still be undone, rather than at the
        first access during a turn.
        """
        self._active_id = conversation_id
        self._on_active_change(self._active_id)
        try:
            self._registry.get(self._active_id)
        except Exception:
            self._active_id = revert_to
            self._on_active_change(self._active_id)
            raise

    # --- CRUD ---------------------------------------------------------------------------------

    def summaries(self) -> list[SessionSummary]:
        """Every stored conversation without its messages, most-recently-updated first.

        One ``list_summaries`` store call that parses no messages, so this is the path for every metadata question:
        the sidebar, task ownership, the startup pick. :meth:`sessions` parses every message of every conversation
        and is much slower; reaching for it to read titles is the trap. Re-read on every call, so a conversation a
        background turn just persisted shows up.
        """
        summaries = self._store.list_summaries()
        summaries.sort(key=lambda summary: summary.metadata.get("updated_at", ""), reverse=True)
        return summaries

    def sessions(self) -> list[Session]:
        """Every stored conversation with its messages, most-recently-updated first.

        Costs a full store read per conversation, so it is only for callers that need message text
        (``search_conversations``). Titles, timestamps, and task ownership belong on :meth:`summaries`; ids on the
        store's ``list_keys`` (see :meth:`matching_ids`); and one known conversation's messages on :meth:`get`, as
        :meth:`most_recent_or_new` does after picking from summaries.
        """
        sessions = [self._store.get(key) for key in self._store.list_keys()]
        sessions.sort(key=lambda session: session.metadata.get("updated_at", ""), reverse=True)
        return sessions

    def sessions_for_task(self, task_id: str) -> list[SessionSummary]:
        """The conversations a scheduled task minted, oldest first.

        Ordered by ``created_at`` rather than the ``updated_at`` :meth:`summaries` uses: retention
        prunes a task's runs in the order they were minted, and a late turn or edit touching an older
        run must not make it look like the newest one. ``updated_at`` then the key break a tie, so a
        session with no ``created_at`` still sorts deterministically.
        """
        owned = [s for s in self.summaries() if s.metadata.get("task_id") == task_id]
        owned.sort(key=lambda s: (s.metadata.get("created_at", ""), s.metadata.get("updated_at", ""), s.key))
        return owned

    def retag_task(self, old_task_id: str, new_task_id: str) -> int:
        """Re-point every conversation a task minted at the task's new name. Returns how many moved.

        A task's name is its identity, so a rename would otherwise orphan its history: the sidebar
        stops nesting the runs under their task, and retention stops counting them against its cap.

        Summaries carry no ``messages`` to save back, so each matching conversation is re-fetched before it
        is saved; only the rename pays that per-conversation cost, not finding which ones need it.
        """
        owned = self.sessions_for_task(old_task_id)
        for summary in owned:
            session = self._store.get(summary.key)
            session.metadata["task_id"] = new_task_id
            self._store.save(session)
        return len(owned)

    def release_task(self, task_id: str) -> int:
        """Make every conversation a task minted an ordinary one. Returns how many there were.

        For a task that is gone while its conversations stay: a later task taking the name would otherwise own
        them, and its retention would delete them as old runs of its own.
        """
        owned = self.sessions_for_task(task_id)
        for summary in owned:
            session = self._store.get(summary.key)
            del session.metadata["task_id"]
            self._store.save(session)
        return len(owned)

    def list(self) -> list[dict]:
        """All conversations as {id, title, updated_at, active, task_id}, most-recently-updated first.

        ``task_id`` is the scheduled task that minted the conversation, or None for one the user
        started. Nothing is filtered out here: a front end that groups task conversations under their
        task does that grouping itself, so the agent's conversation tools still see every conversation.
        """
        return [
            {
                "id": summary.key,
                "title": summary.metadata.get("title") or UNTITLED,
                "updated_at": summary.metadata.get("updated_at", ""),
                "active": summary.key == self._active_id,
                "task_id": summary.metadata.get("task_id"),
            }
            for summary in self.summaries()
        ]

    def create(self) -> str:
        """Start and switch to a new, empty conversation; returns its id.

        The previous conversation's turn (if any) keeps running in the background; switching does not
        cancel it. On a build failure the active pointer reverts (see ``_activate``), and the new empty
        record stays in the store, harmless as any conversation the user never sent to.
        """
        previous_id = self._active_id
        session = self.new_session()
        self._activate(session.key, revert_to=previous_id)
        return session.key

    def select(self, conversation_id: str) -> None:
        """Switch the active conversation to an existing one; its agent (re)builds from the store.

        The previous conversation's turn (if any) keeps running in the background; switching does not
        cancel it. On a build failure the active pointer reverts (see ``_activate``).
        """
        self._activate(conversation_id, revert_to=self._active_id)

    def branchable(self, conversation_id: str, user_index: int) -> bool:
        """Whether :meth:`branch` would accept this turn, asked without raising.

        The front end's question, so a branch control is only ever offered for a turn that can
        actually be branched. Reads the same ``turn_end`` the branch does, so the offer and the
        operation cannot disagree.
        """
        session = self._store.get(conversation_id)
        return turn_end(session.messages, user_index, mid_turn=mid_turn_indices(session.metadata)) is not None

    def saved_turn(self, conversation_id: str, user_index: int) -> tuple[bool, Optional[int]]:
        """:meth:`branchable` and the turn's ordinal from one read of the store, which is a whole-file
        parse. The ordinal is ``None`` for a message that is not a turn's opening one."""
        session = self._store.get(conversation_id)
        branchable = turn_end(session.messages, user_index, mid_turn=mid_turn_indices(session.metadata)) is not None
        return branchable, turn_numbers(session.messages, session.metadata).get(user_index)

    def opening_message(self, conversation_id: str, user_index: int) -> tuple[dict, dict]:
        """The user message that opens the turn at ``user_index``, and its conversation's metadata.

        Copies, since a retry reads them to rebuild the request and then truncates the very session
        they came from. Validity is asked through the same ``turn_end`` a branch and a truncation use,
        so "there is a turn here" means one thing to every turn control.
        """
        if not self.exists(conversation_id):
            raise ConversationNotFound(f"Conversation {conversation_id} is not in the store.")
        session = self._store.get(conversation_id)
        if turn_end(session.messages, user_index, mid_turn=mid_turn_indices(session.metadata)) is None:
            raise TurnNotFound(f"Conversation {conversation_id} has no user turn at message {user_index}.")
        return copy.deepcopy(session.messages[user_index]), copy.deepcopy(session.metadata)

    def branch(self, conversation_id: str, user_index: int) -> str:
        """Fork a conversation at one of its turns into a new one, switch to it, and return its id.

        The branch holds a copy of the parent's transcript through the end of the named turn, and the two are
        independent from here: deleting either leaves the other whole. The copy costs only text, since images are
        content-addressed references it shares. :meth:`truncate` is the mirror image: this keeps
        ``messages[:turn_end(...)]`` in a *new* conversation, truncate keeps ``messages[:user_index]`` in *this* one.

        Read from the store, never from ``agent_for``: building an agent is neither cheap nor side-effect-free (see
        ``toolsets/conversations.py``), and the store holds the last persisted snapshot, so a turn in flight on the
        parent is invisible and the cut is always behind it. No turn-gate hold: the call reads a snapshot and writes
        a brand-new key, which no turn's ``persist`` can collide with.
        """
        parent = self._store.get(conversation_id)
        cut = turn_end(parent.messages, user_index, mid_turn=mid_turn_indices(parent.metadata))
        if cut is None:
            raise TurnNotFound(f"Conversation {conversation_id} has no user turn at message {user_index}.")
        previous_id = self._active_id
        title = f"{BRANCH_TITLE_PREFIX}{parent.metadata.get('title') or UNTITLED}"[:TITLE_MAX]
        # Titled at birth, which is also what keeps `persist` from deriving one from the inherited
        # first user message and handing the branch its parent's title.
        session = self.new_session(title=title)
        # One level per message is enough: a committed message's values are replaced wholesale, never mutated.
        # Metadata values (usage counters, a trace list) can be appended to in place, so those are deep-copied.
        # `TinyDBSessionStore.get` reparses JSON on every call, so both are fresh objects today; the difference
        # matters if a store ever hands back live references.
        session.messages = [dict(message) for message in parent.messages[:cut]]
        session.metadata["branched_from"] = {"conversation_id": conversation_id, "message_index": user_index}
        for key in TURN_KEYED_METADATA:
            kept = _metadata_before(parent.metadata, key, cut)
            if kept:
                session.metadata[key] = copy.deepcopy(kept)
        # `task_id` is deliberately not inherited: a branch of a scheduled run is the user's conversation, and
        # inheriting it would expose the branch to that task's retention pruning.
        self._store.save(session)
        self._activate(session.key, revert_to=previous_id)
        return session.key

    def duplicate(self, conversation_id: str) -> str:
        """Copy a whole conversation into a new one, without switching to it. Returns its id.

        Nothing is cut, so every turn's metadata is kept and no ``turn_end`` boundary is needed. Unlike
        :meth:`branch` it does not activate the copy: the control is a sidebar row's, acting on a conversation the
        user may not be reading, and moving the view would take them out of the one they are. With no
        ``_activate`` there is no agent build to fail and no pointer to revert.

        Read from the store and unheld, for the reasons :meth:`branch` gives, so the copy is the original as last
        persisted.
        """
        if not self.exists(conversation_id):
            raise ConversationNotFound(f"Conversation {conversation_id} is not in the store.")
        original = self._store.get(conversation_id)
        title = f"{COPY_TITLE_PREFIX}{original.metadata.get('title') or UNTITLED}"[:TITLE_MAX]
        # Titled at birth, for the reason `branch` gives.
        session = self.new_session(title=title)
        # The same copy discipline as `branch`.
        session.messages = [dict(message) for message in original.messages]
        session.metadata["copied_from"] = {"conversation_id": conversation_id}
        for key in TURN_KEYED_METADATA:
            if key in original.metadata:
                session.metadata[key] = copy.deepcopy(original.metadata[key])
        # `task_id` is deliberately not inherited, as in `branch`.
        self._store.save(session)
        return session.key

    async def truncate(
        self, conversation_id: str, user_index: int, *, turn_running: Optional[Callable[[str], bool]] = None
    ) -> int:
        """Delete the turn opened at ``user_index`` and every turn after it. Returns messages removed.

        The mirror image of :meth:`branch`: this keeps ``messages[:user_index]`` in *this* conversation. What goes is
        whole turns: the user message, its reasoning, tool calls and results, answer, and recorded cards. Validity
        is asked through ``turn_end``, so the cut lands on a turn boundary (the only cut a transcript survives; see
        there) and "there is a turn here" means the same to every turn control.

        Turn-keyed metadata is filtered through :func:`_metadata_before`, and a map left empty is removed. The title
        is dropped when no user turn survives, so an emptied conversation reads as a fresh one and the next
        ``persist`` derives a new title. The system message survives a cut at the first turn, so "emptied" means no
        user turns, not an empty list. ``updated_at`` is not bumped, as in :meth:`retitle`: it orders the sidebar by
        activity, and tidying a conversation should not move it to the top.

        Held under this conversation's own turn slot, like :meth:`delete` and :meth:`retitle`: the store saves whole
        sessions, so a read-modify-write racing a turn's ``persist`` would revert one of them. That binds this by
        invariant 1 in ``core/turns.py``: a caller already holding a turn must not reach here.

        ``Assistant.truncate_conversation`` refuses a conversation with a turn in flight. ``turn_running`` is that
        check re-asked *inside* the hold, so a turn that started after the caller's check cannot slip through; it is
        injected because the tracker belongs to the assistant, which this layer must not import. ``None`` leaves the
        hold as the only guard. ``exists`` is checked inside the hold too, because a concurrent :meth:`delete` can
        complete while this waits for the gate, and a stale check would report :class:`TurnNotFound` instead of
        :class:`ConversationNotFound`.

        The cached agent is dropped, not discarded (``AgentRegistry.drop_agent`` explains why taking its lock too
        would be a concurrency bug), and rebuilds from the shortened store, so the deleted turns leave the model's
        context as well as the sidebar.
        """
        async with self._gate.turn(conversation_id):
            if not self.exists(conversation_id):
                raise ConversationNotFound(f"Conversation {conversation_id} is not in the store.")
            if turn_running is not None and turn_running(conversation_id):
                raise TurnInFlight(f"Conversation {conversation_id} has a turn in flight.")
            session = self._store.get(conversation_id)
            if turn_end(session.messages, user_index, mid_turn=mid_turn_indices(session.metadata)) is None:
                raise TurnNotFound(f"Conversation {conversation_id} has no user turn at message {user_index}.")
            removed = len(session.messages) - user_index
            session.messages = session.messages[:user_index]
            for key in TURN_KEYED_METADATA:
                kept = _metadata_before(session.metadata, key, user_index)
                if kept:
                    session.metadata[key] = kept
                else:
                    session.metadata.pop(key, None)
            if not any(is_user_turn(message) for message in session.messages):
                session.metadata.pop("title", None)
            self._store.save(session)
            self._registry.drop_agent(conversation_id)
            return removed

    async def delete(self, conversation_id: str, *, cancel_turn: Callable[[str], None]) -> bool:
        """Delete a conversation, switching away from it if it was the active one.

        Returns whether the deleted conversation was the active one, so the caller knows a switch happened.
        ``cancel_turn`` cancels this conversation's in-flight turns, displaced ones included, since any of them can
        hold the slot this waits on. Unlike select/create this does cancel, but only this conversation's own turns,
        since nothing is left for them to persist to.

        If building the replacement's agent fails, ``_activate`` reverts the pointer to the deleted id, whose record
        and registry entry are already gone (the delete is not rolled back). That keeps the pointer off some other
        untested conversation, but touching ``agent`` afterwards fails again; the front end should surface the
        re-raised error and stop, not retry.

        Held under this conversation's own turn slot, not the gate's exclusive hold: the exclusive hold drains every
        turn, so a delete would wait out a turn on an unrelated conversation and queue every other web control
        (``/stop`` included) behind it. The hold only needs this conversation's turn off its agent and message list
        before the record and registry entry go. ``cancel_turn`` has already asked it to stop, and the
        per-conversation lock is FIFO, so a turn already queued on it runs first. A settings apply, which runs as
        the writer, still cannot overlap.

        Bound by invariant 1 in ``core/turns.py``: a caller already holding a turn must not reach here, which is why
        ``TurnRunner._prune_task_conversations`` runs after its firing's hold rather than inside it.
        """
        cancel_turn(conversation_id)
        deleting_active = conversation_id == self._active_id
        previous_id = self._active_id
        async with self._gate.turn(conversation_id):
            self._store.delete(conversation_id)
            self._registry.discard(conversation_id)
            if deleting_active:
                self._active_id = self.most_recent_or_new().key
                self._on_active_change(self._active_id)
        if deleting_active:
            self._activate(self._active_id, revert_to=previous_id)
        return deleting_active

    # --- persistence --------------------------------------------------------------------------

    def persist(self, conversation_id: str) -> bool:
        """Snapshot ``conversation_id``'s agent messages onto its session and save. Returns True if a
        title was just derived (first user message), so a caller can refresh the conversation list."""
        session = self._store.get(conversation_id)
        agent = self._registry.get(conversation_id)
        session.messages = compact_message_images(
            [dict(message) for message in agent.model_client.messages], self._config.images_path
        )
        title_set = False
        if not session.metadata.get("title"):
            title = derive_title(session.messages)
            if title:
                session.metadata["title"] = title
                title_set = True
        session.metadata["updated_at"] = _now()
        self._store.save(session)
        return title_set

    async def retitle(self, conversation_id: str, title: str, *, replacing: Optional[str]) -> bool:
        """Swap ``replacing`` for *title* on a conversation. Returns whether it wrote.

        Serves a generated title (``core/titles.py``), landing after the placeholder ``persist`` derived, and a
        rename (``Assistant.rename_conversation``, ``Assistant.regenerate_title``). A seconds-long model call and a
        page that redraws on its own make three races ordinary, and each has a guard:

        - ``exists``: ``store.get`` answers a missing key with a fresh empty ``Session``, so a blind write would
          re-create a deleted row holding only a title. It cannot be inferred from the title, since an untitled
          conversation and a deleted one both read as ``""``.
        - ``replacing``: the title this call was built to replace. If the slot now holds something else, that wins,
          so a rename typed against a stale sidebar row does not throw away a generated title that landed in
          between. Read through ``or ""`` so an untitled conversation matches the ``""`` the page sends. ``None``
          waives this guard alone, for a caller with nothing to compare against: a rename queued behind a turn
          (``TitleWriter.schedule_rename``) would compare against a title that turn's ``persist`` is about to set,
          and refuse every rename on a conversation's first turn.
        - The gate: this conversation's own turn slot, because the store saves whole sessions and a
          read-modify-write racing the next ``persist`` would revert that turn's messages. Bound by invariant 1 in
          ``core/turns.py``, so the caller must not hold a turn: the title task runs outside the turn that spawned
          it, and a tool cannot call this inline (see ``toolsets/conversations.py``).
        """
        async with self._gate.turn(conversation_id):
            if not self.exists(conversation_id):
                return False
            session = self._store.get(conversation_id)
            if replacing is not None and (session.metadata.get("title") or "") != replacing:
                return False
            session.metadata["title"] = title
            self._store.save(session)
            return True

    def record_workflow_metadata(self, result, conversation_id: str) -> None:
        """Record a workflow turn's sub-agent cards and verbose trace under the turn's user-message
        index, so reload replays them. No-op when the turn did not commit (e.g. a rejected plan)."""
        if not result.committed or result.user_index < 0:
            return
        session = self._store.get(conversation_id)
        changed = False
        if result.subagent_events:
            _merge_subagent_events(session, result.user_index, result.subagent_events)
            changed = True
        if result.trace:
            session.metadata.setdefault("trace", {})[str(result.user_index)] = result.trace
            changed = True
        if changed:
            self._store.save(session)

    def record_turn_provenance(
        self,
        events: list[dict],
        model: str,
        user_index: int,
        conversation_id: str,
        thinking: Optional[Union[bool, str]] = None,
        workflow: Optional[str] = None,
        failure: Optional[str] = None,
        usage: Optional[dict] = None,
        messages: Optional[list[int]] = None,
        requests: Optional[dict] = None,
        toolsets: Optional[dict[str, str]] = None,
        artifacts: Optional[list[dict]] = None,
        approvals: Optional[dict[str, list[dict]]] = None,
        background: Optional[dict] = None,
    ) -> None:
        """Persist what produced a turn's output, each record keyed by the turn's user-message index.

        All of it is metadata, never messages: ``session.messages`` is what the agent rebuilds its context from, so
        anything added there (a synthesized "this failed" turn, a key on a ``tool_calls`` entry) would go back to
        the model or the provider on every later request. An absent or empty value stays out of the file unless
        noted, so "nothing recorded" stays distinguishable from a recorded value.

        - ``events``: sub-agent cards, which reload replays.
        - ``model`` / ``thinking``: per turn, because a conversation outlives the startup config that chose them;
          each spawn card carries its own worker's pair. ``thinking`` is tested ``is not None`` because ``False``
          (reasoning off) differs from nothing configured.
        - ``failure``: why the turn ended in an error. An unattended run needs it most, since its status line goes
          to whichever conversation the user is viewing.
        - ``usage``: model calls, tokens, and seconds from ``core.metrics.TurnMetrics``, stored beside the model
          that gives a token figure meaning. Unreported token counts are omitted rather than zeroed, so an
          unmeasured turn is not mistaken for a free one.
        - ``messages``: where the messages the user sent into the running turn landed
          (``core.messages.resolve_message_indices``). It is the only record of them, since they are committed as
          ordinary ``user`` messages.
        - ``requests``: ``core.requests.TurnRequests.record``'s result, each model call's exact request (as a
          payload-file reference) and how each agent loop ended.
        - ``toolsets``: each of the entry agent's tool call ids mapped to the toolset that served it, so a replayed
          call reads ``toolset.tool`` as it did live.
        - ``artifacts``: files the turn's tools published for the user (``core/artifacts.py``), each with the
          message index replay places it after. An empty list *is* stored, because a turn with no record is served
          by searching its tool results for ``/images/`` references; ``None`` means the turn had no sink.
        - ``workflow``: the command word of the workflow that ran the turn (``"plan"``), which a retry reads to
          rerun it. Nothing else says so: a workflow turn stores the bare task as its user message, and ``trace``
          is written only when ``[planning].show_reasoning`` is on.
        - ``approvals``: the gate's decisions on the turn's gated calls, the entry agent's and its workers' alike,
          keyed by tool call id, in order (``core/approval_log.py``). Copied and written whole rather than merged,
          because the source log is cumulative for the turn and still open across its record calls.
        - ``background``: a completion turn's outcome record (``BackgroundOutcome.to_record``), which a replay
          labels the turn's input by and a retry re-sends.
        """
        if user_index < 0 or not (
            events
            or model
            or thinking is not None
            or workflow
            or failure
            or usage
            or messages
            or requests
            or toolsets
            or artifacts is not None
            or approvals
            or background
        ):
            return
        session = self._store.get(conversation_id)
        if events:
            _merge_subagent_events(session, user_index, events)
        if model:
            session.metadata.setdefault("model", {})[str(user_index)] = model
        if thinking is not None:
            session.metadata.setdefault("thinking", {})[str(user_index)] = thinking
        if workflow:
            session.metadata.setdefault("workflow", {})[str(user_index)] = workflow
        if failure:
            session.metadata.setdefault("failure", {})[str(user_index)] = failure
        if usage:
            session.metadata.setdefault("usage", {})[str(user_index)] = usage
        if requests:
            session.metadata.setdefault("requests", {})[str(user_index)] = requests
        if messages:
            session.metadata.setdefault("messages", {})[str(user_index)] = list(messages)
        if toolsets:
            session.metadata.setdefault("toolsets", {})[str(user_index)] = dict(toolsets)
        if artifacts is not None:
            session.metadata.setdefault("artifacts", {}).setdefault(str(user_index), []).extend(artifacts)
        if approvals:
            session.metadata.setdefault("approvals", {})[str(user_index)] = {
                call_id: [dict(event) for event in events] for call_id, events in approvals.items()
            }
        if background:
            # The body is the message's own text, so it is not stored twice.
            record = {key: value for key, value in background.items() if key != "body"}
            session.metadata.setdefault("background", {})[str(user_index)] = record
        self._store.save(session)

    def record_undelivered(self, conversation_id: str, user_index: int, reports: list[dict]) -> None:
        """Persist what one of this turn's own agents sent and no reader took, so a reload still says so.

        Separate from :meth:`record_turn_provenance` because it is known later: ``MessageBus.close()`` runs in the
        turn's own ``finally``, after every provenance call has returned. ``reports`` are plain
        ``sender``/``to``/``text`` dicts built by ``TurnRunner``, so this module need not import ``core.messaging``.
        Keyed by ``str(user_index)``, so ``TURN_KEYED_METADATA``'s filter carries it through a branch or truncation.
        An empty list, or a negative ``user_index`` (nothing to key it under), writes nothing.

        Unlike every other writer here, this runs after the turn's gate hold has released (invariant 10 in
        ``core/turns.py``), so a concurrent delete is not excluded; the turn's pin keeps the agent in the registry,
        not the session in the store. The window is narrow but real, since ``TurnGate.turn``'s exit can yield after
        releasing this conversation's lock. ``store.get`` on a just-deleted key returns a fresh empty ``Session``
        that ``save`` would resurrect as a blank conversation, so :meth:`exists` is checked first. The check and the
        write share one synchronous call (the store is sync), so no delete can run between them, and a gate hold
        would add nothing.
        """
        if user_index < 0 or not reports:
            return
        if not self.exists(conversation_id):
            return
        session = self._store.get(conversation_id)
        session.metadata.setdefault("undelivered", {})[str(user_index)] = list(reports)
        self._store.save(session)

    def merge_worker_record(
        self, conversation_id: str, user_index: int, events: list[dict], approvals: dict[str, list[dict]]
    ) -> None:
        """Save a background worker's sub-agent cards and approval decisions under a turn that has already recorded.

        Merged rather than written whole, as :meth:`record_turn_provenance` writes ``approvals``, because the turn's
        own decisions are already there. Checked against :meth:`exists` first, for the reason
        :meth:`record_undelivered` gives: no turn gate is held, and the conversation may have been deleted while the
        worker ran. Nothing to save writes nothing.
        """
        if user_index < 0 or not (events or approvals) or not self.exists(conversation_id):
            return
        session = self._store.get(conversation_id)
        if events:
            _merge_subagent_events(session, user_index, events)
        if approvals:
            stored = session.metadata.setdefault("approvals", {}).setdefault(str(user_index), {})
            for call_id, decisions in approvals.items():
                stored.setdefault(call_id, []).extend(dict(event) for event in decisions)
        self._store.save(session)

    def owe_background(self, conversation_id: str, outcome: BackgroundOutcome) -> None:
        """Keep a background outcome that could not be delivered as a turn, to submit on the next start or select.

        A message rather than a display-only record like :meth:`record_undelivered`, because the model has to learn
        the work finished. Checked against :meth:`exists` first, as :meth:`record_undelivered` is.
        """
        if not self.exists(conversation_id):
            return
        session = self._store.get(conversation_id)
        session.metadata.setdefault("background_owed", []).append({**outcome.to_record(), "body": outcome.body})
        self._store.save(session)

    def take_owed_background(self, conversation_id: str) -> list[BackgroundOutcome]:
        """Remove and return a conversation's owed background outcomes, oldest first."""
        # Imported here because core.background reaches core.transcripts, which imports this module.
        from kokua.core.background import BackgroundOutcome

        if not self.exists(conversation_id):
            return []
        session = self._store.get(conversation_id)
        owed = session.metadata.pop("background_owed", [])
        if not owed:
            return []
        self._store.save(session)
        return [BackgroundOutcome.from_record(conversation_id, entry, entry["body"]) for entry in owed]

    def wake_ups(self, conversation_id: str) -> dict:
        """A conversation's wake-ups as ``{"used": int, "pending": [record, ...]}``, a copy the caller may change.

        ``core/wakeups.py`` owns what the records mean. Not in ``TURN_KEYED_METADATA``, so a branch or a duplicate
        starts with none: a copy would run the same check in a conversation that never asked for it.
        """
        stored = self._store.get(conversation_id).metadata.get("wake_ups") if self.exists(conversation_id) else None
        if (
            not isinstance(stored, dict)
            or not isinstance(stored.get("used"), int)
            or not isinstance(stored.get("pending"), list)
        ):
            if stored is not None:
                logger.warning("Ignored unreadable wake-ups in conversation %s: %r", conversation_id, stored)
            return {"used": 0, "pending": []}
        return copy.deepcopy(stored)

    def save_wake_ups(self, conversation_id: str, state: dict) -> None:
        """Store what :meth:`wake_ups` returned, changed. Checked with :meth:`exists` as :meth:`owe_background` is."""
        if not self.exists(conversation_id):
            return
        session = self._store.get(conversation_id)
        session.metadata["wake_ups"] = state
        self._store.save(session)

    def conversations_with_wake_ups(self) -> list[str]:
        """Every conversation with a wake-up pending, from the summaries, so no message is parsed."""
        keys = [summary.key for summary in self.summaries() if summary.metadata.get("wake_ups")]
        return [key for key in keys if self.wake_ups(key)["pending"]]

    def record_lifecycle(self, conversation_id: str, text: str) -> None:
        """Persist the outcome of a reload or restart in the conversation that asked, display-only.

        The record is ``{"after": len(messages), "text": ..., "ts": ...}`` in ``metadata["lifecycle"]``:
        the transcript replay shows it between the messages either side of that index, and it is never a
        message, so the model's context does not carry it. Placed by message index rather than keyed by
        turn, so it stays out of ``TURN_KEYED_METADATA``: a branch or truncation leaves the list alone.
        A truncation can therefore leave an ``after`` past the new end; ``replay_items`` clamps such a
        record to the end of the transcript rather than dropping it.

        Checked against :meth:`exists` first, for the reason :meth:`record_undelivered` gives: the note is written
        by a new assistant after a rebuild, with no turn gate held, so a concurrent delete is not excluded.
        """
        if not self.exists(conversation_id):
            return
        session = self._store.get(conversation_id)
        session.metadata.setdefault("lifecycle", []).append(
            {"after": len(session.messages), "text": text, "ts": _now()}
        )
        self._store.save(session)

    def exists(self, conversation_id: str) -> bool:
        """Whether a conversation is still in the store.

        Checked against ``list_keys()`` rather than ``store.get()``, because the store returns an
        empty ``Session`` for a missing key, which would resurrect a deleted conversation as a blank
        one rather than reporting it gone.
        """
        return conversation_id in self._store.list_keys()

    def get(self, conversation_id: str) -> Session:
        return self._store.get(conversation_id)

    def resolve(self, conversation_id: str) -> Optional[Session]:
        """The stored session for an id, or ``None``.

        A unique leading fragment of at least ``ID_PREFIX_MIN`` characters also resolves; an ambiguous
        one does not, so a caller can report that rather than open the wrong conversation. A caller that
        saw a 32-hex id in a listing is apt to shorten it.

        Matched against ``list_keys``, not :meth:`sessions`, because the question is about ids; the
        exact-hit check is inlined rather than calling ``exists`` so the keys are read once. Never reads
        ``agent_for``: resolving must stay cheap and side-effect-free (see ``toolsets/conversations.py``).
        """
        wanted = _fragment(conversation_id)
        if not wanted:
            return None
        keys = self._store.list_keys()
        if wanted in keys:
            return self.get(wanted)
        if len(wanted) < ID_PREFIX_MIN:
            return None
        matches = [key for key in keys if key.startswith(wanted)]
        return self.get(matches[0]) if len(matches) == 1 else None

    def matching_ids(self, fragment: str) -> list[str]:
        """Every conversation id starting with *fragment*, for a caller explaining a ``resolve`` refusal.

        Reads the fragment exactly as ``resolve`` does, so the explanation always describes the question
        that was actually asked, and applies no length floor: the point is to report what a fragment
        ``resolve`` already rejected does match. Reads ``list_keys`` for the reason ``resolve`` does.
        """
        wanted = _fragment(fragment)
        if not wanted:
            return []
        return [key for key in self._store.list_keys() if key.startswith(wanted)]

    def save(self, session: Session) -> None:
        self._store.save(session)

    def touch(self, session: Session) -> None:
        session.metadata["updated_at"] = _now()
        self._store.save(session)
