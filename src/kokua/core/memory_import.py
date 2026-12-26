"""Bring the memories of an older Kokua into topic files, once.

Before topic files, the `memory` toolset kept its facts in a vector store at ``data/memory``. The first start
that finds one copies every distinct fact into ``data/topics/imported.md``, before any agent is built, so the
first agent's system message already names that topic. Sorting the entries into topics is left to the user and
the assistant. The old store is read from a copy and never changed.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from aimu.memory import render_topic

from kokua.core.agents import RETIRED_MEMORY_TOOLS, available_for

if TYPE_CHECKING:
    from kokua.config import AssistantConfig
    from kokua.registry.registry import ToolsetRegistry

logger = logging.getLogger(__name__)

IMPORTED_TOPIC = "imported"

# Says the import is done. The topics folder existing cannot say it, because a store creates its folder when it
# is built, and `imported.md` cannot either, because its entries are meant to be sorted away. A dot-file, which
# the store ignores.
_DONE_MARKER = ".imported"


@dataclass(frozen=True)
class MemoryImport:
    """What an import did. ``retired_names`` are old memory tools the user's config.toml still mentions, and
    ``stale_skill`` says their installed ``about-you`` skill does. ``error`` is set when nothing was imported."""

    count: int = 0
    path: Optional[Path] = None
    retired_names: tuple[str, ...] = ()
    stale_skill: bool = False
    error: str = ""


def import_semantic_memories(config: AssistantConfig, registry: ToolsetRegistry) -> Optional[MemoryImport]:
    """Import the old store's facts, or return None when there is nothing to do. Never raises.

    Blocks while the old store is read, so call it off the event loop.
    """
    marker = config.topics_path / _DONE_MARKER
    if marker.exists() or not config.memory_path.is_dir():
        return None
    if not any("memory" in available_for(config, registry, name) for name in config.agents):
        return None
    try:
        facts = list(dict.fromkeys(_old_memories(config.memory_path)))
        config.topics_path.mkdir(parents=True, exist_ok=True)
        imported = config.topics_path / f"{IMPORTED_TOPIC}.md"
        mine = bool(facts) and _write_new(imported, render_topic(IMPORTED_TOPIC, facts))
        marker.touch()
    except Exception as error:
        logger.warning("Could not import the old memories from %s.", config.memory_path, exc_info=True)
        return MemoryImport(error=f"{type(error).__name__}: {error}")
    if not mine:
        return None
    return MemoryImport(
        count=len(facts),
        path=imported,
        retired_names=tuple(name for name in RETIRED_MEMORY_TOOLS if name in _text(config.config_path)),
        stale_skill="store_memory" in _text(config.skills_dir / "about-you" / "SKILL.md"),
    )


def _old_memories(path: Path) -> list[str]:
    from aimu.memory import SemanticMemoryStore

    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".memory-import-") as folder:
        copy = Path(folder) / "memory"
        shutil.copytree(path, copy)
        store = SemanticMemoryStore(persist_path=str(copy))
        try:
            return store.list_all()
        finally:
            store.close()


def _write_new(path: Path, text: str) -> bool:
    """Write *text* to *path* unless it is there already: another browser tab's start may have finished first."""
    try:
        file = path.open("x", encoding="utf-8")
    except FileExistsError:
        return False
    try:
        with file:
            file.write(text)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return True


def _text(path: Optional[Path]) -> str:
    try:
        return path.read_text(encoding="utf-8") if path else ""
    except OSError, UnicodeDecodeError:
        return ""
