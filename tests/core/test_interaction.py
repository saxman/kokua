"""The human-decision slot: one pending request, whatever vocabulary the asker brings."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from aimu.tools import Denied
from aimu.tools.approval import current_tool_call_id

from kokua.config.schema import AssistantConfig, ReviewerConfig
from kokua.core.approval import DEFAULT_POLICY, ApprovalPolicies, ApprovalPolicy
from kokua.core.approval_log import ApprovalLog, current_approval_log
from kokua.core.auto_approval import AutoApproval, Outcome, Review, ReviewContext, current_review_context
from kokua.core.interaction import (
    NO_CONVERSATION_DENIAL,
    UNATTENDED_DENIAL,
    HumanGate,
    PendingApprovals,
    PendingRequest,
    _WITHDRAWN,
)


async def _noop() -> None:
    pass


async def test_ask_returns_the_routed_answer():
    request: PendingRequest[bool] = PendingRequest(default=False)
    asking = asyncio.create_task(request.ask(_noop))
    await asyncio.sleep(0)
    assert request.pending
    assert request.resolve(True) is True
    assert await asking is True
    assert not request.pending  # the slot is cleared for the next asker


def test_resolve_without_an_outstanding_request_is_a_no_op():
    request: PendingRequest[bool] = PendingRequest(default=False)
    assert request.resolve(True) is False


async def test_abandon_answers_with_the_default():
    request: PendingRequest[str] = PendingRequest(default="rejected")
    asking = asyncio.create_task(request.ask(_noop))
    await asyncio.sleep(0)
    request.abandon()
    assert await asking == "rejected"


async def test_context_rides_along_and_is_cleared():
    request: PendingRequest[str] = PendingRequest(default="")
    asking = asyncio.create_task(request.ask(_noop, context="the plan under review"))
    await asyncio.sleep(0)
    assert request.context == "the plan under review"
    request.resolve(request.context)
    assert await asking == "the plan under review"
    assert request.context is None


async def test_cancelling_the_waiter_leaves_no_stale_slot():
    """A `/stop` cancels the turn mid-await; the next asker must find a clean slot."""
    request: PendingRequest[bool] = PendingRequest(default=False)
    asking = asyncio.create_task(request.ask(_noop))
    await asyncio.sleep(0)
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    assert not request.pending

    again = asyncio.create_task(request.ask(_noop))
    await asyncio.sleep(0)
    assert request.resolve(True) is True
    assert await again is True


async def test_concurrent_askers_are_serialized_and_neither_slot_is_clobbered():
    """The regression this class exists for.

    Two concurrent turns (or two concurrent gated tool calls in one turn) both ask. Without the
    lock, the second overwrites the slot the first is waiting on: the first hangs forever and the
    resolver's answer lands on the wrong request. With it, the second asker does not even create its
    future until the first has been answered and the slot cleared.

    The plan-review slot lacked this guard until PendingRequest unified the two; only the approval
    slot had it.
    """
    request: PendingRequest[str] = PendingRequest(default="")
    answered: list[str] = []

    async def ask(tag: str) -> None:
        async def prompt() -> None:
            # Yield so the two askers interleave at exactly the point the bug needed.
            await asyncio.sleep(0)
            assert request.context == tag  # the slot in play is this asker's own
            request.resolve(tag)

        answered.append(await request.ask(prompt, context=tag))

    await asyncio.wait_for(asyncio.gather(ask("a"), ask("b")), timeout=2.0)
    assert sorted(answered) == ["a", "b"]  # each asker got its own answer, not the other's


async def test_a_second_askers_default_does_not_leak_onto_the_first():
    """The race `default` is set and restored under the lock to prevent.

    A starts an ask with its own default and is still inside its prompt (holding the lock) when B's
    ask is created and blocks acquiring that same lock. If B's default took effect as soon as `ask` is
    called, rather than once B actually holds the slot, an abandon at this point would answer A's
    waiter with B's safe answer instead of A's own, and an abandon (a parser that raised on A's reply)
    can land on any overlap, not just a contrived one.
    """
    request: PendingRequest[str] = PendingRequest(default="unset")
    a_is_prompting = asyncio.Event()
    release_a = asyncio.Event()

    async def prompt_a() -> None:
        a_is_prompting.set()
        await release_a.wait()

    a = asyncio.create_task(request.ask(prompt_a, default="a-default"))
    await a_is_prompting.wait()
    assert request.pending

    b = asyncio.create_task(request.ask(_noop, default="b-default"))
    await asyncio.sleep(0)  # B blocks acquiring the lock; it must not touch `_default` yet

    request.abandon()  # only A's request occupies the slot right now
    release_a.set()
    assert await a == "a-default"  # not "b-default"

    await asyncio.sleep(0)  # let B acquire the now-free lock and register its own future
    assert request.pending
    request.abandon()
    assert await b == "b-default"


# --- retiring a prompt whose question has closed -------------------------------------------------


async def test_every_way_an_ask_ends_retires_its_prompt():
    """Four ways out, one rule: the controls a prompt put up stop being usable when it stops waiting.

    A page cannot work this out for itself. It knows about the one ending it caused (a click on its
    own buttons) and about none of the other three, and a button that outlives its question sends a
    reply nothing is waiting for, which the serve loop can only read as an ordinary message.
    """
    retired: list[str] = []

    def request() -> PendingRequest[str]:
        return PendingRequest(default="abandoned")

    async def retire() -> None:
        retired.append("retired")

    answered = request()
    task = asyncio.create_task(answered.ask(_noop, retire=retire))
    await asyncio.sleep(0)
    answered.resolve("yes")
    assert await task == "yes"
    assert retired == ["retired"]  # answered here

    typed = request()
    task = asyncio.create_task(typed.ask(_noop, retire=retire))
    await asyncio.sleep(0)
    typed.resolve(typed.parse_reply("y", "y"))
    assert await task == "y"
    assert len(retired) == 2  # answered by a reply the serve loop routed

    abandoned = request()
    task = asyncio.create_task(abandoned.ask(_noop, retire=retire))
    await asyncio.sleep(0)
    abandoned.abandon()
    assert await task == "abandoned"
    assert len(retired) == 3  # the user switched conversations

    cancelled = request()
    task = asyncio.create_task(cancelled.ask(_noop, retire=retire))
    await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert len(retired) == 4  # /stop took the turn the question belonged to


async def test_a_prompt_that_was_never_sent_retires_nothing():
    """Nothing was put up, so there is nothing to take back. `HumanGate.approve` takes this path for a
    call whose turn left the screen while it waited its turn for the slot."""
    retired: list[str] = []

    async def retire() -> None:
        retired.append("retired")

    async def prompt() -> None:
        raise RuntimeError("the asker changed its mind")

    request: PendingRequest[str] = PendingRequest(default="abandoned")
    with pytest.raises(RuntimeError):
        await request.ask(prompt, retire=retire)
    assert retired == []


async def test_a_channel_that_cannot_be_told_does_not_lose_the_answer():
    """The retirement runs in the `finally` that returns the answer, so a raising one would replace
    it. A front end that could not be told is not a reason to drop a decision the user already made.
    """

    async def retire() -> None:
        raise RuntimeError("the socket is gone")

    request: PendingRequest[str] = PendingRequest(default="abandoned")
    task = asyncio.create_task(request.ask(_noop, retire=retire))
    await asyncio.sleep(0)
    request.resolve("yes")
    assert await task == "yes"


async def test_cancelling_one_waiting_approval_leaves_the_other_waiting():
    """A `/stop` cancels the tool calls of one round together, but each owns its own answer and its own retire."""
    approvals = PendingApprovals()
    retired: list[int] = []
    asked: list[int] = []

    async def prompt(prompt_id):
        asked.append(prompt_id)

    async def retire(prompt_id):
        retired.append(prompt_id)

    first = asyncio.create_task(approvals.ask(prompt, conversation_id="a", retire=retire))
    second = asyncio.create_task(approvals.ask(prompt, conversation_id="a", retire=retire))
    await asyncio.sleep(0)
    assert approvals.count == 2

    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert approvals.count == 1 and retired == [asked[0]]

    assert approvals.resolve(True, conversation_id="a") is True  # the oldest left is the second
    assert await second is True
    assert retired == asked and not approvals.pending


async def test_two_quick_unnamed_replies_answer_two_calls():
    """An answered call stays registered until its asker resumes; a second typed reply must skip it."""
    approvals = PendingApprovals()
    first = asyncio.create_task(approvals.ask(_ignore_id, conversation_id="a"))
    second = asyncio.create_task(approvals.ask(_ignore_id, conversation_id="a"))
    await asyncio.sleep(0)

    assert approvals.resolve(True, conversation_id="a") is True
    # No yield in between: the first is answered, not yet gone.
    assert approvals.resolve(False, conversation_id="a") is True
    assert await first is True and await second is False


async def _ignore_id(prompt_id) -> None:
    pass


async def _noop_prompt(prompt_id) -> None:
    pass


async def _until(predicate) -> None:
    """Wait, bounded, until `predicate()` holds; polled for the reason `_wait_for_prompt` is."""
    async with asyncio.timeout(_SETTLE_TIMEOUT):
        while not predicate():
            await asyncio.sleep(0.001)


async def test_a_typed_reply_never_answers_another_conversations_call():
    approvals = PendingApprovals()
    task = asyncio.create_task(approvals.ask(_noop_prompt, conversation_id="a"))
    await _until(lambda: approvals.count == 1)
    assert approvals.resolve(True, conversation_id="b") is False
    assert approvals.resolve(True, conversation_id="a") is True
    assert await task is True


async def test_a_reply_naming_another_conversations_prompt_answers_nothing():
    approvals = PendingApprovals()
    shown: list[int] = []

    async def prompt(prompt_id):
        shown.append(prompt_id)

    task = asyncio.create_task(approvals.ask(prompt, conversation_id="a"))
    await _until(lambda: approvals.count == 1)
    assert approvals.resolve(True, shown[0], conversation_id="b") is False
    assert approvals.count == 1
    assert approvals.resolve(True, shown[0], conversation_id="a") is True
    assert await task is True


async def test_withdrawing_a_conversation_returns_none_to_its_callers_only():
    approvals = PendingApprovals()
    shown: dict[str, int] = {}
    retired: list[int] = []

    def prompt_for(conversation):
        async def prompt(prompt_id):
            shown[conversation] = prompt_id

        return prompt

    async def retire(prompt_id):
        retired.append(prompt_id)

    first = asyncio.create_task(approvals.ask(prompt_for("a"), conversation_id="a", retire=retire))
    second = asyncio.create_task(approvals.ask(prompt_for("b"), conversation_id="b", retire=retire))
    await _until(lambda: approvals.count == 2)
    assert approvals.waiting_conversations() == {"a", "b"}

    approvals.withdraw("a")
    assert await first is None
    assert retired == [shown["a"]]
    assert not second.done()
    assert approvals.waiting_conversations() == {"b"}
    assert approvals.resolve(True, conversation_id="b") is True
    assert await second is True


async def test_a_withdrawn_decision_returns_the_sentinel_and_frees_the_slot():
    request: PendingRequest[str] = PendingRequest(default="abandoned")
    asking = asyncio.create_task(request.ask(_noop, conversation_id="a"))
    await _until(lambda: request.pending)
    assert request.conversation_id == "a"
    request.withdraw()
    # No yield yet, so the asker has not cleared its slot; an answered question is filed under nothing.
    assert request.conversation_id is None
    assert await asking is _WITHDRAWN
    assert not request.pending and request.conversation_id is None

    again = asyncio.create_task(request.ask(_noop))
    await _until(lambda: request.pending)
    request.resolve("yes")
    assert await again == "yes"


async def test_an_approval_whose_prompt_raised_retires_nothing():
    approvals = PendingApprovals()
    retired: list[int] = []

    async def prompt(prompt_id):
        raise RuntimeError("the channel could not show it")

    async def retire(prompt_id):
        retired.append(prompt_id)

    with pytest.raises(RuntimeError):
        await approvals.ask(prompt, conversation_id="a", retire=retire)
    assert retired == [] and not approvals.pending


class _UI:
    # Whether a switch-in redraws recorded decisions from a catch-up record, as the web channel's does.
    replays_decisions = False

    def __init__(self):
        self.asked: list[str] = []
        self.asked_by: list[str | None] = []
        self.asked_for: list[str] = []  # the conversation each prompt was filed against
        self.auto_approvals: list[tuple[str, dict, bool, str, str, str]] = []
        self.auto_approval_agents: list[str | None] = []
        self.alerts: list[str] = []
        self.alert_groups: list[str | None] = []
        self.alert_conversations: list[str | None] = []
        self.retired_alerts: list[str] = []
        self.retired = 0
        self.prompt_ids: list[int | None] = []
        self.retired_ids: list[int | None] = []
        # Every card-shaped thing in the order it reached the channel, so a test can say which came first.
        self.events: list[str] = []
        self.decisions: list[tuple[str | None, dict]] = []  # (conversation, catch-up item) per recorded decision

    async def retire_prompt(self, prompt_id=None):
        self.retired += 1
        self.retired_ids.append(prompt_id)

    async def ask_approval(self, name, arguments, *, agent=None, conversation_id=None, prompt_id=None):
        self.asked.append(f"approve:{name}")
        self.asked_by.append(agent)
        self.asked_for.append(conversation_id)
        self.prompt_ids.append(prompt_id)
        self.events.append("prompt")

    async def show_auto_approval(self, name, arguments, *, approved, reason, model, conversation_id=None, agent=None):
        self.auto_approvals.append((name, arguments, approved, reason, model, conversation_id))
        self.auto_approval_agents.append(agent)
        self.events.append("auto_approval")

    async def alert(self, text, *, conversation_id=None, group=None):
        self.alerts.append(text)
        self.alert_groups.append(group)
        self.alert_conversations.append(conversation_id)
        self.events.append("alert")

    async def retire_alert(self, group):
        self.retired_alerts.append(group)

    async def note_decision(self, conversation_id, item):
        self.decisions.append((conversation_id, item))
        return True


def _policies(*, confirm=(), review=()) -> ApprovalPolicies:
    """The resolved policies a started assistant would hold: one default tier, no agent declaring its own."""
    default = ApprovalPolicy(
        agent=DEFAULT_POLICY, source=DEFAULT_POLICY, confirm=frozenset(confirm), review=frozenset(review)
    )
    return ApprovalPolicies(by_agent={}, default=default)


def _gate(ui):
    """A gate as the composition root leaves it: wired, and with its gated set already resolved.

    Startup resolves `[assistant.tools].confirm` (a list of `toolset.tool` entries) down to tool names
    and assigns them here, so a test builds the gate the same way rather than handing it config.
    """
    gate = HumanGate(ui, active_id=lambda: "c1", is_proactive=lambda: False, turn_conversation=lambda: "c1")
    gate.policies = _policies(confirm={"execute_python"})
    return gate


async def test_a_decision_uses_the_askers_own_parser():
    ui = _UI()
    gate = _gate(ui)

    async def prompt():
        ui.asked.append("decide")

    task = asyncio.create_task(gate.decide(prompt, lambda raw, text: text.upper(), default=None, context="ctx"))
    await asyncio.sleep(0)
    assert gate.decision.pending
    assert gate.resolve_reply("yep", "yep") is True
    assert await task == "YEP"


async def test_the_parser_can_read_the_context_it_was_given():
    gate = _gate(_UI())

    async def prompt():
        return None

    task = asyncio.create_task(
        gate.decide(prompt, lambda raw, text: gate.decision.context, default=None, context="the plan")
    )
    await asyncio.sleep(0)
    gate.resolve_reply("approve", "approve")
    assert await task == "the plan"


async def test_leaving_a_conversation_sends_its_decision_back_to_waiting():
    gate = _gate(_UI())

    async def prompt():
        return None

    task = asyncio.create_task(gate.decide(prompt, lambda raw, text: "parsed", default="fallback"))
    await asyncio.sleep(0)
    gate.leave("c1")
    await asyncio.sleep(0.02)
    assert not task.done()
    assert not gate.decision.pending
    assert gate.waiting_conversations() == ["c1"]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_a_switched_away_decision_waits_and_asks_once_shown():
    """A question is only put to someone who is there to answer it, so a plan review for a turn the
    user left waits for them rather than taking its safe answer: leaving a turn running is not a reply."""
    ui = _UI()
    viewing = {"id": "b"}
    gate = _away_gate(ui, viewing)
    asked = []

    async def prompt():
        asked.append("asked")

    task = asyncio.create_task(
        gate.decide(prompt, lambda raw, text: raw, default="rejected", about="whether to proceed with its plan")
    )
    await _until(lambda: len(ui.alerts) == 1)
    assert asked == [] and not task.done()
    assert ui.alerts == [
        "A turn you switched away from is waiting for you to answer whether to proceed with its plan. "
        "Open the conversation to answer it."
    ]
    assert ui.alert_groups == ["a:decision"]
    assert ui.alert_conversations == ["a"]
    assert gate.waiting_conversations() == ["a"]

    viewing["id"] = "a"
    await gate.show_waiting("a")
    await _until(lambda: gate.decision.pending)
    assert asked == ["asked"]
    assert ui.retired_alerts == ["a:decision"]

    assert gate.resolve_reply("go", "go") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) == "go"
    assert ui.retired_alerts == ["a:decision"]  # retired once
    assert gate.waiting_conversations() == []


async def test_a_waiting_decision_does_not_hold_the_slot_for_another_conversation():
    ui = _UI()
    viewing = {"id": "b"}
    turn = {"id": "a"}
    gate = _away_gate(ui, viewing, turn=lambda: turn["id"])
    asked = []

    async def prompt():
        asked.append("asked")

    waiting = asyncio.create_task(gate.decide(prompt, lambda raw, text: raw, default="rejected"))
    await _until(lambda: len(ui.alerts) == 1)

    turn["id"] = "b"
    viewed = asyncio.create_task(gate.decide(prompt, lambda raw, text: raw, default="rejected"))
    await _until(lambda: gate.decision.pending)
    assert asked == ["asked"]
    assert gate.decision.conversation_id == "b"
    assert gate.resolve_reply("yes", "yes") is True
    assert await asyncio.wait_for(viewed, timeout=_SETTLE_TIMEOUT) == "yes"
    assert not waiting.done()
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    assert ui.retired_alerts == ["a:decision"]  # cancelling the turn takes its card down


async def test_an_unattended_turn_is_never_asked_to_decide():
    """Nobody is at the keyboard, so a question here would not be answered wrongly, it would not be
    answered at all: a firing would wait on it until the scheduler's next restart."""
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: "c1", is_proactive=lambda: True, turn_conversation=lambda: "c1")

    async def prompt():
        raise AssertionError("an unattended turn has nobody to ask")

    assert await asyncio.wait_for(gate.decide(prompt, lambda raw, text: "parsed", default="rejected"), timeout=2.0)


async def test_a_decision_queued_behind_another_rechecks_the_switch():
    """Two questions at once is a shape a workflow can produce (a plugin's is arbitrary code, and
    `WorkflowContext` hands it `decide`), so the second waits inside `PendingRequest.ask` with its
    check already made, exactly as a round's second gated call does. After a switch it is not put to
    the conversation the user moved to: both questions wait for their own."""
    viewing = {"id": "c1"}
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: viewing["id"], is_proactive=lambda: False, turn_conversation=lambda: "c1")
    asked = []

    async def prompt():
        asked.append("asked")

    holds_the_slot = asyncio.create_task(gate.decide(prompt, lambda raw, text: raw, default="rejected"))
    queued = asyncio.create_task(gate.decide(prompt, lambda raw, text: raw, default="rejected"))
    await _until(lambda: gate.decision.pending)

    viewing["id"] = "c2"
    gate.leave("c1")
    await _until(lambda: len(ui.alerts) >= 1)
    await asyncio.sleep(0.05)
    assert asked == ["asked"]  # the one prompt, raised before the switch
    assert not holds_the_slot.done() and not queued.done()

    viewing["id"] = "c1"
    await gate.show_waiting("c1")
    for _ in range(2):
        await _until(lambda: gate.decision.pending)
        assert gate.resolve_reply("ok", "ok") is True
        await asyncio.sleep(0.01)
    answers = await asyncio.wait_for(asyncio.gather(holds_the_slot, queued), timeout=_SETTLE_TIMEOUT)
    assert answers == ["ok", "ok"]


async def test_approval_takes_precedence_over_a_waiting_decision():
    gate = _gate(_UI())

    async def prompt():
        return None

    decision = asyncio.create_task(gate.decide(prompt, lambda raw, text: "decided", default=None))
    await asyncio.sleep(0)
    approval = asyncio.create_task(gate.approve("assistant", "execute_python", {}))
    await asyncio.sleep(0)

    assert gate.resolve_reply("y", "y") is True
    assert await approval is True
    gate.leave("c1")
    await asyncio.sleep(0.02)
    assert not decision.done()  # taken back to wait for its conversation, not answered with its default
    decision.cancel()
    await asyncio.gather(decision, return_exceptions=True)


async def test_a_raising_parser_abandons_the_decision_instead_of_crashing_the_serve_loop():
    """A workflow's parser is arbitrary code (by design, that includes third-party plugins), so it can
    raise on a reply it did not expect. Before decisions had their own parser, the code running here
    was core-owned string matching that could not raise; `resolve_reply` now guards the call so one bad
    reply abandons that decision rather than propagating out of the serve loop and killing the process.
    """
    gate = _gate(_UI())

    async def prompt():
        return None

    def bad_parser(raw, text):
        raise ValueError("does not understand this reply")

    task = asyncio.create_task(gate.decide(prompt, bad_parser, default="safe-default"))
    await asyncio.sleep(0)
    assert gate.resolve_reply("whatever", "whatever") is True  # consumed, not propagated
    assert await task == "safe-default"
    assert not gate.decision.pending  # the slot is clean for the next decision

    # The gate keeps serving: a later decision with a well-behaved parser works normally.
    followup = asyncio.create_task(gate.decide(prompt, lambda raw, text: text.upper(), default=None))
    await asyncio.sleep(0)
    assert gate.resolve_reply("ok", "ok") is True
    assert await followup == "OK"


# --- the auto-approval review, and where it sits in the gate's order ----------------------------


def _auto() -> AutoApproval:
    """The gate `[security.auto_approval]` resolves to, built rather than resolved.

    Nothing on this path reads the reviewer beyond handing it to `review_call`, which every test here
    replaces, so a started assistant would only supply a tool vocabulary none of them consult.
    """
    config = AssistantConfig(reviewers={"approval": ReviewerConfig(model="ollama:b", system_message="judge it")})
    return AutoApproval(
        toolset_of={"run_command": "compute"},
        reviewers=(config.reviewer_for("approval"),),
        timeout_seconds=10.0,
        max_per_turn=5,
    )


@pytest.fixture
def in_turn():
    """The budget a reactive turn opens, which `review_call` reads and fails closed without.

    Opened in every test here, including the ones asserting no review happens, so what those prove is
    the branch order rather than a missing context they would have failed closed on anyway.
    """
    token = current_review_context.set(ReviewContext(request="fix the failing test"))
    try:
        yield
    finally:
        current_review_context.reset(token)


def _answers(outcome: Outcome):
    """A stand-in for `review_call` giving `outcome`, so these tests exercise the wiring."""

    async def review(auto, *, tool, arguments):
        return outcome

    return review


def _never_called(why: str):
    def review(*args, **kwargs):
        raise AssertionError(why)

    return review


#: How long a helper here waits for the state it expects before calling the test failed. Generous
#: enough that a slow machine does not decide the outcome, and short enough that the failure arrives.
_SETTLE_TIMEOUT = 2.0


async def _wait_for_prompt(gate) -> None:
    """Wait, bounded, until `approve` has stopped to ask. Raises `TimeoutError` if it never does.

    Polled rather than counted in loop turns, because a review can sit in front of the prompt and how
    many turns that costs is not this helper's business. Slept rather than spun: on the failure path
    this polls for the whole timeout, and a busy `sleep(0)` would burn a core for two seconds to reach
    an assertion that already failed.
    """
    async with asyncio.timeout(_SETTLE_TIMEOUT):
        while not gate.approval.pending:
            await asyncio.sleep(0.001)


async def _answer_the_prompt(gate, name, arguments, *, with_answer: bool) -> bool:
    """Run `approve`, wait for the prompt it must raise, and route `with_answer` the way the loop does.

    The wait is bounded and polled rather than a fixed number of loop turns, because a review can sit
    in front of the prompt and how many turns that costs is not this helper's business. It fails
    rather than hanging when no prompt arrives, which is what a gate that answered for the user on its
    own would produce: nobody would resolve the request, and a suite that hangs says less than one
    that fails.
    """
    task = asyncio.create_task(gate.approve("assistant", name, arguments))
    try:
        await _wait_for_prompt(gate)
    except TimeoutError:
        task.cancel()
        # Awaited, so the cancellation lands before this returns: a task left pending is collected
        # later and prints "Task was destroyed but it is pending" over the failure being reported.
        with contextlib.suppress(asyncio.CancelledError):
            await task
        raise AssertionError(f"approve({name!r}) never stopped to ask") from None
    gate.approval.resolve(with_answer, conversation_id="c1")
    return await task


async def test_the_gate_names_the_asking_agent_on_its_prompt():
    ui = _UI()
    gate = _gate(ui)
    task = asyncio.create_task(gate.approve("coder", "execute_python", {"code": "1"}))
    async with asyncio.timeout(_SETTLE_TIMEOUT):
        while not gate.approval.pending:
            await asyncio.sleep(0.001)
    gate.approval.resolve(True, conversation_id="c1")
    assert await task is True
    assert ui.asked_by == ["coder"]


async def test_the_prompt_names_the_call_as_toolset_dot_tool():
    """The name a `confirm` entry gates a call by, asked for the calling agent's own toolset."""
    ui = _UI()
    asked: list[tuple] = []

    def toolset_of(agent, tool):
        asked.append((agent, tool))
        return "compute"

    gate = HumanGate(
        ui, active_id=lambda: "c1", is_proactive=lambda: False, turn_conversation=lambda: "c1", toolset_of=toolset_of
    )
    gate.policies = _policies(confirm={"execute_python"})
    assert await _answer_the_prompt(gate, "execute_python", {"code": "1"}, with_answer=True) is True
    assert ui.asked == ["approve:compute.execute_python"]
    assert asked == [("assistant", "execute_python")]


async def test_an_auto_approval_card_names_the_call_as_toolset_dot_tool(monkeypatch, in_turn):
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(True, "harmless", "ollama:b")))
    ui = _UI()
    gate = HumanGate(
        ui,
        active_id=lambda: "c1",
        is_proactive=lambda: False,
        turn_conversation=lambda: "c1",
        toolset_of=lambda agent, tool: "compute",
    )
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()
    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) is True
    assert ui.auto_approvals[0][0] == "compute.run_command"


async def _settle_without_a_prompt(gate, name, arguments, *, agent="assistant") -> bool:
    """`approve`'s answer on a path that must not stop to ask, bounded so a regression fails.

    A plain `await` here would hang instead: these paths raise no prompt, so nothing in the test is
    waiting to answer one, and a gate that started asking would leave the request outstanding forever.
    """
    try:
        return await asyncio.wait_for(gate.approve(agent, name, arguments), timeout=_SETTLE_TIMEOUT)
    except TimeoutError:
        raise AssertionError(f"approve({name!r}) stopped to ask instead of settling") from None


async def test_an_approved_review_needs_no_prompt(monkeypatch, in_turn):
    monkeypatch.setattr(
        "kokua.core.interaction.review_call", _answers(Outcome(True, "runs the test suite", "ollama:b"))
    )
    ui = _UI()
    gate = _gate(ui)
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "uv run pytest -q"}) is True

    assert ui.asked == []
    # Never silent: an auto-approval that replaced a visible prompt with an invisible decision is the
    # outcome this feature exists to avoid producing.
    assert ui.auto_approvals == [
        ("run_command", {"command": "uv run pytest -q"}, True, "runs the test suite", "ollama:b", "c1")
    ]
    assert ui.auto_approval_agents == ["assistant"]


async def test_an_escalated_review_still_prompts_and_carries_the_reason(monkeypatch, in_turn):
    """A reviewer cannot deny, so what it withholds arrives at the prompt an ungated build would show."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(False, "cannot be undone", "ollama:b")))
    ui = _UI()
    gate = _gate(ui)
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _answer_the_prompt(gate, "run_command", {"command": "rm -rf build"}, with_answer=False) is False

    assert ui.asked == ["approve:run_command"]
    assert ui.auto_approvals == [
        ("run_command", {"command": "rm -rf build"}, False, "cannot be undone", "ollama:b", "c1")
    ]


async def test_an_escalated_review_leaves_the_answer_to_the_user(monkeypatch, in_turn):
    """The prompt behind an escalation is the ordinary one, so a yes still runs the call."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(False, "cannot be undone", "ollama:b")))
    gate = _gate(_UI())
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _answer_the_prompt(gate, "run_command", {"command": "rm -rf build"}, with_answer=True) is True


async def test_an_ineligible_gated_tool_is_never_reviewed(monkeypatch, in_turn):
    monkeypatch.setattr("kokua.core.interaction.review_call", _never_called("update_config must never be reviewed"))
    ui = _UI()
    gate = _gate(ui)
    gate.policies = _policies(confirm={"update_config"}, review={"run_command"})
    gate.auto_approval = _auto()  # only run_command is in a review list

    assert await _answer_the_prompt(gate, "update_config", {"section": "security"}, with_answer=False) is False

    assert ui.asked == ["approve:update_config"]
    assert ui.auto_approvals == []


def _two_tiers(*, coder_confirm=(), coder_review=(), default_confirm=(), default_review=()) -> ApprovalPolicies:
    default = ApprovalPolicy(
        agent=DEFAULT_POLICY,
        source=DEFAULT_POLICY,
        confirm=frozenset(default_confirm),
        review=frozenset(default_review),
    )
    coder = ApprovalPolicy(
        agent="coder",
        source="[agents.coder.tools]",
        confirm=frozenset(coder_confirm),
        review=frozenset(coder_review),
    )
    return ApprovalPolicies(by_agent={"coder": coder}, default=default)


async def test_a_worker_that_only_confirms_a_tool_is_not_reviewed_for_it(monkeypatch, in_turn):
    """The review decision reads the calling agent's own policy, not the default tier's."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _never_called("coder confirms run_command"))
    ui = _UI()
    gate = _gate(ui)
    gate.policies = _two_tiers(coder_confirm={"run_command"}, default_review={"run_command"})
    gate.auto_approval = _auto()

    task = asyncio.create_task(gate.approve("coder", "run_command", {"command": "ls"}))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert ui.asked == ["approve:run_command"]
    assert ui.auto_approvals == []
    gate.approval.resolve(False, conversation_id="c1")
    assert await task is False


async def test_a_worker_that_reviews_a_tool_the_default_only_confirms_is_reviewed(monkeypatch, in_turn):
    monkeypatch.setattr(
        "kokua.core.interaction.review_call", _answers(Outcome(True, "runs the test suite", "ollama:b"))
    )
    ui = _UI()
    gate = _gate(ui)
    gate.policies = _two_tiers(coder_review={"run_command"}, default_confirm={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}, agent="coder") is True

    assert ui.asked == []
    assert len(ui.auto_approvals) == 1


async def test_a_proactive_turn_is_never_reviewed(monkeypatch, in_turn):
    """An unattended turn has nobody to escalate to, so it is not offered a way to skip asking."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _never_called("an unattended turn is not reviewable"))
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: "c1", is_proactive=lambda: True, turn_conversation=lambda: "c1")
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) == Denied(UNATTENDED_DENIAL)

    assert ui.asked == []
    assert ui.auto_approvals == []


async def test_an_unattended_turn_is_refused_a_gated_tool_and_told_why():
    """A scheduled task has nobody to approve a gated call, and a refusal that only says "not approved"
    reads to the model like a call worth retrying. The reason is what lets it carry on without the tool and
    say, in the report the user reads afterwards, what it could not do."""
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: "c1", is_proactive=lambda: True, turn_conversation=lambda: "c1")
    gate.policies = _policies(confirm={"edit_document"})

    verdict = await _settle_without_a_prompt(gate, "edit_document", {"path": "/idea.md"})

    assert not verdict
    assert isinstance(verdict, Denied)
    assert "unattended" in verdict.reason and "report" in verdict.reason
    assert ui.asked == []


async def _wait_for_prompts(gate, count: int) -> None:
    """Wait, bounded, until `count` approvals are waiting at once. Raises `TimeoutError` if they never are."""
    async with asyncio.timeout(_SETTLE_TIMEOUT):
        while gate.approval.count < count:
            await asyncio.sleep(0.001)


async def test_two_waiting_approvals_are_both_asked_before_either_is_answered(in_turn):
    """A prompt the user has not seen must not hide the ones behind it, and answering one answers only it."""
    ui = _UI()
    gate = _gate(ui)
    gate.policies = _policies(confirm={"run_command"})

    first = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "one"}))
    second = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "two"}))
    await _wait_for_prompts(gate, 2)

    assert ui.asked == ["approve:run_command", "approve:run_command"]
    assert len(set(ui.prompt_ids)) == 2 and None not in ui.prompt_ids
    assert gate.resolve_reply("y", "y", approval_id=ui.prompt_ids[1]) is True
    assert await asyncio.wait_for(second, timeout=_SETTLE_TIMEOUT) is True
    await asyncio.sleep(0)
    assert not first.done() and gate.approval.count == 1
    assert ui.retired_ids == [ui.prompt_ids[1]]

    assert gate.resolve_reply("n", "n") is True  # no id: the oldest, which is now the only one
    assert await asyncio.wait_for(first, timeout=_SETTLE_TIMEOUT) is False


async def test_a_typed_reply_answers_the_oldest_waiting_approval(in_turn):
    """A terminal, or a "y" typed into the composer, carries no id; the oldest question is the one it answers."""
    ui = _UI()
    gate = _gate(ui)
    gate.policies = _policies(confirm={"run_command"})

    first = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "one"}))
    second = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "two"}))
    await _wait_for_prompts(gate, 2)

    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(first, timeout=_SETTLE_TIMEOUT) is True
    await asyncio.sleep(0)
    assert not second.done()
    gate.resolve_reply("n", "n")
    assert await asyncio.wait_for(second, timeout=_SETTLE_TIMEOUT) is False


async def test_a_reply_naming_no_waiting_approval_is_consumed():
    """A click on a prompt already answered (by a typed "y", say) must not become a turn saying "y"."""
    gate = _gate(_UI())
    assert gate.resolve_reply("y", "y", approval_id=999) is True
    assert gate.resolve_reply("y", "y") is False  # nothing waiting and no id: an ordinary message


async def test_a_gate_with_no_auto_approval_prompts_as_before(monkeypatch, in_turn):
    """The feature ships off, and off means the gate behaves exactly as it did before it existed."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _never_called("the feature is off"))
    ui = _UI()
    gate = _gate(ui)

    assert await _answer_the_prompt(gate, "execute_python", {"code": "1"}, with_answer=True) is True

    assert ui.asked == ["approve:execute_python"]
    assert ui.auto_approvals == []
    assert ui.retired == 1  # the answer closed the question, so the buttons stop being usable


class _ApprovingClient:
    """Stands in for the reviewer's own model client: only `chat(..., schema=...)` is ever called."""

    def __init__(self):
        self.default_generate_kwargs = {}

    async def chat(self, prompt, schema=None, use_tools=None):
        return Review(in_scope=True, reversible=True, injection_suspected=False, reason="runs the test suite")


async def test_an_approving_reviewer_removes_the_prompt_through_the_whole_chain(monkeypatch, in_turn):
    """The gate and the real `review_call` together, with nothing in this module replaced.

    Every test above substitutes `review_call` itself, which is what makes them read the wiring rather
    than the reviewer, and it leaves them unable to notice `review_call` changing shape underneath the
    call site. This one reaches the reviewer's client instead, the seam
    `tests/core/test_auto_approval.py` uses, so the gate's call has to still fit the function it names
    and the outcome's fields have to still reach the card.
    """
    monkeypatch.setattr("kokua.core.auto_approval._build_client", lambda reviewer: _ApprovingClient())
    ui = _UI()
    gate = _gate(ui)
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "uv run pytest -q"}) is True

    assert ui.asked == []
    assert ui.auto_approvals == [
        ("run_command", {"command": "uv run pytest -q"}, True, "runs the test suite", "ollama:b", "c1")
    ]


# --- a call whose conversation is not on screen waits for it -------------------------------------


def _away_gate(ui, viewing: dict, *, turn=lambda: "a", confirm=(), review=()) -> HumanGate:
    """A gate whose calls belong to `turn()` while the user views `viewing["id"]`, which a test moves."""
    gate = HumanGate(ui, active_id=lambda: viewing["id"], is_proactive=lambda: False, turn_conversation=turn)
    gate.policies = _policies(confirm=confirm, review=review)
    return gate


async def test_a_switched_away_call_waits_and_prompts_once_shown(in_turn):
    """Approving a call means reading it, so a call whose turn is off screen waits for the user to come
    back rather than being denied for having been left: leaving a turn running is not a refusal."""
    ui = _UI()
    viewing = {"id": "b"}
    gate = _away_gate(ui, viewing, confirm={"run_command"})

    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _until(lambda: len(ui.alerts) == 1)
    assert ui.asked == [] and not task.done()
    assert ui.alerts == [
        "A turn you switched away from is waiting for you to approve run_command. Open the conversation to answer it."
    ]
    assert ui.alert_conversations == ["a"]  # so the card offers to open the conversation that is waiting
    assert ui.alert_groups[0].startswith("a:waiting:")
    assert gate.waiting_conversations() == ["a"]

    viewing["id"] = "a"
    await gate.show_waiting("a")
    await _wait_for_prompt(gate)
    assert ui.retired_alerts == [ui.alert_groups[0]]
    assert ui.asked_for == ["a"]

    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True
    assert ui.retired_alerts == [ui.alert_groups[0]]  # retired once, not again as the call ended
    assert gate.waiting_conversations() == []


async def test_an_off_screen_review_that_approves_runs_without_a_prompt(monkeypatch, in_turn):
    """The reviewer answers in the user's place whether or not they are watching, and what it decided is
    raised as a card rather than drawn into a transcript nobody is reading."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(True, "lists files", "ollama:b")))
    ui = _UI()
    viewing = {"id": "b"}
    gate = _away_gate(ui, viewing, review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) is True

    assert ui.asked == []
    assert ui.auto_approvals == []
    assert ui.alerts == ["While you were elsewhere, ollama:b approved run_command: lists files"]
    assert ui.alert_groups[0].startswith("a:auto:")
    assert ui.alert_conversations == ["a"]
    assert ui.retired_alerts == []  # it stays up until the user opens the conversation
    viewing["id"] = "a"
    await gate.show_waiting("a")
    assert ui.retired_alerts == [ui.alert_groups[0]]


async def test_forgetting_a_deleted_conversation_takes_its_cards_down_and_drops_its_state(monkeypatch, in_turn):
    """An auto-approval card is retired only by a show, which a deleted conversation never gets again, and
    its Open control would point at nothing. Forgetting it takes the card down, and the bookkeeping kept
    for it goes too, so a long-running process does not accumulate an entry per conversation ever left."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(True, "lists files", "ollama:b")))
    ui = _UI()
    viewing = {"id": "a"}
    gate = _away_gate(ui, viewing, review={"run_command"})
    gate.auto_approval = _auto()
    gate.leave("a")
    viewing["id"] = "b"
    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) is True
    gate.leave("b")
    await gate.show_waiting("b")
    assert ui.alert_groups[0].startswith("a:auto:") and ui.retired_alerts == []

    await gate.forget("a")

    assert ui.retired_alerts == [ui.alert_groups[0]]
    for state in (gate._alert_groups, gate._shows, gate._left_at, gate._shown_events):
        assert "a" not in state
    assert "b" in gate._shows  # only the deleted conversation's entries go


async def test_off_screen_cards_name_their_conversation_in_words(monkeypatch, in_turn):
    """A channel with no card surface prints only an alert's text, so the text has to say which conversation
    is waiting, not leave it to an Open control the terminal does not have."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(True, "lists files", "ollama:b")))
    ui = _UI()
    gate = HumanGate(
        ui,
        active_id=lambda: "b",
        is_proactive=lambda: False,
        turn_conversation=lambda: "a",
        title_of=lambda conversation: {"a": "Release notes"}.get(conversation),
    )
    gate.policies = _policies(confirm={"run_command"}, review={"execute_python"})
    gate.auto_approval = _auto()

    waiting = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _until(lambda: len(ui.alerts) == 1)
    assert await _settle_without_a_prompt(gate, "execute_python", {"code": "1"}) is True

    assert ui.alerts == [
        "A turn in 'Release notes' is waiting for you to approve run_command. Open it to answer.",
        "While you were in another conversation, ollama:b approved execute_python in 'Release notes': lists files",
    ]
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)


async def test_a_waiting_decision_card_names_its_conversation():
    ui = _UI()
    gate = HumanGate(
        ui,
        active_id=lambda: "b",
        is_proactive=lambda: False,
        turn_conversation=lambda: "a",
        title_of=lambda conversation: "Release notes",
    )

    async def prompt():
        pass

    task = asyncio.create_task(gate.decide(prompt, lambda raw, text: raw, about="whether to proceed with its plan"))
    await _until(lambda: len(ui.alerts) == 1)
    assert ui.alerts == [
        "A turn in 'Release notes' is waiting for you to answer whether to proceed with its plan. Open it to answer."
    ]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_an_off_screen_approval_with_no_reason_says_nothing_after_the_tool(monkeypatch, in_turn):
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(True, "", "ollama:b")))
    ui = _UI()
    gate = _away_gate(ui, {"id": "b"}, review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) is True
    assert ui.alerts == ["While you were elsewhere, ollama:b approved run_command"]


async def test_an_off_screen_escalation_waits_for_the_user(monkeypatch, in_turn):
    """The escalation is shown where its prompt is, once the user is there: a reviewer that withheld its
    approval is the preface to a prompt, so the two arrive together, as they do on screen."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(False, "cannot be undone", "ollama:b")))
    ui = _UI()
    viewing = {"id": "b"}
    gate = _away_gate(ui, viewing, review={"run_command"})
    gate.auto_approval = _auto()

    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "rm -rf build"}))
    await _until(lambda: len(ui.alerts) == 1)
    assert not task.done()
    assert ui.alert_groups[0].startswith("a:waiting:")
    assert ui.auto_approvals == [] and ui.asked == []

    viewing["id"] = "a"
    await gate.show_waiting("a")
    await _wait_for_prompt(gate)
    assert ui.auto_approvals == [
        ("run_command", {"command": "rm -rf build"}, False, "cannot be undone", "ollama:b", "a")
    ]
    assert ui.events == ["alert", "auto_approval", "prompt"]

    assert gate.resolve_reply("n", "n") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is False


async def test_leaving_a_conversation_puts_its_prompts_back_to_waiting(in_turn):
    """Two calls from one round, both on screen, then the user leaves. Each prompt is taken down, each
    call raises a card of its own (so neither supersedes the other), and coming back asks both again,
    under fresh ids, so a click on a prompt from before the switch answers nothing."""
    ui = _UI()
    viewing = {"id": "a"}
    gate = _away_gate(ui, viewing, confirm={"run_command"})

    first = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "one"}))
    second = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "two"}))
    await _wait_for_prompts(gate, 2)
    before = list(ui.prompt_ids)

    viewing["id"] = "b"
    gate.leave("a")
    await _until(lambda: len(ui.alerts) == 2)
    assert sorted(ui.retired_ids) == sorted(before)
    assert not first.done() and not second.done()
    assert not gate.approval.pending
    assert len(set(ui.alert_groups)) == 2 and all(group.startswith("a:waiting:") for group in ui.alert_groups)
    assert gate.waiting_conversations() == ["a"]

    viewing["id"] = "a"
    await gate.show_waiting("a")
    await _wait_for_prompts(gate, 2)
    fresh = ui.prompt_ids[2:]
    assert len(fresh) == 2 and not set(fresh) & set(before)
    assert sorted(ui.retired_alerts) == sorted(ui.alert_groups)

    assert gate.resolve_reply("y", "y", approval_id=before[0]) is True  # consumed, and answers nothing
    assert gate.approval.count == 2
    assert gate.resolve_reply("y", "y", approval_id=fresh[0]) is True
    await _until(lambda: first.done() or second.done())
    assert not (first.done() and second.done())  # answering one leaves the other waiting
    assert gate.resolve_reply("n", "n") is True
    assert sorted([await first, await second]) == [False, True]


async def test_switching_back_during_the_review_prompts_exactly_once(monkeypatch, in_turn):
    """A to B and back to A while the reviewer is still thinking: one prompt, and nothing raised while
    B was on screen, since no call of A's was waiting to be shown then."""
    viewing = {"id": "a"}
    ui = _UI()
    gate = _away_gate(ui, viewing, review={"run_command"})
    gate.auto_approval = _auto()

    async def away_and_back(auto, *, tool, arguments):
        viewing["id"] = "b"
        gate.leave("a")
        await asyncio.sleep(0)
        viewing["id"] = "a"
        await gate.show_waiting("a")
        return Outcome(False, "cannot be undone", "ollama:b")

    monkeypatch.setattr("kokua.core.interaction.review_call", away_and_back)
    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _wait_for_prompt(gate)
    await asyncio.sleep(0.01)  # a second prompt, had one been coming, would be drawn by now

    assert ui.asked == ["approve:run_command"]
    assert len(ui.auto_approvals) == 1
    assert ui.alerts == []
    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True


async def test_a_review_ending_between_the_switch_back_and_the_repaint_waits_for_the_repaint(monkeypatch, in_turn):
    """The user went to B and came back to A while the reviewer thought, and the review ends after A is in
    view but before the front end has repainted it. Anything drawn then lands ahead of the history frame
    and is wiped by it, and `show_waiting` would find the call already prompted and redraw nothing."""
    viewing = {"id": "a"}
    review_may_end = asyncio.Event()
    ui = _UI()
    gate = _away_gate(ui, viewing, review={"run_command"})
    gate.auto_approval = _auto()

    async def slow_review(auto, *, tool, arguments):
        await review_may_end.wait()
        return Outcome(False, "cannot be undone", "ollama:b")

    monkeypatch.setattr("kokua.core.interaction.review_call", slow_review)
    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await asyncio.sleep(0)
    gate.leave("a")
    viewing["id"] = "b"
    await gate.show_waiting("b")
    gate.leave("b")
    viewing["id"] = "a"  # selected, not yet repainted
    review_may_end.set()
    await asyncio.sleep(0.01)
    assert ui.events == []  # neither the escalation nor the prompt reached a transcript about to be wiped

    await gate.show_waiting("a")
    await _wait_for_prompt(gate)
    assert ui.events == ["auto_approval", "prompt"]
    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True


async def test_a_fresh_call_in_a_conversation_awaiting_its_repaint_waits_for_it(in_turn):
    ui = _UI()
    viewing = {"id": "a"}
    gate = _away_gate(ui, viewing, confirm={"run_command"})
    gate.leave("a")
    viewing["id"] = "b"
    gate.leave("b")
    viewing["id"] = "a"  # back in view, not yet repainted

    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await asyncio.sleep(0.01)
    assert ui.asked == [] and ui.alerts == []  # nothing drawn ahead of the repaint, and no card for a view in use

    await gate.show_waiting("a")
    await _wait_for_prompt(gate)
    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True


async def test_a_conversation_never_left_prompts_without_being_shown(in_turn):
    """The common case: the user stays where the turn runs, and no front end ever has to say so."""
    ui = _UI()
    gate = _away_gate(ui, {"id": "a"}, confirm={"run_command"})
    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _wait_for_prompt(gate)
    assert ui.asked == ["approve:run_command"] and ui.alerts == []
    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True


async def test_a_switch_between_the_escalation_card_and_the_prompt_waits(monkeypatch, in_turn):
    """The card is an await, and a switch landing in it happens before the call is registered for
    `leave` to reach, so the prompt asks once more as it registers and the call waits instead of
    drawing a prompt into the conversation the user moved to."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(False, "cannot be undone", "ollama:b")))
    viewing = {"id": "a"}

    class _SwitchingUI(_UI):
        async def show_auto_approval(self, *args, **kwargs):
            await super().show_auto_approval(*args, **kwargs)
            viewing["id"] = "b"
            gate.leave("a")

    ui = _SwitchingUI()
    gate = _away_gate(ui, viewing, review={"run_command"})
    gate.auto_approval = _auto()

    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _until(lambda: len(ui.alerts) == 1)
    assert ui.asked == []

    viewing["id"] = "a"
    await gate.show_waiting("a")
    await _wait_for_prompt(gate)
    assert ui.asked == ["approve:run_command"]
    assert len(ui.auto_approvals) == 1  # the escalation was already shown, so it is not shown twice
    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True


async def test_a_withdrawn_call_waits_for_the_repaint_even_when_its_conversation_is_still_in_view(in_turn):
    """Selecting the conversation already in view leaves it and lands back on it at once, and the page
    repaints it after the switch. A prompt drawn before `show_waiting` would land ahead of that repaint and
    be wiped by it, leaving a call waiting with nothing on screen to answer."""
    ui = _UI()
    gate = _away_gate(ui, {"id": "a"}, confirm={"run_command"})
    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _wait_for_prompt(gate)

    gate.leave("a")
    await _until(lambda: ui.retired_ids == ui.prompt_ids)
    await asyncio.sleep(0.01)
    assert len(ui.asked) == 1 and not gate.approval.pending
    assert ui.alerts == []  # the conversation is in view, so there is nowhere else to point the user

    await gate.show_waiting("a")
    await _wait_for_prompt(gate)
    assert len(ui.asked) == 2
    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True


async def test_showing_a_conversation_again_does_not_prompt_twice(in_turn):
    ui = _UI()
    gate = _away_gate(ui, {"id": "a"}, confirm={"run_command"})
    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _wait_for_prompt(gate)

    await gate.show_waiting("a")
    await gate.show_waiting("a")
    await asyncio.sleep(0.01)

    assert ui.asked == ["approve:run_command"]
    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True


async def test_a_stopped_turn_retires_its_waiting_card(in_turn):
    """A `/stop` (or deleting the conversation) is the one way a waiting call ends without the user, and
    a card left standing would point them at a question nothing is asking any more."""
    ui = _UI()
    gate = _away_gate(ui, {"id": "b"}, confirm={"run_command"})
    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _until(lambda: len(ui.alerts) == 1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert ui.retired_alerts == [ui.alert_groups[0]]
    assert ui.retired_ids == []  # no prompt was ever put up, so none is taken back
    assert gate.waiting_conversations() == []


async def test_an_unattended_turn_is_still_denied_and_never_waits(monkeypatch):
    """Nobody will come back to a scheduled task's turn, so waiting for them would hold the firing open
    until the process restarted."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _never_called("an unattended turn is not reviewable"))
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: "b", is_proactive=lambda: True, turn_conversation=lambda: "a")
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) == Denied(UNATTENDED_DENIAL)
    assert ui.alerts == [] and ui.asked == [] and ui.auto_approvals == []
    assert gate.waiting_conversations() == []


async def test_waiting_conversations_are_listed_oldest_first(in_turn):
    ui = _UI()
    turn = {"id": "c"}
    gate = _away_gate(ui, {"id": "b"}, turn=lambda: turn["id"], confirm={"run_command"})

    older = asyncio.create_task(gate.approve("assistant", "run_command", {}))
    await _until(lambda: len(ui.alerts) == 1)
    turn["id"] = "a"
    newer = asyncio.create_task(gate.approve("assistant", "run_command", {}))
    await _until(lambda: len(ui.alerts) == 2)

    assert gate.waiting_conversations() == ["c", "a"]
    for task in (older, newer):
        task.cancel()
    await asyncio.gather(older, newer, return_exceptions=True)


async def test_leaving_one_conversation_leaves_another_conversations_decision_alone():
    gate = _gate(_UI())

    async def prompt():
        return None

    task = asyncio.create_task(gate.decide(prompt, lambda raw, text: text, default="fallback"))
    await _until(lambda: gate.decision.pending)
    gate.leave("elsewhere")
    await asyncio.sleep(0)
    assert gate.decision.pending
    assert gate.resolve_reply("yes", "yes") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) == "yes"


# --- which conversation a reply may answer --------------------------------------------------------


async def test_a_typed_y_in_another_conversation_leaves_the_call_waiting(in_turn):
    viewing = {"id": "a"}
    gate = _away_gate(_UI(), viewing, confirm={"run_command"})
    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _wait_for_prompt(gate)

    viewing["id"] = "b"
    assert gate.resolve_reply("y", "y") is False  # an ordinary message in b, not an answer for a
    assert gate.approval.count == 1 and not task.done()

    viewing["id"] = "a"
    assert gate.resolve_reply("y", "y") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True


async def test_a_decision_filed_under_another_conversation_is_not_answered():
    viewing = {"id": "a"}
    gate = _away_gate(_UI(), viewing)

    async def prompt():
        return None

    task = asyncio.create_task(gate.decide(prompt, lambda raw, text: text, default="fallback"))
    await _until(lambda: gate.decision.pending)

    viewing["id"] = "b"
    assert gate.resolve_reply("approve", "approve") is False
    assert gate.decision.pending

    viewing["id"] = "a"
    assert gate.resolve_reply("approve", "approve") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) == "approve"


async def test_a_reply_naming_another_conversations_prompt_is_consumed_and_answers_nothing(in_turn):
    """A click names its prompt, and a click on one from a conversation no longer on screen must neither
    answer it nor start a turn saying "y"."""
    viewing = {"id": "a"}
    ui = _UI()
    gate = _away_gate(ui, viewing, confirm={"run_command"})
    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _wait_for_prompt(gate)

    viewing["id"] = "b"
    assert gate.resolve_reply("y", "y", approval_id=ui.prompt_ids[0]) is True
    assert gate.approval.count == 1 and not task.done()

    viewing["id"] = "a"
    assert gate.resolve_reply("y", "y", approval_id=ui.prompt_ids[0]) is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is True


# --- every decision is recorded under its tool call's id -----------------------------------------


@pytest.fixture
def approval_log():
    """The log a turn opens, and the id AIMU sets while it asks the gate about one call.

    Set in the test's own context, so a task the test creates copies both, as the per-call task AIMU
    dispatches a tool in copies the turn's.
    """
    log = ApprovalLog()
    log_token = current_approval_log.set(log)
    id_token = current_tool_call_id.set("toolu_1")
    try:
        yield log
    finally:
        current_tool_call_id.reset(id_token)
        current_approval_log.reset(log_token)


def _decided(log: ApprovalLog, call_id: str = "toolu_1") -> list[tuple[str, str]]:
    return [(event["by"], event["outcome"]) for event in log.decisions.get(call_id, [])]


async def test_an_escalated_then_allowed_call_records_both_in_order(monkeypatch, in_turn, approval_log):
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(False, "cannot be undone", "ollama:b")))
    gate = _gate(_UI())
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _answer_the_prompt(gate, "run_command", {"command": "rm -rf build"}, with_answer=True) is True

    assert _decided(approval_log) == [("reviewer", "escalated"), ("user", "allowed")]
    escalation = approval_log.decisions["toolu_1"][0]
    assert escalation["model"] == "ollama:b" and escalation["reason"] == "cannot be undone"
    assert escalation["agent"] == "assistant" and escalation["tool"] == "run_command"
    assert "arguments" not in escalation  # the transcript already holds them, beside the call


async def test_a_users_denial_is_recorded(in_turn, approval_log):
    gate = _gate(_UI())
    assert await _answer_the_prompt(gate, "execute_python", {"code": "1"}, with_answer=False) is False
    assert _decided(approval_log) == [("user", "denied")]


async def test_a_reviewer_approval_is_recorded_with_its_model_and_reason(monkeypatch, in_turn, approval_log):
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(True, "harmless", "ollama:b")))
    gate = _gate(_UI())
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) is True

    (event,) = approval_log.decisions["toolu_1"]
    assert (event["by"], event["outcome"], event["model"], event["reason"]) == (
        "reviewer",
        "allowed",
        "ollama:b",
        "harmless",
    )


async def test_an_off_screen_escalation_is_recorded_when_the_review_returns(monkeypatch, in_turn, approval_log):
    """Not when its deferred card is finally shown, so a switch during that card's send cannot lose it."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(False, "cannot be undone", "ollama:b")))
    ui = _UI()
    gate = _away_gate(ui, {"id": "b"}, review={"run_command"})
    gate.auto_approval = _auto()

    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "rm -rf build"}))
    await _until(lambda: len(ui.alerts) == 1)
    assert _decided(approval_log) == [("reviewer", "escalated")]
    assert ui.auto_approvals == []  # the card is still deferred

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_stopped_waiting_call_is_recorded_stopped(in_turn, approval_log):
    ui = _UI()
    gate = _away_gate(ui, {"id": "b"}, confirm={"run_command"})
    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "ls"}))
    await _until(lambda: len(ui.alerts) == 1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _decided(approval_log) == [("stopped", "denied")]


async def test_a_call_stopped_at_its_prompt_is_recorded_stopped(in_turn, approval_log):
    gate = _gate(_UI())
    task = asyncio.create_task(gate.approve("assistant", "execute_python", {"code": "1"}))
    await _wait_for_prompt(gate)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _decided(approval_log) == [("stopped", "denied")]


async def test_an_unattended_denial_is_recorded(approval_log):
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: "c1", is_proactive=lambda: True, turn_conversation=lambda: "c1")
    gate.policies = _policies(confirm={"edit_document"})

    assert await _settle_without_a_prompt(gate, "edit_document", {"path": "/idea.md"}) == Denied(UNATTENDED_DENIAL)

    assert _decided(approval_log) == [("unattended", "denied")]


async def test_an_ungated_call_records_nothing(approval_log):
    ui = _UI()
    gate = _gate(ui)
    assert await _settle_without_a_prompt(gate, "read_file", {"path": "/x"}) is True
    assert approval_log.decisions == {} and ui.decisions == []


async def test_a_call_without_an_id_is_decided_but_not_recorded(in_turn, approval_log, caplog):
    """A path that set no id still gets its answer; only the record, which could attach to nothing, is lost."""
    ui = _UI()
    gate = _gate(ui)
    token = current_tool_call_id.set(None)
    try:
        assert await _answer_the_prompt(gate, "execute_python", {"code": "1"}, with_answer=True) is True
    finally:
        current_tool_call_id.reset(token)
    assert approval_log.decisions == {} and ui.decisions == []
    assert "call id" in caplog.text


async def test_each_recorded_decision_reaches_the_channel_with_its_call(in_turn, approval_log):
    """A running turn's catch-up record takes each decision as it happens, so a switch-in mid-turn shows
    it; the item carries the call's name and arguments because the catch-up has no stored call to read."""
    ui = _UI()
    gate = _gate(ui)
    assert await _answer_the_prompt(gate, "execute_python", {"code": "1"}, with_answer=True) is True

    ((conversation, item),) = ui.decisions
    assert conversation == "c1"
    event = approval_log.decisions["toolu_1"][0]
    assert item == {
        "type": "approval_record",
        **event,
        "call_id": "toolu_1",
        "name": "execute_python",
        "arguments": {"code": "1"},
    }


async def test_the_call_id_is_the_one_set_when_the_gate_was_asked(monkeypatch, in_turn, approval_log):
    """Read once, before the gate's first await: whatever the context holds later is not this call's."""

    async def review(auto, *, tool, arguments):
        current_tool_call_id.set("toolu_other")
        return Outcome(True, "harmless", "ollama:b")

    monkeypatch.setattr("kokua.core.interaction.review_call", review)
    gate = _gate(_UI())
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) is True
    assert list(approval_log.decisions) == ["toolu_1"]


# --- a call or question with nowhere to be shown ---------------------------------------------------


def _conversationless_gate(ui) -> HumanGate:
    """A reactive gate whose turn names no conversation, which no turn path produces (invariant 3)."""
    gate = HumanGate(ui, active_id=lambda: "c1", is_proactive=lambda: False, turn_conversation=lambda: None)
    gate.policies = _policies(confirm={"execute_python"}, review={"run_command"})
    return gate


@pytest.mark.parametrize("tool", ["execute_python", "run_command"])
async def test_a_gated_call_with_no_turn_conversation_is_denied_rather_than_left_waiting(
    monkeypatch, in_turn, approval_log, caplog, tool
):
    """Waiting needs a conversation to wait for: nothing ever shows "no conversation", so the call would sit
    behind a card with no Open control, unseen by the settings refusal, holding a reload's drain forever.
    It fails closed instead, before any review, since a reviewer's approval would have nowhere to be reported."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _never_called("a call with nowhere to be shown"))
    ui = _UI()
    gate = _conversationless_gate(ui)
    gate.auto_approval = _auto()

    result = await asyncio.wait_for(gate.approve("assistant", tool, {"code": "1"}), timeout=_SETTLE_TIMEOUT)

    assert result == Denied(NO_CONVERSATION_DENIAL) and not result
    assert ui.asked == [] and ui.alerts == [] and gate.waiting_conversations() == []
    assert approval_log.decisions == {} and ui.decisions == []
    assert "no conversation" in caplog.text


async def test_a_decision_with_no_turn_conversation_takes_its_default(caplog):
    ui = _UI()
    gate = _conversationless_gate(ui)
    prompted: list[bool] = []

    async def prompt():
        prompted.append(True)

    answer = await asyncio.wait_for(
        gate.decide(prompt, lambda raw, text: raw, default="reject"), timeout=_SETTLE_TIMEOUT
    )

    assert answer == "reject"
    assert prompted == [] and ui.alerts == [] and not gate.decision.pending
    assert "no conversation" in caplog.text


async def test_a_decision_filed_under_no_conversation_is_not_answered_from_whatever_is_on_screen():
    """`decide` never files one there, so a decision under None is not one a reply on screen was meant
    for, and treating it as belonging to every conversation would let any of them answer it."""
    gate = HumanGate(_UI(), active_id=lambda: "c1", is_proactive=lambda: False, turn_conversation=lambda: "c1")
    asking = asyncio.create_task(gate.decision.ask(_noop, conversation_id=None))
    await _until(lambda: gate.decision.pending)

    assert gate.resolve_reply("approve", "approve") is False
    gate.leave("c1")
    await asyncio.sleep(0)
    assert not asking.done()  # nor is it withdrawn by leaving a conversation it was never filed under

    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)


# --- an escalation is drawn once ---------------------------------------------------------------------


async def test_an_off_screen_escalation_is_not_drawn_again_where_decisions_are_replayed(
    monkeypatch, in_turn, approval_log
):
    """The escalation reached the catch-up record when the review returned, so the history frame the user
    lands on already shows it beside the call; a live card before the prompt would say it a second time."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(False, "cannot be undone", "ollama:b")))
    ui = _UI()
    ui.replays_decisions = True
    viewing = {"id": "b"}
    gate = _away_gate(ui, viewing, review={"run_command"})
    gate.auto_approval = _auto()

    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "rm -rf build"}))
    await _until(lambda: len(ui.alerts) == 1)

    viewing["id"] = "a"
    await gate.show_waiting("a")
    await _wait_for_prompt(gate)
    assert ui.auto_approvals == []
    assert ui.events == ["alert", "prompt"]

    assert gate.resolve_reply("n", "n") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is False


async def test_an_on_screen_escalation_is_drawn_live_where_decisions_are_replayed(monkeypatch, in_turn):
    """Nothing repaints when the user never left, so the live card is the only place the escalation shows."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _answers(Outcome(False, "cannot be undone", "ollama:b")))
    ui = _UI()
    ui.replays_decisions = True
    gate = _gate(ui)
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    task = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "rm -rf build"}))
    await _wait_for_prompt(gate)
    assert ui.events == ["auto_approval", "prompt"]

    assert gate.resolve_reply("n", "n") is True
    assert await asyncio.wait_for(task, timeout=_SETTLE_TIMEOUT) is False


# --- a show counts only for the conversation in view ------------------------------------------------


async def test_a_show_for_a_conversation_already_left_again_does_nothing(in_turn):
    """A front end repaints A, and a concurrent move (an opening's select, a typed `/switch`) lands before
    its show does. That late show must not count: the user is elsewhere, so A's card stays up, and on
    their next visit A waits for that visit's own repaint rather than reading as already shown."""
    ui = _UI()
    viewing = {"id": "b"}
    gate = _away_gate(ui, viewing, confirm={"run_command"})
    first = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "one"}))
    await _until(lambda: len(ui.alerts) == 1)

    gate.leave("b")
    viewing["id"] = "a"  # the front end repaints A here
    gate.leave("a")
    viewing["id"] = "b"  # and the concurrent move lands before the front end's show
    await gate.show_waiting("a")
    await asyncio.sleep(0.01)  # a woken waiter would have re-raised its card by now
    assert ui.retired_alerts == [] and len(ui.alerts) == 1 and ui.asked == []

    gate.leave("b")
    viewing["id"] = "a"  # the next visit, not yet repainted
    second = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "two"}))
    await asyncio.sleep(0.01)
    assert ui.asked == []  # neither call prompts ahead of the repaint that would wipe it

    await gate.show_waiting("a")
    await _wait_for_prompts(gate, 2)
    for task in (first, second):
        task.cancel()
    await asyncio.gather(first, second, return_exceptions=True)
