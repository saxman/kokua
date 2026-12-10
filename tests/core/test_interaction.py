"""The human-decision slot: one pending request, whatever vocabulary the asker brings."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from aimu.tools import Denied

from kokua.config.schema import AssistantConfig, ReviewerConfig
from kokua.core.approval import DEFAULT_POLICY, ApprovalPolicies, ApprovalPolicy
from kokua.core.auto_approval import AutoApproval, Outcome, Review, ReviewContext, current_review_context
from kokua.core.interaction import UNATTENDED_DENIAL, HumanGate, PendingApprovals, PendingRequest, _WITHDRAWN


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
    waiter with B's safe answer instead of A's own -- exactly what a conversation switch's
    `abandon_all()` does on every overlap, not just a contrived one.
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
    assert (
        approvals.resolve(False, conversation_id="a") is True
    )  # no yield in between: the first is answered, not yet gone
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
    def __init__(self):
        self.asked: list[str] = []
        self.asked_by: list[str | None] = []
        self.asked_for: list[str] = []  # the conversation each prompt was filed against
        self.auto_approvals: list[tuple[str, dict, bool, str, str, str]] = []
        self.auto_approval_agents: list[str | None] = []
        self.alerts: list[str] = []
        self.retired = 0
        self.prompt_ids: list[int | None] = []
        self.retired_ids: list[int | None] = []

    async def retire_prompt(self, prompt_id=None):
        self.retired += 1
        self.retired_ids.append(prompt_id)

    async def ask_approval(self, name, arguments, *, agent=None, conversation_id=None, prompt_id=None):
        self.asked.append(f"approve:{name}")
        self.asked_by.append(agent)
        self.asked_for.append(conversation_id)
        self.prompt_ids.append(prompt_id)

    async def show_auto_approval(self, name, arguments, *, approved, reason, model, conversation_id=None, agent=None):
        self.auto_approvals.append((name, arguments, approved, reason, model, conversation_id))
        self.auto_approval_agents.append(agent)

    async def alert(self, text, *, conversation_id=None, group=None):
        self.alerts.append(text)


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


async def test_abandoning_a_decision_answers_with_its_default():
    gate = _gate(_UI())

    async def prompt():
        return None

    task = asyncio.create_task(gate.decide(prompt, lambda raw, text: "parsed", default="fallback"))
    await asyncio.sleep(0)
    gate.abandon_all()
    assert await task == "fallback"


async def test_a_decision_on_a_turn_switched_away_from_takes_its_default():
    """The same rule a gated tool call gets, for the same reason: a question is only put to someone
    who is there to answer it. A plan review drawn into the conversation the user moved to asks them
    about a turn they are not reading, and the `plan_review` frame is not muted, so without this the
    page would draw it exactly there."""
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: "c1", is_proactive=lambda: False, turn_conversation=lambda: "elsewhere")

    asked = []

    async def prompt():
        asked.append("asked")

    answer = await asyncio.wait_for(
        gate.decide(prompt, lambda raw, text: "parsed", default="rejected", about="whether to proceed with its plan"),
        timeout=_SETTLE_TIMEOUT,
    )

    assert answer == "rejected"
    assert asked == []
    assert len(ui.alerts) == 1
    assert "whether to proceed with its plan" in ui.alerts[0]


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
    check already made, exactly as a round's second gated call does."""
    viewing = {"id": "c1"}
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: viewing["id"], is_proactive=lambda: False, turn_conversation=lambda: "c1")
    asked = []

    async def prompt():
        asked.append("asked")

    holds_the_slot = asyncio.create_task(gate.decide(prompt, lambda raw, text: raw, default="rejected"))
    queued = asyncio.create_task(gate.decide(prompt, lambda raw, text: raw, default="rejected"))
    async with asyncio.timeout(_SETTLE_TIMEOUT):
        while not gate.decision.pending:
            await asyncio.sleep(0.001)

    viewing["id"] = "c2"
    gate.abandon_all()

    assert await holds_the_slot == "rejected"
    try:
        assert await asyncio.wait_for(queued, timeout=_SETTLE_TIMEOUT) == "rejected"
    except TimeoutError:
        raise AssertionError("the queued question was put to the conversation the user switched to") from None
    assert asked == ["asked"]  # the one prompt, raised before the switch
    assert len(ui.alerts) == 1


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
    gate.abandon_all()
    assert await decision is None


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


async def test_a_turn_switched_away_from_is_never_reviewed(monkeypatch, in_turn):
    """Approving a call means reading it, and that turn is not on screen."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _never_called("a backgrounded turn is not reviewable"))
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: "c1", is_proactive=lambda: False, turn_conversation=lambda: "elsewhere")
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) is False

    assert ui.asked == []
    assert ui.auto_approvals == []
    assert len(ui.alerts) == 1  # the switched-away card, which says the call was denied


async def test_a_switch_during_the_review_denies_instead_of_approving(monkeypatch, in_turn):
    """The check above `review_call` is as old as the review by the time it answers.

    A review is a model call, up to `timeout_seconds` (10 by default), and the user can switch
    conversations inside that window. An approval reaching the tool then would run it on a turn that is
    not on screen, which is precisely what the switched-away denial exists to prevent, so the question
    is asked again afterwards. No card either: one saying "auto-approved" beside a call that was denied
    would be a false record, and the alert is the true one.
    """
    viewing = {"id": "c1"}

    async def switch_away_then_approve(auto, *, tool, arguments):
        viewing["id"] = "another-conversation"
        return Outcome(True, "runs the test suite", "ollama:b")

    monkeypatch.setattr("kokua.core.interaction.review_call", switch_away_then_approve)
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: viewing["id"], is_proactive=lambda: False, turn_conversation=lambda: "c1")
    gate.policies = _policies(review={"run_command"})
    gate.auto_approval = _auto()

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "rm -rf build"}) is False

    assert ui.asked == []
    assert ui.auto_approvals == []
    assert len(ui.alerts) == 1
    assert "denied automatically" in ui.alerts[0]


async def _wait_for_prompts(gate, count: int) -> None:
    """Wait, bounded, until `count` approvals are waiting at once. Raises `TimeoutError` if they never are."""
    async with asyncio.timeout(_SETTLE_TIMEOUT):
        while gate.approval.count < count:
            await asyncio.sleep(0.001)


async def test_a_switch_denies_every_waiting_approval(in_turn):
    """A conversation switch reaches every waiting call at once, so none can be answered by the wrong reader.

    AIMU dispatches a round's tool calls concurrently (`[assistant].concurrent_tools`, on by default), so
    two gated calls reach the gate at once and both are asked. A switch abandons both: an `approval` frame
    is never muted, so a prompt left live would sit in the conversation now on screen, and a yes there
    would run the tool on a turn nobody is watching.
    """
    viewing = {"id": "c1"}
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: viewing["id"], is_proactive=lambda: False, turn_conversation=lambda: "c1")
    gate.policies = _policies(confirm={"run_command"})

    first = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "one"}))
    second = asyncio.create_task(gate.approve("assistant", "run_command", {"command": "two"}))
    await _wait_for_prompts(gate, 2)

    viewing["id"] = "c2"
    gate.abandon_all()  # what a conversation switch does

    assert await asyncio.wait_for(first, timeout=_SETTLE_TIMEOUT) is False
    assert await asyncio.wait_for(second, timeout=_SETTLE_TIMEOUT) is False
    assert ui.asked_for == ["c1", "c1"]  # both filed against the turn's conversation, not the reader's
    assert sorted(ui.retired_ids) == sorted(ui.prompt_ids)  # each prompt retired, by its own id
    assert not gate.approval.pending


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


async def test_a_denial_that_never_asked_retires_nothing(monkeypatch, in_turn):
    """A call denied before the prompt put nothing on screen, so there is nothing to take back."""
    monkeypatch.setattr("kokua.core.interaction.review_call", _never_called("a backgrounded turn is not reviewable"))
    ui = _UI()
    gate = HumanGate(ui, active_id=lambda: "c1", is_proactive=lambda: False, turn_conversation=lambda: "elsewhere")
    gate.policies = _policies(confirm={"run_command"})

    assert await _settle_without_a_prompt(gate, "run_command", {"command": "ls"}) is False

    assert ui.asked == []
    assert ui.retired == 0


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
