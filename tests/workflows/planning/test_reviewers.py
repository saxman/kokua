"""Mock-only tests for adversarial plan + result review (monkeypatching the reviewer).

The shared critic (``kokua.workflows.critics``) is covered here rather than in a module of its own
because every one of its behaviors is reached through planning's two reviewers: those are the only
prompts in the repository, so a test of the critic's tool loop or its typed verdict is a test of a
planned turn's review round as well, and splitting them would only move the mock setup.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.helpers import MockAsyncModelClient
from kokua.config.schema import ReviewerConfig
from kokua.config.settings_sources import build_settings_table
from kokua.toolsets.planning import PLANNING_WORKFLOW
from kokua.workflows import critics
from kokua.workflows.planning import critics as review
from kokua.core.assistant import Assistant
from kokua.core.agents import build_registry
from kokua.registry.context import LiveState, ToolsetContext
from kokua.workflows.planning.runner import _tool_evidence
from kokua.config import AssistantConfig
from tests.channels import example_agents, planning_settings
from kokua.workflows.critics import Verdict

from aimu import aio
from aimu.aio.channels.base import Channel, ChannelMessage
from aimu.models import StreamingContentType


class FakeChannel(Channel):
    name = "fake"

    def __init__(self):
        self.sent: list = []  # (kind, text): "str" for a plain send, "stream" for a streamed send
        self.subagent: list = []  # sub-agent event dicts

    async def send_subagent(self, event) -> None:
        self.subagent.append(event)

    async def stream_activity(self, chunks, *, show_answer=False) -> str:
        # Mirror WebChannel: accumulate GENERATING (the answer) and return it; loop frames are display-only.
        parts = []
        async for chunk in chunks:
            if chunk.phase == StreamingContentType.GENERATING and isinstance(chunk.content, str):
                parts.append(chunk.content)
        return "".join(parts)

    async def receive(self):
        if False:
            yield None

    async def send(self, content, *, reply_to=None) -> None:
        if isinstance(content, str):
            self.sent.append(("str", content))
            return
        parts = []
        async for chunk in content:
            if chunk.phase == StreamingContentType.GENERATING:
                parts.append(chunk.content)
        self.sent.append(("stream", "".join(parts)))


def _config(tmp_path: Path, **overrides) -> AssistantConfig:
    base = {
        "data_dir": tmp_path,
        "agents": example_agents(),
        "entry_agent": "assistant",
        "toolset_settings": planning_settings(),
    }
    base.update(overrides)
    return AssistantConfig(**base)


def _verdicts(seq, monkeypatch, which):
    """Monkeypatch review.review_plan/review_result to return the given Verdicts in order."""
    calls = {"n": 0}

    async def fake(*args, **kwargs):
        v = seq[min(calls["n"], len(seq) - 1)]
        calls["n"] += 1
        return v

    monkeypatch.setattr(f"kokua.workflows.planning.critics.{which}", fake)
    return calls


REJECT = Verdict(approved=False, issues=["missing a verification step"], suggestions="add checks")
APPROVE = Verdict(approved=True)


# --- reviewer primitive ---------------------------------------------------------------------


def test_verdict_defaults():
    v = Verdict(approved=True)
    assert v.issues == [] and v.suggestions == ""


def test_reviewer_toolset_boundary():
    """The reviewer gets verification tools (date, web, arithmetic) but no access to user state."""
    names = {t.__name__ for t in critics.REVIEWER_TOOLS}
    # Present: the motivating date tool, web lookup, and arithmetic.
    assert {"get_current_date_and_time", "web_search", "get_web_content", "calculate"} <= names
    # Absent: the user's memory/documents, skill authoring, and MCP mutation.
    assert not (names & {"store_memory", "search_memories", "save_document", "search_documents"})
    assert not any(n in names for n in ("author_skill", "add_skill_script", "add_mcp_server", "remove_mcp_server"))


def test_reviewer_toolset_holds_nothing_the_approval_gate_would_have_to_cover():
    """A reviewer cannot be approval-gated (nobody to ask mid-review), so its toolset must contain no
    tool that needs a gate. Pinned against the shipped `confirm_tools` default rather than a literal
    list, so adding a name there fails here until the reviewer's toolset is re-checked.

    A shipped entry names a toolset, so the entries have to be expanded to tool names before they can be
    compared to anything. Intersecting the raw entries would pass no matter what the default held, which
    is the vacuous green this docstring's promise depends on not happening: `fs_write` matches no tool
    name, and `compute.execute_python` matches none either.

    The expansion mirrors `core.agents.gateable_tools` rather than calling it, because that function
    reads a `LiveState` filled in by wiring a whole assistant, and what this test needs is one question
    about one shipped toolset. An entry naming a toolset the registry does not have fails loudly here
    instead of contributing nothing, since a gate silently expanding to zero tools is the same vacuous
    green by a different route."""
    config = AssistantConfig()
    registry = build_registry(config)
    ctx = ToolsetContext(state=LiveState(config=config), agent=None, agent_name="reviewer")
    gated: set[str] = set()
    for entry in config.default_confirm:
        toolset, _, tool = entry.partition(".")
        assert toolset in registry, f"shipped gate {entry!r} names no toolset"
        if tool and tool != "*":
            gated.add(tool)
        else:
            provided = {fn.__name__ for fn in registry[toolset].build(ctx)}
            assert provided, f"shipped gate {entry!r} expands to no tools"
            gated |= provided

    names = {t.__name__ for t in critics.REVIEWER_TOOLS}
    assert not (names & gated)
    assert "execute_python" not in names  # the specific escape this guards: arbitrary code, unsandboxed
    assert "run_command" not in names  # and the same escape one step shorter: an unsandboxed shell
    # Shorter still, and the reason the `fs` group is not mounted here whole: AIMU 0.31.0 put these two
    # inside it, so `[*builtin.fs]` would have handed an ungateable agent a writer at any path.
    assert not (names & {"write_file", "edit_file"})


def test_reviewer_prompts_warn_about_stale_knowledge():
    """Both reviewers are told to verify with tools before flagging; only the result reviewer sees evidence."""
    assert "out of date" in review.PLAN_REVIEW_SYSTEM and "verify" in review.PLAN_REVIEW_SYSTEM.lower()
    assert "out of date" in review.RESULT_REVIEW_SYSTEM
    assert "Evidence section" in review.RESULT_REVIEW_SYSTEM  # evidence guidance
    assert "Evidence section" not in review.PLAN_REVIEW_SYSTEM


def test_tool_evidence_renders_and_truncates():
    """_tool_evidence renders tool results (labeled by call name), truncates long ones, and skips no-tool runs."""
    messages = [
        {"role": "assistant", "tool_calls": [{"function": {"name": "web_search", "arguments": {}}, "id": "a1"}]},
        {"role": "tool", "content": "FRESH-DATA", "tool_call_id": "a1"},  # name resolved via the call id
        {"role": "assistant", "content": "the answer"},
    ]
    evidence = _tool_evidence(messages)
    assert evidence == "- web_search: FRESH-DATA"
    assert _tool_evidence([{"role": "assistant", "content": "no tools used"}]) == ""
    truncated = _tool_evidence([{"role": "tool", "name": "t", "content": "y" * 100}], max_chars=10)
    assert truncated == "- t: " + "y" * 10 + " ...[truncated]"
    image_blocks = [{"type": "text", "text": "drew it"}, {"type": "image_url", "image_url": {"url": "data:..."}}]
    assert _tool_evidence([{"role": "tool", "name": "draw", "content": image_blocks}]) == "- draw: drew it"


async def test_review_result_includes_evidence_in_prompt(monkeypatch):
    """review_result threads evidence into the reviewer's user message; the default omits the block."""
    for evidence, expect in [("SRC-XYZ", True), ("", False)]:
        client = MockAsyncModelClient(["assessment", '{"approved": true, "issues": [], "suggestions": ""}'])
        client.model.supports_structured_output = False
        monkeypatch.setattr(
            "kokua.workflows.critics.reviewer_agent",
            lambda model, system, tools=None, **kwargs: aio.Agent(client, tools=[]),
        )
        reviewer = AssistantConfig(model="mock").reviewer_for("result")
        await review.review_result(reviewer, "do X", "PLAN", "ANSWER", evidence)
        first_user = client.messages[0]["content"]
        assert ("Evidence the agent gathered" in first_user) is expect
        assert ("SRC-XYZ" in first_user) is expect


async def test_reviewer_runs_tool_loop_then_extracts_verdict(monkeypatch):
    """A reviewer runs a bounded tool-calling assessment, then finalize_verdict parses the typed verdict."""
    # The mock's "tool" entry is one tool round: the tool call plus the follow-up prose. finalize_verdict
    # then makes one more (structured) call for the typed verdict.
    client = MockAsyncModelClient(
        ["tool", "prose after the tool call", '{"approved": true, "issues": [], "suggestions": ""}']
    )
    client.model.supports_structured_output = False  # route the verdict through the parse path

    def fake_reviewer_agent(model, system, tools=None, **kwargs):
        return aio.Agent(client, tools=[])  # tools irrelevant: the mock fakes the tool round

    monkeypatch.setattr("kokua.workflows.critics.reviewer_agent", fake_reviewer_agent)

    verdict = await review.review_plan(AssistantConfig(model="mock").reviewer_for("plan"), "do X", "PLAN")

    assert verdict.approved is True
    # The reviewer actually exercised a tool round before verdicting (not a single tool-less call).
    assert any(m.get("role") == "tool" for m in client.messages)


async def test_streamed_reviewer_streams_then_extracts_verdict(monkeypatch):
    """The streamed reviewer yields its assessment chunks, then finalize_verdict returns the verdict.

    Guards the two-phase streamed path (``stream_*`` must ``await agent.run(stream=True)`` to get an
    async iterator, then ``finalize_verdict`` on the same client)."""
    client = MockAsyncModelClient(
        ["tool", "streamed assessment", '{"approved": false, "issues": ["stale date"], "suggestions": ""}']
    )
    client.model.supports_structured_output = False
    monkeypatch.setattr(
        "kokua.workflows.critics.reviewer_agent",
        lambda model, system, tools=None, **kwargs: aio.Agent(client, tools=[]),
    )

    rc, stream = await review.stream_plan_review(AssistantConfig(model="mock").reviewer_for("plan"), "do X", "PLAN")
    parts = [ch.content async for ch in stream if ch.phase == StreamingContentType.GENERATING]
    verdict = await critics.finalize_verdict(rc)

    assert "streamed assessment" in "".join(parts)
    assert any(m.get("role") == "tool" for m in client.messages)
    assert verdict.approved is False and verdict.issues == ["stale date"]


# --- adversarial plan review ----------------------------------------------------------------


async def test_plan_review_replans_then_approves(tmp_path, monkeypatch):
    calls = _verdicts([REJECT, APPROVE], monkeypatch, "review_plan")
    channel = FakeChannel()
    client = MockAsyncModelClient(["PLAN1", "PLAN2", "ANSWER"])  # plan, replan, execute
    assistant = await Assistant.create(
        _config(tmp_path, toolset_settings=planning_settings(plan_review_agent=True)), channel, client=client
    )

    await assistant._handle(
        ChannelMessage(text="do X", channel="fake"), conversation_id=assistant._active_id, workflow=PLANNING_WORKFLOW
    )

    assert calls["n"] == 2  # reviewed twice (reject then approve)
    # The re-planned plan (PLAN2) was shown and executed; the answer came through.
    assert any(kind == "str" and "PLAN2" in text for kind, text in channel.sent)
    assert any("ANSWER" in text for _, text in channel.sent)


async def test_plan_review_exhausts_and_surfaces_critique(tmp_path, monkeypatch):
    _verdicts([REJECT], monkeypatch, "review_plan")  # always rejects
    channel = FakeChannel()
    client = MockAsyncModelClient(["PLAN1", "PLAN2", "ANSWER"])
    assistant = await Assistant.create(
        _config(tmp_path, toolset_settings=planning_settings(plan_review_agent=True, review_rounds=1)),
        channel,
        client=client,
    )

    await assistant._handle(
        ChannelMessage(text="do X", channel="fake"), conversation_id=assistant._active_id, workflow=PLANNING_WORKFLOW
    )

    # review_rounds=1 -> one replan, then proceed with the best plan plus surfaced concerns.
    assert any("remaining concerns" in text.lower() for kind, text in channel.sent if kind == "str")
    assert any("ANSWER" in text for _, text in channel.sent)


# --- adversarial result review --------------------------------------------------------------


async def test_result_review_revises_then_approves(tmp_path, monkeypatch):
    _verdicts([REJECT, APPROVE], monkeypatch, "review_result")
    channel = FakeChannel()
    client = MockAsyncModelClient(["PLAN", "ANS1", "ANS2"])  # plan, execute, revise
    assistant = await Assistant.create(
        _config(tmp_path, toolset_settings=planning_settings(result_review=True)), channel, client=client
    )

    await assistant._handle(
        ChannelMessage(text="do X", channel="fake"), conversation_id=assistant._active_id, workflow=PLANNING_WORKFLOW
    )

    # Result review disables streaming: the answer arrives as a plain-string send, and it's the revised one.
    answer_sends = [text for kind, text in channel.sent if kind == "str" and "ANS" in text]
    assert answer_sends and "ANS2" in answer_sends[-1]
    # Clean history: the user's own words + the final answer.
    msgs = assistant._agent.model_client.messages
    assert msgs[-2] == {"role": "user", "content": "do X"}
    assert msgs[-1]["role"] == "assistant" and "ANS2" in msgs[-1]["content"]


async def test_result_review_exhausts_and_notes_issues(tmp_path, monkeypatch):
    _verdicts([REJECT], monkeypatch, "review_result")  # never approves
    channel = FakeChannel()
    client = MockAsyncModelClient(["PLAN", "ANS1", "ANS2"])
    assistant = await Assistant.create(
        _config(tmp_path, toolset_settings=planning_settings(result_review=True, review_rounds=1)),
        channel,
        client=client,
    )

    await assistant._handle(
        ChannelMessage(text="do X", channel="fake"), conversation_id=assistant._active_id, workflow=PLANNING_WORKFLOW
    )

    assert any("unresolved issues" in text.lower() for kind, text in channel.sent if kind == "str")


async def test_result_review_receives_executor_evidence(tmp_path, monkeypatch):
    """The executor's tool transcript is extracted and passed to the result reviewer as evidence."""
    captured = {}

    async def fake_review_result(model, request, plan, answer, evidence="", **kwargs):
        captured["evidence"] = evidence
        return APPROVE

    monkeypatch.setattr("kokua.workflows.planning.critics.review_result", fake_review_result)
    channel = FakeChannel()
    # planning: PLAN; executor does a tool round ("tool" -> "ANS") then a continuation turn ("FINAL").
    client = MockAsyncModelClient(["PLAN", "tool", "ANS", "FINAL"])
    assistant = await Assistant.create(
        _config(tmp_path, toolset_settings=planning_settings(result_review=True)), channel, client=client
    )

    await assistant._handle(
        ChannelMessage(text="do X", channel="fake"), conversation_id=assistant._active_id, workflow=PLANNING_WORKFLOW
    )

    # The evidence carries the executor's tool result (the mock's tool round), not just the final answer.
    assert "tool result" in captured["evidence"] and "mock_tool" in captured["evidence"]


# --- sub-agent display (frames + persistence) -----------------------------------------------


async def test_plan_review_emits_and_records_subagent(tmp_path, monkeypatch):
    _verdicts([REJECT, APPROVE], monkeypatch, "review_plan")
    channel = FakeChannel()
    client = MockAsyncModelClient(["PLAN1", "PLAN2", "ANSWER"])
    assistant = await Assistant.create(
        _config(tmp_path, toolset_settings=planning_settings(plan_review_agent=True)), channel, client=client
    )

    await assistant._handle(
        ChannelMessage(text="do X", channel="fake"), conversation_id=assistant._active_id, workflow=PLANNING_WORKFLOW
    )

    # Each round emits a running card then its verdict: reject (round 0), approve (round 1).
    assert [e["status"] for e in channel.subagent] == ["running", "rejected", "running", "approved"]
    assert all(e["role"] == "Plan reviewer" for e in channel.subagent)
    # Verdicts are recorded under the turn's user-message index for replay (no "running" persisted).
    recorded = [e for lst in assistant._session.metadata.get("subagent", {}).values() for e in lst]
    assert [e["status"] for e in recorded] == ["rejected", "approved"]


async def test_result_review_emits_and_records_subagent(tmp_path, monkeypatch):
    _verdicts([REJECT, APPROVE], monkeypatch, "review_result")
    channel = FakeChannel()
    client = MockAsyncModelClient(["PLAN", "ANS1", "ANS2"])
    assistant = await Assistant.create(
        _config(tmp_path, toolset_settings=planning_settings(result_review=True)), channel, client=client
    )

    await assistant._handle(
        ChannelMessage(text="do X", channel="fake"), conversation_id=assistant._active_id, workflow=PLANNING_WORKFLOW
    )

    assert [e["status"] for e in channel.subagent] == ["running", "rejected", "running", "approved"]
    assert all(e["role"] == "Result reviewer" for e in channel.subagent)
    assert assistant._session.metadata.get("subagent")  # recorded for replay


# --- settings -------------------------------------------------------------------------------


async def test_settings_carry_review_flags(tmp_path):
    """The panel reaches a planning flag under its namespaced wire key, and applying one lands in the
    toolset's own section -- the same place the workflow reads it from."""
    channel = FakeChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    s = assistant.current_settings()
    assert s["planning.plan_review_agent"] is False and s["planning.result_review"] is False

    await assistant.apply_settings(
        {"planning.plan_review_agent": True, "planning.result_review": True, "generate_kwargs": {}}
    )
    section = assistant._config.toolset_settings["planning"]
    assert section["plan_review_agent"] is True and section["result_review"] is True


def test_sanitize_keeps_review_flags():
    """Through the live table, since these are the planning toolset's declarations rather than core
    entries: a core-only table would drop both keys as unknown."""
    result = build_settings_table().sanitize({"planning.plan_review_agent": True, "planning.result_review": False})
    assert result["planning.plan_review_agent"] is True and result["planning.result_review"] is False


# --- reviewer thinking effort ---------------------------------------------------------------


def test_reviewer_agent_carries_the_thinking_it_is_given(monkeypatch):
    """A reviewer is not an [agents.*] agent, so the [assistant] default is the only tier it has."""
    monkeypatch.setattr(aio, "client", lambda model, system=None, **kwargs: MockAsyncModelClient([]))
    assert critics.reviewer_agent(None, "Judge it.", thinking="high").thinking == "high"
    assert critics.reviewer_agent(None, "Judge it.", thinking=False).thinking is False
    assert critics.reviewer_agent(None, "Judge it.").thinking is None


async def test_the_configured_thinking_reaches_every_planning_reviewer(monkeypatch):
    """[assistant].thinking has to reach the reviewers through all four planning wrappers, not just the
    two non-streamed ones, or a verbose planned turn would review at a different effort than a quiet
    one. Effort now arrives through ``reviewer_for``, which falls back to ``[assistant].thinking`` when
    no ``[reviewers.<name>]`` table declares its own, so driving the wrappers with its answer is what
    exercises the real path rather than a value no caller actually produces."""

    class _StubAgent:
        def __init__(self):
            self.model_client = MockAsyncModelClient([])

        async def run(self, *args, **kwargs):
            return ""

    seen: list = []

    def fake_reviewer(model, system, tools=None, thinking=None, generate_kwargs=None, name=None, **kwargs):
        seen.append(thinking)
        return _StubAgent()

    async def fake_finalize(client):
        return APPROVE

    monkeypatch.setattr(critics, "reviewer_agent", fake_reviewer)
    monkeypatch.setattr(critics, "finalize_verdict", fake_finalize)

    config = AssistantConfig(thinking="high")
    await review.review_plan(config.reviewer_for("plan"), "req", "plan")
    await review.review_result(config.reviewer_for("result"), "req", "plan", "answer")
    await review.stream_plan_review(config.reviewer_for("plan"), "req", "plan")
    await review.stream_result_review(config.reviewer_for("result"), "req", "plan", "answer")

    assert seen == ["high"] * 4


# --- reviewer generation parameters ----------------------------------------------------------


def _recording_client_factory(seen: list):
    def fake_client(model, system=None, **kwargs):
        client = MockAsyncModelClient([])
        client.default_generate_kwargs = {}
        client.request_timeout = kwargs.get("timeout")
        seen.append(client)
        return client

    return fake_client


def test_reviewer_agent_carries_the_generation_parameters_it_is_given(monkeypatch):
    """A reviewer is not an [agents.*] agent, so the [assistant] default is the only tier it has."""
    seen: list = []
    monkeypatch.setattr(aio, "client", _recording_client_factory(seen))

    critics.reviewer_agent(None, "Judge it.", generate_kwargs={"temperature": 0.2})

    assert seen[-1].default_generate_kwargs == {"temperature": 0.2}


def test_reviewer_agent_leaves_a_client_untouched_when_given_nothing(monkeypatch):
    """Absent must stay absent: the tier sits above the model card's own tuned profile."""
    seen: list = []
    monkeypatch.setattr(aio, "client", _recording_client_factory(seen))

    critics.reviewer_agent(None, "Judge it.")

    assert seen[-1].default_generate_kwargs == {}


async def test_the_configured_generation_reaches_every_planning_reviewer(monkeypatch):
    """All four wrappers, not just the two non-streamed ones, or a verbose planned turn would review
    with different parameters than a quiet one. Generation now arrives through ``reviewer_for``, which
    merges ``[assistant.generation]`` with any ``[reviewers.<name>].generation`` per key, so driving the
    wrappers with its answer exercises the real path."""

    class _StubAgent:
        def __init__(self):
            self.model_client = MockAsyncModelClient([])

        async def run(self, *args, **kwargs):
            return ""

    seen: list = []

    def fake_reviewer(model, system, tools=None, thinking=None, generate_kwargs=None, name=None, **kwargs):
        seen.append(generate_kwargs)
        return _StubAgent()

    async def fake_finalize(client):
        return APPROVE

    monkeypatch.setattr(critics, "reviewer_agent", fake_reviewer)
    monkeypatch.setattr(critics, "finalize_verdict", fake_finalize)

    parameters = {"context_length": 32768}
    config = AssistantConfig(generation=parameters)
    await review.review_plan(config.reviewer_for("plan"), "req", "plan")
    await review.review_result(config.reviewer_for("result"), "req", "plan", "answer")
    await review.stream_plan_review(config.reviewer_for("plan"), "req", "plan")
    await review.stream_result_review(config.reviewer_for("result"), "req", "plan", "answer")

    assert seen == [parameters] * 4


async def test_the_request_timeout_reaches_every_planning_reviewers_client(monkeypatch):
    """All four wrappers: a stalled critic holds a /plan turn exactly as a stalled agent holds any turn."""
    seen: list = []
    monkeypatch.setattr(aio, "client", _recording_client_factory(seen))

    async def fake_finalize(client):
        return APPROVE

    async def no_run(self, *args, **kwargs):
        return ""

    monkeypatch.setattr(critics, "finalize_verdict", fake_finalize)
    monkeypatch.setattr(critics.aio.Agent, "run", no_run)

    config = AssistantConfig(request_timeout_seconds=42.0)
    await review.review_plan(config.reviewer_for("plan"), "req", "plan")
    await review.review_result(config.reviewer_for("result"), "req", "plan", "answer")
    await review.stream_plan_review(config.reviewer_for("plan"), "req", "plan")
    await review.stream_result_review(config.reviewer_for("result"), "req", "plan", "answer")

    assert [client.request_timeout for client in seen] == [42.0] * 4


# --- reviewer persona (config-declared model, effort, standard) ------------------------------


_PERSONA_CASES = [
    pytest.param("review_plan", "plan", ("do a thing", "the plan"), id="review_plan"),
    pytest.param("review_result", "result", ("do a thing", "the plan", "the answer"), id="review_result"),
    pytest.param("stream_plan_review", "plan", ("do a thing", "the plan"), id="stream_plan_review"),
    pytest.param("stream_result_review", "result", ("do a thing", "the plan", "the answer"), id="stream_result_review"),
]


@pytest.mark.parametrize("wrapper_name, reviewer_name, call_args", _PERSONA_CASES)
async def test_each_wrapper_carries_its_reviewers_persona_and_falls_back_to_its_own_prompt(
    monkeypatch, wrapper_name, reviewer_name, call_args
):
    """Every one of the four wrappers has to both honor a declared ``[reviewers.<name>]`` table and, when
    none is declared, fall back to *its own* shipped prompt: ``review_plan``/``stream_plan_review`` to
    ``PLAN_REVIEW_SYSTEM``, ``review_result``/``stream_result_review`` to ``RESULT_REVIEW_SYSTEM``.

    Asserting only that a declared ``system_message`` arrives would pass even if two wrappers' fallback
    constants were swapped: a declared prompt overrides either way and never exercises the constant at
    all. The fallback assertion below is what a swapped constant actually fails, since it pins each
    wrapper's undeclared case to the one constant that wrapper owns, not just "some" shipped prompt.
    """
    from kokua.workflows.planning.prompts import PLAN_REVIEW_SYSTEM, RESULT_REVIEW_SYSTEM

    fallback_system = PLAN_REVIEW_SYSTEM if reviewer_name == "plan" else RESULT_REVIEW_SYSTEM
    seen = {}

    async def fake_review(model, system, user_input, thinking=None, generate_kwargs=None, name="reviewer", **kwargs):
        seen.update(model=model, system=system, thinking=thinking)
        return review.critics.Verdict(approved=True)

    async def fake_stream_review(
        model, system, user_input, thinking=None, generate_kwargs=None, name="reviewer", **kwargs
    ):
        seen.update(model=model, system=system, thinking=thinking)
        return None, None  # (client, chunk_stream); nothing here consumes either half

    monkeypatch.setattr(review.critics, "review", fake_review)
    monkeypatch.setattr(review.critics, "stream_review", fake_stream_review)
    wrapper = getattr(review, wrapper_name)

    declared = AssistantConfig(
        model="ollama:a",
        thinking="high",
        reviewers={reviewer_name: ReviewerConfig(model="ollama:b", thinking=False, system_message="my standard")},
    )
    await wrapper(declared.reviewer_for(reviewer_name), *call_args)
    assert seen["model"] == "ollama:b"
    assert seen["thinking"] is False
    assert seen["system"] == "my standard"

    undeclared = AssistantConfig(model="ollama:a")
    await wrapper(undeclared.reviewer_for(reviewer_name), *call_args)
    assert seen["model"] == "ollama:a"
    assert seen["system"] == fallback_system
