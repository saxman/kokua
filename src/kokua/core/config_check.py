"""What `kokua config check` can answer about a config.toml without starting an assistant.

Three questions, each answered by machinery that already exists somewhere else.

**Is the file valid?** ``validated_registry`` is the same call the web front end makes at startup, so an
agent naming a toolset nobody installs, a reviewer on an unresolvable model, or a collection pointing at
a missing folder fails here with the sentence it would fail with there. Only the offline half: a model
string resolves without a client (``core.agents._check_model``), but ``[assistant].model`` is validated
by *building* one (``core.build.validate_model_string``), which this check never does. Two approval-entry
refusals need no tool names and are reached here too: a malformed entry, and an entry naming an installed
toolset its policy's holders do not declare.

**Is anything the shipped install would have gated left open?** The three ``ungated_*`` functions in
``core/approval.py`` are the same records :meth:`Assistant.start` raises its notices from. They are
called here rather than copied, and each caller phrases its own output.

**Has the file fallen behind the shipped defaults?** Every release has added entries to the lists in
``[security]`` that an existing ``config.toml`` does not get, because Kokua never rewrites a user's file.
The expected entries are read from the code defaults the schema already declares
(:data:`~kokua.config.schema.DEFAULT_LOCKED_CONFIG_KEYS`,
:data:`~kokua.config.schema.DEFAULT_NEVER_AUTO_APPROVE`), never from a list kept by hand here, so a
default added in a later release is checked for the moment it is declared. Safety-relevant lists only:
this is not a diff of the file against the shipped example. Drift is never advice that would fail
startup: a floor entry for a toolset no agent declares, or one a ``review`` list reaches, is refused at
startup once auto-approval is on, so neither is suggested.

Records, not sentences: ``cli.py`` words the report, as the toolset modules word what their subsystems
return. Nothing here writes anything. There is no migrate command, by decision, and until a release
drifts a config in a way a rewrite could fix there should not be one.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from kokua.config import ConfigError
from kokua.config.schema import (
    ALL_TOOLSETS,
    DEFAULT_LOCKED_CONFIG_KEYS,
    DEFAULT_NEVER_AUTO_APPROVE,
    DEFAULT_POLICY_SOURCE,
)
from kokua.config.store import declares_key, locked_by
from kokua.core.agents import (
    available_for,
    certain_overlap,
    configured_but_undeclared,
    deferred_profile_agents,
    gate_entry_grammar_fault,
    is_skill,
    validated_registry,
)
from kokua.core.approval import (
    UngatedCollectionAdds,
    UngatedDocumentDeletes,
    UngatedDocumentWrites,
    UngatedFileReads,
    UngatedMemoryEdits,
    UngatedProfileWrites,
    on_code_default,
    ungated_collection_adds,
    ungated_document_deletes,
    ungated_document_writes,
    ungated_file_reads,
    ungated_memory_edits,
    ungated_profile_writes,
)
from kokua.registry.registry import RESERVED_GATE_NAMESPACE, ToolsetError, canonical_names

if TYPE_CHECKING:
    from kokua.config.schema import AssistantConfig
    from kokua.registry.registry import ToolsetRegistry

#: The toolset holding ``reload`` and ``restart``. An entry agent declaring ``available = "all"`` was
#: handed it by an upgrade rather than by a declaration, which is why its gating is checked.
LIFECYCLE_TOOLSET = "lifecycle"

#: The section each drifting list lives in, for the record naming where the edit goes.
SECURITY_SECTION = "[security]"


@dataclass(frozen=True)
class MalformedGateEntry:
    """An approval entry whose shape no toolset could ever match. ``fault`` is the resolver's own words.

    Checked here because the shape needs no tool names (:func:`~kokua.core.agents.gate_entry_grammar_fault`
    exists for exactly that reason), so it is one startup error this check can reach offline.
    """

    setting: str
    entry: str
    fault: str


@dataclass(frozen=True)
class UnheldGateEntry:
    """An approval entry naming an installed toolset that its policy's holders do not declare.

    Startup refuses it, since a toolset nobody holds builds no tools to gate. ``agent`` is the agent whose
    own pair names it, or None for a list that resolves against every agent (the default tier, and the
    ``never_auto_approve`` floor), where the toolset is one no agent declares. ``on_code_default`` is true
    when the list is the built-in one, so the edit is writing a list rather than deleting a line.
    """

    setting: str
    entry: str
    toolset: str
    agent: Optional[str]
    on_code_default: bool


@dataclass(frozen=True)
class MissingEntries:
    """Entries a shipped default names that the list at ``source``'s ``setting`` does not cover.

    ``full`` is that list as it would read with ``missing`` added, because a file declaring no such list
    is running on the built-in one (``on_code_default``), where adding a line means writing the whole
    list out: a list naming only the missing entry replaces the built-in one rather than extending it.
    """

    source: str
    setting: str
    missing: tuple[str, ...]
    full: tuple[str, ...]
    on_code_default: bool


@dataclass(frozen=True)
class ConfigCheck:
    """What one config.toml says, read without building anything.

    ``invalid`` is the validator's own message when the file cannot produce a working assistant, and the
    advisory fields are empty then: a config whose agents do not resolve has no reach to report gaps in.
    """

    path: Path
    invalid: Optional[str] = None
    malformed: tuple[MalformedGateEntry, ...] = ()
    unheld: tuple[UnheldGateEntry, ...] = ()
    document_writes: tuple[UngatedDocumentWrites, ...] = ()
    document_deletes: tuple[UngatedDocumentDeletes, ...] = ()
    profile_writes: tuple[UngatedProfileWrites, ...] = ()
    memory_edits: tuple[UngatedMemoryEdits, ...] = ()
    file_reads: tuple[UngatedFileReads, ...] = ()
    collection_adds: tuple[UngatedCollectionAdds, ...] = ()
    undeclared_sections: tuple[str, ...] = ()
    deferred_profiles: tuple[str, ...] = ()
    drift: tuple[MissingEntries, ...] = ()

    @property
    def broken(self) -> bool:
        """Whether this config fails startup as it stands, the approval-entry refusals included."""
        return self.invalid is not None or bool(self.malformed) or bool(self.unheld)

    @property
    def gaps(self) -> int:
        """How many safety gaps a config that still starts has: the findings that set a nonzero exit.

        Drift is counted apart, because a list a user shortened on purpose is drift forever, and a check
        that could never exit 0 for a deliberate choice would teach a script to ignore it.
        """
        return (
            len(self.document_writes)
            + len(self.document_deletes)
            + len(self.profile_writes)
            + len(self.memory_edits)
            + len(self.file_reads)
            + len(self.collection_adds)
            + len(self.undeclared_sections)
        )

    @property
    def advisories(self) -> int:
        """How many things are worth telling the user about a config that still starts, drift and a profile that is
        not in context included: neither leaves anything unsafe."""
        return self.gaps + len(self.drift) + len(self.deferred_profiles)


def check_config(config: AssistantConfig) -> ConfigCheck:
    """Validate ``config`` and collect every advisory, without building a tool, client, or store."""
    try:
        registry = validated_registry(config)
    except (ConfigError, ToolsetError) as error:
        return ConfigCheck(path=config.config_path, invalid=str(error))

    gate_lists = _gate_lists(config)
    malformed = tuple(_malformed_entries(gate_lists))
    unheld = tuple(_unheld_entries(config, registry, gate_lists))
    if malformed or unheld:
        # Reported alone, like a validator's refusal: these entries fail startup, and what a policy
        # covers cannot be read off a list holding one that matches nothing.
        return ConfigCheck(path=config.config_path, malformed=malformed, unheld=unheld)

    return ConfigCheck(
        path=config.config_path,
        document_writes=tuple(ungated_document_writes(config, registry)),
        document_deletes=tuple(ungated_document_deletes(config, registry)),
        profile_writes=tuple(ungated_profile_writes(config, registry)),
        memory_edits=tuple(ungated_memory_edits(config, registry)),
        file_reads=tuple(ungated_file_reads(config, registry)),
        collection_adds=tuple(ungated_collection_adds(config, registry)),
        undeclared_sections=tuple(configured_but_undeclared(config, registry)),
        deferred_profiles=tuple(deferred_profile_agents(config, registry)),
        drift=tuple(_drift(config, registry, gate_lists)),
    )


@dataclass(frozen=True)
class _GateList:
    """One list written in the gate vocabulary, with what startup resolves it against.

    ``holder`` is the agent whose own pair this is, or None for a list resolved against every agent's
    toolsets. ``floor`` marks ``never_auto_approve``, which startup resolves only with auto-approval on, and
    ``review`` marks a review list, which the floor may not reach.
    """

    setting: str
    entries: tuple[str, ...]
    holder: Optional[str]
    on_code_default: bool
    floor: bool = False
    review: bool = False


def _gate_lists(config: AssistantConfig) -> list[_GateList]:
    """Every list written in the gate vocabulary: the default tier, each agent's own declared pair, and
    the floor no reviewer may cross."""
    default_on_code = on_code_default(config, DEFAULT_POLICY_SOURCE)
    lists = [
        _GateList(f"{DEFAULT_POLICY_SOURCE}.confirm", tuple(config.default_confirm), None, default_on_code),
        _GateList(f"{DEFAULT_POLICY_SOURCE}.review", tuple(config.default_review), None, default_on_code, review=True),
    ]
    for name, agent in config.agents.items():
        if agent.confirm is None or agent.review is None:
            continue  # inherits the default tier, already listed above
        lists.append(_GateList(f"[agents.{name}.tools].confirm", tuple(agent.confirm), name, False))
        lists.append(_GateList(f"[agents.{name}.tools].review", tuple(agent.review), name, False, review=True))
    lists.append(
        _GateList(
            f"{SECURITY_SECTION}.never_auto_approve",
            tuple(config.never_auto_approve),
            None,
            not declares_key(config.config_path, "security", "never_auto_approve"),
            floor=True,
        )
    )
    return lists


def _malformed_entries(gate_lists: list[_GateList]) -> Iterator[MalformedGateEntry]:
    for gate_list in gate_lists:
        for entry in gate_list.entries:
            fault = gate_entry_grammar_fault(entry)
            if fault:
                yield MalformedGateEntry(setting=gate_list.setting, entry=entry, fault=fault)


def _declared_toolsets(config: AssistantConfig, registry: ToolsetRegistry, agent: Optional[str] = None) -> set[str]:
    """The toolsets ``agent`` declares, or that any agent declares when ``agent`` is None, by toolset name."""
    names = [agent] if agent is not None else list(config.agents)
    return {toolset for name in names for toolset in canonical_names(available_for(config, registry, name), registry)}


def _unheld_entries(
    config: AssistantConfig, registry: ToolsetRegistry, gate_lists: list[_GateList]
) -> Iterator[UnheldGateEntry]:
    """Entries naming an installed toolset their list's holders do not declare, which startup refuses.

    Deliberately narrower than startup, so this never reports a refusal startup would not make. Left to
    startup: a name that is no installed toolset (its "did you mean" needs the built tools), a part name,
    and a skill, which the entry agent's ``SkillAgent`` may hold without declaring it.
    """
    declared_by_any = _declared_toolsets(config, registry)
    for gate_list in gate_lists:
        if gate_list.floor and not config.auto_approval_enabled:
            continue
        declared = (
            declared_by_any if gate_list.holder is None else _declared_toolsets(config, registry, gate_list.holder)
        )
        for entry in gate_list.entries:
            toolset = _toolset_of(entry)
            if (
                gate_entry_grammar_fault(entry)
                or toolset == RESERVED_GATE_NAMESPACE
                or toolset not in registry
                or is_skill(toolset, registry)
                or toolset in declared
            ):
                continue
            yield UnheldGateEntry(
                setting=gate_list.setting,
                entry=entry,
                toolset=toolset,
                agent=gate_list.holder,
                on_code_default=gate_list.on_code_default,
            )


def _toolset_of(entry: str) -> str:
    return entry.split(".")[0]


def _covered(entry: str, entries: Iterable[str]) -> bool:
    """Whether ``entries`` already decide about ``entry``.

    The answer :func:`~kokua.core.agents.certain_overlap` gives, which is the rule startup uses to refuse
    a review list reaching the floor: a whole toolset covers each of its tools, and for an ``entry`` that
    names a whole toolset, a list naming any one of its tools counts too. That second half is the
    precedent ``core/approval.py`` sets for document writes, where gating either writer is a choice and
    the user's policy wins; it also needs no tool names, which this check cannot know without building.
    """
    return bool(certain_overlap([entry], list(entries)))


def _drift(config: AssistantConfig, registry: ToolsetRegistry, gate_lists: list[_GateList]) -> list[MissingEntries]:
    """Where this file is behind the defaults a fresh `kokua config init` would write.

    Three lists, and only safety-relevant ones. Two are compared against the code defaults directly. The
    third, lifecycle gating, has no default to compare against on purpose: neither code default names
    ``lifecycle``, because the toolset reaches only an entry agent that declared it, and an agent
    declaring ``available = "all"`` is the one that received it from an upgrade instead.
    """
    reviewed = [entry for gate_list in gate_lists if gate_list.review for entry in gate_list.entries]
    drift = [
        _missing_locked_keys(config),
        _missing_floor_entries(config, registry, reviewed),
        _ungated_lifecycle(config, registry),
    ]
    return [missing for missing in drift if missing is not None]


def _missing_locked_keys(config: AssistantConfig) -> Optional[MissingEntries]:
    """Default lock patterns this file's ``locked_config_keys`` does not cover.

    Asked through ``locked_by``, the matcher ``update_config`` itself consults, rather than by set
    difference: a file writing ``"*"`` or a broader ``"<section>.*"`` already refuses everything a
    narrower default names, and telling it to add the narrower pattern would be noise. A
    ``"<section>.*"`` default is asked about with an empty key, which only a pattern locking that whole
    section can answer.
    """
    missing = tuple(
        pattern
        for pattern in DEFAULT_LOCKED_CONFIG_KEYS
        if locked_by(*_lock_target(pattern), config.locked_config_keys) is None
    )
    if not missing:
        return None
    return MissingEntries(
        source=SECURITY_SECTION,
        setting="locked_config_keys",
        missing=missing,
        full=(*config.locked_config_keys, *missing),
        # A file declaring no list runs on the default itself, which cannot be missing one of its own
        # entries, so this is only ever reached for a list the file wrote.
        on_code_default=False,
    )


def _lock_target(pattern: str) -> tuple[str, str]:
    """The ``(section, key)`` a lock pattern stands for, to ask ``locked_by`` whether anything covers it."""
    if pattern.endswith(".*"):
        return pattern[:-2], ""
    section, _, key = pattern.rpartition(".")
    return section, key


def _missing_floor_entries(
    config: AssistantConfig, registry: ToolsetRegistry, reviewed: list[str]
) -> Optional[MissingEntries]:
    """Default ``never_auto_approve`` entries this file's list does not cover, plus ``lifecycle`` when
    the entry agent was handed that toolset by an ``available = "all"`` declaration.

    Two kinds of default are left out because adding them would fail startup with auto-approval on: one
    for a toolset no agent declares (it holds nothing back), and one a ``review`` list reaches (startup's
    own refusal for that case tells the user to take the entry out of the floor, so suggesting it back
    would undo the fix it asked for).
    """
    expected = [*DEFAULT_NEVER_AUTO_APPROVE]
    if _holds_lifecycle_undeclared(config, registry):
        expected.append(LIFECYCLE_TOOLSET)
    declared = _declared_toolsets(config, registry)
    missing = tuple(
        entry
        for entry in expected
        if _toolset_of(entry) in declared
        and not _covered(entry, config.never_auto_approve)
        and not _covered(entry, reviewed)
    )
    if not missing:
        return None
    return MissingEntries(
        source=SECURITY_SECTION,
        setting="never_auto_approve",
        missing=missing,
        full=(*config.never_auto_approve, *missing),
        on_code_default=not declares_key(config.config_path, "security", "never_auto_approve"),
    )


def _ungated_lifecycle(config: AssistantConfig, registry: ToolsetRegistry) -> Optional[MissingEntries]:
    """The entry agent's missing ``lifecycle`` gate, when it holds the toolset by way of ``"all"``.

    A ``review`` entry counts as gating it: what the gate is for is that nobody reloads or restarts
    without a decision, and a review falls back to the user. Which list to write it to is the advice's
    question, not this one's. So does an entry naming one of its tools, by :func:`_covered`.
    """
    if not _holds_lifecycle_undeclared(config, registry):
        return None
    confirm, review, source = config.approval_entries_for(config.entry_agent)
    if _covered(LIFECYCLE_TOOLSET, [*confirm, *review]):
        return None
    return MissingEntries(
        source=source,
        setting="confirm",
        missing=(LIFECYCLE_TOOLSET,),
        full=(*confirm, LIFECYCLE_TOOLSET),
        on_code_default=on_code_default(config, source),
    )


def _holds_lifecycle_undeclared(config: AssistantConfig, registry: ToolsetRegistry) -> bool:
    """Whether the entry agent holds ``lifecycle`` without having named it.

    ``available = "all"`` is the whole question. An agent that lists the toolset by name declared it
    deliberately, after the toolset existed, and its gates are its own to choose; an ``"all"`` agent was
    handed ``reload`` and ``restart`` by an upgrade, with nothing in its config to show it.
    """
    entry = config.agents.get(config.entry_agent)
    if entry is None or entry.available is not ALL_TOOLSETS:
        return False
    return LIFECYCLE_TOOLSET in available_for(config, registry, config.entry_agent)
