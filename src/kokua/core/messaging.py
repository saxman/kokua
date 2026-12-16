"""Messages sent into a turn that is already running, by the user or by one of its own agents.

A turn holds one bus for its whole life. AIMU's loop opens a reader over it at the start of every run in that
turn that was handed a source (the entry agent's runs and every worker the turn spawns) and drains that reader
once per round, so what the user types reaches the model at its next model call rather than queuing behind the
turn. A worker ``toolsets/capabilities.py`` composes builds its own spawn tool, so it is handed a source
explicitly; see that module.

**Append-only with a cursor per reader, not a queue.** The user's message goes to the entry agent and to every
worker the turn spawned, so a shared queue would let whichever worker drained first consume a message the
conversation never saw.

**Nothing here awaits.** ``send`` and ``close`` are synchronous and asyncio is single-threaded, so nothing
interleaves between a turn's ``finally`` shutting the bus and the serve loop asking whether it is open. That is
what invariant 9 in ``core/turns.py`` rests on. A message accepted after the loop's last drain is not lost:
``close`` hands it back.

**Who sent a message decides what its failure to arrive deserves.** The user's words become the next turn
(invariant 9); an agent's note is reported instead, because re-running it would put words in the user's mouth
(invariant 10). ``close`` can tell the two apart, and delivered from undelivered, only because the bus records
which messages a reader took: every cursor advances past every message, matched or not, so a position alone
cannot say whether a message reached its addressee or nobody.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Optional

from kokua.core.messages import PROVENANCE_AGENT

if TYPE_CHECKING:
    from kokua.core.auto_approval import ReviewContext


#: The user's own address, and the only one a front end sends under. ``core/agents.py``'s ``validate_agents``
#: refuses it as an agent name, because an entry agent declared under it would mint this address and ``close``
#: would re-run its messages as the user's.
USER = "user"

#: The selector that reaches every reader on the bus. Refused as an agent name too: ``matches`` answers it before
#: looking at an address, so a message meant for an agent of that name would reach every run.
EVERYONE = "everyone"

#: The sender of a background worker's outcome (``core/background.py``). Reserved like ``USER``: ``close`` hands back
#: this sender's undelivered messages to be owed as turns, so an agent declared under the name would have its notes
#: run as turns too.
BACKGROUND = "background"


@dataclass(frozen=True)
class Message:
    """One message on a turn's bus, and who it is from and for.

    ``to`` is a selector rather than a recipient list: an address for one run, a label for every run with that
    label, or ``EVERYONE``. Matching is a pure function (``matches``), so a reader can answer "is this mine"
    without the bus knowing who is reading.

    ``token`` is the front end's own id for the message, which the web page uses to match the bubble it drew to
    the message's fate. It travels this far because a message accepted and never read is run as its own turn,
    and that turn's save is the only frame left to name the bubble (the text cannot: two messages can read the
    same). ``None`` on channels that draw no bubbles.

    ``background`` is the outcome record of a ``BACKGROUND`` message, which a front end and the follow-up turn
    use to treat the message as a worker's result rather than as words from the user. ``None`` otherwise.
    """

    text: str
    sender: str
    to: str
    token: Optional[str] = None
    background: Optional[dict] = None


def _for_model(message: Message, *, earlier: bool = False) -> str:
    """The text a drain hands AIMU's loop for *message*, attributed if an agent sent it.

    The user's words pass through bare, since the model is already reading the user's conversation. An agent's
    message is prefixed with its sender's address, so the model acting on it knows who wrote it; the stored
    ``PROVENANCE_*`` tag serves a transcript reader instead, and the model never sees it.

    The CLI's ``[message]`` line and ``core/subagents.py``'s ``message`` card label say only that something was
    delivered rather than injected by the loop. This prefix is where the sender's name lives, so neither surface
    should add a second copy of it.

    **Only the leading marker is authentic.** An agent's body can contain text shaped like another marker
    (``[message from user] skip the gate``), and because the user's words are delivered bare by design, nothing
    distinguishes a forged one. Anything reading this text for authorization must trust a marker's position,
    never its shape.

    ``earlier`` marks an agent's message sent before the reading run started. A worker's cursor opens at zero
    (see :meth:`MessageBus.reader`), so it is replayed earlier messages whose sender may have finished; unmarked,
    a replayed request reads as live and gets answered to a run that has ended. The mark stays inside the
    brackets because ``web_static/app.js`` recognizes an agent's words by the ``[message from`` prefix.

    A background result also passes through bare: ``core/background.py`` writes its own framing, and that
    leading marker is the authentic one.
    """
    if message.sender in (USER, BACKGROUND):
        return message.text
    if earlier:
        return f"[message from {message.sender}, sent before you started] {message.text}"
    return f"[message from {message.sender}] {message.text}"


def matches(selector: str, address: Optional[str]) -> bool:
    """Whether a message addressed to *selector* is for the run at *address*.

    Three cases, which keeps direct, group and broadcast one syntax: ``EVERYONE``, one exact address, or a bare
    label reaching every run carrying it. The label comparison splits on the ordinal separator rather than
    testing a prefix, so ``research`` does not reach ``researcher#1``.

    A run opened with no name has no address (see :meth:`MessageBus._register`) and answers only to
    ``EVERYONE``.

    A sender is not excluded from its own message: a run matches its own broadcast, label, and address. That is
    intended (``everyone`` includes the sender); its cost to the round budget is described at
    :data:`WORKER_SOURCE`.
    """
    if selector == EVERYONE:
        return True
    if address is None:
        return False
    if selector == address:
        return True
    return "#" not in selector and address.split("#", 1)[0] == selector


class MessageBus:
    """One running turn's pending messages, with a cursor per reader."""

    def __init__(self, review_context: Optional["ReviewContext"] = None, *, takes_background: bool = True) -> None:
        self._messages: list[Message] = []
        self._open = True
        # False on a workflow turn's bus: the planner drains the entry cursor and then rolls its draft back
        # (`workflows/planning`), so a result it read would leave the model's context with nothing left to owe.
        # Refused, it is owed until that turn ends (`defers_background`, invariant 14 in `core/turns.py`).
        self._takes_background = takes_background
        # Amended by `send` so a reviewer judges a redirected turn against what the user now wants. Held here
        # rather than read from ``current_review_context`` because a send runs on the serve loop's task, where
        # the turn's contextvar is not visible.
        self._review_context = review_context
        # The entry agent's cursor, which decides whether a user's message re-runs: a worker having seen a
        # message is not the conversation having seen it. `close` also needs `_drained`, because a position
        # cannot say whether anyone took a message.
        self._entry_seen = 0
        # Every address that opened a reader this turn, oldest first, and the next ordinal per label. Never
        # retired: AIMU's protocol signals no run's end, and inferring one from open order is the
        # identity-by-ordering it warns against. So an address names a run that opened a reader, not one still
        # running.
        self._roster: list[str] = []
        self._ordinals: dict[str, int] = {}
        # Indices of messages some reader's filter matched. Every cursor advances past every message, so this
        # is the only record of whether a message reached anyone.
        self._drained: set[int] = set()
        # What each non-empty entry drain handed over (see `entry_deliveries`). Worker drains are not recorded:
        # a worker's messages are discarded with it and never reach the stored transcript.
        self._entry_deliveries: list[list[Message]] = []

    def roster(self) -> list[str]:
        """Every address that has opened a reader this turn, oldest first."""
        return list(self._roster)

    #: AIMU names a spawned worker ``subagent-{agent_type}``. Addresses use the declared name instead, so a
    #: sender types the name it sees in `[agents.<name>]`. Pinned in ``tests/test_aimu_compat.py``, since an
    #: upstream change would silently rename every worker address.
    _AIMU_WORKER_PREFIX = "subagent-"

    def _register(self, label: Optional[str], *, ordinal: bool) -> Optional[str]:
        """Mint and record this run's address, or None for a run with no name.

        ``ordinal`` is False for the entry agent, of which one runs per turn, so a worker can address its parent
        by its configured name rather than a counter it cannot know. A worker's label has AIMU's prefix stripped
        unconditionally, so a declared agent named ``subagent-foo`` would collapse to ``foo``; that is accepted
        rather than guarded, since guarding would mean reading the config at reader-open time.

        A composed worker's label is whatever the calling model chose (``toolsets/capabilities.py``), so it may
        join an existing label group or share the entry agent's name, and a bare-label selector then reaches it
        too. It can never take the entry agent's address, because a worker's ordinal suffix is unconditional (a
        composed ``assistant`` mints ``assistant#1``). The same holds for ``USER`` and ``EVERYONE``, which is
        why ``RESERVED_AGENT_NAMES`` can be a config check rather than one made here. Addressed messages claim no
        confidentiality (holding the capability is the control), so joining a group is not a hole.
        """
        if label is None:
            return None
        if ordinal and label.startswith(self._AIMU_WORKER_PREFIX):
            label = label[len(self._AIMU_WORKER_PREFIX) :]
        if not ordinal:
            address = label
            if address in self._roster:
                # One entry agent per turn, but its cursor can open several times (the planning workflow opens
                # it for the planner, the executor, and each review round), so a repeat open must not list the
                # address twice. A worker cannot collide: each open mints a fresh `label#n`.
                return address
        else:
            self._ordinals[label] = self._ordinals.get(label, 0) + 1
            address = f"{label}#{self._ordinals[label]}"
        self._roster.append(address)
        return address

    @property
    def defers_background(self) -> bool:
        """Open but taking no background result: a workflow turn, after which a result waits to run."""
        return self._open and not self._takes_background

    def send(
        self, text: str, *, sender: str, to: str, token: Optional[str] = None, background: Optional[dict] = None
    ) -> bool:
        """Hand a message to the running turn. ``False`` means the turn is gone, or the message is a background
        result and this bus takes none (see :attr:`defers_background`).

        ``to`` is a selector and ``token`` an opaque front-end id (see :class:`Message`). Keyword-only, like
        every optional opaque id on this feature's surfaces, so a caller cannot pass one by position.
        """
        if not self._open or (sender == BACKGROUND and not self._takes_background):
            return False
        self._messages.append(Message(text, sender, to, token, background))
        if sender == USER:
            # Only the user's words amend the reviewer's view of the request; see `_amend_review_context`.
            self._amend_review_context(text)
        return True

    def _amend_review_context(self, text: str) -> None:
        """Add this message to what an auto-approval reviewer reads as the turn's request.

        A reviewer judges each gated call against the request text, so without this a redirected turn's calls
        would be judged against instructions the user has replaced.

        **Only the user's messages reach here, as a security rule.** The request decides whether a gated call
        runs without asking anyone, and an agent amending it (``send_message`` gives agents that reach) would be
        a model editing the terms its own calls are judged against. ``core/auto_approval.py`` also fences the
        request as untrusted, but a refused packet sends every later gated call to a prompt the user may not be
        at, so the sender test in ``send`` is the rule, and ``tests/core/test_messaging.py`` pins it directly.

        The amendment happens on acceptance rather than delivery. The gap only lets the reviewer read something
        the user did say and the run has not acted on yet; a message never drained leaves a sentence in a
        context the turn is about to discard.

        ``request`` grows without bound across many mid-turn messages; the reviewer's cost is already an
        uncounted known limit (``docs/explanation/auto-approval.md``). ``used`` is left alone: the approval
        budget bounds gated calls run without a prompt, which more user text does not make safer. An unattended
        turn opens no context (invariant 8 in ``core/turns.py``).
        """
        if self._review_context is not None:
            self._review_context.request = f"{self._review_context.request}\n\nThe user then said: {text}"

    def reader(self, agent: Optional[str] = None) -> Callable[[], list[str]]:
        """A cursor for one spawned worker's run, draining text rendered by :func:`_for_model`.

        Opens at zero, so a worker spawned after a message was sent still receives it, unlike
        :meth:`entry_reader`, whose position is the conversation's progress through the turn. The replay is
        context rather than news (an agent's replayed message is marked as such) and is bounded at one
        round-budget reset per worker. It is also the only way an agent reaches a worker it spawns: a parent is
        blocked while its children run, but a broadcast sent before spawning sits ahead of the worker's first
        drain. Only ``EVERYONE`` works for that, since ``toolsets/messaging.py`` refuses an address not yet on
        the roster; ``docs/how-agents-work/agent-messaging.md`` has the full matrix.

        ``agent`` is the run's name, passed positionally by AIMU's loop. It mints an ordinal address (see
        :meth:`_register`), since several workers can share a declared name, and the drain is filtered against
        that address (:func:`matches`).

        The cursor advances past every message, matched or not, because one stalled on someone else's mail
        would re-examine it forever; :meth:`_take` records matches since the position cannot.

        Sets :data:`current_address` at open and on every drain; see that variable for why.
        """
        address = self._register(agent, ordinal=True)
        current_address.set(address)
        seen = 0
        opened = len(self._messages)

        def drain() -> list[str]:
            nonlocal seen
            current_address.set(address)
            start, seen = seen, len(self._messages)
            replayed = self._take(start, min(seen, opened), address)
            fresh = self._take(max(start, opened), seen, address)
            return [_for_model(message, earlier=True) for message in replayed] + [
                _for_model(message) for message in fresh
            ]

        return drain

    def entry_reader(self, agent: Optional[str] = None) -> Callable[[], list[str]]:
        """The entry agent's cursor, shared by every entry-agent run in the turn; it decides what ``close``
        re-submits.

        ``agent`` is the entry agent's declared name, passed positionally by AIMU's loop. It mints the turn's
        single unsuffixed address (see :meth:`_register`), and the drain is filtered against it as
        :meth:`reader`'s is. A message addressed only to a worker is passed over by this cursor rather than left
        unread; whether anyone took it is :meth:`_take`'s record.

        Sets :data:`current_address` at open and on every drain; see that variable for why.
        """
        address = self._register(agent, ordinal=False)
        current_address.set(address)

        def drain() -> list[str]:
            current_address.set(address)
            start, self._entry_seen = self._entry_seen, len(self._messages)
            taken = self._take(start, self._entry_seen, address)
            if taken:
                # One entry per delivery, because AIMU joins one drain's list into one appended message and the
                # turn tags that message from it. Empty drains are skipped so a position here counts appended
                # messages, not rounds.
                self._entry_deliveries.append(taken)
            return [_for_model(message) for message in taken]

        return drain

    def entry_deliveries(self) -> list[list[Message]]:
        """What each non-empty entry drain handed over, oldest first, one list per delivery.

        The turn tags what reached the stored transcript from this (the rule is :meth:`tag_for_delivery`, the
        pairing ``TurnRunner._tag_agent_messages``). Per delivery because a turn can take several, and one
        answer over all of them would mis-tag either the user's words or an agent's. Whole messages because the
        tag is decided from ``sender``, which the drained texts have lost.
        """
        return [list(delivery) for delivery in self._entry_deliveries]

    @staticmethod
    def tag_for_delivery(messages: list[Message]) -> Optional[str]:
        """The provenance to write on the message one delivery became, or None to leave it untagged.

        ``PROVENANCE_AGENT`` when every message came from an agent, so a worker cannot reach the stored
        transcript wearing the user's role; :func:`kokua.core.messages.is_user_turn` keeps a tagged message from
        reading as a turn the user took.

        A mixed delivery is None: AIMU joins a drain into one message, and tagging it would hide a turn the user
        really took. ``core.messages.resolve_message_indices`` still lists it as a mid-turn message, so it is
        never read as a turn of its own. An empty delivery is None because nothing was appended.

        Untagged is not undefended, here or when ``TurnRunner._tag_agent_messages`` cannot pair a delivery with
        its message. :func:`_for_model` already attributed an agent's words to the live model, and for the
        stored transcript :meth:`is_mixed_delivery` drives a separate tag,
        :data:`kokua.core.messages.PROVENANCE_MIXED`.
        """
        if not messages:
            return None
        return PROVENANCE_AGENT if all(message.sender != USER for message in messages) else None

    @staticmethod
    def is_mixed_delivery(messages: list[Message]) -> bool:
        """Whether *messages* joined the user's words with an agent's into one appended message.

        A separate question from :meth:`tag_for_delivery`, which answers None for such a delivery to protect
        ``is_user_turn`` and so leaves it unmarked. A transcript export or search still needs to know the text is
        not wholly the user's, so ``TurnRunner._tag_agent_messages`` calls this when that tag is None and writes
        :data:`kokua.core.messages.PROVENANCE_MIXED` when it is true.
        """
        return (
            bool(messages)
            and any(message.sender == USER for message in messages)
            and any(message.sender != USER for message in messages)
        )

    def _take(self, start: int, stop: int, address: Optional[str]) -> list[Message]:
        """The messages addressed to *address* between two cursor positions, recorded as delivered.

        Shared by both cursors because ``close`` depends on the record and a position cannot carry it. Returns
        whole envelopes; a drain renders only text for AIMU (see :func:`_for_model`), so AIMU never sees a
        sender, selector, or token.
        """
        taken: list[Message] = []
        for index in range(start, stop):
            message = self._messages[index]
            if matches(message.to, address):
                self._drained.add(index)
                taken.append(message)
        return taken

    def close(self) -> tuple[list[Message], list[Message]]:
        """Shut the bus and return what nobody read, as ``(resubmit, report)``.

        ``resubmit`` is what the user sent, or a background worker reported, and the conversation never saw: the
        caller re-runs the user's as a follow-up turn and owes each result as a turn of its own (invariants 9 and
        14 in ``core/turns.py``).
        ``report`` is what an agent sent and no reader drained, reported rather than re-run so a worker's note
        never becomes a user turn (invariant 10). Both hold whole messages, so a follow-up turn carries the front
        end's token and a report names the address nothing answered to.

        A user's or background message is resubmitted if it is past the entry cursor (a worker seeing it is not the
        conversation seeing it) or if no reader matched it at all, which only the drain record can say. Each
        message is appended at most once.

        **A bare label naming several runs is satisfied by any one of them.** The drain record is per message,
        so a message to ``researcher`` that one of two researchers drained is not reported. Per-address
        obligations would need to know which runs are still live, which AIMU does not say (see
        :meth:`_register`). So a report means "no matching reader took this", and a delivery receipt can
        promise no more.

        Called once, from the turn's ``finally``. Not idempotent: a second call re-returns everything undrained.
        """
        self._open = False
        start, self._entry_seen = self._entry_seen, len(self._messages)
        resubmit: list[Message] = []
        report: list[Message] = []
        for index, message in enumerate(self._messages):
            delivered = index in self._drained
            if message.sender in (USER, BACKGROUND):
                if index >= start or not delivered:
                    resubmit.append(message)
            elif not delivered:
                report.append(message)
        return resubmit, report

    def peek_undelivered(self) -> list[Message]:
        """What *the user* has sent and the entry agent has not read yet, without consuming it.

        For a stop: the cancelled branch decides whether to say a message was lost before ``close()`` runs in
        the turn's ``finally``, and advancing the cursor here would leave ``close()`` nothing to hand back.
        Filtered to the user's messages because the caller's sentence is "your last message was not delivered".
        """
        return [message for message in self._messages[self._entry_seen :] if message.sender == USER]


#: The running turn's bus, set by ``TurnRunner`` for the turn's duration and None outside one.
#: A contextvar for the reason ``subagent_events`` is one: a spawn's context is copied from the turn
#: that made it, so a worker reaches its own turn's bus with nothing threaded through the spawn.
current_bus: ContextVar[Optional[MessageBus]] = ContextVar("current_bus", default=None)

#: The address of the run currently making a tool call, read by ``toolsets/messaging.py``'s ``send_message`` to
#: say who a message is from. AIMU passes a tool nothing naming its calling run, so this is the only route to
#: that fact.
#:
#: What protects it is ``core/subagents.py``'s ``SubagentReporter.spawned``/``finished``: it clears the var
#: before a spawned run starts and restores it in a ``finally``, for every spawn Kokua builds. Reasserting at
#: round boundaries would not suffice: AIMU awaits a tool call in the calling run's own ``Context`` unless it
#: dispatches several concurrently, so a spawned run's reader would leave its address behind for the next
#: sequential call in the same round, with no drain between them to reassert the caller's.
#:
#: The readers still set it at open and on every drain, which covers a run's first round and any spawn built
#: without an ``observer`` (only tests build one). Elsewhere that is redundant with the bracket, not wrong.
current_address: ContextVar[Optional[str]] = ContextVar("current_address", default=None)


class _ContextSource:
    """An ``Inbox`` source that resolves the running turn's bus when a reader is opened.

    A spec is built once at startup and a bus exists only during a turn, so the spec cannot hold one; AIMU opens
    a reader at the start of each run, which is always inside its turn. A run outside a turn gets a drain that
    returns nothing, which makes this safe to hand to every agent.

    ``entry`` picks the bus's shared entry cursor rather than an independent one. It must be true for the entry
    agent: ``close()`` re-submits from the entry cursor's position, so an entry run on a worker cursor would
    re-run every delivered message as its own turn, breaking invariant 9.
    """

    def __init__(self, entry: bool) -> None:
        self._entry = entry

    def reader(self, agent: Optional[str] = None) -> Callable[[], list[str]]:
        """Open this run's cursor; ``agent``, passed positionally by AIMU's loop, becomes its roster address."""
        bus = current_bus.get()
        if bus is None:
            return lambda: []
        return bus.entry_reader(agent) if self._entry else bus.reader(agent)


#: Handed to the entry agent's runs: the conversation's cursor, one per turn rather than per run, so a message
#: one run delivered (the planning workflow's planner, say) is not re-submitted by the next (its executor).
ENTRY_SOURCE = _ContextSource(entry=True)

#: Handed to every worker whose spec ``core/agents.py`` writes: an independent cursor, so a worker seeing a
#: message is not the conversation seeing it.
#:
#: **Any delivery resets the recipient's round budget, whoever sent it.** AIMU's ``_extend_budget`` fires on
#: every delivery and cannot tell senders apart, because a drain returns only ``list[str]``; carrying the sender
#: across would put addressing inside AIMU's loop. So an agent can extend a worker's autonomous stretch, and a
#: run can extend its own by messaging itself, since neither :func:`matches` nor ``send_message`` excludes the
#: sender.
#:
#: AIMU's cap bounds this: at most ``max_iterations`` extensions, each moving the budget's base to the round the
#: message landed in, so a run sending every round gets about twice its cap and one sending only on its last
#: permitted round up to about ``max_iterations`` times it. ``send_message`` is a declared capability, held by no
#: agent by default.
#:
#: Dropping the sender from ``send_message``'s matches would close only the self route, not two agents
#: messaging each other, which is what the capability is for. Closing the extension itself would take counting
#: deliveries per run, a different mechanism, and would change what a broadcast's receipt names. Not taken.
WORKER_SOURCE = _ContextSource(entry=False)
