"""The registry's three jobs: collision detection, name resolution, and tool assembly."""

import pytest

from kokua.config.schema import AssistantConfig
from kokua.registry.context import LiveState, ToolsetContext
from kokua.registry.registry import (
    Toolset,
    ToolsetError,
    build_tools,
    canonical_names,
    register,
    select,
    with_parts,
)


def _toolset(name: str, *, tools=(), **kwargs) -> Toolset:
    return Toolset(name=name, description=f"{name} description", build=lambda ctx: list(tools), **kwargs)


def test_register_indexes_by_name():
    registry = register([("core subsystem", [_toolset("memory"), _toolset("config")])])
    assert sorted(registry) == ["config", "memory"]


def test_register_rejects_a_name_claimed_twice_and_names_both_providers():
    with pytest.raises(ToolsetError) as excinfo:
        register([("core subsystem", [_toolset("stocks")]), ("MCP server", [_toolset("stocks")])])
    message = str(excinfo.value)
    assert "stocks" in message
    assert "core subsystem" in message
    assert "MCP server" in message


def test_register_collision_message_reads_cleanly_when_a_description_ends_in_a_period():
    """Every MCP toolset's description already ends in a period ("Tools from the MCP server at {url}.");
    interpolating it straight into the template's own closing sentence used to render "...mcp.)." --
    a closing paren immediately followed by the template's period. Covers both a same-provider collision
    (two MCP servers deriving one name) and a different-provider one, since either could double up."""
    mcp_one = Toolset(
        name="stocks", description="Tools from the MCP server at https://broker/quotes.", build=lambda ctx: []
    )
    mcp_two = Toolset(
        name="stocks", description="Tools from the MCP server at https://broker/orders.", build=lambda ctx: []
    )
    with pytest.raises(ToolsetError) as excinfo:
        register([("MCP server", [mcp_one]), ("MCP server", [mcp_two])])
    message = str(excinfo.value)
    assert ").)" not in message
    assert ".)." not in message

    with pytest.raises(ToolsetError) as excinfo:
        register([("core subsystem", [_toolset("stocks")]), ("MCP server", [mcp_one])])
    message = str(excinfo.value)
    assert ").)" not in message
    assert ".)." not in message


def test_select_returns_toolsets_in_declared_order():
    registry = register([("core subsystem", [_toolset("a"), _toolset("b")])])
    selected = select(["b", "a"], registry, agent="assistant", entry_point="assistant")
    assert [t.name for t in selected] == ["b", "a"]


def test_select_deduplicates_a_repeated_name():
    registry = register([("core subsystem", [_toolset("a")])])
    selected = select(["a", "a"], registry, agent="assistant", entry_point="assistant")
    assert [t.name for t in selected] == ["a"]


def test_select_rejects_an_unresolvable_name_and_lists_the_available_ones():
    registry = register([("core subsystem", [_toolset("memory"), _toolset("config")])])
    with pytest.raises(ToolsetError) as excinfo:
        select(["memry"], registry, agent="researcher", entry_point="assistant")
    message = str(excinfo.value)
    assert "memry" in message
    assert "researcher" in message
    assert "config, memory" in message


def test_select_rejects_an_entry_point_only_toolset_on_another_agent():
    registry = register([("core subsystem", [_toolset("skills", entry_point_only=True)])])
    with pytest.raises(ToolsetError) as excinfo:
        select(["skills"], registry, agent="researcher", entry_point="assistant")
    assert "skills" in str(excinfo.value)
    assert "researcher" in str(excinfo.value)


def test_select_allows_an_entry_point_only_toolset_on_the_entry_point():
    registry = register([("core subsystem", [_toolset("skills", entry_point_only=True)])])
    selected = select(["skills"], registry, agent="assistant", entry_point="assistant")
    assert [t.name for t in selected] == ["skills"]


def test_build_tools_concatenates_and_keeps_the_first_tool_of_a_repeated_name():
    def first():
        pass

    def second():
        pass

    second.__name__ = "first"
    ctx = ToolsetContext(state=LiveState(config=AssistantConfig()), agent=None, agent_name="assistant")
    tools = build_tools([_toolset("a", tools=[first]), _toolset("b", tools=[second])], ctx=ctx)
    assert tools == [first]


def test_build_tools_records_each_name_under_the_toolset_that_built_it():
    """The vocabulary the [assistant.tools].confirm check matches against is collected here, and it is
    collected per toolset because a gate entry names one. A name dropped from the returned list as a
    duplicate is still recorded under the toolset that offered it: `b` really does provide `first`, and
    an entry saying so gates a call that `b` can serve on some other agent."""

    def first():
        pass

    def second():
        pass

    second.__name__ = "first"

    def third():
        pass

    state = LiveState(config=AssistantConfig())
    ctx = ToolsetContext(state=state, agent=None, agent_name="assistant")
    build_tools([_toolset("a", tools=[first, third]), _toolset("b", tools=[second])], ctx=ctx)
    assert state.tools_by_toolset == {"a": {"first", "third"}, "b": {"first"}}


def test_build_tools_records_a_toolset_that_built_nothing():
    """`planning` contributes a workflow and no tools. Recorded as an empty set rather than left out,
    so a gate entry naming it can say "that capability provides no tools" instead of "no such
    toolset", which would send the reader hunting for a misspelling that is not there."""
    state = LiveState(config=AssistantConfig())
    ctx = ToolsetContext(state=state, agent=None, agent_name="assistant")
    build_tools([_toolset("empty", tools=[])], ctx=ctx)
    assert state.tools_by_toolset == {"empty": set()}


def test_build_tools_calls_the_hook_and_a_raising_hook_refuses_the_build():
    from kokua.config import ConfigError

    def first():
        pass

    def second():
        pass

    calls = []
    state = LiveState(config=AssistantConfig())
    state.toolset_built = lambda name, names: calls.append((name, names))
    ctx = ToolsetContext(state=state, agent=None, agent_name="assistant")
    assert build_tools([_toolset("a", tools=[first, second])], ctx=ctx) == [first, second]
    # Once per toolset with the complete set: a bare approval entry is resolved by the first call.
    assert calls == [("a", frozenset({"first", "second"}))]

    def refuse(name, names):
        raise ConfigError("refused")

    state.toolset_built = refuse
    with pytest.raises(ConfigError, match="refused"):
        build_tools([_toolset("b", tools=[first])], ctx=ctx)


def test_the_hook_gets_this_builds_names_not_the_shared_record():
    """A concurrent build of the same toolset may be adding to the shared set, so the hook is handed
    what this call built."""

    def mine():
        pass

    state = LiveState(config=AssistantConfig())
    state.tools_by_toolset["a"] = {"someone_elses"}
    calls = []
    state.toolset_built = lambda name, names: calls.append(names)
    build_tools([_toolset("a", tools=[mine])], ctx=ToolsetContext(state=state, agent=None, agent_name="x"))
    assert calls == [frozenset({"mine"})]
    assert state.tools_by_toolset["a"] == {"someone_elses", "mine"}


def test_register_refuses_a_toolset_claiming_the_reserved_gate_namespace():
    """`core` is the [assistant.tools].confirm prefix for the tools no toolset builds (spawn_subagent,
    activate_skill). A toolset of that name would make those gates unwritable, so it fails at
    registration rather than at the gate."""
    with pytest.raises(ToolsetError) as error:
        register([("a plugin", [_toolset("core")])])
    assert "core" in str(error.value)


def test_a_toolset_named_all_is_refused_at_registration():
    with pytest.raises(ToolsetError, match="'all'.*reserved"):
        register([("plugin", [Toolset(name="all", description="x", build=lambda ctx: [])])])


def test_plugins_module_reexports_the_public_contract():
    from kokua import plugins

    assert plugins.Toolset is Toolset
    assert plugins.TOOLSET_GROUP == "kokua.toolsets"
    assert hasattr(plugins, "ToolsetContext")
    assert hasattr(plugins, "discover_toolsets")


def test_a_toolset_may_carry_a_workflow():
    from kokua.registry.registry import workflows_of
    from kokua.workflows import Workflow

    workflow = Workflow(
        name="debate",
        description="Argue it out.",
        command="debate",
        usage="/debate <question>",
        build=lambda ctx: None,
    )
    carrier = Toolset(name="debate", description="Debate.", build=lambda ctx: [], workflow=workflow)
    plain = Toolset(name="plain", description="Plain.", build=lambda ctx: [])

    assert workflows_of([plain, carrier]) == [("debate", workflow)]


def test_a_toolset_carries_no_workflow_by_default():
    assert Toolset(name="plain", description="Plain.", build=lambda ctx: []).workflow is None


def test_a_toolset_declares_settings_with_defaults():
    from kokua.registry.registry import Setting, Toolset

    toolset = Toolset(
        name="planning",
        description="P.",
        build=lambda ctx: [],
        settings=(Setting("review_rounds", int, 2), Setting("plan_review", bool, False, hot=True)),
    )

    assert [s.key for s in toolset.settings] == ["review_rounds", "plan_review"]
    assert toolset.settings[0].hot is False
    assert toolset.settings[1].hot is True


def test_a_toolset_declares_no_settings_by_default():
    from kokua.registry.registry import Toolset

    assert Toolset(name="plain", description="P.", build=lambda ctx: []).settings == ()


def _shelf(seen: list | None = None, **kwargs) -> Toolset:
    """A toolset granted whole as ``shelf`` or narrower as its parts ``a`` and ``b``. ``seen`` records
    each build: ``"whole"`` for the unbound build, otherwise the parts the bound build was handed."""
    seen = seen if seen is not None else []
    defaults = dict(
        parts=lambda config: {"a": "a", "b": "b"},
        build_parts=lambda ctx, parts: seen.append(parts) or [],
    )
    return Toolset(
        name="shelf",
        description="shelf description",
        build=lambda ctx: seen.append("whole") or [],
        **{**defaults, **kwargs},
    )


def _parted(*toolsets: Toolset) -> dict:
    return with_parts(register([("core subsystem", list(toolsets))]), AssistantConfig())


def _ctx() -> ToolsetContext:
    return ToolsetContext(state=LiveState(config=AssistantConfig()), agent=None, agent_name="assistant")


def test_parts_select_one_bound_toolset():
    """Two parts of one toolset are one toolset, so one build runs and the approval vocabulary recorded
    under its name is the same one a whole grant would record."""
    seen: list = []
    registry = _parted(_toolset("other"), _shelf(seen))
    assert registry.parts == {"a": ("shelf", "a"), "b": ("shelf", "b")}
    selected = select(["a", "other", "b"], registry, agent="assistant", entry_point="assistant")
    assert [t.name for t in selected] == ["shelf", "other"]
    assert selected[0].description == "shelf description"
    selected[0].build(_ctx())
    assert seen == [frozenset({"a", "b"})]


def test_whole_name_wins_over_parts():
    seen: list = []
    registry = _parted(_shelf(seen))
    selected = select(["a", "shelf"], registry, agent="assistant", entry_point="assistant")
    assert [t.name for t in selected] == ["shelf"]
    selected[0].build(_ctx())
    assert seen == ["whole"]


def test_part_name_collision_refused():
    with pytest.raises(ToolsetError) as excinfo:
        _parted(_toolset("web"), _shelf(parts=lambda config: {"web": "web"}))
    message = str(excinfo.value)
    assert "web" in message
    assert "shelf" in message


def test_part_names_reserved_or_repeated_are_refused():
    for reserved in ("core", "all"):
        with pytest.raises(ToolsetError, match=repr(reserved)):
            _parted(_shelf(parts=lambda config, name=reserved: {name: name}))
    second = Toolset(
        name="rack",
        description="rack description",
        build=lambda ctx: [],
        parts=lambda config: {"a": "a"},
        build_parts=lambda ctx, parts: [],
    )
    with pytest.raises(ToolsetError, match="'a'.*shelf.*rack|'a'.*rack.*shelf"):
        _parted(_shelf(), second)


def test_unknown_name_error_lists_parts():
    registry = _parted(_toolset("other"), _shelf())
    with pytest.raises(ToolsetError) as excinfo:
        select(["c"], registry, agent="assistant", entry_point="assistant")
    assert "a, b, other, shelf" in str(excinfo.value)


def test_canonical_names():
    registry = _parted(_shelf())
    assert canonical_names(["a", "x", "b"], registry) == ["shelf", "x"]
    assert canonical_names(["shelf", "a"], registry) == ["shelf"]


def test_parts_without_build_parts_refused():
    with pytest.raises(ToolsetError, match="shelf"):
        _parted(_shelf(build_parts=None))
    with pytest.raises(ToolsetError, match="shelf"):
        _parted(_shelf(parts=None))


def test_a_part_of_an_entry_point_only_toolset_is_refused_on_a_worker():
    registry = _parted(_shelf(entry_point_only=True))
    with pytest.raises(ToolsetError, match="'a'"):
        select(["a"], registry, agent="researcher", entry_point="assistant")


def test_a_write_twin_of_a_part_says_the_part_is_read_only():
    """A name one ``_write`` away from a part is almost always the writable grant of a read-only part, so
    the refusal says that instead of listing every name the agent could have meant."""
    registry = _parted(_shelf())
    with pytest.raises(ToolsetError) as excinfo:
        select(["a_write"], registry, agent="assistant", entry_point="assistant")
    message = str(excinfo.value)
    assert "'a_write' is not a part of toolset 'shelf': 'a' is, read-only" in message
    assert "writable where 'a' is configured" in message


def test_a_stray_brace_in_a_plugins_remedy_cannot_break_the_refusal():
    """The remedy is a plugin author's text, read on an error path: only ``{part}`` is substituted, so a
    brace meant literally reaches the user rather than raising in place of the refusal."""
    registry = _parted(_shelf(writable_part_remedy="set {writable: true} on shelf '{part}'"))
    with pytest.raises(ToolsetError, match=r"set \{writable: true\} on shelf 'a'"):
        select(["a_write"], registry, agent="assistant", entry_point="assistant")


def test_guidance_for_prefers_computed():
    toolset = _toolset("x", guidance="static", compute_guidance=lambda cfg: "live")
    assert toolset.guidance_for(AssistantConfig()) == "live"


def test_guidance_for_falls_back_to_static():
    assert _toolset("x", guidance="static").guidance_for(AssistantConfig()) == "static"
