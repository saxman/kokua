"""Reading the capability registry, and composing a worker from what it holds."""

import pytest
from aimu.tools import tool as aimu_tool
from aimu.tools.builtin import SUBAGENT_SPEC_KEYS

from kokua.config.schema import AgentConfig, AssistantConfig
from kokua.core.agents import aimu_spec
from kokua.toolsets.capabilities import (
    DEFAULT_SUBAGENT_NAME,
    TOOLSET,
    _catalogue,
    _compose_spec,
    make_capability_tools,
)
from kokua.registry.context import LiveState, ToolsetContext
from tests.helpers import allow_all_gates
from kokua.registry.registry import Toolset, ToolsetError, register


def _named_tool(name: str):
    async def fn() -> str:
        return "ok"

    fn.__name__ = fn.__qualname__ = name
    fn.__doc__ = f"The {name} tool."
    return aimu_tool(fn)


def _toolset(name: str, *, tools=None, **kwargs) -> Toolset:
    """A toolset holding one tool of its own unless ``tools`` says otherwise, since composing from one
    that holds none is refused (see the empty-toolset tests below)."""
    tools = [_named_tool(f"{name}_tool")] if tools is None else list(tools)
    return Toolset(name=name, description=f"{name} description", build=lambda ctx: list(tools), **kwargs)


def _state(tmp_path, *, sources=None, **config_kwargs) -> LiveState:
    """A LiveState over a small registry, with one agent so `select` has an entry point to compare to."""
    config = AssistantConfig(
        data_dir=tmp_path,
        agents={"assistant": AgentConfig(available=["capabilities"])},
        **config_kwargs,
    )
    sources = sources if sources is not None else [("AIMU capability", [_toolset("web"), _toolset("fs")])]
    return LiveState(gate_for=allow_all_gates, config=config, registry=register(sources))


def _tools_by_name(state) -> dict:
    return {
        fn.__name__: fn
        for fn in make_capability_tools(ToolsetContext(state=state, agent=object(), agent_name="assistant"))
    }


@aimu_tool
async def _sample_tool() -> str:
    """A tool a test toolset can hand to a composed worker."""
    return "ok"


def _spec(state, *, name="quote-checker", tools=("web",), instructions="Check the quote.", extra_tools=None):
    return _compose_spec(name, list(tools), instructions, state, extra_tools=extra_tools, model="ollama:test")


class _RecordingSpawn:
    """Stands in for AIMU's spawn-tool factory, which builds a real model client per call.

    The dispatch path cannot run against MockAsyncModelClient because `make_async_subagent_tool`
    constructs its own client per spawn, so what is worth asserting here is the call it would make, and
    the agent its `build_agent` would return for a given type.
    """

    def __init__(self):
        self.calls = []

    def __call__(self, model, **kwargs):
        self.calls.append({"model": model, **kwargs})

        async def spawn_subagent(agent_type: str, task: str, ctx=None) -> str:
            return f"{agent_type} ran: {task}"

        return spawn_subagent

    def agent(self, agent_type: str, call: int = 0):
        """The agent a spawn of ``agent_type`` would run, built from the ``call``-th factory call."""
        from tests.helpers import MockAsyncModelClient

        return self.calls[call]["build_agent"](agent_type, MockAsyncModelClient([]))


def _recording(monkeypatch) -> _RecordingSpawn:
    """Patches the factory where Kokua's one spawn-tool builder binds it, `kokua.core.agents`."""
    spawn = _RecordingSpawn()
    monkeypatch.setattr("kokua.core.agents.make_async_subagent_tool", spawn)
    return spawn


def _compose(state, monkeypatch):
    spawn = _recording(monkeypatch)
    return _tools_by_name(state)["compose_subagent"], spawn


def test_core_names_this_tool_the_way_the_toolset_does(tmp_path):
    """`core/transcripts.py` cannot import a toolset, so it carries the tool's name as a literal of its
    own, and a card stands in for this call only while the two agree."""
    from kokua.core.transcripts import COMPOSE_SUBAGENT_TOOL_NAME

    assert COMPOSE_SUBAGENT_TOOL_NAME in _tools_by_name(_state(tmp_path))


async def test_compose_subagent_declares_its_call_to_the_card_for_the_length_of_the_spawn(tmp_path, monkeypatch):
    """The worker's card stands in for this call's tool block, so it needs the call's own arguments,
    the capability names above all, and AIMU tells the observer only the role and the task."""
    from kokua.core.subagents import spawn_call

    seen = []

    def factory(model, **kwargs):
        async def spawn_subagent(agent_type: str, task: str, ctx=None) -> str:
            seen.append(spawn_call.get())
            return "ran"

        return spawn_subagent

    monkeypatch.setattr("kokua.core.agents.make_async_subagent_tool", factory)
    compose = _tools_by_name(_state(tmp_path))["compose_subagent"]
    await compose("quote-checker", "Check AAPL.", ["web"], "Check quotes.")

    assert seen == [
        {
            "tool": "compose_subagent",
            "arguments": {
                "name": "quote-checker",
                "tools": ["web"],
                "instructions": "Check quotes.",
                "task": "Check AAPL.",
            },
        }
    ]
    assert spawn_call.get() is None, "the declaration must not outlive the spawn"


async def test_compose_subagent_hands_the_calling_run_to_the_worker_as_its_parent(tmp_path, monkeypatch):
    """A composed worker's run is parented to the run that called compose_subagent, the way AIMU's own
    spawn tool parents a named sub-agent; without it the worker's rounds never reach its card."""
    from aimu.tools.context import ToolContext

    received = []

    def factory(model, **kwargs):
        async def spawn_subagent(agent_type: str, task: str, ctx=None) -> str:
            received.append(ctx)
            return "ran"

        return spawn_subagent

    monkeypatch.setattr("kokua.core.agents.make_async_subagent_tool", factory)
    compose = _tools_by_name(_state(tmp_path))["compose_subagent"]
    await compose("quote-checker", "Check AAPL.", ["web"], "Check quotes.", ctx=ToolContext(run_id="lead-1"))

    assert [ctx.run_id for ctx in received] == ["lead-1"]


def test_compose_subagent_does_not_show_its_context_to_the_model(tmp_path):
    spec = _tools_by_name(_state(tmp_path))["compose_subagent"].__tool_spec__
    assert "ctx" not in spec["function"]["parameters"]["properties"]


async def test_list_capabilities_reports_every_name_with_its_provider_and_description(tmp_path):
    listing = await _tools_by_name(_state(tmp_path))["list_capabilities"]()
    assert "web [AIMU capability]: web description" in listing
    assert "fs [AIMU capability]: fs description" in listing


async def test_list_capabilities_sorts_by_name(tmp_path):
    listing = await _tools_by_name(_state(tmp_path))["list_capabilities"]()
    assert listing.index("fs [") < listing.index("web [")


async def test_list_capabilities_filters_on_name_and_description(tmp_path):
    sources = [("MCP server", [Toolset(name="stocks", description="Quotes and trades.", build=lambda ctx: [])])]
    sources.append(("AIMU capability", [_toolset("web")]))
    listing = await _tools_by_name(_state(tmp_path, sources=sources))["list_capabilities"](filter="quotes")
    assert "stocks" in listing
    assert "web" not in listing


async def test_list_capabilities_says_so_when_nothing_matches(tmp_path):
    listing = await _tools_by_name(_state(tmp_path))["list_capabilities"](filter="zzz")
    assert "zzz" in listing
    assert "No capability" in listing


async def test_list_capabilities_omits_its_own_entry(tmp_path):
    """The agent reading the catalogue already holds this toolset; listing it back is noise, and it
    would invite naming it to compose_subagent, which only earns a rejection."""
    sources = [("core", [_toolset("capabilities")]), ("AIMU capability", [_toolset("web")])]
    listing = await _tools_by_name(_state(tmp_path, sources=sources))["list_capabilities"]()
    assert "capabilities [" not in listing
    assert "web [" in listing


async def test_list_capabilities_never_builds_a_toolset(tmp_path):
    """Discovery must not pay build()'s side effects to answer a question: `memory` instantiates a
    store and loads an embedding model, and a plugin's build may fail outright."""
    built = []

    def _explode(ctx):
        built.append(True)
        raise AssertionError("build() must not run during discovery")

    sources = [("plugin", [Toolset(name="boom", description="Never built.", build=_explode)])]
    await _tools_by_name(_state(tmp_path, sources=sources))["list_capabilities"]()
    assert built == []


def test_the_toolset_is_cross_cutting_and_not_entry_point_only():
    """Cross-cutting so a lean supervisor declaring it still reads as lean to the delegation guidance;
    not entry-point-only because a composed worker holding it is how recursion works."""
    assert TOOLSET.cross_cutting
    assert not TOOLSET.entry_point_only


def test_the_toolset_declares_a_hot_max_depth_setting():
    settings = {setting.key: setting for setting in TOOLSET.settings}
    assert settings["max_depth"].kind is int
    assert settings["max_depth"].default == 1
    assert settings["max_depth"].hot


def test_aimu_sees_only_the_keys_it_applies_of_a_composed_spec(tmp_path):
    """AIMU's builder mode refuses any key beyond the label, model, and generation parameters, so the
    projection Kokua hands it must stay inside that set even as the composed spec grows."""
    spec = _spec(_state(tmp_path))
    assert set(aimu_spec(spec)) <= {"system_message", "model", "generate_kwargs"}
    assert set(aimu_spec(spec)) <= SUBAGENT_SPEC_KEYS


def test_a_composed_worker_carries_its_composed_gate(tmp_path):
    state = _state(tmp_path)
    state.gate_for = lambda agent: ("gate", agent)
    assert _spec(state, name="x")["tool_approval"] == ("gate", "composed:x")


def test_compose_spec_gives_the_composed_worker_its_own_inbox(tmp_path):
    """A composed worker needs an inbox of its own. Without one it never opens a reader, never mints
    an address on the bus, and `core/messaging.py`'s `current_address` is left holding whatever its
    caller set -- so a composed worker's message would be sent under the address of the agent that
    composed it. That is reachable on the shipped `[agents.assistant].tools`, which holds both
    `capabilities` and `messaging`, rather than hypothetical. `WORKER_SOURCE`, not
    `ENTRY_SOURCE`: a composed worker is an independent run, not the conversation's own cursor, the
    same distinction `build_agent_specs` draws for a declared one."""
    from kokua.core.messaging import WORKER_SOURCE

    assert _spec(_state(tmp_path))["inbox"] is WORKER_SOURCE


def test_compose_spec_builds_the_named_toolsets_tools(tmp_path):
    sources = [("AIMU capability", [_toolset("web", tools=[_sample_tool])])]
    spec = _spec(_state(tmp_path, sources=sources))
    assert [fn.__name__ for fn in spec["tools"]] == ["_sample_tool"]


def test_compose_spec_appends_each_toolsets_guidance_to_the_instructions(tmp_path):
    """A capability's usage instructions travel with it into an ad-hoc worker exactly as they do into a
    declared one, so installing a toolset brings the words that make the model use it."""
    guided = _toolset("web", guidance=" Search before answering.")
    spec = _spec(_state(tmp_path, sources=[("AIMU capability", [guided])]))
    assert spec["system_message"] == "Check the quote. Search before answering."


def test_compose_spec_falls_back_to_default_instructions_when_given_none(tmp_path):
    spec = _spec(_state(tmp_path), instructions="   ")
    assert spec["system_message"].strip()


def test_compose_spec_rejects_an_unknown_capability_by_name(tmp_path):
    with pytest.raises(ToolsetError) as excinfo:
        _spec(_state(tmp_path), tools=["nope"])
    assert "nope" in str(excinfo.value)
    assert "Available toolsets" in str(excinfo.value)


def test_compose_spec_rejects_an_entry_point_only_capability(tmp_path):
    sources = [("AIMU capability", [_toolset("skills", entry_point_only=True)])]
    with pytest.raises(ToolsetError):
        _spec(_state(tmp_path, sources=sources), tools=["skills"])


def test_compose_spec_rejects_an_entry_point_only_capability_even_when_named_after_the_entry_agent(tmp_path):
    """`select` rejects an entry-point-only toolset by testing `agent != entry_point`, so a worker the
    model happened to call "assistant" would otherwise resolve `skills` and then reach `build` with
    agent=None, where make_skill_script_tool needs a live agent."""
    sources = [("AIMU capability", [_toolset("skills", entry_point_only=True)])]
    with pytest.raises(ToolsetError):
        _spec(_state(tmp_path, sources=sources), name="assistant", tools=["skills"])


def test_compose_spec_rejects_naming_this_toolset_itself(tmp_path):
    """Naming `capabilities` among `tools` would let a worker rebuild a fresh, full-budget
    `compose_subagent` of its own, bypassing the depth count the caller already holds; the rejection is
    checked ahead of `select`, so it fires whether or not `capabilities` is even installed here."""
    with pytest.raises(ToolsetError) as excinfo:
        _spec(_state(tmp_path), tools=["capabilities"])
    assert "max_depth" in str(excinfo.value)


@pytest.mark.parametrize("variant", ["Capabilities", "CAPABILITIES", " capabilities "])
def test_compose_spec_rejects_naming_this_toolset_however_it_is_spelled(tmp_path, variant):
    """An exact-match guard would let a variant spelling fall through to `select`, which answers an
    unresolvable name by listing the available toolsets -- `capabilities` among them, re-advertising the
    one name the guard exists to close."""
    with pytest.raises(ToolsetError) as excinfo:
        _spec(_state(tmp_path), tools=[variant])
    assert "max_depth" in str(excinfo.value)


def test_compose_spec_inherits_the_assistant_thinking_default(tmp_path):
    """A composed worker resolves its tuning through the same `thinking_for` call an undeclared worker
    does: the name is absent from [agents.*], so the [assistant] default applies with no special case."""
    spec = _spec(_state(tmp_path, thinking="high"))
    assert spec["thinking"] == "high"


def test_compose_spec_omits_generate_kwargs_when_nothing_is_configured(tmp_path):
    """A key absent from the file must be absent from the request, so a model card's own tuned profile
    stays in force."""
    assert "generate_kwargs" not in _spec(_state(tmp_path))


def test_compose_spec_carries_the_resolved_model(tmp_path):
    assert _spec(_state(tmp_path))["model"] == "ollama:test"


def test_compose_spec_hands_the_worker_a_composition_tool_when_given_one(tmp_path):
    """Whether a worker may compose again is the caller's decision, made from the depth count it holds;
    this function only places what it is handed."""
    spec = _spec(_state(tmp_path), extra_tools=[_sample_tool])
    assert "_sample_tool" in {fn.__name__ for fn in spec["tools"]}


def test_compose_spec_leaves_the_worker_without_one_by_default(tmp_path):
    assert [fn.__name__ for fn in _spec(_state(tmp_path))["tools"]] == ["web_tool"]


def test_compose_spec_inherits_the_assistant_generation_defaults(tmp_path):
    """The omission case alone would pass for an implementation that never wrote the key at all, so the
    inheritance itself is pinned: a composed worker reads [assistant.generation] the way any agent
    absent from [agents.*] does."""
    spec = _spec(_state(tmp_path, generation={"temperature": 0.2}))
    assert spec["generate_kwargs"] == {"temperature": 0.2}


def test_the_catalogue_labels_an_entry_whose_provider_is_unrecorded(tmp_path):
    """`LiveState.registry` is typed as a plain dict, so a state assembled by hand carries no provider
    map; a missing label must degrade to an unlabeled line rather than break discovery."""
    assert _catalogue({"web": _toolset("web")}, "") == "web [unknown]: web description"


async def test_compose_subagent_runs_the_worker_under_its_given_name(tmp_path, monkeypatch):
    compose, spawn = _compose(_state(tmp_path), monkeypatch)
    result = await compose("quote-checker", "Check AAPL.", ["web"], "Check quotes.")
    assert result == "quote-checker ran: Check AAPL."
    assert list(spawn.calls[0]["agent_types"]) == ["quote-checker"]


# A toolset can build to nothing: `image` without AIMU_IMAGE_MODEL, `github_backup` without its token,
# `planning` always for a worker. Composing anyway handed the model a worker without the tool its task
# needed and no word of why, and each worker delegated the same request again a level down until the
# depth cap ran out, seven workers deep in one recorded conversation.


def test_compose_spec_refuses_a_capability_that_provides_no_tools(tmp_path):
    state = _state(tmp_path, sources=[("plugin", [_toolset("image", tools=[])])])
    with pytest.raises(ToolsetError) as excinfo:
        _spec(state, tools=["image"])
    assert "'image' (image description)" in str(excinfo.value), "the reason lives in the description"


def test_compose_spec_names_only_the_empty_capability_among_several(tmp_path):
    state = _state(tmp_path, sources=[("plugin", [_toolset("web"), _toolset("image", tools=[])])])
    with pytest.raises(ToolsetError) as excinfo:
        _spec(state, tools=["web", "image"])
    assert "'image'" in str(excinfo.value)
    assert "'web'" not in str(excinfo.value)


def test_compose_spec_keeps_the_first_tool_when_two_capabilities_share_a_name(tmp_path):
    first, second = _named_tool("shared"), _named_tool("shared")
    state = _state(tmp_path, sources=[("plugin", [_toolset("web", tools=[first]), _toolset("fs", tools=[second])])])
    assert _spec(state, tools=["web", "fs"])["tools"] == [first]


async def test_compose_subagent_answers_an_empty_capability_without_spawning(tmp_path, monkeypatch):
    compose, spawn = _compose(_state(tmp_path, sources=[("plugin", [_toolset("image", tools=[])])]), monkeypatch)
    result = await compose("cat-image-maker", "Draw a cat.", ["image"], "Generate images.")
    assert result.startswith("Could not compose 'cat-image-maker'")
    assert "Do not compose another sub-agent" in result
    assert spawn.calls == []


def test_the_shipped_image_toolset_is_refused_when_no_image_model_is_configured(tmp_path, monkeypatch):
    """The case that was recorded, against the real toolset rather than a stand-in."""
    from kokua.toolsets.image import TOOLSET as IMAGE

    monkeypatch.delenv("AIMU_IMAGE_MODEL", raising=False)
    with pytest.raises(ToolsetError) as excinfo:
        _spec(_state(tmp_path, sources=[("built-in toolset", [IMAGE])]), tools=["image"])
    assert "AIMU_IMAGE_MODEL" in str(excinfo.value)


async def test_compose_subagent_labels_an_unnamed_worker_rather_than_leaving_the_card_blank(tmp_path, monkeypatch):
    """The agent_types key is both the observer's card label and AIMU's Agent name, so it reaches the
    web sub-agent card and the logs; a blank one makes two concurrent workers indistinguishable."""
    compose, spawn = _compose(_state(tmp_path), monkeypatch)
    await compose("  ", "Check AAPL.", ["web"], "Check quotes.")
    assert list(spawn.calls[0]["agent_types"]) == [DEFAULT_SUBAGENT_NAME]


async def test_compose_subagent_forwards_the_approval_gate_and_the_observer(tmp_path, monkeypatch):
    """Every tool a composed worker holds must still route to the human through confirm_tools, and the
    run must still reach the web sub-agent card."""
    state = _state(tmp_path)
    state.gate_for = lambda agent: ("gate", agent)
    state.observer = object()
    compose, spawn = _compose(state, monkeypatch)
    await compose("w", "Do it.", ["web"], "Instructions.")
    assert spawn.agent("w").tool_approval == ("gate", "composed:w")
    assert spawn.calls[0]["observer"] is state.observer


async def test_a_composed_worker_named_like_an_agent_gets_the_default_tier(tmp_path, monkeypatch):
    """The gate is bound to the composed label, never the bare name, so a worker composed as "coder"
    is not judged by the declared coder's policy."""
    from kokua.core.approval import DEFAULT_POLICY, ApprovalPolicies, ApprovalPolicy

    empty = frozenset()
    declared = ApprovalPolicy(agent="coder", source="[agents.coder.tools]", confirm=frozenset({"x"}), review=empty)
    default = ApprovalPolicy(agent=DEFAULT_POLICY, source=DEFAULT_POLICY, confirm=empty, review=empty)
    policies = ApprovalPolicies(by_agent={"coder": declared}, default=default)
    state = _state(tmp_path)
    state.gate_for = lambda agent: agent
    compose, spawn = _compose(state, monkeypatch)
    await compose("coder", "Do it.", ["web"], "Instructions.")
    bound = spawn.agent("coder").tool_approval
    assert bound == "composed:coder"
    assert policies.for_agent(bound).source == DEFAULT_POLICY


async def test_compose_subagent_passes_events_for_turn_metrics(tmp_path, monkeypatch):
    """`events`, the other argument this spawn call was missing, for the same reason `inbox` was:
    without it, a composed worker's model calls never reach `current_metrics`, so the turn's own cost
    accounting silently excludes whatever it spent. `_spawn_tool`/`make_delegation_tool` (the
    declared-worker factories in core/agents.py) pass the same module-level constant."""
    from kokua.core.metrics import record_event

    compose, spawn = _compose(_state(tmp_path), monkeypatch)
    await compose("w", "Do it.", ["web"], "Instructions.")
    assert spawn.calls[0]["events"] is record_event
    assert spawn.agent("w").events is record_event


async def test_compose_subagent_builds_the_worker_itself_and_leaves_recursion_to_kokua(tmp_path, monkeypatch):
    """Kokua owns the recursion, exactly as `build_agent_specs` does: AIMU's own max_depth would give
    every level the same menu, which cannot express a worker composed fresh per call. The builder is the
    only door a worker is made through, and it names the agent the way run ids and cards key on."""
    compose, spawn = _compose(_state(tmp_path), monkeypatch)
    await compose("w", "Do it.", ["web"], "Instructions.")
    assert "max_depth" not in spawn.calls[0]
    assert spawn.agent("w").name == "subagent-w"


async def test_compose_subagent_passes_the_configured_tool_loop_cap(tmp_path, monkeypatch):
    """A composed worker is built per call and discarded with it, so `[assistant].max_iterations` is the
    only tier it has, and this is the one construction site nothing else watches. Dropping the fallback
    would leave every composed worker on AIMU's own default instead of the configured one, silently.
    """
    state = _state(tmp_path, max_iterations=30)
    compose, spawn = _compose(state, monkeypatch)
    await compose("w", "Do it.", ["web"], "Instructions.")
    assert spawn.agent("w").max_iterations == 30


async def test_a_composed_worker_can_compose_again_while_depth_remains(tmp_path, monkeypatch):
    state = _state(tmp_path, toolset_settings={"capabilities": {"max_depth": 2}})
    compose, spawn = _compose(state, monkeypatch)
    await compose("w", "Do it.", ["web"], "Instructions.")
    worker_tools = spawn.agent("w").tools
    assert "compose_subagent" in {fn.__name__ for fn in worker_tools}


async def test_a_worker_that_can_compose_again_can_also_look_names_up(tmp_path, monkeypatch):
    """A nested compose_subagent is useless without list_capabilities to find names with, so the two are
    handed to a worker as a pair rather than compose_subagent alone."""
    state = _state(tmp_path, toolset_settings={"capabilities": {"max_depth": 2}})
    compose, spawn = _compose(state, monkeypatch)
    await compose("w", "Do it.", ["web"], "Instructions.")
    worker_tools = spawn.agent("w").tools
    assert "list_capabilities" in {fn.__name__ for fn in worker_tools}


async def test_the_last_worker_in_the_chain_gets_no_composition_tool(tmp_path, monkeypatch):
    """The decrementing counter is the entire termination argument: at zero the worker gets neither
    list_capabilities nor compose_subagent, since discovery with no way to act on what it finds is
    useless to the worker holding it."""
    state = _state(tmp_path, toolset_settings={"capabilities": {"max_depth": 1}})
    compose, spawn = _compose(state, monkeypatch)
    await compose("w", "Do it.", ["web"], "Instructions.")
    worker_tools = spawn.agent("w").tools
    assert "compose_subagent" not in {fn.__name__ for fn in worker_tools}


async def test_the_decrement_reaches_a_second_level_of_composition(tmp_path, monkeypatch):
    """The presence tests above only look one level deep, so writing `remaining_depth=depth` instead of
    `depth - 1` (an infinite chain) would still pass every one of them. Driving the nested tool a second
    worker deep is what actually pins the decrement, which is the whole termination argument."""
    state = _state(tmp_path, toolset_settings={"capabilities": {"max_depth": 3}})
    compose, spawn = _compose(state, monkeypatch)
    await compose("w", "Do it.", ["web"], "Instructions.")
    first_tools = {fn.__name__: fn for fn in spawn.agent("w").tools}
    await first_tools["compose_subagent"]("w2", "Do it.", ["web"], "Instructions.")
    second_tools = spawn.agent("w2", call=1).tools
    assert "compose_subagent" in {fn.__name__ for fn in second_tools}

    state = _state(tmp_path, toolset_settings={"capabilities": {"max_depth": 2}})
    compose, spawn = _compose(state, monkeypatch)
    await compose("w", "Do it.", ["web"], "Instructions.")
    first_tools = {fn.__name__: fn for fn in spawn.agent("w").tools}
    await first_tools["compose_subagent"]("w2", "Do it.", ["web"], "Instructions.")
    second_tools = spawn.agent("w2", call=1).tools
    assert "compose_subagent" not in {fn.__name__ for fn in second_tools}


async def test_the_depth_cap_is_read_at_call_time_so_a_hot_change_reaches_a_built_agent(tmp_path, monkeypatch):
    """`build` runs once per conversation agent, so a build-time read would strand a hot setting change
    until restart, which is what hot=True promises will not happen."""
    state = _state(tmp_path, toolset_settings={"capabilities": {"max_depth": 2}})
    compose, spawn = _compose(state, monkeypatch)
    state.config.toolset_settings["capabilities"]["max_depth"] = 1
    await compose("w", "Do it.", ["web"], "Instructions.")
    worker_tools = spawn.agent("w").tools
    assert "compose_subagent" not in {fn.__name__ for fn in worker_tools}


async def test_a_max_depth_of_zero_switches_composition_off(tmp_path, monkeypatch):
    """The cap is a genuine off switch, not just a nesting bound: at zero the tool is still present but
    composes nothing, so a user who wants the behavior gone can turn it off without editing an agent."""
    state = _state(tmp_path, toolset_settings={"capabilities": {"max_depth": 0}})
    compose, spawn = _compose(state, monkeypatch)
    result = await compose("w", "Do it.", ["web"], "Instructions.")
    assert "max_depth" in result
    assert spawn.calls == []


async def test_compose_subagent_refuses_to_hand_a_worker_its_own_toolset_by_name(tmp_path, monkeypatch):
    """Naming `capabilities` in `tools` is the escape hatch that would defeat the depth cap: a worker
    handed that name would resolve a fresh, full-budget compose_subagent of its own rather than the
    depth-limited one this call would otherwise build, regardless of what the cap says."""
    state = _state(tmp_path, toolset_settings={"capabilities": {"max_depth": 1}})
    compose, spawn = _compose(state, monkeypatch)
    result = await compose("w", "Do it.", ["capabilities"], "Instructions.")
    assert "max_depth" in result
    assert spawn.calls == []


async def test_compose_subagent_reports_an_unknown_capability_as_text(tmp_path, monkeypatch):
    """A tool that raises breaks the agent's tool loop, so an unresolvable name comes back as an answer
    the model can act on."""
    compose, spawn = _compose(_state(tmp_path), monkeypatch)
    result = await compose("w", "Do it.", ["nope"], "Instructions.")
    assert "nope" in result
    assert "Available toolsets" in result
    assert spawn.calls == []


def _refusing_build(state, alerts: list) -> None:
    """The approval hook refusing a build, as ``Assistant._on_toolset_built`` does for a dead gate entry."""
    from kokua.config import ConfigError

    def refuse(toolset, tool_names):
        raise ConfigError(f"[assistant.tools].confirm names {toolset + '.nope'!r}, but the {toolset!r} toolset ...")

    state.toolset_built = refuse
    state.alert_soon = alerts.append


async def test_compose_subagent_answers_a_refused_build_naming_the_entry(tmp_path, monkeypatch):
    """A refusal raised from the build would otherwise reach the model as AIMU's generic "raised an
    error", which names neither the entry nor the fix."""
    state = _state(tmp_path)
    _refusing_build(state, [])
    compose, spawn = _compose(state, monkeypatch)

    result = await compose("w", "Do it.", ["web"], "Instructions.")

    assert result.startswith("Could not compose 'w':")
    assert "'web.nope'" in result
    assert spawn.calls == []


async def test_compose_subagent_tells_the_user_when_a_build_is_refused(tmp_path, monkeypatch):
    """The same card a refused load gets: a capability the user expected did not arrive, and the model's
    tool result is not something the user reliably sees."""
    state = _state(tmp_path)
    alerts: list[str] = []
    _refusing_build(state, alerts)
    compose, _ = _compose(state, monkeypatch)

    await compose("w", "Do it.", ["web"], "Instructions.")

    assert len(alerts) == 1
    assert alerts[0].startswith("Composing w failed: ") and "'web.nope'" in alerts[0]


async def test_compose_subagent_asks_for_a_capability_when_given_none(tmp_path, monkeypatch):
    compose, spawn = _compose(_state(tmp_path), monkeypatch)
    result = await compose("w", "Do it.", [], "Instructions.")
    assert "list_capabilities" in result
    assert spawn.calls == []


async def test_compose_subagent_uses_the_resolved_default_not_the_holders_client(tmp_path, monkeypatch):
    """With no [assistant].model, a composition runs on the string AIMU's default resolved to.

    It used to read the holder's already-built client instead. A client reports a resolved ``Model``
    enum, so an ``@base_url`` in the default never survived the trip, and the composed sub-agent was
    built against the provider default while the agent that composed it talked to the override.
    """
    from tests.conftest import TEST_DEFAULT_MODEL

    class _Agent:
        model_client = type("_Client", (), {"model": "ollama:resolved"})()

    spawn = _recording(monkeypatch)
    state = _state(tmp_path)
    tools = {
        fn.__name__: fn
        for fn in make_capability_tools(ToolsetContext(state=state, agent=_Agent(), agent_name="assistant"))
    }
    await tools["compose_subagent"]("w", "Do it.", ["web"], "Instructions.")
    assert spawn.calls[0]["model"] == TEST_DEFAULT_MODEL


def test_the_guidance_ranks_the_declared_roles_above_composing_one(tmp_path):
    """Composition is the fallback, not the first move: spawn_subagent's roles carry instructions
    written for their job, and an agent that composes by default pays an extra step for a worse worker."""
    assert "spawn_subagent" in TOOLSET.guidance
    assert "list_capabilities" in TOOLSET.guidance
    assert "compose_subagent" in TOOLSET.guidance


def test_a_composed_sub_agents_toolsets_are_built_under_its_own_label(tmp_path):
    """The ad-hoc label is what `ctx.agent_name` carries here, and it is the honest answer: the label is
    in no `[agents.*]` table, so every per-agent accessor falls back to the `[assistant]` defaults, which
    is exactly the tier a composed sub-agent runs on."""
    holders: list[str] = []

    def record(ctx) -> list:
        holders.append(ctx.agent_name)
        return [_sample_tool]

    state = _state(tmp_path, sources=[("test", [Toolset(name="probe", description="records", build=record)])])

    _spec(state, name="quote-checker", tools=("probe",))

    assert holders == ["quote-checker"]


async def test_compose_subagent_sees_a_skill_written_mid_session(tmp_path, monkeypatch):
    """Discovery and composition read the registry once per call, so a skill authored after startup is
    listable and composable on the very next call, with no restart."""
    from kokua.core.assistant import Assistant
    from tests.channels import FakeChannel, _config
    from tests.helpers import MockAsyncModelClient

    agents = {"assistant": AgentConfig(available=["capabilities", "skills", "time"])}
    config = _config(tmp_path, agents=agents, default_confirm=[], default_review=[])
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    tools = {getattr(fn, "__name__", ""): fn for fn in assistant._agent.tools}
    spawn = _recording(monkeypatch)

    await tools["author_skill"](name="weekly-digest", description="Digest the week.", body="Do the thing.")
    listing = await tools["list_capabilities"]()
    result = await tools["compose_subagent"](
        name="digester", task="Digest this week.", tools=["weekly-digest"], instructions="Digest."
    )

    assert "weekly-digest [skill]: Digest the week." in listing
    assert result == "digester ran: Digest this week."
    assert "weekly-digest" in spawn.calls[-1]["agent_types"]["digester"]["system_message"]
    assistant._state.close()


def test_the_guidance_opens_with_the_default_and_gives_every_reason_to_compose():
    """The loaded guidance restates the pre-load rule, then the reasons: material too large for the caller's
    context, independent subtasks, and a capability the caller does not hold."""
    guidance = TOOLSET.guidance
    assert "directly" in guidance.split(".")[0] + guidance.split(".")[1]
    assert "flood your context" in guidance
    assert "independent" in guidance
    assert "a capability you do not hold" in guidance
    assert "`spawn_subagent` roles" in guidance
    assert "`list_capabilities`" in guidance and "`compose_subagent`" in guidance


def test_the_deferred_note_carries_the_delegation_rule():
    note = TOOLSET.deferred_guidance.lower()
    assert "directly" in note  # answer directly by default
    assert "context" in note  # material too large for your own context
    assert "independent" in note  # several subtasks that do not depend on each other
    assert "capabilities" in note  # what to load
    assert note.startswith(" ")  # joins the prompt like every other guidance string


def test_the_deferred_note_does_not_rule_out_a_reason_the_loaded_guidance_gives():
    """A deferring agent decides whether to load from the note alone, so a reason to compose that only the
    loaded guidance names is unreachable: an MCP server installed but not declared on the agent can be
    used only through a composed worker, and a note saying "only" for the other two cases forbids it."""
    assert "a capability you do not hold" in TOOLSET.guidance
    assert "a capability you do not hold" in TOOLSET.deferred_guidance
    assert "a capability you do not hold" in TOOLSET.description


def test_a_rewritten_system_message_still_reaches_the_rule():
    """The rule rides the toolset, not the shipped opener, so a user who replaced the opener keeps it while
    `capabilities` is deferred, and gets the full guidance instead once it is resident."""
    from kokua.core.agents import build_registry, split_by_residency
    from kokua.core.build import resolve_system_message
    from kokua.registry.registry import select
    from kokua.toolsets.capabilities import CAPABILITIES_DEFERRED_GUIDANCE, CAPABILITIES_GUIDANCE

    def message(resident: list[str]) -> str:
        agent = AgentConfig(system_message="You are terse.", available=["time", "capabilities"], resident=resident)
        config = AssistantConfig(agents={"assistant": agent}, entry_agent="assistant")
        registry = build_registry(config)
        toolsets = select(agent.available, registry, agent="assistant", entry_point="assistant")
        return resolve_system_message(config, "assistant", *split_by_residency(config, registry, "assistant", toolsets))

    deferred = message(["time"])
    assert deferred.startswith("You are terse.")
    assert CAPABILITIES_DEFERRED_GUIDANCE in deferred
    assert CAPABILITIES_GUIDANCE not in deferred

    resident = message(["time", "capabilities"])
    assert CAPABILITIES_GUIDANCE in resident
    assert CAPABILITIES_DEFERRED_GUIDANCE not in resident


def _parted_registry():
    from kokua.registry.registry import with_parts
    from tests.fakes import shelf_toolset

    return with_parts(register([("plugin", [_toolset("web"), shelf_toolset()])]), AssistantConfig())


def test_the_catalogue_lists_a_toolsets_parts_beneath_it():
    """A model composing a sub-agent can only name what it can discover, and a part is the narrower
    grant: listing parts under their toolset is what lets it hand a worker less than the whole."""
    lines = _catalogue(_parted_registry(), "").splitlines()
    assert lines == [
        "shelf [plugin]: Shelves.",
        "  parts: a, b (name one instead of 'shelf' to grant only that part)",
        "web [plugin]: web description",
    ]


def test_a_composed_worker_named_after_the_entry_agent_does_not_hold_start_conversation(tmp_path):
    """A composed worker's name is a label the model picks, so it can pick the entry agent's. Holding the
    tool that moves the user must follow from how the agent was built, not from what it is called."""
    from kokua.toolsets.conversations import TOOLSET as CONVERSATIONS

    config = AssistantConfig(data_dir=tmp_path, agents={"assistant": AgentConfig(available=["capabilities"])})
    state = LiveState(
        gate_for=allow_all_gates,
        config=config,
        registry=register([("Kokua", [CONVERSATIONS])]),
        schedule_opening=lambda calling_id, title, skill: False,
    )

    spec = _compose_spec("assistant", ["conversations"], "Read history.", state, extra_tools=None, model="ollama:test")

    names = {fn.__name__ for fn in spec["tools"]}
    assert "list_conversations" in names
    assert "start_conversation" not in names


def test_the_catalogue_filter_matches_a_part_name():
    assert _catalogue(_parted_registry(), "a").splitlines() == [
        "shelf [plugin]: Shelves.",
        "  parts: a, b (name one instead of 'shelf' to grant only that part)",
    ]


# Background composition


def _background_state(tmp_path, *, pending=lambda: False):
    from kokua.core.background import BackgroundWorkers

    delivered: list = []
    state = _state(tmp_path)
    state.background = BackgroundWorkers(
        deliver=delivered.append, pending=pending, merge_record=lambda *a: None, owe=lambda *a: None
    )
    return state, delivered


def _spawn_factory(monkeypatch, behaviour):
    def factory(model, **kwargs):
        async def spawn_subagent(agent_type: str, task: str, ctx=None) -> str:
            return await behaviour()

        return spawn_subagent

    monkeypatch.setattr("kokua.core.agents.make_async_subagent_tool", factory)


@pytest.fixture
def attended():
    """A reactive turn's context: a conversation on screen and a review context holding the request."""
    from kokua.channels.web import streaming_conversation
    from kokua.core.auto_approval import ReviewContext, current_review_context

    tokens = (streaming_conversation.set("c1"), current_review_context.set(ReviewContext(request="research X")))
    yield
    current_review_context.reset(tokens[1])
    streaming_conversation.reset(tokens[0])


async def test_background_compose_returns_a_handle_at_once_and_delivers_later(tmp_path, monkeypatch, attended):
    import asyncio

    release = asyncio.Event()

    async def behaviour():
        await release.wait()
        return "the findings"

    _spawn_factory(monkeypatch, behaviour)
    state, delivered = _background_state(tmp_path)
    compose = _tools_by_name(state)["compose_subagent"]

    reply = await compose("researcher", "Research X.", ["web"], "Research.", background=True)

    assert "bg-1" in reply and "researcher" in reply
    assert delivered == []
    release.set()
    await state.background.wait_idle()
    assert [(o.handle, o.outcome, o.body) for o in delivered] == [("bg-1", "answer", "the findings")]


async def test_background_compose_carries_the_handle_to_the_card(tmp_path, monkeypatch, attended):
    from kokua.core.subagents import spawn_call

    seen = []

    async def behaviour():
        seen.append(spawn_call.get())
        return "ok"

    _spawn_factory(monkeypatch, behaviour)
    state, _ = _background_state(tmp_path)
    await _tools_by_name(state)["compose_subagent"]("r", "t", ["web"], "i", background=True)
    await state.background.wait_idle()

    assert seen[0]["arguments"]["background"] == "bg-1"
    assert seen[0]["tool"] == "compose_subagent"
    assert spawn_call.get() is None


async def test_background_compose_inherits_the_spawning_request(tmp_path, monkeypatch, attended):
    from kokua.core.auto_approval import current_review_context

    seen = []

    async def behaviour():
        seen.append(current_review_context.get().request)
        return "ok"

    _spawn_factory(monkeypatch, behaviour)
    state, _ = _background_state(tmp_path)
    await _tools_by_name(state)["compose_subagent"]("r", "t", ["web"], "i", background=True)
    await state.background.wait_idle()

    assert seen == ["research X"]


async def test_background_is_refused_in_an_unattended_turn(tmp_path, monkeypatch):
    _spawn_factory(monkeypatch, lambda: None)
    state, _ = _background_state(tmp_path)
    reply = await _tools_by_name(state)["compose_subagent"]("r", "t", ["web"], "i", background=True)

    assert "unattended" in reply
    assert state.background.running("c1") == []


async def test_background_is_refused_to_a_nested_composer(tmp_path, monkeypatch, attended):
    from kokua.toolsets.capabilities import _make_compose_tool

    _spawn_factory(monkeypatch, lambda: None)
    state, _ = _background_state(tmp_path)
    nested = _make_compose_tool(state, remaining_depth=1, model="ollama:test")
    reply = await nested("r", "t", ["web"], "i", background=True)

    assert "can only be started by the agent the user talks to" in reply
    assert state.background.running("c1") == []


async def test_background_is_refused_while_a_lifecycle_request_is_pending(tmp_path, monkeypatch, attended):
    _spawn_factory(monkeypatch, lambda: None)
    state, _ = _background_state(tmp_path, pending=lambda: True)
    reply = await _tools_by_name(state)["compose_subagent"]("r", "t", ["web"], "i", background=True)

    assert reply.count("reload or restart is pending") == 1
    assert state.background.running("c1") == []


async def test_background_is_refused_when_not_wired(tmp_path, monkeypatch, attended):
    _spawn_factory(monkeypatch, lambda: None)
    reply = await _tools_by_name(_state(tmp_path))["compose_subagent"]("r", "t", ["web"], "i", background=True)

    assert "not available" in reply


async def test_a_bad_capability_name_still_fails_inside_the_turn_in_background(tmp_path, monkeypatch, attended):
    _spawn_factory(monkeypatch, lambda: None)
    state, _ = _background_state(tmp_path)
    reply = await _tools_by_name(state)["compose_subagent"]("r", "t", ["nonesuch"], "i", background=True)

    assert reply.startswith("Could not compose 'r'")
    assert state.background.running("c1") == []


async def test_list_background_tasks_shows_this_conversations_workers_only(tmp_path, monkeypatch):
    import asyncio

    from kokua.channels.web import streaming_conversation
    from kokua.core.auto_approval import ReviewContext, current_review_context

    async def behaviour():
        await asyncio.Event().wait()

    _spawn_factory(monkeypatch, behaviour)
    state, _ = _background_state(tmp_path)
    tools = _tools_by_name(state)
    assert "no background tasks" in await tools["list_background_tasks"]()

    current_review_context.set(ReviewContext(request="q"))
    streaming_conversation.set("c1")
    await tools["compose_subagent"]("mine", "x" * 200, ["web"], "i", background=True)
    streaming_conversation.set("c2")
    await tools["compose_subagent"]("theirs", "t", ["web"], "i", background=True)
    streaming_conversation.set("c1")

    listing = await tools["list_background_tasks"]()
    assert "bg-1" in listing and "mine" in listing and "theirs" not in listing
    assert "x" * 120 in listing and "x" * 121 not in listing
    await state.background.shutdown()


async def test_stop_background_task_stops_one_and_answers_for_unknown_handles(tmp_path, monkeypatch, attended):
    import asyncio

    from kokua.channels.web import streaming_conversation

    async def behaviour():
        await asyncio.Event().wait()

    _spawn_factory(monkeypatch, behaviour)
    state, delivered = _background_state(tmp_path)
    tools = _tools_by_name(state)
    await tools["compose_subagent"]("r", "t", ["web"], "i", background=True)

    assert "bg-1" in await tools["stop_background_task"]("bg-1")
    await state.background.wait_idle()
    assert [o.outcome for o in delivered] == ["stopped"]
    assert "no running background task" in await tools["stop_background_task"]("bg-1")
    assert "no running background task" in await tools["stop_background_task"]("bg-99")

    await tools["compose_subagent"]("r2", "t", ["web"], "i", background=True)
    streaming_conversation.set("other")
    assert "no running background task" in await tools["stop_background_task"]("bg-2")
    await state.background.shutdown()


async def test_a_declared_worker_holding_capabilities_cannot_start_background_work(tmp_path, monkeypatch, attended):
    """Only the entry agent may background: a declared worker's turn has no conversation of its own to report into,
    and its compose_subagent is built with the same unspent depth as the entry agent's."""
    _spawn_factory(monkeypatch, lambda: None)
    state, _ = _background_state(tmp_path)
    tools = {
        fn.__name__: fn
        for fn in make_capability_tools(ToolsetContext(state=state, agent=None, agent_name="researcher"))
    }

    reply = await tools["compose_subagent"]("r", "t", ["web"], "i", background=True)

    assert "can only be started by the agent the user talks to" in reply
    assert state.background.running("c1") == []
    assert "list_background_tasks" not in tools and "stop_background_task" not in tools


async def test_background_is_refused_inside_a_completion_turn(tmp_path, monkeypatch):
    """Work nobody typed must not start more work nobody typed: a chain of results each spawning another worker
    would run with no one asking."""
    from kokua.channels.web import streaming_conversation
    from kokua.core.auto_approval import ReviewContext, current_review_context

    _spawn_factory(monkeypatch, lambda: None)
    state, _ = _background_state(tmp_path)
    streaming_conversation.set("c1")
    current_review_context.set(ReviewContext(request="research X", completion=True))

    reply = await _tools_by_name(state)["compose_subagent"]("r", "t", ["web"], "i", background=True)

    assert "only from a turn the user typed" in reply
    assert state.background.running("c1") == []


async def test_background_is_refused_in_a_turn_opened_by_the_models_own_message(tmp_path, monkeypatch):
    """A background worker is reviewed against its spawning turn's request, which here the model wrote."""
    from kokua.channels.web import streaming_conversation
    from kokua.core.auto_approval import ReviewContext, current_review_context

    _spawn_factory(monkeypatch, lambda: None)
    state, _ = _background_state(tmp_path)
    streaming_conversation.set("c1")
    current_review_context.set(ReviewContext(request="research X", model_written=True))

    reply = await _tools_by_name(state)["compose_subagent"]("r", "t", ["web"], "i", background=True)

    assert "only from a turn the user typed" in reply
    assert state.background.running("c1") == []


async def test_composing_with_a_connecting_server_says_so_and_records_no_build(tmp_path, monkeypatch):
    """Building it would record a toolset with no tools, which reads as a server that has none to offer."""
    from kokua.config import MCPServerConfig
    from tests.fakes import idle_connector

    state = _state(
        tmp_path,
        sources=[("AIMU capability", [_toolset("web"), _toolset("remote", tools=[])])],
        mcp_servers=[MCPServerConfig(url="https://svc/mcp", name="remote")],
    )
    state.servers = idle_connector(state.config, state.connections)
    compose, spawn = _compose(state, monkeypatch)

    result = await compose(name="finder", task="look it up", tools=["web", "remote"], instructions="")

    assert "the MCP server 'remote' (https://svc/mcp) is still connecting" in result
    assert "remote" not in state.tools_by_toolset and "web" not in state.tools_by_toolset
