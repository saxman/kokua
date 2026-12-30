"""An independent, context-free critic any workflow can reuse to check its own work.

The critic runs as a *fresh* agent holding only the system prompt it is given, so it sees none of the
calling conversation -- an independent judge, not the author defending its own work. It is a
*tool-using* critic: it runs a bounded tool-calling loop over a curated verification toolset
(`REVIEWER_TOOLS`: web lookup, arithmetic, and the current date/time) so it can check recency and
factual/numeric claims instead of rejecting anything it cannot verify from its input alone. The typed
verdict is then extracted in a second, tool-less structured call (`finalize_verdict`); that call stays
`use_tools=False` because a forced schema and forced tools conflict on most Anthropic models. The reviewer toolset
deliberately excludes the user's memory/documents, skills, MCP mutation, and every tool that writes
anywhere the model chose -- see `REVIEWER_TOOLS`.

What counts as approvable is the caller's, never this module's: the prompts are arguments, so a
workflow brings its own standard (see :mod:`kokua.workflows.planning.critics` for the pair deep
planning uses). These functions are module-level so a workflow can orchestrate bounded
reject-and-retry loops around them, and so tests can monkeypatch them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional, Union

from aimu import aio
from aimu.tools import builtin

from kokua.core.keep_alive import apply_keep_alive
from kokua.core.metrics import record_event

# The reviewer's verification toolset: an independent critic that can look things up and check
# arithmetic, but has no access to user state. web = get_weather/get_web_content/get_webpage_html/
# web_search/wikipedia;
# `calculate` for numeric claims; plus the current date/time (the original motivation: reviewers were
# rejecting correct recency claims for date-unawareness). Deliberately EXCLUDES the memory/document
# stores, skill authoring, and MCP add/remove.
#
# `calculate` rather than the whole `builtin.compute` group, because that group's other members are
# `execute_python` and `run_command`, which run arbitrary code with the user's privileges and no
# sandbox. A reviewer cannot be approval-gated (an autonomous critic has nobody to ask mid-review, and a
# gate it could not satisfy would just deadlock it), so mounting either one here would hand it a
# capability the approval policies (`[assistant.tools]`) exist to hold back, with the gate structurally unable to apply.
# Arithmetic is the only thing a verdict actually needs computed, and `calculate` covers it.
#
# Naming individual callables rather than groups is what kept that true through AIMU 0.31.0, which put
# `write_file` and `edit_file` *into* `builtin.fs`. Nothing here mounts `fs`, so nothing changed; had
# this line read `[*builtin.fs]` for the file reads a reviewer might want, the same release would have
# handed an ungateable agent a writer at any path. `web` is taken whole deliberately, being the one
# group whose every member only reads, and `tests/workflows/planning/test_reviewers.py` pins the
# absences against the shipped `[assistant.tools]` default so a name added there fails the suite until this
# toolset is re-checked.
REVIEWER_TOOLS: list[Callable] = [*builtin.web, builtin.calculate, builtin.get_current_date_and_time]

_VERDICT_PROMPT = (
    "Based on your assessment above, report your verdict: whether it is approved, the concrete issues "
    "(if any), and any suggestions."
)


@dataclass
class Verdict:
    """An independent reviewer's structured judgement of whatever it was asked to assess."""

    approved: bool
    issues: list[str] = field(default_factory=list)
    suggestions: str = ""


def reviewer_agent(
    model: Optional[str],
    system: str,
    tools: Optional[list[Callable]] = None,
    thinking: Optional[Union[bool, str]] = None,
    generate_kwargs: Optional[dict] = None,
    name: str = "reviewer",
    request_timeout_seconds: Optional[float] = None,
    model_keep_alive_seconds: Optional[int] = None,
) -> aio.Agent:
    """A fresh, context-free reviewer agent with the verification toolset (an independent, tool-using
    critic). ``tools`` overrides ``REVIEWER_TOOLS``, for a workflow that needs its judge grounded in a
    different (or narrower) toolset than the default. No ``tool_approval`` gate: the reviewer runs
    unattended, so the toolset is curated to hold nothing that would need one -- see ``REVIEWER_TOOLS``.
    Public so a workflow that needs a judge shaped differently (a debate round, a scored rubric) can
    build on the same independent agent instead of assembling its own.

    ``name`` is what a caller measuring cost sees: with no ``name=`` on construction, AIMU assigns a
    generated ``agent-<hex>`` unique to the Python object, which is stable for exactly one review and
    unreadable in an export meant for a person to read. ``"reviewer"`` is a sensible default for a
    caller with no finer-grained label to offer; a workflow that runs more than one kind of review (see
    ``workflows.planning.critics``) can pass its own, and every review from the same workflow round
    shares one name, so the export's per-agent breakdown groups them rather than listing one hex per
    call.

    ``thinking`` is the reviewer's reasoning effort and ``generate_kwargs`` its generation parameters,
    and both are the caller's to decide: a reviewer is not an ``[agents.*]`` agent, so
    ``[assistant].thinking`` and ``[assistant.generation]`` are the only tiers it has, exactly as
    ``[assistant].model`` is for the model above it. ``thinking`` is an agent field, so it applies to
    every turn of the review, including the typed verdict. ``request_timeout_seconds`` is the client's
    stall timeout, ``[assistant].request_timeout_seconds`` for a Kokua caller; ``None`` leaves the
    provider's own default, which for Ollama is no timeout at all.

    Wired to :func:`kokua.core.metrics.record_event` unconditionally, not a parameter: a critic builds
    its own client, so a caller's own scoped sink never reaches it, and a review's model turns are part
    of what the turn that asked for it cost. ``record_event`` is a module-level constant that reads the
    running turn off a contextvar when an event actually fires, so a reviewer built here reports into
    whichever turn is running at review time with no plumbing back to the caller.

    ``client.events`` is set as well as the agent's, because :func:`finalize_verdict` calls
    ``client.chat(..., schema=Verdict)`` directly, outside any ``run()``, where the agent's own
    ``events`` override never applies. That still leaves the verdict call itself uncounted: AIMU's
    structured (``schema=``) path returns before a turn event is ever emitted, on any client, so no sink
    can observe it. The tool-calling assessment that precedes it is fully counted; the one call that
    turns it into a typed ``Verdict`` is not, and nothing in this module can close that gap.
    """
    client = aio.client(model, system=system, timeout=request_timeout_seconds)
    apply_keep_alive(client, model_keep_alive_seconds)
    # Only when there is something to set: this is the tier above the model card's own tuned profile, so
    # an empty write would shadow it. The caller's to decide, like the model and the effort -- a reviewer
    # is no [agents.*] agent, so [assistant.generation] is the only tier it has.
    if generate_kwargs:
        client.default_generate_kwargs = dict(generate_kwargs)
    # Covers any call a caller makes directly on the client (finalize_verdict's schema= call included),
    # not just the agent's own run() loop, which has its own events= below.
    client.events = record_event
    # No `inbox=` here, deliberately: this agent is not one of `build_agent_specs`'s workers, so
    # nothing mints it a `core/messaging.py` address, and `toolsets/messaging.py`'s `send_message`
    # cannot refuse it the way it refuses a worker that forgot one. The two cases look identical from
    # the var's own side (neither ever calls `current_address.set`) but are not identical in what they
    # leave behind: a forgetful worker is wrapped by `core/subagents.py`'s `SubagentReporter`, which
    # clears the var to `None` before it runs, so it is refused; this agent is built and `run()` directly
    # by whichever turn asked for a review, with no spawn and so no bracket around it, so it inherits
    # the ambient address rather than `None` and would be refused by nothing. Safe today only because
    # `tools` is never Kokua's `messaging` (``REVIEWER_TOOLS`` is a fixed AIMU-only list the caller can
    # narrow but never widen with a Kokua toolset) and `ReviewerConfig` rejects a config-declared
    # `tools`/`delegates_to` by name at parse time, so nothing reaches this parameter with `messaging`
    # in it. Giving a reviewer real tools here would need an `inbox=` alongside, or this limit reopens
    # without a single line in `core/messaging.py` or `core/subagents.py` changing.
    return aio.Agent(
        client,
        tools=REVIEWER_TOOLS if tools is None else tools,
        max_iterations=6,  # bound verification cost
        final_answer_prompt=_VERDICT_PROMPT,  # force an assessment if it hits the cap mid-tool-call
        thinking=thinking,
        events=record_event,
        name=name,
    )


async def review(
    model: Optional[str],
    system: str,
    user_input: str,
    thinking: Optional[Union[bool, str]] = None,
    generate_kwargs: Optional[dict] = None,
    name: str = "reviewer",
    request_timeout_seconds: Optional[float] = None,
    model_keep_alive_seconds: Optional[int] = None,
) -> Verdict:
    """Run one context-free review: a bounded tool-calling assessment, then the typed verdict.

    The prompts are the caller's, not this module's: a critic is the reusable half (a fresh agent, a
    curated verification toolset, a typed verdict), while what counts as approvable is the workflow's
    own business. ``name`` is forwarded to :func:`reviewer_agent`, unchanged.
    """
    agent = reviewer_agent(
        model,
        system,
        thinking=thinking,
        generate_kwargs=generate_kwargs,
        name=name,
        request_timeout_seconds=request_timeout_seconds,
        model_keep_alive_seconds=model_keep_alive_seconds,
    )
    await agent.run(user_input)  # free-text tool-calling loop; assessment lands in the agent's client
    return await finalize_verdict(agent.model_client)


async def stream_review(
    model: Optional[str],
    system: str,
    user_input: str,
    thinking: Optional[Union[bool, str]] = None,
    generate_kwargs: Optional[dict] = None,
    name: str = "reviewer",
    request_timeout_seconds: Optional[float] = None,
    model_keep_alive_seconds: Optional[int] = None,
):
    """Open a streamed review. Returns ``(client, chunk_stream)``; the caller streams the chunks (the
    reviewer's prose reasoning and tool activity) then calls :func:`finalize_verdict`.

    Streamed rather than structured because a workflow that shows its work needs the reviewer's
    *reasoning* visible, and a structured (``schema=``) call cannot stream readable prose: it returns
    JSON, and on most models it is a forced tool that drops reasoning altogether (a few recent Anthropic
    models answer through native JSON output, which keeps reasoning but still returns only the JSON
    answer). So the assessment loop streams and the typed verdict
    is extracted from that reasoning afterwards, on the same client.
    """
    agent = reviewer_agent(
        model,
        system,
        thinking=thinking,
        generate_kwargs=generate_kwargs,
        name=name,
        request_timeout_seconds=request_timeout_seconds,
        model_keep_alive_seconds=model_keep_alive_seconds,
    )
    stream = await agent.run(user_input, stream=True)
    return agent.model_client, stream


async def finalize_verdict(client) -> Verdict:
    """Extract the structured verdict from the reviewer's assessment (now in ``client``'s context).

    Uncounted: AIMU's ``schema=`` path returns through ``_chat_structured`` before a turn event is
    emitted at all, on any client, so this call never reaches ``TurnMetrics`` no matter what ``client``
    is set to report to. A ``/plan`` turn's recorded cost is therefore short by exactly one model call
    per review round, with no qualifier able to say so, since the missing call never enters the count
    `_format_tokens` reports against.

    ``approved`` is narrowed to a real boolean here, at the one boundary where the dataclass is built
    from a model's JSON. That path constructs it with ``schema(**parsed)`` and validates no types, so a
    reviewer answering ``{"approved": "false"}`` yields the string ``"false"``, which is truthy, and
    every caller testing ``if verdict.approved`` would read a rejection as an approval. Narrowing at
    the boundary rather than at each call site keeps the four readers of that field (two decisions and
    two status labels in ``workflows.planning.runner``) from having to agree about it, and a value that
    is not ``True`` becomes "not approved", so the plan reaches the user instead of proceeding on a
    verdict nobody gave. The same coercion gap, with a sharper edge, is why
    ``core.auto_approval.decide`` tests identity.
    """
    verdict = await client.chat(_VERDICT_PROMPT, schema=Verdict, use_tools=False)
    verdict.approved = verdict.approved is True
    return verdict
