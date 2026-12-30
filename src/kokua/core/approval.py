"""The approval axis: which tool calls ask before they run, and who answers.

Every agent has an approval policy with two disjoint halves. A ``confirm`` tool asks the user. A
``review`` tool asks a reviewer first, and falls back to the user when the reviewer declines or cannot
answer. An agent declares its pair in ``[agents.<name>.tools]``; an agent that declares none inherits
``[assistant.tools]`` whole, never per key, so a tool cannot end up in both halves by merging.

Policies resolve after every agent is wired, not at config parse, because a gate entry is written in
the ``<toolset>.<tool>`` vocabulary and the tool names behind it exist only once the toolsets have
built them. That is also why the gate itself is bound by tool name and looked up at call time: the
approval hook sees a name and the agent making the call, and asks the resolved policy what to do.

Resolution is a startup check as much as a lookup. An entry matching no tool, naming a toolset the
agent cannot reach, or landing a tool in both halves fails startup, because a gate that holds nothing
back is the one mistake whose symptom is the absence of a symptom.

Startup is not the last time an entry resolves. Every build of a toolset, whoever triggers it, reports
the tools it built (``LiveState.toolset_built``), and every entry naming that toolset is matched again
against them, the resolved ones as well as the ones still waiting. A toolset's tools can grow after
startup: a skill gains a script mid-session, and ``review = ["weekly-digest"]`` means every script that
skill has, not the ones it had when Kokua started. So each policy keeps the entries it was written with
beside the names they resolved to, and a build only ever adds names, before any of its tools is returned.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from kokua.config import ConfigError
from kokua.config.schema import BUILTIN_COLLECTION, DEFAULT_CONFIRM, DEFAULT_POLICY_SOURCE
from kokua.config.store import declares_assistant_tools
from kokua.core.agents import (
    available_for,
    built_toolsets,
    certain_overlap,
    deferred_for,
    gateable_tools,
    loadable_toolsets,
    pending_gate_entries,
    resident_for,
    resolve_built_entries,
    resolve_gate_entries,
    without_skill_names,
)
from kokua.registry.registry import RESERVED_GATE_NAMESPACE, canonical_names
from kokua.toolsets.capabilities import TOOLSET_NAME as CAPABILITIES_TOOLSET, max_depth

if TYPE_CHECKING:
    from kokua.config.schema import AssistantConfig
    from kokua.registry.context import LiveState
    from kokua.registry.registry import ToolsetRegistry

#: The default tier's name (defined with the config, which labels entries by it). No agent can have it.
DEFAULT_POLICY = DEFAULT_POLICY_SOURCE

_GATE_EFFECT = "gate nothing"
_GATE_REMEDY = (
    "An entry matching no tool holds nothing back, so the call it was written to stop runs with no "
    "prompt and nothing reports it. Only tools that exist at startup can be gated, so a tool from a "
    "server the assistant connects later with add_mcp_server cannot be listed ahead of time: give the "
    "server a [[mcp.server]] table in config.toml and name it in an agent's tools, and its tools are "
    "gateable from the next start."
)


@dataclass(frozen=True)
class ApprovalPolicy:
    """One agent's resolved policy, as tool names. ``source`` is the table the entries came from."""

    agent: str
    source: str
    confirm: frozenset[str]
    review: frozenset[str]
    # Raw entries whose toolset is deferred and not yet built by anyone. They hold nothing back until
    # `ApprovalPolicies.with_built` resolves them, which happens before the build returns any tool, so a
    # tool is never callable while its entry is still waiting.
    pending_confirm: frozenset[str] = frozenset()
    pending_review: frozenset[str] = frozenset()
    # Every entry as written, resolved or pending, so a later build of a toolset can match them again.
    confirm_entries: frozenset[str] = frozenset()
    review_entries: frozenset[str] = frozenset()

    @property
    def gated(self) -> frozenset[str]:
        return self.confirm | self.review


@dataclass(frozen=True)
class ApprovalPolicies:
    """The default policy plus the pair each declaring agent carries."""

    by_agent: Mapping[str, ApprovalPolicy]
    default: ApprovalPolicy

    def for_agent(self, name: str) -> ApprovalPolicy:
        """The declared policy for ``name``, else the default relabelled with its name.

        A name nobody declared (a worker composed for one task) takes the default tier, so the lookup
        never fails and never leaves a call ungoverned.
        """
        declared = self.by_agent.get(name)
        if declared is not None:
            return declared
        return dataclasses.replace(self.default, agent=name)

    def with_built(self, toolset: str, tool_names: frozenset[str]) -> ApprovalPolicies:
        """These policies with every entry naming ``toolset`` matched against what it built, added to the
        names each already holds.

        Approval has to hold for a toolset however late, and by whomever, it is built: an agent loading
        it, a worker composed for one task, or a skill refresh after a new script. So the build itself
        calls this (through ``LiveState.toolset_built``) before it returns a single tool, and a pending
        entry that matches nothing raises there, refusing the build, because a gate naming a tool that
        does not exist holds nothing back. Pure: returns a new object, so a reader holding the old one
        never sees a half-updated pair.
        """
        policies = {name: _with_built(policy, toolset, tool_names) for name, policy in self.by_agent.items()}
        return ApprovalPolicies(by_agent=policies, default=_with_built(self.default, toolset, tool_names))


@dataclass(frozen=True)
class AgentReach:
    """One agent's reach in an unattended run, as configured now. ``denied`` holds the agent's gate entries
    as written (``config.update_config``, ``lifecycle``), not the tool names they resolve to: an entry
    for a deferred toolset nobody has built yet denies just the same, and has no tool names to show."""

    name: str
    resident: tuple[str, ...]
    deferred: tuple[str, ...]
    denied: tuple[str, ...]
    delegates: tuple[str, ...]
    max_iterations: int
    # The entry agent is a SkillAgent, so every skill its catalogue holds is in reach from the first turn
    # whatever `resident` says; empty for a worker, whose skills arrive as ordinary toolsets.
    skills: tuple[str, ...] = ()


@dataclass(frozen=True)
class UnattendedReach:
    """What a scheduled task's run can reach: the entry agent first, then every agent reachable from it
    through ``delegates_to``, each once.

    ``composable`` is every toolset a composed sub-agent may be built from (``compose_subagent`` draws
    from the whole registry, not from any declaration), and ``composed_denied`` the default tier's entries
    it runs under. Both are None when no agent here can compose, or ``[capabilities].max_depth`` is 0."""

    agents: tuple[AgentReach, ...]
    composable: tuple[str, ...] | None
    composed_denied: tuple[str, ...] | None


def unattended_reach(
    config: AssistantConfig, registry: ToolsetRegistry, policies: ApprovalPolicies, skills: Iterable[str]
) -> UnattendedReach:
    """What a scheduled task can reach when it fires. ``skills`` is the entry agent's skill catalogue.

    A firing has no grant of its own: it runs as the entry agent, with that agent's whole declaration,
    and the one difference from a reactive turn is that ``HumanGate.approve`` denies every call the
    calling agent's policy gates, since nobody is there to answer. Workers and composed sub-agents are
    judged by their own policies the same way. So the reach is the declarations plus the policies.
    """
    order = [config.entry_agent]
    for name in order:
        for delegate in config.agents[name].delegates_to:
            if delegate not in order:
                order.append(delegate)

    def denied(policy: ApprovalPolicy) -> tuple[str, ...]:
        return tuple(sorted(policy.confirm_entries | policy.review_entries))

    def reach_of(name: str) -> AgentReach:
        resident = resident_for(config, registry, name)
        deferred = deferred_for(config, registry, name)
        held_skills: tuple[str, ...] = ()
        if name == config.entry_agent:
            # Wiring holds skill names back from the entry agent's residency split (`loadable_toolsets`),
            # since its SkillAgent already holds them; report them where they actually are.
            resident = without_skill_names(resident, registry)
            deferred = loadable_toolsets(config, registry, name)
            held_skills = tuple(sorted(skills))
        return AgentReach(
            name=name,
            resident=tuple(resident),
            deferred=tuple(deferred),
            denied=denied(policies.for_agent(name)),
            delegates=tuple(config.agents[name].delegates_to),
            max_iterations=config.max_iterations_for(name),
            skills=held_skills,
        )

    agents = tuple(reach_of(name) for name in order)
    composes = max_depth(config) > 0 and any(
        CAPABILITIES_TOOLSET in available_for(config, registry, name) for name in order
    )
    if not composes:
        return UnattendedReach(agents=agents, composable=None, composed_denied=None)
    composable = tuple(
        name for name, toolset in registry.items() if name != CAPABILITIES_TOOLSET and not toolset.entry_point_only
    )
    return UnattendedReach(agents=agents, composable=composable, composed_denied=denied(policies.default))


def _with_built(policy: ApprovalPolicy, toolset: str, tool_names: frozenset[str]) -> ApprovalPolicy:
    confirm, pending_confirm = resolve_built_entries(
        policy.confirm_entries, policy.pending_confirm, toolset, tool_names, setting=f"{policy.source}.confirm"
    )
    review, pending_review = resolve_built_entries(
        policy.review_entries, policy.pending_review, toolset, tool_names, setting=f"{policy.source}.review"
    )
    confirm |= policy.confirm
    review |= policy.review
    _refuse_overlap(policy.source, confirm & review)
    return dataclasses.replace(
        policy,
        confirm=frozenset(confirm),
        review=frozenset(review),
        pending_confirm=frozenset(pending_confirm),
        pending_review=frozenset(pending_review),
    )


def _refuse_overlap(source: str, both: Iterable[str]) -> None:
    """Refuse a pair whose halves share ``both``: tool names once resolved, or entries still pending."""
    both = set(both)
    if both:
        raise ConfigError(
            f"{source} gates {', '.join(sorted(both))} in both confirm and review. "
            "A gated tool either asks you (confirm) or asks a reviewer first (review); pick one."
        )


def _vocabulary_for(
    name: str, config: AssistantConfig, state: LiveState, full: dict[str, set[str]]
) -> dict[str, set[str]]:
    """The toolsets ``name`` can reach, with their tools, plus the reserved ``core`` namespace.

    The entry agent also reaches every skill's toolset, because its ``SkillAgent`` holds every skill
    whether or not it declares one. An agent granted a toolset through its parts reaches that toolset,
    under its own name, since that is the name its tools were recorded under.
    """
    reachable = set(canonical_names(available_for(config, state.registry, name), state.registry))
    reachable.add(RESERVED_GATE_NAMESPACE)
    if name == config.entry_agent:
        reachable |= {skill.name for skill in state.skill_manager.skills.values()}
    return {toolset: tools for toolset, tools in full.items() if toolset in reachable}


def _resolve_pair(
    agent: str,
    source: str,
    confirm: list[str],
    review: list[str],
    vocabulary: dict[str, set[str]],
    full: dict[str, set[str]],
    state: LiveState,
    deferred: set[str],
) -> ApprovalPolicy:
    """Resolve one pair; entries naming a deferred, unbuilt toolset wait in ``pending_*`` instead.

    ``deferred`` is the toolsets this pair's holder(s) can load later. One already built, in the sense of
    :func:`~kokua.core.agents.built_toolsets` (a recorded build, or a skill the entry agent's
    ``SkillAgent`` holds), resolves now like any other, so only a toolset that is not built yet waits.
    """
    resolved = {}
    pending = {}
    built = built_toolsets(state)
    for key, entries in (("confirm", confirm), ("review", review)):
        setting = f"{source}.{key}"
        waiting = pending_gate_entries(entries, deferred, built)
        pending[key] = frozenset(waiting)
        entries = [entry for entry in entries if entry not in waiting]
        for entry in entries:
            toolset = entry.split(".")[0]
            # A toolset that exists but is out of this agent's reach gets its own sentence. One that
            # exists nowhere falls through to the resolver, whose "did you mean" is the better answer.
            if toolset in full and toolset not in vocabulary:
                raise ConfigError(
                    f"{setting} names {entry!r}, but {agent} cannot reach the {toolset!r} toolset: "
                    f"it is not in [agents.{agent}.tools].available."
                )
        resolved[key] = resolve_gate_entries(
            entries, vocabulary, state.registry, setting=setting, effect=_GATE_EFFECT, remedy=_GATE_REMEDY
        )
    _refuse_overlap(source, resolved["confirm"] & resolved["review"])
    # Pending entries are checked too, by their text: a conflict certain to appear at the build would
    # otherwise pass startup and then refuse every load of the toolset. `_with_built` still checks the
    # built names, for an overlap no entry's text reveals.
    _refuse_overlap(source, certain_overlap(pending["confirm"], pending["review"]))
    return ApprovalPolicy(
        agent=agent,
        source=source,
        confirm=resolved["confirm"],
        review=resolved["review"],
        pending_confirm=pending["confirm"],
        pending_review=pending["review"],
        confirm_entries=frozenset(confirm),
        review_entries=frozenset(review),
    )


def _covering_entries(*tools: str) -> frozenset[str]:
    """Every entry a policy could hold ``tools`` back with: each tool, and its toolset either spelling.

    One answer to "is this call gated" for the notices below, so a policy naming a whole capability is
    never read as leaving one of its tools open.
    """
    return frozenset({entry for tool in tools for entry in (tool, tool.split(".")[0], f"{tool.split('.')[0]}.*")})


#: The entries a policy holds a document write back with: the toolset whole, or either writer. One is
#: enough, since a user gating only ``edit_document`` made a choice, and the user's policy wins.
_DOCUMENT_TOOLSET = "documents"
DOCUMENT_WRITE_ENTRIES = ("documents.save_document", "documents.edit_document")
_DOCUMENT_GATING_ENTRIES = _covering_entries(*DOCUMENT_WRITE_ENTRIES)


@dataclass(frozen=True)
class UngatedDocumentWrites:
    """Agents that can write a declared vault with no document write in their approval policy.

    ``source`` is the table holding that policy, where the entries would go; ``collections`` are the
    writable collections those agents reach.
    """

    source: str
    agents: tuple[str, ...]
    collections: tuple[str, ...]


def ungated_document_writes(config: AssistantConfig, registry: ToolsetRegistry) -> list[UngatedDocumentWrites]:
    """Every policy leaving a writable ``[[documents.collection]]`` writable without asking, by its table.

    A notice rather than an error, unlike a gate that names nothing: an ungated tool is a choice a policy
    may make, and the user's policy wins. What makes it worth saying is how the choice gets made without
    anyone making it. An ``[assistant.tools]`` table written before document gates existed lacks both
    entries, so the first ``writable = true`` lets every vault edit through unasked, a scheduled task's and
    one a poisoned passage talked the model into among them. Kokua's own ``kokua`` collection is left out:
    writing it ungated is what an install did before collections existed.

    Read from the entries as written, which is what a resolved policy keeps too, so a toolset that is
    deferred and unbuilt answers the same as one already built.
    """
    writable = [collection.name for collection in config.document_collections if collection.writable]
    if not writable:
        return []
    by_source: dict[str, tuple[list[str], set[str]]] = {}
    for name in config.agents:
        available = set(available_for(config, registry, name))
        reached = [c for c in writable if _DOCUMENT_TOOLSET in available or f"{c}_write" in available]
        if not reached:
            continue
        confirm, review, source = config.approval_entries_for(name)
        if _DOCUMENT_GATING_ENTRIES & {*confirm, *review}:
            continue
        agents, collections = by_source.setdefault(source, ([], set()))
        agents.append(name)
        collections.update(reached)
    return [
        UngatedDocumentWrites(source, tuple(agents), tuple(c for c in writable if c in collections))
        for source, (agents, collections) in by_source.items()
    ]


PROFILE_WRITE_ENTRY = "profile.update_profile"
_PROFILE_GATING_ENTRIES = _covering_entries(PROFILE_WRITE_ENTRY)


@dataclass(frozen=True)
class UngatedProfileWrites:
    """Agents that hold ``profile`` with no profile entry in their approval policy.

    ``source`` is the table holding that policy, where the entry would go. ``on_code_default`` says that
    policy is the built-in default tier, where the advice differs: a ``confirm`` list naming only the
    missing entry would replace the default whole and stop gating everything else it gates.
    """

    source: str
    agents: tuple[str, ...]
    on_code_default: bool


def ungated_profile_writes(config: AssistantConfig, registry: ToolsetRegistry) -> list[UngatedProfileWrites]:
    """Every policy leaving ``update_profile`` callable without asking, by its table.

    A notice rather than an error for the reason ``ungated_document_writes`` is: the user's policy wins.
    It earns a notice because the profile is written into every later system message, so an ungated write
    is how one poisoned page becomes instructions that outlive the conversation. The shipped default
    cannot carry the entry in the schema, since a default entry naming a toolset nobody declares fails
    startup, so a config with its own ``[assistant.tools]`` table or a hand-added ``profile`` is where the
    gate goes missing without anyone choosing that.
    """
    by_source = _ungated_by_source(config, registry, {"profile"}, _PROFILE_GATING_ENTRIES)
    return [
        UngatedProfileWrites(source, tuple(agents), on_code_default(config, source))
        for source, agents in by_source.items()
    ]


MEMORY_EDIT_ENTRY = "memory.edit_topic"
_MEMORY_GATING_ENTRIES = _covering_entries(MEMORY_EDIT_ENTRY)


@dataclass(frozen=True)
class UngatedMemoryEdits:
    """Agents that hold ``memory`` with no entry gating ``edit_topic``. The fields mean what they mean on
    ``UngatedProfileWrites``."""

    source: str
    agents: tuple[str, ...]
    on_code_default: bool


def ungated_memory_edits(config: AssistantConfig, registry: ToolsetRegistry) -> list[UngatedMemoryEdits]:
    """Every policy leaving ``edit_topic`` callable without asking, by its table.

    A notice rather than an error, like ``ungated_profile_writes``. Memory's other writer only adds, but this
    one can erase what the user told Kokua and there is no undo, and a config written before it existed cannot
    name it. The code default leaves it out for the reason it leaves out ``update_profile``.
    """
    by_source = _ungated_by_source(config, registry, {"memory"}, _MEMORY_GATING_ENTRIES)
    return [
        UngatedMemoryEdits(source, tuple(agents), on_code_default(config, source))
        for source, agents in by_source.items()
    ]


FILE_READ_ENTRY = "fs"
_FILE_READ_GATING_ENTRIES = _covering_entries("fs.read_file")


@dataclass(frozen=True)
class UngatedFileReads:
    """Agents that hold ``fs`` with no entry gating ``read_file``. The fields mean what they mean on
    ``UngatedProfileWrites``."""

    source: str
    agents: tuple[str, ...]
    on_code_default: bool


def ungated_file_reads(config: AssistantConfig, registry: ToolsetRegistry) -> list[UngatedFileReads]:
    """Every policy leaving ``read_file`` free to open any file, by its table.

    A notice rather than an error, like ``ungated_profile_writes``: a config written before reads could be
    gated by folder does not name ``fs``, because naming it used to mean a prompt for every read.
    """
    by_source = _ungated_by_source(config, registry, {"fs"}, _FILE_READ_GATING_ENTRIES)
    return [
        UngatedFileReads(source, tuple(agents), on_code_default(config, source)) for source, agents in by_source.items()
    ]


DOCUMENT_DELETE_ENTRY = "documents.delete_document"
_DOCUMENT_DELETE_GATING_ENTRIES = _covering_entries(DOCUMENT_DELETE_ENTRY)


@dataclass(frozen=True)
class UngatedDocumentDeletes:
    """Agents that can write a collection with no entry gating ``delete_document``. The fields mean what they
    mean on ``UngatedProfileWrites``."""

    source: str
    agents: tuple[str, ...]
    on_code_default: bool


def ungated_document_deletes(config: AssistantConfig, registry: ToolsetRegistry) -> list[UngatedDocumentDeletes]:
    """Every policy leaving ``delete_document`` callable without asking, by its table.

    A notice rather than an error, like ``ungated_profile_writes``: a config written before the tool existed names
    the other writers and not this one. Separate from ``ungated_document_writes`` for that reason, since there
    either writer's entry counts as the user's choice. It covers Kokua's own collection too, which is always
    writable.
    """
    writable = [BUILTIN_COLLECTION, *(c.name for c in config.document_collections if c.writable)]
    grants = {_DOCUMENT_TOOLSET, *(f"{name}_write" for name in writable)}
    by_source = _ungated_by_source(config, registry, grants, _DOCUMENT_DELETE_GATING_ENTRIES)
    return [
        UngatedDocumentDeletes(source, tuple(agents), on_code_default(config, source))
        for source, agents in by_source.items()
    ]


COLLECTION_ADD_ENTRY = "documents.add_document_collection"
_COLLECTION_ADD_GATING_ENTRIES = _covering_entries(COLLECTION_ADD_ENTRY)


@dataclass(frozen=True)
class UngatedCollectionAdds:
    """Agents that hold ``documents`` whole with no entry gating ``add_document_collection``.

    ``source`` and ``on_code_default`` mean what they mean on ``UngatedProfileWrites``. The code default
    names this entry itself, so ``on_code_default`` is false today; it is carried so the advice stays right
    if the default ever drops it.
    """

    source: str
    agents: tuple[str, ...]
    on_code_default: bool


def ungated_collection_adds(config: AssistantConfig, registry: ToolsetRegistry) -> list[UngatedCollectionAdds]:
    """Every policy leaving ``add_document_collection`` callable without asking, by its table.

    Only a whole ``documents`` grant carries the tool, so an agent holding parts is not asked about. A
    notice rather than an error, like ``ungated_profile_writes``: a config written before the tool existed
    names the two document writers and not this, so the gate goes missing without anyone choosing that.
    """
    by_source = _ungated_by_source(config, registry, {_DOCUMENT_TOOLSET}, _COLLECTION_ADD_GATING_ENTRIES)
    return [
        UngatedCollectionAdds(source, tuple(agents), on_code_default(config, source))
        for source, agents in by_source.items()
    ]


def on_code_default(config: AssistantConfig, source: str) -> bool:
    """Whether ``source`` is the default tier running on the code's own entries, which is what a config
    file with no ``[assistant.tools]`` table gets. Read from the file, not the effective config, because
    ``--confirm-tools`` overwrites the effective list while the file still has no table: the advice for a
    file is what gets written into it, and writing a table there replaces the code default whole."""
    return source == DEFAULT_POLICY_SOURCE and not declares_assistant_tools(config.config_path)


def toml_list_block(source: str, setting: str, entries: Iterable[str]) -> str:
    """``source``'s ``setting`` as a TOML list a reader can paste, one quoted entry per line."""
    lines = "\n".join(f'    "{entry}",' for entry in entries)
    return f"{source}\n{setting} = [\n{lines}\n]"


def confirm_advice(source: str, entry: str, *, on_code_default: bool) -> str:
    """How to gate ``entry``, for whoever found it ungated: a startup notice or ``kokua config check``.

    On the code default the short advice is a trap: a ``confirm`` list holding only ``entry`` replaces the
    default whole, so following it would stop asking before ``update_config``, ``fs_write``, and the rest.
    That case gets the full list to write instead.
    """
    if not on_code_default:
        return f'To be asked first, add "{entry}" to {source}.confirm.'
    return (
        f"{source} is the built-in default here, and a confirm list naming only that entry would replace the "
        f"default whole, so every other call it asks about would stop asking. To be asked first, write the "
        f"full list to config.toml:\n{toml_list_block(source, 'confirm', (*DEFAULT_CONFIRM, entry))}"
    )


def _ungated_by_source(
    config: AssistantConfig, registry: ToolsetRegistry, grants: set[str], gating: frozenset[str]
) -> dict[str, list[str]]:
    """Agents declaring any of ``grants`` whose policy names none of ``gating``, grouped by policy table."""
    by_source: dict[str, list[str]] = {}
    for name in config.agents:
        if grants.isdisjoint(available_for(config, registry, name)):
            continue
        confirm, review, source = config.approval_entries_for(name)
        if gating & {*confirm, *review}:
            continue
        by_source.setdefault(source, []).append(name)
    return by_source


def resolve_approval_policies(config: AssistantConfig, state: LiveState, entry_agent) -> ApprovalPolicies:
    """Resolve the default tier and every declared pair to tool names, rejecting any that gate nothing.

    The default tier resolves against every tool any agent built, since an inheriting agent may be any
    of them. A declared pair resolves against that agent's own toolsets, so it cannot gate a capability
    the agent does not hold.
    """
    full = gateable_tools(state, entry_agent)
    any_deferred = {toolset for name in config.agents for toolset in deferred_for(config, state.registry, name)}
    default = _resolve_pair(
        DEFAULT_POLICY, DEFAULT_POLICY, config.default_confirm, config.default_review, full, full, state, any_deferred
    )
    by_agent = {}
    for name, agent in config.agents.items():
        if agent.confirm is None or agent.review is None:
            continue
        confirm, review, source = config.approval_entries_for(name)
        vocabulary = _vocabulary_for(name, config, state, full)
        by_agent[name] = _resolve_pair(
            name, source, confirm, review, vocabulary, full, state, set(deferred_for(config, state.registry, name))
        )
    return ApprovalPolicies(by_agent=by_agent, default=default)
