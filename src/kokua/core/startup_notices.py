"""What the user is told once an assistant has started: a tool nobody can reach, a write nothing asks about.

Each notice is about the config the user wrote, so each says what to change. None is an error, because the
config is theirs to choose. `Assistant.start` sends them as alerts after the entry agent is built, since a
shadowed tool is only known once every startup tool exists. (`kokua.startup_notice` is something else: the
terminal's progress while startup runs.)
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Iterator

from kokua.core import agents, approval
from kokua.registry.registry import RESERVED_GATE_NAMESPACE

if TYPE_CHECKING:
    from kokua.config import AssistantConfig
    from kokua.core.memory_import import MemoryImport
    from kokua.registry.context import LiveState

logger = logging.getLogger(__name__)


def startup_notices(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    """Every notice this config calls for. A kind that cannot be computed is logged, and the rest still come."""
    for notices in (
        _shadowed_tools,
        _document_writes,
        _profile_writes,
        _memory_edits,
        _file_reads,
        _unusable_read_folders,
        _document_deletes,
        _collection_adds,
        _deferred_profiles,
    ):
        try:
            yield from list(notices(config, state))
        except Exception:
            logger.warning("Could not compute the startup notices from %s.", notices.__name__, exc_info=True)


def memory_import_notice(result: MemoryImport) -> str:
    """What the user is told, once, after memories from an older Kokua were imported, or could not be."""
    if result.error:
        return (
            f"Your memories from before this version could not be imported into topic files: {result.error}. "
            "Nothing was lost, and the next start tries again."
        )
    memories = "1 memory" if result.count == 1 else f"{result.count} memories"
    copied = "was copied" if result.count == 1 else "were copied"
    text = (
        f"Memory is now kept in files you can open and edit. {memories} from before this version {copied} to "
        f"{result.path}. To tidy up, ask the assistant to sort the imported entries into topics. The old store was "
        f"left as it is and still holds every one of them, so delete {result.old_store} once you are happy with the "
        "copy."
    )
    if result.embedding_model:
        text += (
            f"\n\nSearching memory now sends what is remembered to `{result.embedding_model}`, the model "
            "[documents].embedding_model names for your document collections, starting with the first search. If that "
            'is a remote service and you do not want it to have them, set the key to "" (keyword search) or to an '
            "`hf:` model, which runs on this machine, and restart."
        )
    if result.retired_names:
        names = ", ".join(f"`{name}`" for name in result.retired_names)
        text += (
            f"\n\nconfig.toml still mentions {names}, which no longer exist. A scheduled task or an agent's prompt "
            "may be asking for them, so look for the name there and use "
            + ", ".join(f"`{agents.RETIRED_MEMORY_TOOLS[name]}`" for name in result.retired_names)
            + " instead."
        )
    if result.stale_skill:
        text += (
            "\n\nYour installed `about-you` skill uses the old tools too. `kokua skills install about-you --force` "
            "replaces it, along with any changes you made to it."
        )
    return text


def _quoted(names) -> str:
    return ", ".join(repr(name) for name in names)


def _shadowed_tools(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    shadows = agents.shadowed_tools(
        config, state.registry, state.tools_by_toolset, entry_skills=bool(state.skill_manager.skills)
    )
    for shadow in shadows:
        if shadow.kept == RESERVED_GATE_NAMESPACE:
            reason = "is shadowed by a core tool of the same name, so it was dropped."
        else:
            reason = f"is shadowed by {shadow.kept!r} (the earlier resident toolset keeps the name)."
        yield f"{shadow.agent}: {shadow.tool} from {shadow.shadowed!r} {reason}"


def _document_writes(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    lines = "\n".join(f'    "{entry}",' for entry in approval.DOCUMENT_WRITE_ENTRIES)
    for ungated in approval.ungated_document_writes(config, state.registry):
        yield (
            f"Document writes are not gated for {_quoted(ungated.agents)}: each can write the writable collection(s) "
            f"{_quoted(ungated.collections)} without asking, since {ungated.source} names neither document writer. "
            f"To be asked first, add these lines to {ungated.source}.confirm:\n{lines}"
        )


def _profile_writes(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    for ungated in approval.ungated_profile_writes(config, state.registry):
        advice = approval.confirm_advice(
            ungated.source, approval.PROFILE_WRITE_ENTRY, on_code_default=ungated.on_code_default
        )
        yield (
            f"Profile writes are not gated for {_quoted(ungated.agents)}: each can change the profile, which is "
            f"written into every later system message, without asking, since {ungated.source} does not name "
            f"it. {advice}"
        )


def _memory_edits(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    for ungated in approval.ungated_memory_edits(config, state.registry):
        advice = approval.confirm_advice(
            ungated.source, approval.MEMORY_EDIT_ENTRY, on_code_default=ungated.on_code_default
        )
        yield (
            f"Memory edits are not gated for {_quoted(ungated.agents)}: each can change or remove what is remembered "
            f"about you without asking, and there is no undo, since {ungated.source} does not name the tool. {advice}"
        )


def _file_reads(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    for ungated in approval.ungated_file_reads(config, state.registry):
        advice = approval.confirm_advice(
            ungated.source, approval.FILE_READ_ENTRY, on_code_default=ungated.on_code_default
        )
        yield (
            f"File reads are not gated for {_quoted(ungated.agents)}: each can read any file your account can, "
            f"without asking, and a hosted model receives what it reads. {advice} Reads in its document "
            "collections, and in folders you list in [fs].folders, still will not ask."
        )


def _unusable_read_folders(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    from kokua.toolsets.fs import listed_folders

    for folder in listed_folders(config):
        if not folder.is_absolute() or not folder.is_dir():
            yield (
                f"[fs].folders lists {str(folder)!r}, which is not an existing folder with a full path, so reads there "
                "still ask. The folders are separated by commas."
            )


def _document_deletes(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    for ungated in approval.ungated_document_deletes(config, state.registry):
        advice = approval.confirm_advice(
            ungated.source, approval.DOCUMENT_DELETE_ENTRY, on_code_default=ungated.on_code_default
        )
        yield (
            f"Deleting documents is not gated for {_quoted(ungated.agents)}: each can move a document from a writable "
            f"collection to its .trash folder without asking, since {ungated.source} does not name it. {advice}"
        )


def _collection_adds(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    for ungated in approval.ungated_collection_adds(config, state.registry):
        advice = approval.confirm_advice(
            ungated.source, approval.COLLECTION_ADD_ENTRY, on_code_default=ungated.on_code_default
        )
        yield (
            f"Adding document collections is not gated for {_quoted(ungated.agents)}: each can add a read-only "
            f"folder to config.toml without asking, since {ungated.source} does not name it. {advice}"
        )


def _deferred_profiles(config: AssistantConfig, state: LiveState) -> Iterator[str]:
    for agent in agents.deferred_profile_agents(config, state.registry):
        yield agents.deferred_profile_advice(agent)
