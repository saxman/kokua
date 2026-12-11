"""Kokua owns the delegation topology: each agent's menu is its own targets, and a target that
delegates carries its own delegate rather than inheriting the parent's menu."""

from aimu.tools import builtin

from kokua.config.schema import AgentConfig, AssistantConfig
from kokua.core.agents import build_agent_specs, build_registry
from kokua.core.messaging import WORKER_SOURCE
from kokua.registry.context import LiveState
from tests.helpers import allow_all_gates

SPAWN = "spawn_subagent"
#: What the `web` toolset builds beyond AIMU's `builtin.web` group.
PAGE_TOOLS = {"fetch_page", "read_page", "find_in_page"}


def _state(tmp_path, agents, entry="assistant") -> tuple[AssistantConfig, LiveState]:
    config = AssistantConfig(data_dir=tmp_path, agents=agents, entry_agent=entry)
    state = LiveState(gate_for=allow_all_gates, config=config, registry=build_registry(config))
    return config, state


def test_a_spec_is_produced_for_each_target(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher", "coder"]),
        "researcher": AgentConfig(available=["web"]),
        "coder": AgentConfig(available=["fs"]),
    }
    config, state = _state(tmp_path, agents)
    specs = build_agent_specs(config, state, "assistant")
    assert sorted(specs) == ["coder", "researcher"]


def test_a_spec_carries_only_its_own_declared_tools(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    names = {fn.__name__ for fn in build_agent_specs(config, state, "assistant")["researcher"]["tools"]}
    assert names == {fn.__name__ for fn in builtin.web} | PAGE_TOOLS
    assert SPAWN not in names


def test_a_spec_description_opens_its_system_message(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(description="Research specialist.", available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    spec = build_agent_specs(config, state, "assistant")["researcher"]
    assert spec["system_message"].startswith("Research specialist.")


def test_a_target_that_delegates_gets_its_own_delegate(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["lead"]),
        "lead": AgentConfig(available=["time"], delegates_to=["helper"]),
        "helper": AgentConfig(available=["fs"]),
    }
    config, state = _state(tmp_path, agents)
    names = {fn.__name__ for fn in build_agent_specs(config, state, "assistant")["lead"]["tools"]}
    assert SPAWN in names


def test_a_leaf_target_gets_no_delegate(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["helper"]),
        "helper": AgentConfig(available=["fs"]),
    }
    config, state = _state(tmp_path, agents)
    names = {fn.__name__ for fn in build_agent_specs(config, state, "assistant")["helper"]["tools"]}
    assert SPAWN not in names


def test_an_agent_with_no_targets_produces_no_specs(tmp_path):
    config, state = _state(tmp_path, {"assistant": AgentConfig(available=["time"])})
    assert build_agent_specs(config, state, "assistant") == {}


def test_a_nested_spawn_tool_offers_only_the_childs_own_targets(tmp_path):
    """The whole point of Kokua owning the topology: a nested spawn tool's menu is the child's own
    delegates_to, never the parent's menu it was built under."""
    agents = {
        "assistant": AgentConfig(delegates_to=["lead"]),
        "lead": AgentConfig(available=["time"], delegates_to=["helper", "other"]),
        "helper": AgentConfig(available=["fs"]),
        "other": AgentConfig(available=["fs"]),
    }
    config, state = _state(tmp_path, agents)
    lead_tools = build_agent_specs(config, state, "assistant")["lead"]["tools"]
    spawn = next(fn for fn in lead_tools if fn.__name__ == SPAWN)
    assert "helper" in spawn.__doc__
    assert "other" in spawn.__doc__
    assert "lead" not in spawn.__doc__


def test_a_spec_carries_the_model_its_agent_declares(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"], model="ollama:qwen4:35b-a3b"),
    }
    config, state = _state(tmp_path, agents)
    assert build_agent_specs(config, state, "assistant")["researcher"]["model"] == "ollama:qwen4:35b-a3b"


def test_a_spec_declaring_no_model_carries_none_so_the_spawn_default_applies(tmp_path):
    """AIMU reads a missing spec ``model`` as "use the tool's own model", which is the default one the
    delegate was built with. A worker therefore inherits the default rather than its delegator's pin."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"], model="ollama:qwen4:35b-a3b"),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    assert "model" not in build_agent_specs(config, state, "assistant")["researcher"]


class _EnumLikeModel:
    """What a live client actually reports: a catalogued id and nothing else.

    The fake client here used to hold a plain ``provider:model_id`` string, which is why the endpoint
    bug survived a test suite that covered this path. A real ``AsyncModelClient.model`` is a ``Model``
    enum member, and no ``@base_url`` reaches it. Shaped like one so a fallback that reads it cannot
    look correct here while dropping the endpoint in production.
    """

    def __init__(self, model_id):
        self.value = model_id

    def __str__(self):
        return f"OllamaModel.{self.value}"


class _FakeClient:
    def __init__(self, model):
        self.model = model


class _FakeAgent:
    """Enough of a live agent for ``make_delegation_tool``: a name and a client carrying a model."""

    def __init__(self, name, model):
        self.name = name
        self.model_client = _FakeClient(model)


def _captured_spawn_call(monkeypatch, config, state, agent) -> tuple[object, dict]:
    """The positional model and keyword arguments ``make_delegation_tool`` builds its spawn tool with.

    Shared by ``_captured_spawn_model`` and ``_captured_spawn_kwargs``: what a delegate is built with
    is not observable from the tool it returns, so capturing has to happen inside the patched factory.
    """
    from kokua.core import agents as agents_mod

    captured: dict = {"model": None, "kwargs": {}}

    def fake_make(model, **kwargs):
        captured["model"] = model
        captured["kwargs"] = kwargs

        async def spawn_subagent(agent_type: str, task: str) -> str:
            """menu"""
            return "ok"

        spawn_subagent.__name__ = "spawn_subagent"
        return spawn_subagent

    monkeypatch.setattr(agents_mod, "make_async_subagent_tool", fake_make)
    agents_mod.make_delegation_tool(agent, config, state)
    return captured["model"], captured["kwargs"]


def _captured_spawn_model(monkeypatch, config, state, agent) -> object:
    return _captured_spawn_call(monkeypatch, config, state, agent)[0]


def _captured_spawn_kwargs(monkeypatch, config, state, agent) -> dict:
    """The keyword arguments `make_delegation_tool` builds its spawn tool with.

    A sibling of ``_captured_spawn_model``, which captures the positional model. Both exist because
    what a delegate is built with is not observable from the tool it returns.
    """
    return _captured_spawn_call(monkeypatch, config, state, agent)[1]


def test_the_delegate_is_built_with_the_default_model_not_the_delegators_pin(tmp_path, monkeypatch):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"], model="ollama:qwen4:35b-a3b"),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    config.model = "ollama:qwen3:8b"
    agent = _FakeAgent("assistant", "ollama:qwen4:35b-a3b")
    assert _captured_spawn_model(monkeypatch, config, state, agent) == "ollama:qwen3:8b"


def test_an_unset_default_is_the_resolved_string_not_the_delegators_client(tmp_path, monkeypatch):
    """With no [assistant].model, the delegate is built with the string AIMU's default resolved to.

    The regression this pins: it used to be built with ``agent.model_client.model``, and a live
    client answers with a resolved ``Model`` enum. An enum names a catalogued id and carries nothing
    else, so a default like ``ollama:qwen3.8:27b@http://gpu-box:11434`` reached the spawn tool as
    ``qwen3.8:27b`` and every sub-agent was rebuilt against the provider default. The fake here keeps
    an enum-shaped model for that reason: nothing may read the endpoint back off a client, because on
    a real one it is not there to read.
    """
    from tests.conftest import TEST_DEFAULT_MODEL

    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    agent = _FakeAgent("assistant", _EnumLikeModel("qwen3.8:27b"))
    assert _captured_spawn_model(monkeypatch, config, state, agent) == TEST_DEFAULT_MODEL


def test_a_spec_carries_the_thinking_level_its_agent_declares(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"], thinking="high"),
    }
    config, state = _state(tmp_path, agents)
    config.thinking = "low"
    assert build_agent_specs(config, state, "assistant")["researcher"]["thinking"] == "high"


def test_a_spec_carries_the_resolved_default_when_its_agent_declares_nothing(tmp_path):
    """Unlike ``model``, an omitted spec ``thinking`` is not a fallback AIMU can resolve: the spawn tool
    has no thinking tier, so a worker inheriting the default requires the resolved value written in."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    config.thinking = "medium"
    assert build_agent_specs(config, state, "assistant")["researcher"]["thinking"] == "medium"


def test_a_spec_carries_thinking_off_rather_than_dropping_it(tmp_path):
    """``False`` must survive into the spec, or a worker declaring "do not reason" would silently
    inherit the default instead."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"], thinking=False),
    }
    config, state = _state(tmp_path, agents)
    config.thinking = "high"
    assert build_agent_specs(config, state, "assistant")["researcher"]["thinking"] is False


def test_a_spec_omits_thinking_when_nothing_is_declared_anywhere(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    assert "thinking" not in build_agent_specs(config, state, "assistant")["researcher"]


def test_a_spec_carries_the_generation_parameters_its_agent_resolves(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"], generation={"temperature": 0.2}),
    }
    config, state = _state(tmp_path, agents)
    config.generation = {"temperature": 0.7, "context_length": 32768}
    assert build_agent_specs(config, state, "assistant")["researcher"]["generate_kwargs"] == {
        "temperature": 0.2,
        "context_length": 32768,
    }


def test_a_spec_carries_the_resolved_generation_default_when_its_agent_declares_nothing(tmp_path):
    """AIMU reads a missing spec key as "none" rather than falling back, so the resolved value has to
    be written in or an undeclared worker would skip the default instead of inheriting it."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    config.generation = {"context_length": 32768}
    assert build_agent_specs(config, state, "assistant")["researcher"]["generate_kwargs"] == {"context_length": 32768}


def test_a_spec_omits_generate_kwargs_when_nothing_is_declared_anywhere(tmp_path):
    """An empty dict is still a written tier, and this tier sits above the model card's own profile."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    assert "generate_kwargs" not in build_agent_specs(config, state, "assistant")["researcher"]


def test_aimu_sees_only_the_keys_it_applies(tmp_path):
    """AIMU's builder mode refuses every spec key but these three at factory-call time, so Kokua's richer
    worker dict must be projected down; the real factory accepting the projection is the proof."""
    from aimu.aio.tools.builtin import make_async_subagent_tool

    from kokua.core.agents import aimu_spec
    from tests.conftest import TEST_DEFAULT_MODEL

    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"], model="ollama:qwen3:8b", max_iterations=25),
    }
    config, state = _state(tmp_path, agents)
    config.generation = {"temperature": 0.2}
    workers = build_agent_specs(config, state, "assistant")
    for worker in workers.values():
        assert set(aimu_spec(worker)) <= {"system_message", "model", "generate_kwargs"}
    make_async_subagent_tool(
        TEST_DEFAULT_MODEL,
        agent_types={n: aimu_spec(w) for n, w in workers.items()},
        build_agent=lambda agent_type, client: None,
    )


def _worker_agent(config, state, name, delegator="assistant", client=None):
    from kokua.core.agents import build_worker
    from tests.helpers import MockAsyncModelClient

    workers = build_agent_specs(config, state, delegator)
    return build_worker(name, workers[name], client or MockAsyncModelClient([]), config), workers[name]


def test_a_spawned_worker_is_built_with_its_own_gate_inbox_groups_and_cap(tmp_path):
    from aimu import aio

    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"], max_iterations=25),
    }
    config, state = _state(tmp_path, agents)
    agent, worker = _worker_agent(config, state, "researcher")
    assert isinstance(agent, aio.Agent) and agent.name == "subagent-researcher"
    assert agent.tool_approval is worker["tool_approval"]
    assert agent.inbox is WORKER_SOURCE
    assert [g.name for g in agent.tool_groups] == [g.name for g in worker["tool_groups"]]
    assert agent.max_iterations == 25
    assert agent.concurrent_tool_calls is True


def test_an_undeclared_cap_and_window_fall_back_to_the_assistant_defaults(tmp_path):
    agents = {"assistant": AgentConfig(delegates_to=["plain"]), "plain": AgentConfig(available=["web"])}
    config, state = _state(tmp_path, agents)
    config.max_iterations = 17
    config.generation = {"context_length": 8000}
    agent, worker = _worker_agent(config, state, "plain")
    assert "max_iterations" not in worker
    assert agent.max_iterations == 17
    assert agent.compaction is not None


def test_a_worker_without_a_window_of_its_own_gets_the_global_trimmer(tmp_path):
    """`generation_for` folds the global window into every worker dict, so the fallback inside
    `build_worker` is only reached by a dict that omits the key; calling it on one is what exercises it."""
    from kokua.core.agents import build_worker
    from tests.helpers import MockAsyncModelClient

    agents = {"assistant": AgentConfig(delegates_to=["plain"]), "plain": AgentConfig(available=["web"])}
    config, state = _state(tmp_path, agents)
    config.generation = {"context_length": 8000}
    worker = dict(build_agent_specs(config, state, "assistant")["plain"])
    worker.pop("compaction", None)
    assert build_worker("plain", worker, MockAsyncModelClient([]), config).compaction is not None


def test_two_spawns_of_one_type_get_distinct_agents(tmp_path):
    agents = {"assistant": AgentConfig(delegates_to=["researcher"]), "researcher": AgentConfig(available=["web"])}
    config, state = _state(tmp_path, agents)
    from kokua.core.agents import build_worker
    from tests.helpers import MockAsyncModelClient

    worker = build_agent_specs(config, state, "assistant")["researcher"]
    first = build_worker("researcher", worker, MockAsyncModelClient([]), config)
    second = build_worker("researcher", worker, MockAsyncModelClient([]), config)
    assert first is not second and first._groups is not second._groups


def test_a_spec_carries_a_trimmer_sized_to_the_window_its_agent_resolves(tmp_path):
    """A declared ``context_length`` is the only statement of a window anywhere: no client reports the
    one it is talking to. So it does two jobs, and the second is bounding a worker's own growth."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"], generation={"context_length": 8000}),
    }
    config, state = _state(tmp_path, agents)
    config.generation = {"context_length": 200_000}
    compaction = build_agent_specs(config, state, "assistant")["researcher"]["compaction"]

    # Its own window, not the global one and not its delegator's: 8,000 leaves 6,000 for messages, so a
    # conversation over that is compacted and one under it is handed back unchanged. The bulk sits after the
    # task, because the task is the one message compaction keeps (AIMU's `keep_first`, default 1): a worker
    # that lost it would carry on answering a question it could no longer see.
    task = {"role": "user", "content": "find the release date"}
    long_conversation = [
        task,
        {"role": "assistant", "content": "word " * 20_000},
        {"role": "user", "content": "and?"},
        {"role": "assistant", "content": "ok"},
    ]
    compacted = compaction(long_conversation)
    assert long_conversation[1] not in compacted  # the bulk is gone (masked to a note naming it)
    assert compacted[0] == task
    short = [{"role": "user", "content": "hello"}]
    assert compaction(short) == short


def test_a_spec_omits_compaction_when_no_window_is_declared_anywhere(tmp_path):
    """Omitted rather than written as None, which AIMU reads by *membership*: a written None means "no
    compaction for this specialist whatever the global window says", a decision nobody made."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    assert "compaction" not in build_agent_specs(config, state, "assistant")["researcher"]


def test_a_window_too_small_to_hold_a_turn_declines_to_trim(tmp_path):
    """A trimmer built from a window whose message share rounds to nothing could only delete. The value
    that gets here is not hypothetical: `context_length` is validated as an int of at least 1 and `bool`
    is an int subclass, so `context_length = true` arrives as a window of 1."""
    from kokua.core.agents import compaction_for_window

    assert compaction_for_window({"context_length": True}) is None
    assert compaction_for_window({"context_length": 1}) is None
    assert compaction_for_window({"context_length": 4096}) is not None


def test_a_worker_inherits_the_global_window_when_it_declares_none(tmp_path):
    """``generation_for`` has already folded [assistant.generation] in, so the trimmer written into a
    spec is the worker's own declared window when it has one and the global window otherwise. Never its
    delegator's, which is the trap ``model`` and ``max_iterations`` each document one field over."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"], generation={"context_length": 999}),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    config.generation = {"context_length": 32768}
    spec = build_agent_specs(config, state, "assistant")["researcher"]

    assert "compaction" in spec
    # The delegator's 999 would trim a two-message exchange; the global 32,768 does not.
    exchange = [{"role": "user", "content": "word " * 400}, {"role": "assistant", "content": "ok"}]
    assert spec["compaction"](exchange) == exchange


def test_a_compacting_worker_masks_its_old_results_before_dropping_anything():
    """A worker's compaction is mask first, trim as the backstop. The old search result becomes a note naming
    it and ``get_message``, in place, so the worker still sees that it searched and how to read the result
    back; no message is dropped while masking is enough."""
    from kokua.core.agents import compaction_for_window

    task = {"role": "user", "content": "find the release date"}
    lookup = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "search", "arguments": {}}}],
    }
    found = {"role": "tool", "tool_call_id": "c1", "name": "search", "content": "word " * 3_000}
    latest = [{"role": "assistant", "content": "checking"}, {"role": "user", "content": "and?"}]
    messages = [{"role": "system", "content": "You are a researcher."}, task, lookup, found, *latest]

    compacted = compaction_for_window({"context_length": 800})(messages)

    assert [m["role"] for m in compacted] == [m["role"] for m in messages]
    assert compacted[2] == lookup  # the call stays, so the worker knows it searched
    assert compacted[3]["content"].startswith("[Message 3, the result of search")
    assert "get_message(3)" in compacted[3]["content"]


def test_a_compacting_workers_get_message_is_a_core_tool(tmp_path):
    """AIMU gives every run with a compaction ``get_message``, which no toolset provides, so a call to it is
    shown, and can be gated, under the reserved ``core`` prefix like ``available_tools``. It is reserved
    only when some window engages compaction, since otherwise no agent holds it."""
    from types import SimpleNamespace

    from aimu.tools.builtin import HISTORY_TOOL_NAME

    from kokua.core.agents import gateable_tools, toolset_of

    entry = SimpleNamespace(tools=[])
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"], generation={"context_length": 8000}),
    }
    config, state = _state(tmp_path, agents)
    assert toolset_of(state, "researcher", HISTORY_TOOL_NAME) == "core"
    assert HISTORY_TOOL_NAME in gateable_tools(state, entry)["core"]

    agents["researcher"] = AgentConfig(available=["web"])
    config, state = _state(tmp_path, agents)
    assert HISTORY_TOOL_NAME not in gateable_tools(state, entry)["core"]


async def test_the_conversation_the_user_reads_is_never_trimmed(tmp_path):
    """Compaction reaches a spawned worker's requests and nothing else. A compaction no longer rewrites
    the history it runs on, so compacting the conversation the user reads would not delete it; but no
    strategy for it is something the configuration lets a user declare yet, so the entry agent has none."""
    from kokua.core.agents import compaction_for_window
    from kokua.core.assistant import Assistant

    from tests.channels import FakeChannel
    from tests.helpers import MockAsyncModelClient

    config, _ = _state(
        tmp_path,
        {
            "assistant": AgentConfig(delegates_to=["researcher"]),
            "researcher": AgentConfig(available=["web"]),
        },
    )
    config.generation = {"context_length": 32768}
    # Emptied because these two agents provide none of the tools the shipped gate list names, which
    # `validate_confirm_tools` refuses at startup rather than let a dead gate sit there.
    config.default_confirm = []
    # The window is declared, so a worker built from this config would get a trimmer...
    assert compaction_for_window(config.generation) is not None

    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))

    # ...and the agent the user talks to has none, which is the asymmetry worth pinning.
    assert assistant._agent.compaction is None


def test_a_nested_delegate_is_built_with_the_resolved_default(tmp_path, monkeypatch):
    """A worker that itself delegates gets a spawn tool, and it needs a model like any other.

    This path passed ``config.model`` straight through, so with no ``[assistant].model`` it handed
    AIMU None. Nothing failed at build time: the spec's own model covers a worker that declares one,
    and the tool is only constructed per spawn, so an undeclared worker two levels down raised
    ``ValueError: No available async client for model type 'NoneType'`` at the moment it was asked to
    do something, and only then.

    ``max_iterations`` is the same trap one field over, which is why ``lead`` pins its own cap here.
    ``build_worker`` reads a worker without the key as ``config.max_iterations``, so falling back to
    ``max_iterations_for("lead")`` would hand every worker below it a cap it never declared. Nothing else in the suite watches this construction site.
    """
    from kokua.core import agents as agents_mod

    from tests.conftest import TEST_DEFAULT_MODEL

    captured: list[tuple[object, dict]] = []

    def fake_make(model, **kwargs):
        captured.append((model, kwargs))

        async def spawn_subagent(agent_type: str, task: str) -> str:
            """menu"""
            return "ok"

        spawn_subagent.__name__ = "spawn_subagent"
        return spawn_subagent

    agents = {
        "assistant": AgentConfig(delegates_to=["lead"]),
        "lead": AgentConfig(available=["web"], delegates_to=["helper"], max_iterations=25),
        "helper": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    monkeypatch.setattr(agents_mod, "make_async_subagent_tool", fake_make)
    agents_mod.build_agent_specs(config, state, "assistant")
    assert [model for model, _ in captured] == [TEST_DEFAULT_MODEL]
    from tests.helpers import MockAsyncModelClient

    helper = captured[0][1]["build_agent"]("helper", MockAsyncModelClient([]))
    assert helper.max_iterations == config.max_iterations
    assert config.max_iterations_for("lead") == 25  # so the assertion above could have failed


def test_the_delegate_is_built_with_the_metrics_forwarder(tmp_path, monkeypatch):
    """A spawn builds its own client, so without an explicit sink the delegated work is never
    measured and a heavily delegating turn reads as cheap.

    The forwarder, not a turn's own accumulator: it is built once here and reads the running turn
    off a contextvar when an event actually fires, so one tool serves every later turn correctly.

    Coverage of the delegation seam splits into three links, none proven by a single test. This one
    pins the first: Kokua wires the spawn tool to the forwarder, by calling ``make_delegation_tool``
    for real and asserting the captured ``events=`` kwarg is ``record_event``; severing the wiring
    fails this assertion. The second link, AIMU delivering a sink passed as
    ``make_async_subagent_tool(events=...)`` to a spawned child's model turns, is pinned by AIMU's own
    suite, not this one, since Kokua has no reason to re-prove a library capability it depends on. The
    third, ``record_event`` routing to whichever turn opened the accumulator and attributing by the
    event's ``agent`` field, is pinned by
    ``test_the_forwarder_attributes_a_delegates_cost_to_the_delegate`` below, which calls
    ``record_event`` directly with hand-built events and so says nothing about the first two links.
    ``make_delegation_tool`` offers no seam to inject a fake spawned child, so a single test spanning
    all three would mean contorting it for injectability to re-cover ground these three already cover
    between them. What none of the three catches: someone changing this wiring and this test in the
    same change would not be caught by the third test, since that one never touches
    ``make_delegation_tool`` at all. That composition is accepted, not closed, deliberately.
    """
    from kokua.core.metrics import record_event

    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(),
    }
    config, state = _state(tmp_path, agents)
    captured = _captured_spawn_kwargs(monkeypatch, config, state, _FakeAgent("assistant", "ollama:qwen4:35b-a3b"))
    assert captured["events"] is record_event


def test_the_forwarder_attributes_a_delegates_cost_to_the_delegate():
    """``record_event`` routes to whichever accumulator the running turn opened, and ``TurnMetrics``
    attributes by the event's ``agent`` field rather than folding it into the entry agent's total.

    This calls ``record_event`` directly with a hand-built event; it does not go through
    ``make_delegation_tool`` or a real model call, so it proves the routing and attribution half of the
    delegation seam, not the wiring (see the previous test's docstring for where each link is pinned).

    Two calls, not one: ``TurnMetrics.record`` only publishes a ``by_agent`` breakdown once more than
    one distinct agent contributed (see ``test_omits_by_agent_when_only_the_entry_agent_ran`` in
    ``test_metrics.py``), so a lone delegated call would settle into the top-level totals with nothing
    to distinguish it. Including the entry agent's own call is also the realistic shape: a turn that
    delegates still made at least one call of its own before or after doing so.
    """
    from aimu.events import ModelTurnFinished

    from kokua.core.metrics import TurnMetrics, current_metrics, record_event

    metrics = TurnMetrics()
    token = current_metrics.set(metrics)
    try:
        record_event(
            ModelTurnFinished(model="m1", usage={"input_tokens": 50, "output_tokens": 5}, duration_s=1.0, agent=None)
        )
        # A stand-in for what a delegate's own model turn would carry, once AIMU delivers the spawn
        # factory's events=record_event to it.
        record_event(
            ModelTurnFinished(
                model="m2",
                usage={"input_tokens": 900, "output_tokens": 90},
                duration_s=2.0,
                agent="subagent-research",
            )
        )
    finally:
        current_metrics.reset(token)
    record = metrics.record(wall_seconds=3.0)
    assert record["by_agent"]["subagent-research"]["input_tokens"] == 900


def test_a_spec_carries_the_cap_its_agent_declares(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"], max_iterations=25),
    }
    config, state = _state(tmp_path, agents)
    assert build_agent_specs(config, state, "assistant")["researcher"]["max_iterations"] == 25


def test_a_spec_omits_the_cap_when_its_agent_declares_none(tmp_path):
    """Unlike thinking and generate_kwargs, this key needs no resolved value written in: ``build_worker``
    reads a missing max_iterations as ``config.max_iterations``, which is the [assistant] default."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    config.max_iterations = 15
    assert "max_iterations" not in build_agent_specs(config, state, "assistant")["researcher"]


def test_a_worker_without_a_cap_gets_the_global_one_not_the_delegators(tmp_path, monkeypatch):
    """The inheritance bug this guards against: falling back to max_iterations_for(delegator) would make
    an undeclared worker inherit its delegator's pin, which is the one thing max_iterations_for promises
    not to do."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"], max_iterations=40),
        "researcher": AgentConfig(available=["web"]),
    }
    config, state = _state(tmp_path, agents)
    config.max_iterations = 10
    agent = _FakeAgent("assistant", "ollama:qwen3:8b")
    from tests.helpers import MockAsyncModelClient

    build_agent = _captured_spawn_kwargs(monkeypatch, config, state, agent)["build_agent"]
    assert build_agent("researcher", MockAsyncModelClient([])).max_iterations == 10


def test_the_documented_introspector_can_both_export_a_conversation_and_read_the_export(tmp_path):
    """Evaluating a run takes both halves, and neither alone is enough: `export_conversation` is the
    only route to the reasoning and tool calls `read_conversation` drops, and `read_file` is the only
    thing that turns the path it answers with into something to evaluate. Holding one without the
    other leaves the delegation a dead end, which is why this pins the pair over the introspector table
    the add-a-sub-agent how-to declares (carried verbatim by the delegating roster) rather than trusting
    the table's prose."""
    from tests.channels import delegating_agents

    config, state = _state(tmp_path, delegating_agents())
    names = {fn.__name__ for fn in build_agent_specs(config, state, "assistant")["introspector"]["tools"]}

    assert {"export_conversation", "read_file"} <= names


def test_every_worker_spec_carries_the_worker_source(tmp_path):
    """``WORKER_SOURCE``, never ``ENTRY_SOURCE``: a worker reads an independent cursor, so a
    message only a worker consumed still comes back from ``close`` and runs as a follow-up turn rather
    than counting as the conversation having seen it.

    Written for every worker rather than only a declared one, which is the exception documented beside
    the key itself: the value is one process-wide source, not a setting resolved per worker, so there is
    no tier a missing key could fall back to."""
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher", "coder"]),
        "researcher": AgentConfig(available=["web"]),
        "coder": AgentConfig(available=["fs"]),
    }
    config, state = _state(tmp_path, agents)
    specs = build_agent_specs(config, state, config.entry_agent)

    assert sorted(specs) == ["coder", "researcher"]
    assert all(spec["inbox"] is WORKER_SOURCE for spec in specs.values())


def test_a_worker_spec_carries_its_deferred_toolsets_as_groups(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web", "time"], resident=["time"]),
    }
    config, state = _state(tmp_path, agents)
    spec = build_agent_specs(config, state, "assistant")["researcher"]
    assert [fn.__name__ for fn in spec["tools"]] == ["get_current_date_and_time", "convert_time"]
    assert [g.name for g in spec["tool_groups"]] == ["time", "web"]
    assert spec["tool_groups"][0].resident and not spec["tool_groups"][1].resident


def test_a_worker_spec_names_its_deferred_toolsets_in_its_prompt(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web", "time"], resident=["time"]),
    }
    config, state = _state(tmp_path, agents)
    message = build_agent_specs(config, state, "assistant")["researcher"]["system_message"]
    assert "Also available, load before use: web." in message
    assert "training cutoff" not in message


async def test_a_worker_loads_a_deferred_group_and_its_guidance_comes_with_it(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["researcher"]),
        "researcher": AgentConfig(available=["web", "time"], resident=["time"]),
    }
    config, state = _state(tmp_path, agents)
    web_group = build_agent_specs(config, state, "assistant")["researcher"]["tool_groups"][1]
    assert {fn.__name__ for fn in web_group.build()} == {fn.__name__ for fn in builtin.web} | PAGE_TOOLS
    assert "training cutoff" in web_group.guidance


def test_a_group_carries_the_approval_note_of_its_holder(tmp_path):
    agents = {
        "assistant": AgentConfig(delegates_to=["coder"]),
        "coder": AgentConfig(
            available=["compute", "time"], resident=["time"], confirm=["compute.run_command"], review=[]
        ),
    }
    config, state = _state(tmp_path, agents)
    groups = {g.name: g for g in build_agent_specs(config, state, "assistant")["coder"]["tool_groups"]}
    assert groups["compute"].note == "Asks first: run_command."
    assert groups["time"].note == ""
