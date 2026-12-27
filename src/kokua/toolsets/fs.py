"""AIMU's filesystem reads, wrapped as a toolset.

Defines no tools of its own: an agent declaring ``fs`` gets the read members of AIMU's ``builtin.fs``
group. These read the machine Kokua runs on, so declaring this in an agent's ``tools`` is what grants
that reach.

Note what the ``build`` does not say, because it used to be ``list(builtin.fs)``. AIMU 0.31.0 added
``write_file`` and ``edit_file`` *into* that group, so handing it out unchanged would have granted a
write to every agent already declaring ``fs``, on an upgrade, with no config change and nothing
reported: an ``introspector`` (as docs/how-to/add-a-sub-agent.md declares one) holds ``fs`` to read an
export it was asked to evaluate, and would have gained the ability to rewrite one. A capability is
declared, never defaulted, which is why this narrows and ``fs_write`` exists to be declared separately.

``select(..., exclude=builtin.unscoped)`` rather than a list of the two tools Kokua wants. The
exclusion is by *reach*: ``builtin.unscoped`` is AIMU's own name for the tools whose target the model
names (arbitrary code, an arbitrary command, an arbitrary path), so a read tool AIMU adds to ``fs``
later arrives here on its own, and a writer arrives in ``fs_write`` instead of here. A name list would
have to be edited for either, and the failure of forgetting differs by direction: a missed read is a
capability quietly absent, a missed writer is this toolset quietly no longer read-only.

A gate on this toolset asks by path (``asks_because``): a read inside a folder the agent may already read runs,
and any other asks. A gate that asked for every read would be approved unread, and none at all lets a
confused model, or one a web page has misled, open any file on the machine and send it to a hosted model.
Kokua's own state folder is not among the free ones, because it holds sign-in tokens. This decides when to
ask and contains nothing: an approved ``run_command`` can still read any file.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional

from aimu.tools import builtin

from kokua.config.schema import BUILTIN_COLLECTION, AssistantConfig
from kokua.registry import Toolset
from kokua.registry.registry import Setting

if TYPE_CHECKING:
    from kokua.registry.context import LiveState

TOOLSET_NAME = "fs"


def listed_folders(config: AssistantConfig) -> list[Path]:
    """The folders ``[fs].folders`` names, comma-separated, with ``~`` expanded."""
    raw = config.toolset_settings.get(TOOLSET_NAME, {}).get("folders", "")
    return [Path(name.strip()).expanduser() for name in raw.split(",") if name.strip()]


def _free_folders(state: "LiveState", agent_name: str) -> list[Path]:
    """Where ``agent_name`` may read without asking."""
    # Imported here for the cycle: `core.agents` reaches this package through `core.build`.
    from kokua.core.agents import collections_held

    config = state.config
    folders = [config.skills_dir, config.downloads_path, *(f for f in listed_folders(config) if f.is_absolute())]
    # A worker composed for one task is not in the config, so nothing says which collections it holds.
    held = collections_held(config, state.registry, agent_name) if agent_name in config.agents else {}
    if BUILTIN_COLLECTION in held:
        folders.append(config.documents_path)
    folders += [collection.path for collection in config.document_collections if collection.name in held]
    return folders


def _asks_because(state: "LiveState", agent_name: str, arguments: dict) -> Optional[str]:
    path = arguments.get("path")
    try:
        # Resolved, so neither ".." nor a symlink leads out of a free folder unnoticed.
        target = Path(path).expanduser().resolve()
    except TypeError, ValueError, OSError, RuntimeError:
        return f"{path!r} is not a path that can be resolved"
    if any(target.is_relative_to(folder.resolve()) for folder in _free_folders(state, agent_name)):
        return None
    return (
        f"{target} is outside the folders that can be read without asking: this agent's document collections, "
        "Kokua's skills and downloads, and the ones [fs].folders lists in config.toml"
    )


TOOLSET = Toolset(
    name=TOOLSET_NAME,
    description="Read files and list directories on this machine.",
    build=lambda ctx: builtin.select(builtin.fs, exclude=builtin.unscoped),
    settings=(Setting("folders", str, ""),),
    asks_because=_asks_because,
)
