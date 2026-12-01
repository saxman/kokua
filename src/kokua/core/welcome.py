"""What a first run leaves behind: the setup skills, and the welcome note that suggests them.

The welcome text lives here, a stated exception to "a subsystem holds logic, not presentation", on the
``core/lifecycle_commands.py`` precedent: it is core text shown to the user and never to a model, so there
is no tool schema or model-facing docstring for a toolset module to own.

The note is display-only, kept in conversation metadata and never as a message. Strict chat templates
(Gemma's, through mlx-lm) reject a conversation that opens with an assistant message, and AIMU strips
per-message provenance before sending, so the model would read the welcome as its own words. It does not
need to see it: each suggestion matches one setup skill's description in the catalogue the entry agent
already holds, so the model handles the request the same with or without the note.

The skills ship inside the package, unlike the repository's ``skills/``, because a first run has to work from
a wheel: the welcome points a new user at them before they have any reason to have cloned anything. They are
copied only when no sessions file exists yet, and never over a folder that is already there, so a user's
edit is not undone.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from importlib.resources import as_file, files
from typing import TYPE_CHECKING

from kokua.config import AssistantConfig, ConfigError
from kokua.config import store as config_store
from kokua.config.schema import BUILTIN_COLLECTION

if TYPE_CHECKING:
    from kokua.registry import ToolsetRegistry

logger = logging.getLogger(__name__)

SETUP_SKILLS = ("about-you", "daily-tasks", "kokua-tour")

SUGGESTIONS = (
    "Start a conversation to learn about me",
    "Start a conversation to set up some daily tasks",
    "What can you do, and how do you work?",
)

DOCS = "https://saxman.info/kokua/"


@dataclass(frozen=True)
class WelcomeNote:
    """The welcome's text, with its requests as data so a front end can render them as controls."""

    text: str
    suggestions: tuple[str, ...]


def install_setup_skills(config: AssistantConfig) -> list[str]:
    """Copy each setup skill missing from the skills folder into it, and return the names copied.

    A copy that fails (a read-only or full disk) is logged and skipped rather than raised: this runs on a
    first start, before the welcome, and a missing setup skill costs one suggestion where a raise would cost
    the user the whole first screen.
    """
    copied = []
    for name in SETUP_SKILLS:
        destination = config.skills_dir / name
        if destination.exists():
            continue
        try:
            with as_file(files("kokua") / "setup_skills" / name) as source:
                shutil.copytree(source, destination)
        except FileExistsError:
            # Something else made the folder after the `exists()` check above. It is not ours to remove:
            # `copytree` refuses an existing destination before it writes anything.
            continue
        except OSError:
            logger.warning("Could not install the %s setup skill into %s", name, config.skills_dir, exc_info=True)
            # A partial copy would pass for an installed one, and `kokua skills install` skips what exists.
            shutil.rmtree(destination, ignore_errors=True)
            continue
        copied.append(name)
    return copied


def build_welcome(config: AssistantConfig, registry: ToolsetRegistry) -> WelcomeNote:
    """The welcome note for this install, a snapshot that `/reload` does not rewrite.

    Every fact is read on its own, and a failure reading one is said on its own line rather than raised:
    the welcome is built during startup, and a broken ``config.toml`` task table must not turn the first
    screen a user sees into a crash. It opens no lazy store; memory is reported by whether its directory
    exists, since counting would open Chroma.
    """
    collections = ", ".join([BUILTIN_COLLECTION, *(collection.name for collection in config.document_collections)])
    memory = "in use" if config.memory_path.exists() else "nothing stored yet"
    profile = "present" if config.profile_path.exists() else "not written yet"
    requests = "\n".join(f"- {suggestion}" for suggestion in SUGGESTIONS)
    text = f"""Welcome to Kokua. It is an assistant you learn from by using it: what it does, what it is \
asked, and what it costs are shown on screen as they happen.

## On this machine

- {_model_line(config)}
- {_toolsets_line(config, registry)}
- Document collections: {collections}
- {_tasks_line(config)}
- Memory: {memory}
- Profile: {profile}

## While you use it, watch for

- [Reasoning and the loop]({DOCS}how-agents-work/the-turn-loop/): the model's thinking, round by round.
- [Tool cards]({DOCS}how-agents-work/tool-calling/): each tool the assistant calls, with its result.
- [Approvals]({DOCS}explanation/tool-access/): a prompt before a tool that reaches outside Kokua.

## Try asking

{requests}"""
    return WelcomeNote(text=text, suggestions=SUGGESTIONS)


def _model_line(config: AssistantConfig) -> str:
    try:
        return f"Model: {config.model_for(config.entry_agent)}"
    except ConfigError:
        logger.warning("Could not resolve the entry agent's model for the welcome", exc_info=True)
        return "Model: none resolves; set `[assistant].model` (see the configuration reference)."


def _toolsets_line(config: AssistantConfig, registry: ToolsetRegistry) -> str:
    # Imported here: core.agents reaches toolsets, and this module is imported by core.assistant early.
    from kokua.core import agents

    try:
        resident = len(agents.resident_for(config, registry, config.entry_agent))
        deferred = len(agents.deferred_for(config, registry, config.entry_agent))
    except ConfigError:
        logger.warning("Could not count the entry agent's toolsets for the welcome", exc_info=True)
        return "Toolsets: could not be read."
    return f"Toolsets: {resident} loaded from the start, {deferred} more it can load when needed."


def _tasks_line(config: AssistantConfig) -> str:
    try:
        count = len(config_store.load_tasks(config.config_path))
    except ConfigError, OSError:
        logger.warning("Could not read the scheduled tasks for the welcome", exc_info=True)
        return "Scheduled tasks: could not be read from config.toml."
    return f"{count} scheduled task{'' if count == 1 else 's'}"
