"""Human-in-the-loop decisions: tool approval, and whatever a workflow needs to ask.

Both are the same shape -- a turn stops, asks the user something over the channel, and waits; the
serve loop reads the next inbound message and resolves the wait. ``PendingRequest`` is that shape,
once. Tool approval fixes its own vocabulary (y/n) because the core owns it; a workflow's decision
brings its own parser, so no one workflow's reply words live here.

**A workflow decision is single-slot and lock-guarded; tool approvals are keyed.** A decision is
one question a turn asks at a time, so a second asker waits until the first is answered and the slot
cleared, and the serve loop can never resolve the wrong waiter. Approvals cannot work that way:
concurrent tool dispatch puts several gated calls from one round in front of the user at once, and
when they queued behind one slot only the oldest showed a prompt, so a prompt the user had scrolled
past held every call behind it with nothing on screen to answer. ``PendingApprovals`` gives each call
its own id and its own future instead, every prompt is shown as soon as it is ready, and a reply
names the call it answers.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Generic, Optional, TypeVar, Union

from aimu.tools import Denied
from aimu.tools.approval import current_tool_call_id

from kokua.core.approval_log import current_approval_log
from kokua.core.auto_approval import AutoApproval, Outcome, review_call

if TYPE_CHECKING:
    from kokua.core.approval import ApprovalPolicies

logger = logging.getLogger(__name__)

T = TypeVar("T")

_UNSET = object()  # distinguishes "no default given for this ask" from a legitimate default of None

#: What a decision's ``ask`` returns when a conversation switch took the question back rather than the
#: user answering it. Module-private and compared by identity, so no answer a workflow's parser can
#: produce (including None) can be mistaken for it.
_WITHDRAWN = object()

#: Why a gated call in an unattended turn is refused, as the model reads it in the tool result. Without it
#: the model sees only that the call was not approved, which reads like a call worth retrying, and has
#: nothing to put in the report the user reads afterwards. It says the user can do it, not approve it next
#: time: nothing ever approves an unattended call, so that promise would be false on every later run.
UNATTENDED_DENIAL = (
    "this is an unattended turn (a scheduled task), so nobody is here to approve this tool, and it did not "
    "run. Do not retry it. Carry on without it, and say in your report what you would have done with it, "
    "so the user can do it."
)

#: Why a gated call is refused when the turn asking for it belongs to no conversation. No turn path makes
#: one (every turn sets its conversation, invariant 3 in ``core/turns.py``), so this is a defect's symptom
#: rather than a situation the model can act on, and it says only that the call did not run and why.
NO_CONVERSATION_DENIAL = (
    "this tool needs the user's approval, but the turn asking for it belongs to no conversation, so there "
    "is nowhere to ask them, and it did not run. Do not retry it."
)


class PendingRequest(Generic[T]):
    """One outstanding human decision.

    ``default`` is the answer used when the request is abandoned (the asker's parser raised on the
    reply it was given), whichever safe answer the current asker chose. A conversation switch does not
    abandon: it withdraws (:meth:`withdraw`), which hands the asker ``_WITHDRAWN`` so it can decide for
    itself what a question nobody is looking at should become.
    """

    def __init__(self, default: T):
        self._default = default
        self._lock = asyncio.Lock()
        self._future: Optional[asyncio.Future] = None
        self._context: Any = None
        self._parse: Optional[Callable[[str, str], T]] = None
        self._conversation_id: Optional[str] = None

    @property
    def pending(self) -> bool:
        return self._future is not None and not self._future.done()

    @property
    def conversation_id(self) -> Optional[str]:
        """The conversation whose turn asked the outstanding question, None when nothing is pending or the
        asker named none. A reply may only answer a question belonging to the conversation on screen."""
        # Checked rather than relied on: an answered question keeps its asker's slot until that asker
        # resumes, and it is filed under nothing from the moment it is answered.
        return self._conversation_id if self.pending else None

    @property
    def context(self) -> Any:
        """Whatever the asker attached for the resolver to read (the plan text under review)."""
        return self._context

    async def ask(
        self,
        prompt: Callable[[], Awaitable[None]],
        *,
        context: Any = None,
        parse: Optional[Callable[[str, str], T]] = None,
        default: Any = _UNSET,
        retire: Optional[Callable[[], Awaitable[None]]] = None,
        conversation_id: Optional[str] = None,
    ) -> Union[T, object]:  # `object` admits `_WITHDRAWN`, which is no T by construction
        """Send ``prompt`` and wait for the answer, serialized against any other asker.

        ``parse`` turns the user's reply into the answer, and is the asker's rather than this class's:
        a workflow's vocabulary belongs to the workflow. ``default`` (if given) overrides the answer an
        abandoned request resolves with, for this ask only: it is set under the same lock that guards
        the rest of this ask's state and restored in the ``finally``, so an overlapping second asker's
        default can never leak onto the first asker's abandon. The slot is cleared in that same
        ``finally``, so a ``/stop`` that cancels the waiting turn mid-await still leaves no stale
        pending request behind.

        ``retire`` takes back what ``prompt`` put up, and runs once this request is no longer
        outstanding *however* it stopped being outstanding: answered, withdrawn by a switch, abandoned,
        or cancelled with the turn that raised it. It is the asker's too, and it is paired with ``prompt``
        rather than left to the answering paths because there are four of those and every one of them
        leaves the same live question on a page that has no other way to learn it is closed. A front
        end whose prompt is a printed line has nothing to take back and passes none.

        Two details of the pairing matter. Nothing is retired when ``prompt`` itself raised, since
        nothing was put up (``HumanGate.decide`` raises there for a question whose turn left the screen).
        And a ``retire`` that fails is logged rather than raised: it runs in a ``finally``, where an
        exception would replace the answer this call is returning, and a channel that could not be
        told is not a reason to lose a decision the user already made.

        ``conversation_id`` files the question under the conversation whose turn asked it, which is what
        lets a reply be refused when another conversation is on screen. A switch that takes the question
        back calls :meth:`withdraw`, and this returns ``_WITHDRAWN`` as-is for the caller to recognize,
        where :meth:`abandon` would have answered with the default.
        """
        async with self._lock:
            previous_default = self._default
            if default is not _UNSET:
                self._default = default
            self._future = asyncio.get_running_loop().create_future()
            self._context = context
            self._parse = parse
            self._conversation_id = conversation_id
            prompted = False
            try:
                await prompt()
                prompted = True
                return await self._future
            finally:
                self._default = previous_default
                self._future = None
                self._context = None
                self._parse = None
                self._conversation_id = None
                if prompted and retire is not None:
                    try:
                        await retire()
                    except Exception:
                        logger.warning("Could not retire an answered prompt", exc_info=True)

    def resolve(self, value: T) -> bool:
        """Answer the outstanding request. Returns whether there was one to answer."""
        if not self.pending:
            return False
        self._future.set_result(value)
        return True

    def withdraw(self) -> None:
        """Take the outstanding question back without answering it: the asker gets ``_WITHDRAWN``."""
        self.resolve(_WITHDRAWN)

    def parse_reply(self, raw: str, text: str) -> T:
        """The outstanding request's answer for this reply, via the asker's parser (raw text if none)."""
        if self._parse is None:
            return raw
        return self._parse(raw, text)

    def abandon(self) -> None:
        """Resolve with the default answer, if outstanding."""
        self.resolve(self._default)


class PendingApprovals:
    """Every gated tool call waiting on the user, each under its own prompt id.

    No lock, unlike :class:`PendingRequest`: the lock there exists so two askers cannot write one
    slot, and here each asker owns its own future, so there is nothing shared to guard. The map keeps
    insertion order, which is what "the oldest" means for a reply that names no call (a terminal's
    typed "y", or one typed into the web composer).

    Each call is filed under the conversation whose turn raised it, and a reply answers only a call of
    the conversation it was typed in: a call waiting off screen must never be answered by a "y" meant for
    what is on screen. A switch takes a conversation's calls back with :meth:`withdraw`, which resolves
    them with None so the caller can wait and ask again. Nothing here denies a call on the user's
    behalf: a call stops waiting only when it is answered, or when its turn is cancelled.
    """

    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._waiting: dict[int, tuple[Optional[str], asyncio.Future]] = {}

    @property
    def pending(self) -> bool:
        return self.count > 0

    @property
    def count(self) -> int:
        """Calls still waiting on an answer. An answered call stays registered until its asker resumes, and
        is not counted: it is no longer waiting on anyone."""
        return sum(1 for _, future in self._waiting.values() if not future.done())

    async def ask(
        self,
        prompt: Callable[[int], Awaitable[None]],
        *,
        conversation_id: Optional[str],
        retire: Optional[Callable[[int], Awaitable[None]]] = None,
    ) -> Optional[bool]:
        """Show ``prompt`` for a fresh id and wait for that call's answer.

        The answer is None when :meth:`withdraw` took the call back for a switch rather than the user
        deciding; the caller waits for its conversation to be viewed again and asks anew.

        The future is registered before ``prompt`` runs, so a reply arriving the instant the prompt is
        drawn already has something to resolve. ``retire`` takes the prompt back once the call stops
        waiting, however it stopped, and is skipped when ``prompt`` itself raised (nothing was put up).
        A failing ``retire`` is logged rather than raised: it runs in a ``finally``, where an exception
        would replace the answer the user already gave.
        """
        prompt_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._waiting[prompt_id] = (conversation_id, future)
        prompted = False
        try:
            await prompt(prompt_id)
            prompted = True
            return await future
        finally:
            self._waiting.pop(prompt_id, None)
            if prompted and retire is not None:
                try:
                    await retire(prompt_id)
                except Exception:
                    logger.warning("Could not retire an answered approval prompt", exc_info=True)

    def waiting_conversations(self) -> set[str]:
        """The conversations holding at least one unanswered call (a call filed under no conversation is not named)."""
        return {
            conversation_id
            for conversation_id, future in self._waiting.values()
            if conversation_id is not None and not future.done()
        }

    def withdraw(self, conversation_id: Optional[str]) -> None:
        """Resolve every unanswered call of ``conversation_id`` with None, so its callers wait and ask again."""
        for filed_under, future in self._waiting.values():
            if filed_under == conversation_id and not future.done():
                future.set_result(None)

    def resolve(self, allowed: bool, prompt_id: Optional[int] = None, *, conversation_id: Optional[str]) -> bool:
        """Answer call ``prompt_id``, or the oldest unanswered call when None, of ``conversation_id`` only.

        Returns whether one was answered. A call filed under another conversation is never answered, even
        when ``prompt_id`` names it.

        "Unanswered" rather than "first in the map": an answered call stays registered until its asker
        resumes, so two quick typed replies would otherwise both land on the first call, and the second
        would fall through to the serve loop and start a turn saying "y".
        """
        if prompt_id is None:
            prompt_id = next(
                (
                    key
                    for key, (filed_under, future) in self._waiting.items()
                    if filed_under == conversation_id and not future.done()
                ),
                None,
            )
        filed_under, future = self._waiting.get(prompt_id, (None, None))
        if future is None or future.done() or filed_under != conversation_id:
            return False
        future.set_result(allowed)
        return True


class _SwitchedAway(Exception):
    """The viewed conversation moved on before a question could be put up.

    Flow control, not a failure: ``approve`` catches it and goes back to waiting for its conversation,
    and ``decide`` does the same. It travels as an exception because the prompt callable is where the
    question has to be asked one last time: for a decision, the only code ``PendingRequest.ask`` runs
    while holding the lock that orders the askers; for an approval, the first code
    ``PendingApprovals.ask`` runs once the call is registered for ``HumanGate.leave`` to reach.
    """


class DecisionWaiting(Exception):
    """A settings save refused because an approval or a workflow decision is waiting on the user.

    The save drains every turn in flight, and a turn waiting on the user does not finish until they
    answer, so the save would wait on that answer while the click giving it queued behind the save on
    the same socket. Refused before the hold is taken, as ``LifecyclePending`` is. ``titles`` names the
    conversation each wait is in, oldest first, so the reply can say where the answer is wanted.

    A snapshot of what waits at the moment of the save: a call still under review, or a turn that
    reaches a gate during the drain, can still make a save wait (saxman/kokua#61 is the fix that
    removes the drain instead).
    """

    def __init__(self, titles: list[str]):
        self.titles = titles
        super().__init__(f"waiting for an answer in {', '.join(repr(title) for title in titles)}")


class HumanGate:
    """The assistant's two human-decision points, and how a channel reply routes to them."""

    def __init__(
        self,
        ui,
        *,
        active_id: Callable[[], str],
        is_proactive: Callable[[], bool],
        turn_conversation: Callable[[], Optional[str]],
        toolset_of: Callable[[Optional[str], str], Optional[str]] = lambda agent, tool: None,
        title_of: Callable[[Optional[str]], Optional[str]] = lambda conversation: None,
        asks_because: Optional[Callable[[str, str, dict], Awaitable[Optional[str]]]] = None,
    ):
        self._ui = ui
        self._active_id = active_id
        self._is_proactive = is_proactive
        self._turn_conversation = turn_conversation
        # Names the toolset a gated call came from, so a prompt asks about `toolset.tool`: the name the
        # `confirm` or `review` entry that gated it was written in.
        self._toolset_of = toolset_of
        # Why a gated call has to ask, None when its toolset lets this one run, "" when the toolset has no rule.
        self._asks_because = asks_because
        # A conversation's title, or None when there is none to give, for the off-screen cards: a channel
        # with no card surface prints only an alert's text (``ChannelUI.alert``), so the text itself has to
        # say which conversation is waiting. Read as each card is raised, so a title generated meanwhile
        # is the one shown.
        self._title_of = title_of
        # Every agent's resolved approval policy, assigned once every agent has been wired
        # (core.approval.resolve_approval_policies, called from Assistant.start). None until then,
        # deliberately, rather than an empty set: this gate is built in the composition root's __init__
        # because wiring needs `approve` to hand to each agent, while the vocabulary a config entry
        # resolves against does not exist until that wiring finishes. An empty default would make the
        # window between the two read as "nothing is gated", which is the exact silent failure the
        # startup check exists to prevent, so `approve` raises in it instead. The window is wider than
        # it looks: boot's remote half runs in `start`, so it spans every MCP handshake.
        self.policies: Optional[ApprovalPolicies] = None
        # The gate [security.auto_approval] resolves to, or None when it is off, assigned from the same
        # place and at the same point as `policies` above (core.auto_approval.resolve_auto_approval,
        # called from Assistant.start). Unlike that one, None is a real answer here rather than a
        # not-yet-wired sentinel: the feature ships off, and `policies is None` already refuses every
        # call made before wiring finishes, so one sentinel covers both.
        self.auto_approval: Optional[AutoApproval] = None
        self.approval = PendingApprovals()
        # One slot for whatever the running workflow asks, single-slot and lock-guarded: a second asker
        # waits until the first is answered, so the serve loop can never resolve the wrong waiter. Unlike
        # approvals, one turn never raises two of these at once.
        self.decision: PendingRequest[Any] = PendingRequest(default=None)
        # Every approval and decision past its review and not yet answered, under a key from
        # `self._keys`, naming its conversation. Insertion order is age, which is what "oldest first"
        # means to `waiting_conversations`. The same key names a call's alert cards, so a card stays
        # in one group however many times its call goes back to waiting.
        self._keys = itertools.count(1)
        self._waiting: dict[int, Optional[str]] = {}
        # What a call waiting for its conversation to be shown sleeps on: `show_waiting` pops and sets
        # it, and the next waiter makes a fresh one.
        self._shown_events: dict[str, asyncio.Event] = {}
        # How many times `show_waiting` has run for each conversation, and the count `leave` last saw.
        # The event alone would lose a wakeup: a waiter has to know whether a show already happened
        # between the moment it needed one and the moment it got around to waiting, and a count read
        # beside the event answers that where an event that was already popped cannot. The pair is also
        # what `_shown` reads: a conversation left since its last show is not shown yet.
        self._shows: dict[str, int] = {}
        self._left_at: dict[str, int] = {}
        # The off-screen alert cards this gate has up, per conversation, so `show_waiting` can take down
        # every one of them when the user arrives. A group is filed once its card is raised and removed
        # by whichever retires it, so a card is retired exactly once.
        self._alert_groups: dict[str, set[str]] = {}

    def leave(self, conversation_id: Optional[str]) -> None:
        """Take the prompts of the conversation being left back down; its calls go back to waiting.

        Called before the view moves off ``conversation_id``. Its turn keeps running in the background
        (switching does not cancel it), and its gated calls keep waiting for the user rather than being
        answered for them: each prompt is retired, and each call waits until :meth:`show_waiting` says
        the conversation has been drawn again, then asks under a fresh prompt id, so a click on the old
        prompt answers nothing. A workflow decision filed under it is withdrawn too.
        """
        if conversation_id is not None:
            self._left_at[conversation_id] = self._shows.get(conversation_id, 0)
        self.approval.withdraw(conversation_id)
        if self.decision.pending and self.decision.conversation_id == conversation_id:
            self.decision.withdraw()

    async def show_waiting(self, conversation_id: str) -> None:
        """Say that ``conversation_id`` is now drawn for the user, so whatever waits on them there asks.

        A front end calls this after it repaints the conversation, not as the switch begins: a prompt
        drawn before the repaint would be wiped by it. Every waiting call of the conversation then
        prompts, and every off-screen card this gate raised for it is retired, since the user is now
        where those cards pointed. Idempotent: a call already prompted is not prompted again.

        The cards are retired before the waiters wake, so a waiter that finds itself off screen again
        and re-raises its card under the same group cannot have that new card taken down by this call.

        Does nothing unless ``conversation_id`` is still the one in view. The front end names the
        conversation it repainted rather than this reading whatever is active, because a concurrent move
        (an opening's select, a typed ``/switch``) can land between the repaint and this call: counted
        then, the show would mark a conversation drawn that the user has already left again, so its
        card would come down with the user elsewhere, and on their next visit it would read as shown
        before that visit's repaint, which would wipe the prompts it let through.
        """
        if conversation_id != self._active_id():
            return
        self._shows[conversation_id] = self._shows.get(conversation_id, 0) + 1
        event = self._shown_events.pop(conversation_id, None)
        groups = self._alert_groups.pop(conversation_id, set())
        try:
            for group in sorted(groups):
                await self._retire_alert_quietly(group)
        finally:
            if event is not None:
                event.set()

    async def forget(self, conversation_id: str) -> None:
        """Drop what this gate keeps for a deleted conversation, and take down its cards still up.

        Called once every turn on the conversation (displaced ones included) has been cancelled and has
        settled, so none of its calls is still waiting. What can remain is an off-screen auto-approval card, which only
        :meth:`show_waiting` retires and which a deleted conversation will never get, so its Open control
        would point at nothing; and the show and leave counts, which would otherwise accumulate one entry
        per conversation for the life of the process.
        """
        self._shows.pop(conversation_id, None)
        self._left_at.pop(conversation_id, None)
        self._shown_events.pop(conversation_id, None)
        for group in sorted(self._alert_groups.pop(conversation_id, set())):
            await self._retire_alert_quietly(group)

    def waiting_conversations(self) -> list[str]:
        """The conversations with an approval or decision waiting on the user, prompted or not, oldest first.

        A call under review is not listed: it is waiting on the reviewer, and may never reach the user.
        """
        return list(dict.fromkeys(conversation for conversation in self._waiting.values() if conversation is not None))

    async def approve(self, agent: str, name: str, arguments: dict) -> Union[bool, Denied]:
        """Tool-approval gate run before each tool call (published to the model client per run).

        ``agent`` is the name the calling agent was wired with (``Assistant._gate_for`` binds it), so the
        call is judged by that agent's own policy. Ungated tools pass, and what is gated is that
        policy's ``gated`` set: the tool names startup resolved its ``confirm`` and ``review`` entries
        to, not the config entries themselves, which name a toolset each.

        A proactive/scheduled turn always denies a gated tool: it is unattended, so nobody will ever
        come to confirm it, and a firing that fell back to the viewed conversation would otherwise look
        foreground (its turn conversation equals the viewed one) and wrongly prompt. That denial is a
        ``Denied`` carrying :data:`UNATTENDED_DENIAL`, which AIMU writes into the tool result, so the
        model learns why rather than only that; it is falsy like ``False``.

        **A reactive turn's gated call waits for the user, and is never denied on their behalf.**
        Approving a call means reading it, so it is only asked where it can be read: a call whose
        conversation is not on screen raises a card saying it is waiting (one card per call, in a group
        of its own, so a second call's card supersedes nothing) and sleeps until :meth:`show_waiting`
        says that conversation has been drawn, then prompts there. A switch away from a prompt already
        up reaches it through :meth:`leave`, which takes the prompt back, and the call waits again. "On
        screen" is :meth:`_shown`, the same question for every call and every card: a conversation the
        user left counts as shown again only once ``show_waiting`` has run for it, not as soon as it is
        back in view, since the front end repaints after a switch and anything sent before the repaint
        is wiped by it. That holds for a withdrawn call, for one whose review ends inside that window,
        and for a fresh call arriving in it. A call stops waiting without the user only when its turn is
        cancelled (``/stop``, deleting the conversation, shutdown), and its card comes down then too.

        Waiting needs a conversation to wait for, so a reactive call whose turn names none is denied
        with :data:`NO_CONVERSATION_DENIAL` instead, before any review, and a warning is logged. No turn
        path produces one (every turn sets its conversation, invariant 3 in ``core/turns.py``), but were
        one to, nothing would ever show "no conversation": the call would wait forever behind a card with
        no Open control, invisible to ``waiting_conversations`` and so to the settings refusal, holding a
        reload's drain. Failing closed is what the gate did for it before calls waited at all. Nothing is
        recorded for it: a decision record is replayed in its conversation, and this call has none, so
        the warning in ``kokua.log`` is where it can be found.

        "On screen" is asked again as the call is registered to wait (the prompt callable, the first
        code ``PendingApprovals.ask`` runs once the call is registered), because every await between
        the loop's own check and that registration is one a switch can land in, and a switch there
        reaches no registered call for ``leave`` to withdraw. After the registration, ``leave`` reaches
        it. Every waiting call is prompted as soon as it can be and answered on its own
        (``PendingApprovals``), so a gated call never waits behind another call's prompt.

        A gated tool in the agent's ``review`` list is reviewed first (when ``[security.auto_approval]``
        is on), whether or not its conversation is on screen: the reviewer answers in the user's place,
        and it needs nobody watching to do that. Only a reactive turn gets here, by two independent
        guarantees: the unattended denial above runs first, and a reactive turn is the only path that
        opens a review context, so a call in an unattended turn reaching ``review_call`` would fail
        closed anyway. An approval returns True once it is reported, because an auto-approval nobody saw
        is a decision made on the user's behalf in silence: a live card if the conversation is on
        screen, otherwise an alert card carrying the model and reason that stays up until the user
        opens the conversation. A review can only remove the prompt, never the capability: anything it
        withholds, and every way it can fail, arrives at the prompt this method would have shown, and
        its escalation card is shown just before that prompt, once the conversation is on screen, so
        the two read together as they would have if the user had never left. The one exception is an
        escalation made while the conversation was not shown, on a channel that replays recorded
        decisions (``ChannelUI.replays_decisions``): the record reached the turn's catch-up as the review
        returned, so the repaint that has to come before the prompt already draws it beside the call,
        and a live card would say it twice.

        Every decision about a gated call is recorded under the call's id (``core/approval_log.py``) so
        replay can say it beside the call: the unattended denial, a reviewer's approval or escalation,
        the user's answer, and a cancellation while the call was undecided (``stopped``, recorded before
        the cancellation propagates). An ungated call records nothing, since nothing was decided, and neither does
        a gated one its toolset lets run (``Toolset.asks_because``), which is settled before anything above.
        """
        # Read once, before anything awaits, so every record below files under the id AIMU set for this
        # call, whatever a review or a wait leaves in the context by the time it ends.
        call_id = current_tool_call_id.get()
        if self.policies is None:
            raise RuntimeError(
                "the tool-approval gate was asked about a call before startup resolved "
                f"the approval policies, so it cannot say whether {name!r} is gated. Nothing may run "
                "a tool before Assistant.start has finished wiring."
            )
        policy = self.policies.for_agent(agent)
        if name not in policy.gated:
            return True
        reason = await self._reason_to_ask(agent, name, arguments)
        if reason is None:
            return True
        # What the prompt shows: the reason names where a path leads, which the argument alone may hide.
        shown = {**arguments, "asks because": reason} if reason else arguments
        conversation = self._turn_conversation()
        label = self._label(agent, name)

        async def record(by: str, outcome: str, reviewed: Optional[Outcome] = None) -> bool:
            return await self._record_decision(
                call_id,
                conversation,
                by=by,
                outcome=outcome,
                agent=agent,
                name=name,
                label=label,
                arguments=arguments,
                reviewed=reviewed,
            )

        if self._is_proactive():
            await record("unattended", "denied")
            return Denied(f"{UNATTENDED_DENIAL} It would have asked because {reason}." if reason else UNATTENDED_DENIAL)
        if conversation is None:
            logger.warning("Denied %s: its turn belongs to no conversation, so there is nowhere to ask", label)
            return Denied(NO_CONVERSATION_DENIAL)
        key = next(self._keys)
        try:
            escalation: Optional[Outcome] = None
            if self.auto_approval is not None and name in policy.review:
                # No `try`: `review_call` turns every failure into an outcome that escalates, so the wait
                # below is the only thing a failed review can reach.
                outcome = await review_call(self.auto_approval, tool=name, arguments=arguments)
                # Recorded as the review returns rather than when its card is shown, which for an
                # escalation can be much later, after a switch that a deferred record would not survive.
                if outcome.approved:
                    await record("reviewer", "allowed", outcome)
                    await self._report_auto_approval(
                        outcome, label, arguments, agent=agent, conversation=conversation, key=key
                    )
                    return True
                unseen = not self._shown(conversation)
                recorded = await record("reviewer", "escalated", outcome)
                # Off screen, a replaying channel's repaint draws the recorded escalation beside the call
                # before the prompt can be asked, so the live card is kept only where nothing redraws it.
                if not (unseen and recorded and self._ui.replays_decisions):
                    escalation = outcome

            async def prompt(prompt_id: int) -> None:
                if not self._shown(conversation):
                    raise _SwitchedAway
                await self._ui.ask_approval(
                    label, shown, agent=agent, conversation_id=conversation, prompt_id=prompt_id
                )

            waiting = f"{conversation}:waiting:{key}"
            self._waiting[key] = conversation
            try:
                while True:
                    await self._wait_until_shown(
                        conversation, waiting, self._waiting_text(conversation, f"approve {label}")
                    )
                    await self._retire_alert(conversation, waiting)
                    if escalation is not None:
                        reviewed, escalation = escalation, None
                        await self._ui.show_auto_approval(
                            label,
                            arguments,
                            approved=False,
                            reason=reviewed.reason,
                            model=reviewed.model,
                            conversation_id=conversation,
                            agent=agent,
                        )
                    try:
                        answer = await self.approval.ask(
                            prompt, conversation_id=conversation, retire=self._ui.retire_prompt
                        )
                    except _SwitchedAway:
                        continue
                    if answer is not None:
                        await record("user", "allowed" if answer else "denied")
                        return answer
            finally:
                del self._waiting[key]
                await self._retire_alert(conversation, waiting)
        except asyncio.CancelledError:
            # The turn was stopped (or its conversation deleted, or the process shut down) with this call
            # undecided, which is the one way a call ends without the user. The call does not run.
            await record("stopped", "denied")
            raise

    async def _reason_to_ask(self, agent: str, name: str, arguments: dict) -> Optional[str]:
        """Why this gated call asks, or None to let it run. A rule that fails leaves the call gated."""
        if self._asks_because is None:
            return ""
        try:
            return await self._asks_because(agent, name, arguments)
        except Exception:
            logger.warning("Could not tell whether %s has to ask, so it asks.", name, exc_info=True)
            return ""

    def _label(self, agent: str, name: str) -> str:
        """``name`` as the prompt shows it: ``toolset.tool``, or bare when no toolset is known."""
        toolset = self._toolset_of(agent, name)
        return f"{toolset}.{name}" if toolset else name

    async def _record_decision(
        self,
        call_id: Optional[str],
        conversation: Optional[str],
        *,
        by: str,
        outcome: str,
        agent: str,
        name: str,
        label: str,
        arguments: dict,
        reviewed: Optional[Outcome] = None,
    ) -> bool:
        """File one decision in the running turn's log, and hand it to the channel's catch-up record.

        Logged first and synchronously, so a cancellation landing in the channel call cannot lose the
        record the store will keep. The channel's copy carries the call id, which is what joins it to its
        call's card (the catch-up record keeps items in arrival order, so two calls of one round decided
        in turn sit after both cards), and the call's name and arguments, which the log leaves out,
        because a turn still running has no stored call yet for a switch-in to read them from. No log (a
        gate asked outside any turn) records nothing.

        Returns whether the channel's catch-up record took it, which is what lets ``approve`` leave an
        off-screen escalation to the repaint rather than draw it live as well.
        """
        log = current_approval_log.get()
        if log is None:
            return False
        event = log.record(
            call_id,
            by=by,
            outcome=outcome,
            agent=agent,
            tool=label,
            model=reviewed.model if reviewed is not None else None,
            reason=reviewed.reason if reviewed is not None else None,
        )
        if event is None:
            return False
        return await self._ui.note_decision(
            conversation,
            {"type": "approval_record", **event, "call_id": call_id, "name": name, "arguments": arguments},
        )

    async def _report_auto_approval(
        self, outcome: Outcome, label: str, arguments: dict, *, agent: str, conversation: Optional[str], key: int
    ) -> None:
        """Report a reviewer's approval where the user will see it: live beside the call when its
        conversation is on screen, otherwise as a card that stays up until they open it.

        The card rather than the live frame off screen because the live frame lands on a transcript
        nobody is reading (or, in view but not yet repainted, one the repaint wipes), and the history
        the user returns to does not carry it.
        """
        if self._shown(conversation):
            await self._ui.show_auto_approval(
                label,
                arguments,
                approved=True,
                reason=outcome.reason,
                model=outcome.model,
                conversation_id=conversation,
                agent=agent,
            )
            return
        title = self._title_of(conversation)
        if title is None:
            text = f"While you were elsewhere, {outcome.model} approved {label}"
        else:
            text = f"While you were in another conversation, {outcome.model} approved {label} in {title!r}"
        await self._raise_alert(
            conversation, f"{conversation}:auto:{key}", f"{text}: {outcome.reason}" if outcome.reason else text
        )

    def _waiting_text(self, conversation: Optional[str], what: str) -> str:
        """The off-screen card for a call or question waiting on the user; ``what`` completes "waiting for
        you to ...". Names the conversation in words when it has a title, since the terminal prints only this."""
        title = self._title_of(conversation)
        if title is None:
            return f"A turn you switched away from is waiting for you to {what}. Open the conversation to answer it."
        return f"A turn in {title!r} is waiting for you to {what}. Open it to answer."

    def _shown(self, conversation: Optional[str]) -> bool:
        """Whether ``conversation`` is drawn for the user, so a prompt or card sent for it now will be read.

        In view is not enough once the user has left it: after a switch back the front end repaints, and
        anything sent before that repaint is wiped by it, so a conversation that was left counts as shown
        again only once :meth:`show_waiting` has run for it since. One never left (the user stayed where
        the turn runs) is shown whenever it is in view, with no ``show_waiting`` needed.
        """
        if conversation != self._active_id():
            return False
        return self._left_at.get(conversation, -1) < self._shows.get(conversation, 0)

    async def _wait_until_shown(self, conversation: Optional[str], group: str, text: str) -> None:
        """Sleep until ``conversation`` is :meth:`_shown`, with a card in ``group`` while the user is elsewhere.

        Shared by a gated call and a workflow decision, so both wait by one rule. The card is raised
        once per ``group`` (through :meth:`_raise_alert`, so ``show_waiting`` retires it) and only when
        the user is elsewhere: a conversation in view that is waiting for its repaint has nowhere else
        to point them. The caller retires the card once it has what it waited for.
        """
        while not self._shown(conversation):
            shows = self._shows.get(conversation, 0)
            if conversation != self._active_id() and group not in self._alert_groups.get(conversation, ()):
                await self._raise_alert(conversation, group, text)
            # Re-read after the card's await: a show landing inside it has already popped the
            # event this would otherwise wait on.
            if self._shows.get(conversation, 0) == shows:
                await self._shown_event(conversation).wait()

    def _shown_event(self, conversation: Optional[str]) -> asyncio.Event:
        return self._shown_events.setdefault(conversation, asyncio.Event())

    async def _raise_alert(self, conversation: Optional[str], group: str, text: str) -> None:
        """Raise an off-screen card for ``conversation``, filed so ``show_waiting`` can take it down.

        Filed once the send returns (or is interrupted) rather than before it: a ``show_waiting`` landing
        while the card is on its way would otherwise retire it before it arrived, and the card would then
        stand with nothing left to take it down.
        """
        try:
            await self._ui.alert(text, conversation_id=conversation, group=group)
        finally:
            self._alert_groups.setdefault(conversation, set()).add(group)

    async def _retire_alert(self, conversation: Optional[str], group: str) -> None:
        """Take down ``group`` if this gate still has it up; a card ``show_waiting`` retired is left alone."""
        groups = self._alert_groups.get(conversation)
        if groups is None or group not in groups:
            return
        groups.discard(group)
        if not groups:
            del self._alert_groups[conversation]
        await self._retire_alert_quietly(group)

    async def _retire_alert_quietly(self, group: str) -> None:
        # Logged rather than raised: this runs in `approve`'s `finally`, where an exception would replace
        # the answer the user gave, and a channel that could not be told is no reason to lose it.
        try:
            await self._ui.retire_alert(group)
        except Exception:
            logger.warning("Could not retire the alert card %r", group, exc_info=True)

    async def decide(
        self,
        prompt: Callable[[], Awaitable[None]],
        parse: Callable[[str, str], Any],
        *,
        default: Any = None,
        context: Any = None,
        about: str = "something",
    ) -> Any:
        """Ask the user something on a workflow's behalf and wait for the answer.

        ``default`` is the answer used when the workflow's parser raises on the user's reply
        (``PendingRequest.abandon``), and never for a switch: a question the user left waits for them.
        It is passed per call rather than fixed at construction because it is the workflow's safe
        answer, not the core's: "reject" for a plan review, but a different word for the next workflow
        along.

        **A question is only put to someone who is there to answer it**, which is the rule ``approve``
        follows, by the same machinery. A turn the user switched away from does not take its safe answer:
        it raises one card for the conversation (:meth:`_raise_alert`, so ``show_waiting`` retires it)
        and waits until the conversation is shown, then asks. A switch away from a question already up
        reaches it through :meth:`leave`, which withdraws it, and it waits again. Only an unattended turn
        takes ``default`` without asking, since nobody will ever come to answer and the firing would be
        held open until the process restarted. No path reaches here from an unattended turn today, since
        ``_unattended_body`` calls ``agent.run`` rather than dispatching a workflow; the check is here
        because it is the same rule, and because the failure it would prevent has no other recovery.
        A turn naming no conversation takes ``default`` too, with a warning logged, as ``approve`` denies
        its call: there is no conversation to wait for, so nothing would ever show the question.

        ``about`` is how the card names the question, and it belongs to the asker for the reason
        ``parse`` does: only the workflow knows what it was asking. The default is deliberately
        vague, since a workflow that says nothing leaves the core nothing true to say.

        The retirement is the core's, though, and it is the same one an approval gets: what the page
        has to be told is that the question is closed, which is true of every prompt this class puts
        up and says nothing about whose vocabulary asked it.
        """
        if self._is_proactive():
            return default
        turn_conversation = self._turn_conversation()
        if turn_conversation is None:
            logger.warning("Answered %s with its default: its turn belongs to no conversation", about)
            return default
        group = f"{turn_conversation}:decision"

        async def prompt_if_shown() -> None:
            # Asked again under the lock that orders the askers, as `approve` does and for the same
            # reason: the wait above is as old as the lock's queue. A workflow is a plugin seam and a
            # plugin's is arbitrary code, so two questions asked concurrently is a shape this class has
            # to answer for.
            if not self._shown(turn_conversation):
                raise _SwitchedAway
            await prompt()

        key = next(self._keys)
        self._waiting[key] = turn_conversation
        try:
            while True:
                # One card per conversation, not per question: a workflow that asks repeatedly should
                # supersede its own card rather than stack one per attempt, and unlike a tool call there
                # is no name here to tell two questions apart. Waiting happens before the slot is
                # taken, so a question nobody can see never holds it against another conversation's.
                await self._wait_until_shown(
                    turn_conversation, group, self._waiting_text(turn_conversation, f"answer {about}")
                )
                await self._retire_alert(turn_conversation, group)
                try:
                    answer = await self.decision.ask(
                        prompt_if_shown,
                        context=context,
                        parse=parse,
                        default=default,
                        retire=self._ui.retire_prompt,
                        conversation_id=turn_conversation,
                    )
                except _SwitchedAway:
                    continue
                if answer is not _WITHDRAWN:  # `leave` takes the question back, and it waits again
                    return answer
        finally:
            del self._waiting[key]
            await self._retire_alert(turn_conversation, group)

    def resolve_reply(self, raw: str, text: str, *, approval_id: Optional[int] = None) -> bool:
        """Route an inbound message to whichever request is outstanding. Returns whether it was consumed.

        ``text`` is the lowercased, stripped form; ``raw`` preserves the user's casing, which an edited
        plan needs. Approval takes precedence: the two are never outstanding at once in practice, and
        checking in a fixed order keeps that assumption from mattering.

        ``approval_id`` is the prompt a control reply names (the web page's Allow and Deny send one).
        Such a reply is always consumed, even when its call is no longer waiting: it was a click on a
        prompt that closed meanwhile, and read as an ordinary message it would start a turn saying
        "y". A reply naming no call answers the oldest one still waiting in the active conversation,
        which is what a typed "y" means in a terminal; a call waiting in another conversation is never
        answered by it. A decision is answered the same way: only when filed under the active
        conversation, otherwise the message falls through to the serve loop. One filed under no
        conversation is not answered from any: ``decide`` never files one there (it answers its default
        instead), so such a decision was never put to whoever is on screen, and treating it as everyone's
        would let any conversation answer it.

        A decision's parser is the asker's code, not the core's, so it can raise on a reply it did not
        expect (a plugin workflow's parser is by design arbitrary). Left unguarded that would propagate
        out of the serve loop and take the whole assistant down over one bad reply; caught here, the
        request is abandoned (answered with its own default) and the loop keeps serving.
        """
        active = self._active_id()
        if approval_id is not None:
            self.approval.resolve(text in ("y", "yes"), approval_id, conversation_id=active)
            return True
        if self.approval.resolve(text in ("y", "yes"), conversation_id=active):
            return True
        if self.decision.pending and self.decision.conversation_id == active:
            try:
                answer = self.decision.parse_reply(raw, text)
            except Exception:
                logger.warning("Workflow decision parser failed; answering with its default", exc_info=True)
                self.decision.abandon()
                return True
            return self.decision.resolve(answer)
        return False
