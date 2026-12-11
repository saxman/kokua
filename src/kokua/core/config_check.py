"""What `kokua config check` can answer about a config.toml without starting an assistant.

Three questions, each answered by machinery that already exists somewhere else.

**Is the file valid?** ``validated_registry`` is the same call the web front end makes at startup, so an
agent naming a toolset nobody installs, a reviewer on an unresolvable model, or a collection pointing at
a missing folder fails here with the sentence it would fail with there. Only the offline half: a model
string resolves without a client (``core.agents._check_model``), but ``[assistant].model`` is validated
by *building* one (``core.build.validate_model_string``), which this check never does.

**Is anything the shipped install would have gated left open?** The three ``ungated_*`` functions in
``core/approval.py`` are the same records :meth:`Assistant.start` raises its notices from. They are
called here rather than copied, and each caller phrases its own output.

**Has the file fallen behind the shipped defaults?** Every release has added entries to the lists in
``[security]`` that an existing ``config.toml`` does not get, because Kokua never rewrites a user's file.
The expected entries are read from the code defaults the schema already declares
(:data:`~kokua.config.schema.DEFAULT_LOCKED_CONFIG_KEYS`,
:data:`~kokua.config.schema.DEFAULT_NEVER_AUTO_APPROVE`), never from a list kept by hand here, so a
default added in a later release is checked for the moment it is declared. Safety-relevant lists only:
this is not a diff of the file against the shipped example.

Records, not sentences: ``cli.py`` words the report, as the toolset modules word what their subsystems
return. Nothing here writes anything. There is no migrate command, by decision, and until a release
drifts a config in a way a rewrite could fix there should not be one.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from kokua.config import ConfigError
from kokua.config.schema import (
    ALL_TOOLSETS,
    DEFAULT_LOCKED_CONFIG_KEYS,
    DEFAULT_NEVER_AUTO_APPROVE,
)
from kokua.config.store import declares_key, locked_by
from kokua.core.agents import (
    available_for,
    configured_but_undeclared,
    gate_entry_grammar_fault,
    validated_registry,
)
from kokua.core.approval import (
    UngatedCollectionAdds,
    UngatedDocumentWrites,
    UngatedProfileWrites,
    covering_entries,
    on_code_default,
    ungated_collection_adds,
    ungated_document_writes,
    ungated_profile_writes,
)
from kokua.registry.registry import ToolsetError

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
    document_writes: tuple[UngatedDocumentWrites, ...] = ()
    profile_writes: tuple[UngatedProfileWrites, ...] = ()
    collection_adds: tuple[UngatedCollectionAdds, ...] = ()
    undeclared_sections: tuple[str, ...] = ()
    drift: tuple[MissingEntries, ...] = ()

    @property
    def broken(self) -> bool:
        """Whether this config fails startup as it stands, malformed approval entries included."""
        return self.invalid is not None or bool(self.malformed)

    @property
    def advisories(self) -> int:
        """How many things are worth telling the user about a config that still starts."""
        return (
            len(self.document_writes)
            + len(self.profile_writes)
            + len(self.collection_adds)
            + len(self.undeclared_sections)
            + len(self.drift)
        )


def check_config(config: AssistantConfig) -> ConfigCheck:
    """Validate ``config`` and collect every advisory, without building a tool, client, or store."""
    try:
        registry = validated_registry(config)
    except (ConfigError, ToolsetError) as error:
        return ConfigCheck(path=config.config_path, invalid=str(error))

    malformed = tuple(_malformed_entries(config))
    if malformed:
        # Reported alone, like a validator's refusal: these entries fail startup, and what a policy
        # covers cannot be read off a list holding one that matches nothing.
        return ConfigCheck(path=config.config_path, malformed=malformed)

    return ConfigCheck(
        path=config.config_path,
        document_writes=tuple(ungated_document_writes(config, registry)),
        profile_writes=tuple(ungated_profile_writes(config, registry)),
        collection_adds=tuple(ungated_collection_adds(config, registry)),
        undeclared_sections=tuple(configured_but_undeclared(config, registry)),
        drift=tuple(_drift(config, registry)),
    )


def _gate_settings(config: AssistantConfig) -> list[tuple[str, list[str]]]:
    """Every list written in the gate vocabulary, as ``(setting, entries)``: the default tier, each
    agent's own declared pair, and the floor no reviewer may cross."""
    settings: list[tuple[str, list[str]]] = [
        ("[assistant.tools].confirm", config.default_confirm),
        ("[assistant.tools].review", config.default_review),
    ]
    for name, agent in config.agents.items():
        if agent.confirm is None or agent.review is None:
            continue  # inherits the default tier, already listed above
        settings.append((f"[agents.{name}.tools].confirm", agent.confirm))
        settings.append((f"[agents.{name}.tools].review", agent.review))
    settings.append((f"{SECURITY_SECTION}.never_auto_approve", config.never_auto_approve))
    return settings


def _malformed_entries(config: AssistantConfig) -> Iterator[MalformedGateEntry]:
    for setting, entries in _gate_settings(config):
        for entry in entries:
            fault = gate_entry_grammar_fault(entry)
            if fault:
                yield MalformedGateEntry(setting=setting, entry=entry, fault=fault)


def _drift(config: AssistantConfig, registry: ToolsetRegistry) -> list[MissingEntries]:
    """Where this file is behind the defaults a fresh `kokua config init` would write.

    Three lists, and only safety-relevant ones. Two are compared against the code defaults directly. The
    third, lifecycle gating, has no default to compare against on purpose: neither code default names
    ``lifecycle``, because the toolset reaches only an entry agent that declared it, and an agent
    declaring ``available = "all"`` is the one that received it from an upgrade instead.
    """
    drift = [_missing_locked_keys(config), _missing_floor_entries(config, registry)]
    drift.append(_ungated_lifecycle(config, registry))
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


def _missing_floor_entries(config: AssistantConfig, registry: ToolsetRegistry) -> Optional[MissingEntries]:
    """Default ``never_auto_approve`` entries this file's list does not cover, plus ``lifecycle`` when
    the entry agent was handed that toolset by an ``available = "all"`` declaration."""
    expected = [*DEFAULT_NEVER_AUTO_APPROVE]
    if _holds_lifecycle_undeclared(config, registry):
        expected.append(LIFECYCLE_TOOLSET)
    held = set(config.never_auto_approve)
    missing = tuple(entry for entry in expected if not covering_entries(entry) & held)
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
    question, not this one's.
    """
    if not _holds_lifecycle_undeclared(config, registry):
        return None
    confirm, review, source = config.approval_entries_for(config.entry_agent)
    if covering_entries(LIFECYCLE_TOOLSET) & {*confirm, *review}:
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
