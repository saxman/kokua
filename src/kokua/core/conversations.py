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

if TYPE_CHECKING:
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

# The session-metadata maps keyed by a turn's user-message index. A branch copies a *prefix* of the
# transcript, so indices do not move and these are filtered rather than remapped. That is only true
# while a branch keeps the parent's messages from index 0 onward; anything that changes what index 0
# is has to revisit this.
# `messages` is the first entry whose *values* are message indices too, and the argument for those
# runs one step further than the argument for keys: every index a turn recorded sits below the *next*
# turn's user message, so a key a prefix cut keeps brings values that are still inside the kept
# transcript, and a key it drops takes its values with it. Nothing points across the cut either way.
# `undelivered` does not share that further argument: its values are sender/selector/text dicts, not
# indices, so it only needs the argument every other entry here already makes. `artifacts` records carry a
# message index (`after`) too, and the further argument does not hold for it on a reviewed `/plan` turn,
# whose executor messages are replaced; replay tolerates an `after` that names nothing.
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
)


class TurnNotFound(Exception):
    """An operation named a turn the stored transcript does not have.

    Raised by branching and by truncation rather than acting at some nearby point, because the caller
    asked for one exchange and silently giving it another is the failure a user cannot see. The case
    that happens is a turn whose ``persist`` has not landed yet; a page holding an index from before an
    earlier truncation is the other.
    """


class ConversationNotFound(Exception):
    """An operation named a conversation the store does not have.

    Kept distinct from :class:`TurnNotFound` because the two want different sentences: a conversation
    that is gone is nothing the user can act on, while a turn that is not stored yet becomes actionable
    a moment later. Telling them apart needs ``exists``, since ``store.get`` answers a missing key with
    a fresh empty ``Session``, which has no user turn at any index and would otherwise be reported as an
    unsaved turn.
    """


class TurnInFlight(Exception):
    """A destructive edit was asked for on a conversation whose turn is still running.

    Raised first by ``Assistant.truncate_conversation``, because the tracker that knows which
    conversations have a turn in flight belongs to the assistant, while the book holds only the gate,
    which can wait for a turn but cannot report that one exists. The book raises it too, from inside its
    hold, but only through the predicate that method injects, for the same reason. Declared here with
    the other refusals of the same operation, so a caller catching them finds them together and the
    front end words them in one place.
    """


def mid_turn_indices(metadata: dict) -> frozenset[int]:
    """Every message index a session recorded as a message sent into a turn while it ran.

    Flattened across turns, for the reason ``core.transcripts.replay_items`` flattens the same map:
    the question any reader asks is "was this message mid-turn", and a message belongs to at most one
    turn, so which turn recorded it adds nothing. Unlike :func:`_metadata_before`, which has to refuse
    a non-digit key before comparing it to a cut, nothing here reads a key at all: a value that is not
    a message index simply matches no message, so a hand-edited key costs a reader nothing.

    What that tolerance does not extend to is a record of the wrong *shape*. A ``messages`` that is not
    a mapping has no ``values()``, and an index that is not hashable cannot enter a set, so either one
    raises out of here rather than being skipped. That is the exposure ``core/transcripts.py`` already
    has over this same map, so the two readers of it agree on what a malformed record does, and
    hardening one of them alone would only move where the failure surfaces.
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

    The end is the next message the user sent to *start* a turn, or the end of the transcript. Four
    kinds of ``user``-role message sit inside a turn rather than opening one, and none of them ends it:

    - the nudges the agent loop injects between tool-calling iterations, which carry the role and a
      provenance tag :func:`kokua.core.messages.is_user_turn` recognises;
    - a message one of the turn's own agents sent to another run on it (see ``core/messaging.py``),
      which carries ``messages.PROVENANCE_AGENT`` and so is recognised by that same predicate, with
      no record needed;
    - a message the user typed while the turn was running, which carries no tag at all, because it
      genuinely is user input rather than something a machine put in their place; and
    - one delivery that joined the two, which carries ``messages.PROVENANCE_MIXED``: a tag that
      predicate deliberately does *not* recognise, because part of the message really is the user's
      own words, so it answers ``True`` here exactly as the untagged kind above does.

    ``mid_turn`` is what names the third kind and the fourth, and it has to be a parameter because
    nothing in such a message distinguishes it: ``session.metadata["messages"]`` is the only record,
    flattened by :func:`mid_turn_indices`. It names the second kind too, which is belt and braces
    rather than redundancy worth removing: there the record and the tag answer independently, so a
    reader holding the messages without the record still cannot cut an agent's message in half. The
    mixed kind gets no such second answer, which is why it is listed apart from that one rather than
    folded into it: for a mixed delivery the record is the whole of what keeps a cut out, exactly as it
    is for the user's own mid-turn words. Ending at any of the four would cut the turn off before the
    answer it produced, which
    for a mid-turn message is the redirected answer a user branching there almost certainly wants.
    A mid-turn index is refused as a turn *start* for the same reason, so no cut this function approves
    can land inside a turn.

    ``mid_turn`` defaults to empty, which is what makes a transcript stored before mid-turn messaging
    existed behave exactly as it did before: no record, no indices, and every untagged ``user`` message
    the boundary it has always been.

    A turn boundary is also the only cut a transcript survives. Anywhere else can fall between an
    assistant message holding ``tool_calls`` and the ``tool`` messages answering them, which a provider
    rejects on the next request rather than here, where it could still be reported.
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
    ``messages[:cut]`` (a new conversation's whole transcript there, this conversation's remainder
    here) and so both need the same answer to "which turn-indexed records survive with it". A prefix
    cut leaves every surviving index exactly where it was, so a turn-keyed map is filtered rather than
    remapped; that stops being true the moment anything changes what index 0 of a stored transcript is.

    ``index.isdigit()`` guards against a key this map was never meant to hold: every real entry is
    written as ``str(user_index)`` by ``record_turn_provenance``/``record_workflow_metadata``, so a
    non-digit key would only appear from a hand-edited or foreign session file, and comparing it to
    ``cut`` would raise rather than simply being excluded.

    Callers differ only in what they do with the result: :meth:`branch` deep-copies it into a fresh
    session and sets it only when non-empty; :meth:`truncate` rebinds its own session's key to the
    filtered map and removes the key entirely when nothing survives. Both dispositions stay at the call site.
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

        Two-phase because the registry's agent builder needs callbacks bound to the assistant, which
        in turn needs this book: the store and the active pointer are readable before any agent can
        be built (``adopt_most_recent`` deliberately does not build one), so the cycle breaks here.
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

        ``welcome`` builds the first-run note (``None`` for no note, which keeps today's behavior). It is a
        callable, not a note, because building one reads config, the registry, and the filesystem, and a
        start with conversations on file must pay for none of that. It is called only when the store is
        empty, or holds one welcome conversation nobody has written in: a first start that failed (a bad
        model string, say) leaves that behind, and the next start rebuilds it so the facts it states are
        current. Anything else, a single conversation the user did write in included, is left alone.
        """
        # One read serves the predicate, the deletion, and the pick, since a web connection runs this on
        # every connect and a summaries read is one pass over the store.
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
        under that task. It is the task's id rather than its name because a name is optional and
        ``update_scheduled_task`` can change it, so only the id survives an edit.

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

        The path for every caller whose question is about metadata: the sidebar, task ownership, and
        which conversation to open at startup. One store call rather than one per conversation, which
        is the difference between a switch that repaints immediately and one that parses the whole
        session file once per stored conversation first.

        Re-read on every call, like :meth:`sessions`, so a conversation a background turn just
        persisted shows up.
        """
        summaries = self._store.list_summaries()
        summaries.sort(key=lambda summary: summary.metadata.get("updated_at", ""), reverse=True)
        return summaries

    def sessions(self) -> list[Session]:
        """Every stored conversation with its messages, most-recently-updated first.

        Costs one store read per conversation, so this is for the one caller that genuinely needs
        message text: ``search_conversations``, which has to read what was actually said to match a
        query against it. Everything asking about titles, timestamps, or task ownership belongs on
        :meth:`summaries` instead; everything asking about ids belongs on the store's ``list_keys``
        (:meth:`matching_ids` wraps that for a caller explaining a ``resolve`` refusal); and a caller
        that wants one particular conversation's messages, once it already knows which, calls
        :meth:`get` rather than scanning every stored session to find it (see :meth:`most_recent_or_new`
        and ``cli.py``'s ``_resolve_export_session`` for the shape: :meth:`summaries` picks the
        conversation, then exactly one :meth:`get` fetches its messages).
        """
        sessions = [self._store.get(key) for key in self._store.list_keys()]
        sessions.sort(key=lambda session: session.metadata.get("updated_at", ""), reverse=True)
        return sessions

    def sessions_for_task(self, task_id: str) -> list[SessionSummary]:
        """The conversations a scheduled task minted, oldest first.

        Ordered by ``created_at`` rather than the ``updated_at`` :meth:`summaries` uses: retention
        prunes a task's runs in the order they were minted, and a late turn or edit touching an older
        run must not make it look like the newest one. ``updated_at`` then the key break a tie, so a
        session stored before conversations recorded ``created_at`` still sorts deterministically.
        """
        owned = [s for s in self.summaries() if s.metadata.get("task_id") == task_id]
        owned.sort(key=lambda s: (s.metadata.get("created_at", ""), s.metadata.get("updated_at", ""), s.key))
        return owned

    def retag_task(self, old_task_id: str, new_task_id: str) -> int:
        """Re-point every conversation a task minted at the task's new name. Returns how many moved.

        A task's name is its identity, so a rename would otherwise orphan its history: the sidebar
        stops nesting the runs under their task, and retention stops counting them against its cap.

        ``sessions_for_task`` gives summaries now, which have no ``messages`` to save back, so this
        re-fetches each matching conversation by key before mutating and saving it. Only a rename pays
        that per-conversation cost; finding which conversations need it does not.
        """
        owned = self.sessions_for_task(old_task_id)
        for summary in owned:
            session = self._store.get(summary.key)
            session.metadata["task_id"] = new_task_id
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

        The previous conversation's turn (if any) keeps running in the background -- switching does
        not cancel it. On a build failure the active pointer reverts to the previous conversation
        (see ``_activate``); the new session record itself lingers in the store, unused but harmless
        (it mirrors an ordinary empty conversation the user never sent to).
        """
        previous_id = self._active_id
        session = self.new_session()
        self._activate(session.key, revert_to=previous_id)
        return session.key

    def select(self, conversation_id: str) -> None:
        """Switch the active conversation to an existing one; its agent (re)builds from the store.

        The previous conversation's turn (if any) keeps running in the background -- switching does
        not cancel it. On a build failure the active pointer reverts (see ``_activate``).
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

        The branch holds a copy of the parent's transcript through the end of the named turn, and the
        two are ordinary independent conversations from here: nothing about the parent changes, and
        deleting either leaves the other whole. A copy rather than a reference to the parent for that
        reason, and because the duplication is text (images are already content-addressed references,
        which a copy shares rather than duplicates).

        The mirror image of :meth:`truncate`, named from the other side of one boundary: this keeps
        ``messages[:turn_end(...)]`` in a *new* conversation, and truncate keeps ``messages[:user_index]``
        in *this* one. A reader who has followed either should know they are looking at the other.

        Read from the store, never from ``agent_for``, for the reason ``toolsets/conversations.py``
        gives: building an agent is neither cheap nor side-effect-free, and a running turn mutates the
        live message list in place while the store holds a snapshot written once per turn. A turn in
        flight on the parent is therefore invisible here, which is correct: the cut is always behind it.

        No turn-gate hold. The call reads a snapshot of the parent and writes a brand-new key, so there
        is nothing for another turn's ``persist`` (which saves whole sessions, under their own keys) to
        collide with.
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
        # A one-level copy of each message, not a deep one: a message dict's values (role, content,
        # provenance, tool_calls) are only ever replaced wholesale, never mutated in place, once a turn
        # commits it, so the branch and the parent sharing the same nested lists/dicts is safe under
        # that discipline. The metadata slices just below get `copy.deepcopy` instead because their
        # values (usage counters, a trace list) are the opposite: a subsystem reading `session.metadata`
        # off a live in-memory session could still append to one in place. Both copies are equally safe
        # today only because `TinyDBSessionStore.get` reparses from JSON on every call, handing back
        # fresh objects either way; the distinction matters the day a store hands back live references.
        session.messages = [dict(message) for message in parent.messages[:cut]]
        session.metadata["branched_from"] = {"conversation_id": conversation_id, "message_index": user_index}
        for key in TURN_KEYED_METADATA:
            kept = _metadata_before(parent.metadata, key, cut)
            if kept:
                session.metadata[key] = copy.deepcopy(kept)
        # `task_id` is deliberately not inherited: a branch of a scheduled run is the user's
        # conversation, not another run of that task, and inheriting it would expose the branch to
        # that task's retention pruning.
        self._store.save(session)
        self._activate(session.key, revert_to=previous_id)
        return session.key

    def duplicate(self, conversation_id: str) -> str:
        """Copy a whole conversation into a new one, without switching to it. Returns its id.

        A branch asks about a turn; this asks about a conversation, which is why it takes no index,
        keeps every turn's metadata rather than filtering it through :func:`_metadata_before`, and does
        not need ``turn_end``: nothing is cut, so there is no boundary to land on. The copy and the
        original are ordinary independent conversations from here, exactly as a branch and its parent
        are.

        Unlike :meth:`branch` it does not activate what it wrote. The control this serves is a sidebar
        row's, so it acts on a conversation the user is not necessarily reading, and moving the view
        onto the copy would take them out of the one they are. That also leaves this the one
        conversation-minting method with no ``_activate`` and so no pointer to revert: nothing here can
        fail on an agent build, because no agent is built.

        Read from the store, never from ``agent_for``, and unheld, for the reasons :meth:`branch` gives
        in full: the read is a snapshot and the write is a brand-new key. A turn in flight on the
        original is therefore invisible, so the copy is that conversation as last persisted, which is
        the same thing a branch of its last turn would give.
        """
        if not self.exists(conversation_id):
            raise ConversationNotFound(f"Conversation {conversation_id} is not in the store.")
        original = self._store.get(conversation_id)
        title = f"{COPY_TITLE_PREFIX}{original.metadata.get('title') or UNTITLED}"[:TITLE_MAX]
        # Titled at birth for the reason `branch` documents: it is what stops `persist` deriving a title
        # from the inherited first user message and handing the copy its original's title.
        session = self.new_session(title=title)
        # The same copy discipline as `branch`: one level per message, since a committed message's values
        # are replaced wholesale rather than mutated, and a deep copy of the metadata maps, whose values a
        # subsystem holding a live session could still append to in place.
        session.messages = [dict(message) for message in original.messages]
        session.metadata["copied_from"] = {"conversation_id": conversation_id}
        for key in TURN_KEYED_METADATA:
            if key in original.metadata:
                session.metadata[key] = copy.deepcopy(original.metadata[key])
        # `task_id` is deliberately not inherited, as in `branch`: a copy of a scheduled run is the
        # user's conversation, not another run of that task, and inheriting it would expose the copy to
        # that task's retention pruning.
        self._store.save(session)
        return session.key

    async def truncate(
        self, conversation_id: str, user_index: int, *, turn_running: Optional[Callable[[str], bool]] = None
    ) -> int:
        """Delete the turn opened at ``user_index`` and every turn after it. Returns messages removed.

        The mirror image of :meth:`branch`, named from the other side of one boundary: a branch keeps
        ``messages[:turn_end(...)]`` in a *new* conversation, and this keeps ``messages[:user_index]`` in
        *this* one. A reader who has followed either should know they are looking at the other. What is
        deleted is whole turns: the named turn's user message, its reasoning, its tool calls and the
        results answering them, its answer, and its recorded cards.

        A turn boundary is the only cut a transcript survives. Everything before a message the user
        actually sent is complete turns, so the remainder can never end between an assistant message
        holding ``tool_calls`` and the ``tool`` messages answering them, which a provider rejects on the
        conversation's next request rather than here, where it can still be reported. Validity is asked
        through ``turn_end`` rather than an inline index check, so "there is a turn here" means the same
        thing to a branch, to a truncation, and to the control a front end offers for either.

        The per-turn metadata maps are filtered through :func:`_metadata_before`, the same helper
        :meth:`branch` uses; a map left with nothing is removed rather than stored empty, so a tidied
        conversation reads like one that never had that kind of record. See that function for why the
        filter, not a remap, is what a prefix cut needs.

        The title is dropped when no user turn survives, which makes an emptied conversation
        indistinguishable from a fresh one: the sidebar shows it as untitled, and the next turn's
        ``persist`` derives a placeholder that ``Assistant._spawn_title`` replaces. Keeping the old title
        would leave the conversation named after a turn that is gone. Note the system message survives a
        cut at the first turn (AIMU seeds it as part of that turn), so "emptied" is about user turns
        rather than about the list being empty.

        ``updated_at`` is deliberately *not* bumped, unlike :meth:`persist` and like :meth:`retitle`.
        The timestamp orders the sidebar by when a conversation last had activity in it, and deleting
        turns is an edit of a record rather than activity in it; bumping it would shuffle every
        conversation the user tidies to the top of the list.

        Held under this conversation's own turn slot, like :meth:`delete` and :meth:`retitle`: the store
        saves whole sessions, so a read-modify-write racing a turn's ``persist`` would revert one of
        them. That hold is why the cut can never be interleaved with a turn's own save, since a turn
        holds the same slot across its ``persist``. Being one ``gate.turn`` makes this bound by
        invariant 1 in ``core/turns.py``, so a caller already holding a turn must not reach here. A
        conversation with a turn actually in flight is refused a layer up, in
        ``Assistant.truncate_conversation``; see that method for what the refusal covers that the hold
        does not.

        ``turn_running`` re-asks that refusal question *inside* the hold, so a turn already in flight when
        the caller's check ran cannot slip through the window between the check and the hold. It is
        injected rather than looked up here because the two halves live in different places: the book
        holds the gate, and the tracker that knows which conversations have a turn in flight belongs to
        the assistant, which this layer must not import upward to reach. Left as None (a caller with no
        tracker to ask, which every test of the book alone is) the hold is the only guard, exactly as
        before.

        The ``exists`` check is made *inside* that same hold, not before it, even though entering the
        hold is itself an ``await``. A check made before the hold answers a question about the moment
        before the wait, not the moment after it: a concurrent :meth:`delete` (retention pruning off the
        socket task reaches one the same way a user's own delete does) can complete while this call is
        waiting to enter the gate, and a stale "yes" would then read a just-vacated key as an unsaved
        turn, raising :class:`TurnNotFound` where the caller was promised :class:`ConversationNotFound`.
        ``retitle`` already makes its own "is this still real" check inside its hold for the identical
        reason, which is the precedent this follows.

        The cached agent is dropped, not discarded: see ``AgentRegistry.drop_agent`` for why taking the
        lock with it would be a concurrency bug. It rebuilds from the shortened store on next access, so
        the deleted turns leave the model's context as well as the sidebar.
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

        Returns whether the deleted conversation was the active one (so the caller knows a switch
        happened). ``cancel_turn`` cancels that conversation's in-flight turns, displaced ones
        included, since any of them can hold the slot this waits on: unlike select/create this DOES
        cancel, but only the deleted conversation's own, because there is no conversation left for them
        to keep persisting to.

        On a failure to build the replacement's agent, ``_activate`` reverts the pointer to the
        just-deleted id. Its store record and registry entry are already gone by then (the delete is
        not rolled back), so this is a best-effort revert: it keeps the pointer off some OTHER
        untested conversation, but a caller that touches ``agent`` afterward hits the same build
        failure again. The front end is expected to surface the re-raised error and stop, not retry.

        Held under this conversation's own turn slot rather than the gate's exclusive hold. The writer
        drains every in-flight turn before it proceeds, so a delete used to wait out a turn on an
        unrelated conversation. The web front end applies controls in arrival order on a single task, so
        that wait queued every other control behind it, ``/stop`` included; the socket is read on a
        separate task, which makes that a delay rather than a wedge (see ``frontends/web.py``), but it
        was still the queueing cost that moved this off the exclusive hold. What the hold has to cover is
        narrower than the writer anyway. This conversation's own turn must be off its agent and message
        list before the store record and the registry entry go, and ``cancel_turn`` above has already
        asked that turn to stop. So the wait is bounded by this conversation's own work: the
        cancellation landing, plus any turn already queued on it, which the per-conversation lock hands
        the slot to first (it is FIFO, so a queued turn is drained ahead of this delete exactly as the
        writer used to drain it). A reader still keeps a settings apply out, since that runs as the
        writer and so cannot overlap one.

        Being one ``gate.turn`` makes this bound by invariant 1 (see ``core/turns.py``): a caller already
        holding a turn must not reach here, which is why ``TurnRunner._prune_task_conversations`` is
        sequenced after its firing's hold rather than inside it.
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

        The write for a generated title (``core/titles.py``), landing a moment after the placeholder
        ``persist`` derived, and for a rename (``Assistant.rename_conversation``,
        ``Assistant.regenerate_title``), landing whenever the user asked. Three guards, each covering
        a race that a seconds-long model call and a page that redraws on its own make ordinary rather
        than theoretical:

        ``exists`` is the "is this still real" check, and it has to be its own question rather than
        an inference from the title: ``store.get`` answers a missing key with a fresh empty
        ``Session``, so a blind write would re-create the row a delete removed, holding a title and
        nothing else. The title comparison used to stand in for this, which worked only because every
        caller then passed a non-empty ``replacing``; a rename typed into an untitled conversation
        passes ``""``, which is exactly what a deleted one reads as.

        ``replacing`` is the title this call was built to replace, so whatever is in that slot now
        wins instead. A sidebar row is a moment out of date by construction, so the title the page was
        showing is what a rename typed against it has to match, or a generated title that landed in
        between is silently thrown away. Read through ``or ""`` so an untitled conversation answers to
        the ``""`` the page sends for it.

        ``replacing=None`` waives that second guard, and only that one. It is for the caller with no
        title to compare against rather than the caller in a hurry: a rename queued behind a turn
        (``Assistant.schedule_rename``) cannot read the title it is replacing before the write, because
        the title it would read is the one from before that turn's ``persist`` derived or changed it,
        and comparing against a value this call is waiting to become stale would refuse every rename
        asked for on a conversation's first turn. ``exists`` and the gate still apply.

        The gate is the third. Held under this conversation's own turn slot, like :meth:`delete` and
        for the same bounded reason (see ``core/turn_gate.py``): the store saves whole sessions, so a
        read-modify-write racing the next turn's ``persist`` would revert that turn's messages. Being
        one ``gate.turn`` makes this bound by invariant 1 in ``core/turns.py``, so the caller must not
        already hold a turn: the title task runs outside the turn that spawned it, which is what
        makes this safe *and* what makes it wait for that turn to finish. It is also why a tool cannot
        call this inline (see ``toolsets/conversations.py``).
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
    ) -> None:
        """Persist what produced a turn's output: its sub-agent activity, the model that answered, the
        reasoning effort it ran at, why it stopped early if it did, what it cost, which of its
        messages the user sent into it while it ran, and which toolset served each of its tool calls.

        The cards are what reload replays. The model and the effort are recorded per turn rather than
        once per conversation because a conversation outlives the config that started it:
        ``[assistant].model``, ``[assistant].thinking``, and an agent's own declarations are all read at
        startup, so two turns of one conversation can have been answered by different models at
        different efforts. Each spawn card carries its own worker's pair, since a worker need not match.

        ``thinking`` is guarded on ``is not None`` rather than truthiness, because ``False`` means
        "reasoning off" and has to be distinguishable from "nothing configured", which is the common
        case and stays out of the file.

        ``failure`` is the reason a turn ended in an error, and belongs in metadata rather than in
        ``session.messages`` for the reason every other entry here does: the messages are what this
        conversation's agent rebuilds its context from, so a synthesized assistant turn saying "this
        failed" would come back to the model as its own prior words. An unattended run needs it most --
        its status line goes to whichever conversation the user is viewing, leaving the run's own
        conversation with no account of why it has only half a turn in it.

        ``usage`` is what the turn cost: model calls, tokens, and seconds, as ``core.metrics.TurnMetrics``
        accumulated them. It belongs here for the same reason the model does, and one more: a token
        figure is only meaningful beside the model that produced it, and this is the record that already
        says which model that was. A turn whose provider reported no token counts stores the record
        without them rather than storing zeros, so a reader can tell an unmeasured turn from a free one.

        ``messages`` is where the messages the user sent into this turn landed in the transcript, as
        ``core.messages.resolve_message_indices`` resolved them. It is the only record of the
        difference: a message handed to a running turn is committed as an ordinary ``user`` message, so
        nothing in the transcript tells it apart from one that started a turn, and a replay that
        guesses from position offers a turn's own controls on a message that has no turn. An empty list
        stays out of the file, like an unconfigured effort, so a turn that received none reads as one
        that never had the question put to it.

        ``requests`` is what ``core.requests.TurnRequests.record`` returned: each model call's exact
        request (by reference to a payload file) and how each agent loop ended. It sits beside ``usage``
        because the two answer one question from two sides, what the turn cost and what it was shown.

        ``toolsets`` maps each of the entry agent's tool call ids to the toolset that served it, so a
        replayed call reads ``toolset.tool`` as it did live. A message's own ``tool_calls`` are not the
        place for it, for ``failure``'s reason: the messages are what this conversation's agent rebuilds
        its context from, so a key added there would travel to the provider on every later request.

        ``artifacts`` are the files the turn's tools published for the user (``core/artifacts.py``),
        each with the message index it was published after, which is what replay places it by. Unlike an
        empty ``messages``, an empty list is stored: a turn with no record is one stored before artifacts
        were recorded, which replay serves by searching its tool results for ``/images/`` references, and
        a turn that published nothing must not be mistaken for one. ``None`` means the turn had no sink.

        ``workflow`` is the command word of the workflow that ran the turn (``"plan"``), absent for a
        plain turn. It is what a retry reads to rerun the same workflow, and it has to be its own record:
        a workflow turn stores the bare task as its user message, and the ``trace`` beside it is written
        only when ``[planning].show_reasoning`` is on, so neither says the turn was a workflow turn.

        ``approvals`` is what the approval gate decided about each of the turn's gated calls, the
        entry agent's and its workers' alike, keyed by tool call id, each id's decisions in order
        (``core/approval_log.py``). It is metadata for ``failure``'s reason, and an empty map stays out
        of the file like an empty ``messages``: a turn that gated nothing has nothing to replay. Copied,
        and written whole rather than merged, because the log it comes from is cumulative for the turn
        and still open while an earlier record call of the same turn runs.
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
        self._store.save(session)

    def record_undelivered(self, conversation_id: str, user_index: int, reports: list[dict]) -> None:
        """Persist what one of this turn's own agents sent and no reader took, so a reload still says so.

        A separate call rather than one more keyword on :meth:`record_turn_provenance`, because what it
        records is discovered later than everything else that method writes: ``MessageBus.close()``
        runs in the turn's own ``finally``, after every call this turn makes to that method has already
        returned. ``reports`` is plain ``sender``/``to``/``text`` dicts rather than ``core.messaging``'s
        ``Message`` objects, which is the caller's to build (``TurnRunner``, which already holds the
        bus); this module has no reason to import that dataclass just to read three of its fields back
        out again.

        Keyed the same way every other turn-indexed record here is, ``str(user_index)``, which is what
        lets it ride ``TURN_KEYED_METADATA``'s existing filter unchanged: a branch or a truncation that
        keeps this turn keeps this list with it, and one that drops the turn drops the list too, with no
        special case written for it.

        An empty list stays out of the file, like every other optional entry :meth:`record_turn_provenance`
        writes, so a turn whose agents' messages all landed reads as one with nothing to report. A
        negative ``user_index`` means the turn committed no message of its own to key this under, so
        there is nowhere to write it and this is a no-op, exactly as :meth:`record_turn_provenance`
        treats the same case.

        **Checked against :meth:`exists` before the read, which is the one guard
        :meth:`record_turn_provenance` has never needed.** Every other write in this class runs from
        inside a caller already holding this conversation's ``gate.turn`` (a turn's own record calls,
        made before its ``finally`` releases the gate; ``retitle``/``truncate``/``delete`` taking that
        hold directly), so a concurrent ``delete`` is already excluded by the time any of them touches
        the store. This one is not: ``TurnRunner`` only learns what to write here from
        ``MessageBus.close()``, which by design runs in the turn's own outer ``finally`` *after* that
        hold has released (see ``core/turns.py``'s invariant 10 and its own note on this call), so
        nothing stands between this write and a ``delete_conversation`` racing it. The pin that turn
        still holds while it writes is no second defense: a pin keeps the conversation's agent in the
        registry, not its session in the store. The window is narrower than it looks and is not closed,
        which is the form that invariant states it in: ``TurnGate.turn``'s own exit releases this
        conversation's lock before re-acquiring the gate's shared condition, and that re-acquire
        suspends whenever another conversation's turn is finishing in the same instant, which is a
        yield point a waiting delete can run on. Without the guard, ``get`` on a key a concurrent
        delete just removed hands back a fresh empty ``Session`` (exactly the hazard this method's own sibling warns about), and
        ``save`` would write that straight back, resurrecting a conversation someone just deleted as a
        blank "New conversation". The check and the write that follows it share one synchronous call
        (this class's store is sync throughout, by the ABC's own contract -- see ``aimu.sessions``),
        so nothing else on the event loop can run a delete in between them: either the conversation
        is already gone by the time this call starts, and it stays gone, or it is not, and nothing can
        remove it before ``save`` lands. A hold of this conversation's own gate would close the same
        window (and is how every *other* writer here closes it), but would do so by re-opening one
        this call does not otherwise need, just to serialize against a delete that a plain existence
        check already rules out cheaply.
        """
        if user_index < 0 or not reports:
            return
        if not self.exists(conversation_id):
            return
        session = self._store.get(conversation_id)
        session.metadata.setdefault("undelivered", {})[str(user_index)] = list(reports)
        self._store.save(session)

    def record_lifecycle(self, conversation_id: str, text: str) -> None:
        """Persist the outcome of a reload or restart in the conversation that asked, display-only.

        The record is ``{"after": len(messages), "text": ..., "ts": ...}`` in ``metadata["lifecycle"]``:
        the transcript replay shows it between the messages either side of that index, and it is never a
        message, so the model's context does not carry it. Placed by message index rather than keyed by
        turn, so it stays out of ``TURN_KEYED_METADATA``: a branch or truncation leaves the list alone.
        A truncation can therefore leave an ``after`` past the new end; ``replay_items`` clamps such a
        record to the end of the transcript rather than dropping it.

        Checked against :meth:`exists` first, for the reason :meth:`record_undelivered` documents: ``get``
        on a conversation deleted in the meantime returns a fresh empty ``Session``, and ``save`` would
        resurrect it as a blank one. The note is written by a new assistant after a rebuild, with no turn
        gate held, so a concurrent delete is not otherwise excluded.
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
        one does not, so a caller can report that rather than open the wrong conversation. The fragment
        exists because a caller that saw a 32-hex id in a listing is apt to shorten it, and it is long
        enough that a prefix hit is not a coincidence.

        Matched against ``list_keys`` and not ``sessions``: the question is about ids, and a store read
        per stored conversation to answer it cost seconds on a large file. The exact-hit check is
        inlined here rather than delegating to ``exists`` so the keys are read once instead of twice.

        Reads only the store, never ``agent_for``: resolving must stay cheap and side-effect-free, and
        building an agent is neither (see ``toolsets/conversations.py`` for the full reasoning).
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
        ``resolve`` already rejected does match. Reads ``list_keys`` for the same reason ``resolve``
        does: the answer is a list of ids, and loading transcripts to produce it is pure waste.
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
