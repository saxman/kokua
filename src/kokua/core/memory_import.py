"""Bring the memories of an older Kokua into topic files, once.

Before topic files, the `memory` toolset kept its facts in a vector store at ``data/memory``. The first start
that finds one copies every distinct fact into ``data/topics/imported.md``, before any agent is built, so the
first agent's system message already names that topic. Sorting the entries into topics is left to the user and
the assistant. The old store is read from a copy and never changed.
"""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from aimu.memory import render_topic

from kokua.config.store import write_atomically
from kokua.core.agents import RETIRED_MEMORY_TOOLS, available_for

if TYPE_CHECKING:
    from kokua.config import AssistantConfig
    from kokua.registry.registry import ToolsetRegistry

logger = logging.getLogger(__name__)

IMPORTED_TOPIC = "imported"


@dataclass(frozen=True)
class MemoryImport:
    """What an import did. ``retired_names`` are old memory tools the user's config.toml still mentions, and
    ``stale_skill`` says their installed ``about-you`` skill does. ``embedding_model`` is the model that will read
    the memories when they are searched, set only when it may be a remote one. ``error`` is set when nothing was
    imported."""

    count: int = 0
    path: Optional[Path] = None
    old_store: Optional[Path] = None
    embedding_model: str = ""
    retired_names: tuple[str, ...] = ()
    stale_skill: bool = False
    error: str = ""


def import_semantic_memories(config: AssistantConfig, registry: ToolsetRegistry) -> Optional[MemoryImport]:
    """Import the old store's facts once, or return None when the user has nothing to be told. Never raises.

    Returns the same result on every start until ``import_notice_shown``, since a page closed during the first
    start would otherwise take the only notice with it. Blocks while the old store is read, so call it off the
    event loop.
    """
    if not any("memory" in available_for(config, registry, name) for name in config.agents):
        return None
    try:
        record = _read_record(config)
        if record is None:
            if not config.memory_path.is_dir():
                return None
            record = _import(config)
    except Exception as error:
        logger.warning("Could not import the old memories from %s.", config.memory_path, exc_info=True)
        return MemoryImport(error=f"{type(error).__name__}: {error}")
    if record["notice_shown"]:
        return None
    model = config.toolset_settings.get("documents", {}).get("embedding_model", "")
    return MemoryImport(
        count=record["count"],
        path=config.topics_path / record["file"],
        old_store=config.memory_path,
        embedding_model="" if model.startswith("hf:") else model,
        retired_names=tuple(name for name in RETIRED_MEMORY_TOOLS if name in _text(config.config_path)),
        stale_skill="store_memory" in _text(config.skills_dir / "about-you" / "SKILL.md"),
    )


def import_notice_shown(config: AssistantConfig) -> None:
    """Record that the user has been told about the import, so no later start tells them again."""
    record = _read_record(config)
    if record is not None:
        _write_record(config, {**record, "notice_shown": True})


def _import(config: AssistantConfig) -> dict:
    """Write the old store's distinct facts to a topic file, and the record that says it was done."""
    facts = list(dict.fromkeys(_old_memories(config.memory_path)))
    file = _write_topic(config.topics_path, render_topic(IMPORTED_TOPIC, facts)) if facts else ""
    record = {"count": len(facts), "file": file, "notice_shown": not facts}
    _write_record(config, record)
    return record


def _write_topic(folder: Path, text: str) -> str:
    """Write *text* as the imported topic and return its file name, beside any topic already called that.

    A file already holding *text* is this import, by a start that stopped before recording it.
    """
    number = 1
    while True:
        path = folder / (f"{IMPORTED_TOPIC}.md" if number == 1 else f"{IMPORTED_TOPIC}-{number}.md")
        if not path.exists():
            write_atomically(path, text)
            return path.name
        if path.read_bytes() == text.encode("utf-8"):
            return path.name
        number += 1


def _read_record(config: AssistantConfig) -> Optional[dict]:
    """What an earlier start recorded, or None if none has imported.

    Kept outside the topics folder, so that deleting the folder does not bring every old memory back.
    """
    try:
        return json.loads(config.memory_import_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _write_record(config: AssistantConfig, record: dict) -> None:
    write_atomically(config.memory_import_path, json.dumps(record) + "\n")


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


def _text(path: Optional[Path]) -> str:
    try:
        return path.read_text(encoding="utf-8") if path else ""
    except OSError, UnicodeDecodeError:
        return ""
