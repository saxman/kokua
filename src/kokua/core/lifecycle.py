"""Records and the side-effect-free check behind reloading or restarting a running assistant.

:func:`prepare` answers "would config.toml as it is now load?" without opening anything: it re-resolves
the config through a caller-supplied callable, validates it against the toolset registry, and diffs the
file text the process started with against the file text now. Nothing it calls starts a model client,
connects an MCP server, or opens a store, so a refused check leaves the running assistant exactly as it was.

What it cannot catch, because catching it needs the built thing: a gate entry naming a toolset that is
deferred or backed by an MCP server (its tools do not exist until it is built, so only its shape and its
toolset name are checked here), and a ``model`` string that does not resolve to a client. The host's
fallback covers both: a reload that fails while applying keeps the old assistant running.
"""

from __future__ import annotations

import json
import logging
import os
import tomllib
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional, Protocol

from kokua.config.file import ConfigError
from kokua.config.schema import AssistantConfig
from kokua.config.store import locked_by, read_text
from kokua.plugins import installed_toolset_names, pinned_toolset_names
from kokua.registry.registry import ToolsetError

logger = logging.getLogger(__name__)

#: Keys read once at process start (the listening socket, the front end, the log handler, the state
#: directory), so a change to one needs a restart no matter what a reload does. Each maps to the
#: ``AssistantConfig`` field it loads into, which is what :func:`keep_process_level` holds still.
_PROCESS_LEVEL_FIELDS = {
    "web.host": "host",
    "web.port": "port",
    "frontend.name": "frontend",
    "logging.level": "log_level",
    "paths.data_dir": "data_dir",
}
PROCESS_LEVEL_KEYS = frozenset(_PROCESS_LEVEL_FIELDS)

_CORE = "core"

# The scheduling tools and `TaskService` write these routinely (a one-shot retires itself with `enabled` and
# `fired_at`), so their lock is about routing writes through the scheduler, not about capability: one of
# them changing says nothing about who edited the file, which is the only thing the locked flag reports.
_SCHEDULER_WRITTEN = "scheduling.task."


class Action(StrEnum):
    RELOAD = "reload"
    RESTART = "restart"


@dataclass(frozen=True)
class ChangeReport:
    """How config.toml now differs from the text this process started with, as sorted ``section.key`` names."""

    changed: tuple[str, ...] = ()
    locked: tuple[str, ...] = ()
    process_level: tuple[str, ...] = ()
    flag_overridden: tuple[str, ...] = ()
    plugins_added: tuple[str, ...] = ()
    plugins_removed: tuple[str, ...] = ()
    #: False when no comparison was made (a forced request skips the check), so an empty report means
    #: "unknown" rather than "unchanged" and no renderer may say the file has not changed.
    computed: bool = True

    @property
    def empty(self) -> bool:
        # `process_level` counts on its own: after a reload it can hold a key `changed` no longer does.
        return not (self.changed or self.process_level or self.plugins_added or self.plugins_removed)


@dataclass(frozen=True)
class Prepared:
    """The outcome of :func:`prepare`: a config that passed, or the reasons it did not."""

    config: Optional[AssistantConfig]
    errors: tuple[str, ...]
    report: ChangeReport
    text: Optional[str]


@dataclass(frozen=True)
class Request:
    action: Action
    source: Literal["tool", "command"]
    conversation_id: Optional[str]
    force: bool
    report: ChangeReport


@dataclass(frozen=True)
class Scheduled:
    """The request is held, and runs once every turn in flight has finished.

    ``waiting`` names the conversations with a turn in flight when it was scheduled. When the lifecycle tool
    asked, its own conversation is left out: that turn is the one making the request, so naming it says
    nothing. A typed command names every one, the viewed conversation included.
    """

    report: ChangeReport
    waiting: tuple[str, ...]


@dataclass(frozen=True)
class Refused:
    """config.toml as it is now would not load, so nothing was scheduled."""

    errors: tuple[str, ...]


@dataclass(frozen=True)
class Unsupported:
    """The front end cannot carry out ``action``, so nothing was scheduled."""

    action: Action


@dataclass(frozen=True)
class AlreadyPending:
    """A request is already waiting, and ``action`` is *that* request's, which is what the asker needs to hear."""

    action: Action


Answer = Scheduled | Refused | Unsupported | AlreadyPending


class LifecyclePending(Exception):
    """A turn was refused because a reload or restart is waiting for the turns in flight to finish.

    Raised by every front-end operation that would take the turn gate while a request is pending (a retry,
    a delete, a truncate, a rename, a settings change, a task run), which has no reply of its own to send.
    Each would queue behind the drain, and a turn started now would either be cut off by a restart or extend
    a wait that has no timeout, so it is turned away rather than queued.
    """

    def __init__(self, action: Action):
        super().__init__(f"A {action} is pending.")
        self.action = action


class LifecycleHost(Protocol):
    """What a front end offers so a reload or restart can wait for a safe moment and be called off.

    The assistant calls ``hold`` when it schedules a request and ``withdraw`` when the request is called
    off or its own check after the drain fails. A request still ``held`` once ``Assistant.run`` has returned
    is the host's to carry out, and **the host runs :func:`prepare` again before acting on it**, unless the
    request is ``force``. ``run`` returns after a completed drain, but also when the channel closes during
    the drain (a page disconnecting), and in that case the assistant's own check never ran. The host cannot
    tell the two endings apart, so it checks in both; the check opens nothing, so the repeat is cheap.
    """

    supports: frozenset[Action]
    held: Optional[Request]

    def hold(self, request: Request) -> None: ...

    def withdraw(self) -> None: ...


class RequestHolder:
    """A :class:`LifecycleHost` that only holds the request, for a front end to read once ``Assistant.run`` returns."""

    def __init__(self, supports: frozenset[Action] = frozenset(Action)) -> None:
        self.supports = supports
        self.held: Optional[Request] = None

    def hold(self, request: Request) -> None:
        self.held = request

    def withdraw(self) -> None:
        self.held = None


def keep_process_level(config: AssistantConfig, running: AssistantConfig) -> AssistantConfig:
    """``config`` with every process-level key left at ``running``'s value, which is what a reload applies.

    Each is read once at process start, so taking the file's new value would at best do nothing and at
    worst, for ``data_dir``, move the session store out from under a live front end. The change report
    names each one changed as needing a restart.
    """
    return replace(config, **{field: getattr(running, field) for field in _PROCESS_LEVEL_FIELDS.values()})


# Set by a front end carrying out a restart and read by ``kokua.cli`` once the event loop has returned, so
# the exec happens with every assistant torn down. A process flag rather than a return value, because a
# `FrontEnd`'s `run` returns None and third-party front ends already implement it that way.
_restart_requested = False


def request_restart() -> None:
    """Ask for this process to be replaced by a fresh run of the same command once the front end returns."""
    global _restart_requested
    _restart_requested = True


def restart_requested() -> bool:
    return _restart_requested


@dataclass(frozen=True)
class Rebuild:
    """Build the next assistant on ``config``, read from the file text ``text``, and let it deliver ``note``.

    ``reloaded`` says ``config`` is the one a reload resolved rather than the one already running. Only a
    reloaded config can fail to build where the running one did not, so only then does a failed build fall
    back to the running config, with :func:`lifecycle_commands.reload_failed` as its note.
    """

    config: AssistantConfig
    text: str
    note: Note
    reloaded: bool


@dataclass(frozen=True)
class Restarting:
    """The restart's note is written and the restart requested, so the front end has only to stop serving."""


def carry_out(
    request: Request,
    running: AssistantConfig,
    resolve: Callable[[], AssistantConfig],
    *,
    startup_text: str,
    process_text: str,
    flag_keys: frozenset[str],
) -> Rebuild | Restarting:
    """What a front end does with a request still held once the assistant that held it has returned.

    config.toml is checked again first (see :class:`LifecycleHost` for why); a forced restart is the one
    request that skips it. A failed check rebuilds the running config, saying why. A restart writes its note
    where the new process will look, which a ``data_dir`` edit moves (the asking conversation may then not
    exist in the new store, and the new assistant sends the note live and records nothing), and asks for
    the exec; a forced one resolved no new config, so its note goes where this process keeps it. A reload
    returns the new config with the process-level keys left as they run (:func:`keep_process_level`).
    """
    # Imported here: lifecycle_commands imports this module for its records.
    from kokua.core import lifecycle_commands

    prepared = None
    if not (request.force and request.action is Action.RESTART):
        prepared = prepare(
            running,
            resolve,
            startup_text=startup_text,
            process_text=process_text,
            flag_keys=flag_keys,
            pinned_toolsets=pinned_toolset_names(),
        )
        if prepared.errors:
            note = Note(request.conversation_id, lifecycle_commands.failure_text(prepared.errors))
            return Rebuild(running, startup_text, note, reloaded=False)

    if request.action is Action.RESTART:
        new_home = prepared.config if prepared else running
        report = prepared.report if prepared else request.report
        write_note(new_home.lifecycle_note_path, Note(request.conversation_id, lifecycle_commands.restarted(report)))
        request_restart()
        return Restarting()

    note = Note(request.conversation_id, lifecycle_commands.reloaded(prepared.report))
    return Rebuild(keep_process_level(prepared.config, running), prepared.text, note, reloaded=True)


def flatten_toml(text: str) -> dict[str, Any]:
    """``text`` as one flat dict keyed by dotted path, so two files compare key by key.

    An array of tables (``[[mcp.server]]``) stays one key holding the whole list, because its entries
    have no names to key them by and a reordering is a change either way.
    """
    flat: dict[str, Any] = {}

    def walk(prefix: str, table: dict[str, Any]) -> None:
        for key, value in table.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                walk(path, value)
            else:
                flat[path] = value

    walk("", tomllib.loads(text))
    return flat


def _is_locked(dotted_key: str, patterns: list[str]) -> bool:
    section, _, key = dotted_key.rpartition(".")
    return locked_by(section, key, patterns) is not None


def _changed_keys(before_text: str, after_text: str) -> list[str]:
    before, after = flatten_toml(before_text), flatten_toml(after_text)
    return sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))


def _diff(
    running: AssistantConfig, startup_text: str, process_text: str, now_text: str, flag_keys: frozenset[str]
) -> ChangeReport:
    changed = _changed_keys(startup_text, now_text)
    since_process_start = _changed_keys(process_text, now_text)
    return ChangeReport(
        changed=tuple(changed),
        locked=tuple(
            key
            for key in changed
            if not key.startswith(_SCHEDULER_WRITTEN) and _is_locked(key, running.locked_config_keys)
        ),
        process_level=tuple(key for key in since_process_start if key in PROCESS_LEVEL_KEYS),
        # A process-level key is diffed against the process start, so it is overridden for as long as it is
        # reported, which a later reload's `changed` no longer shows.
        flag_overridden=tuple(
            sorted(key for key in set(changed) | (set(since_process_start) & PROCESS_LEVEL_KEYS) if key in flag_keys)
        ),
    )


def _gate_faults(config: AssistantConfig, registry: Mapping[str, Any]) -> list[str]:
    """Shape and toolset faults in every approval list, found from the text alone."""
    from kokua.core.agents import gate_entry_grammar_fault

    lists: list[tuple[str, list[str]]] = [
        ("[assistant.tools].confirm", config.default_confirm),
        ("[assistant.tools].review", config.default_review),
        ("[security].never_auto_approve", config.never_auto_approve),
    ]
    for name, agent in config.agents.items():
        lists.append((f"[agents.{name}.tools].confirm", agent.confirm or []))
        lists.append((f"[agents.{name}.tools].review", agent.review or []))

    faults = []
    for setting, entries in lists:
        for entry in entries:
            fault = gate_entry_grammar_fault(entry)
            toolset = entry.split(".")[0]
            if not fault and toolset != _CORE and toolset not in registry:
                fault = f"{entry!r} names no installed toolset"
            if fault:
                faults.append(f"{setting}: {fault}")
    return faults


def prepare(
    running: AssistantConfig,
    resolve: Callable[[], AssistantConfig],
    *,
    startup_text: str,
    flag_keys: frozenset[str],
    pinned_toolsets: frozenset[str],
    process_text: Optional[str] = None,
) -> Prepared:
    """Check config.toml as it is now, opening nothing, and report how it differs from startup.

    ``resolve`` is the caller's own path from file to config (it knows the flags and environment that
    layer on top), so the check loads exactly what a reload would. Every way the load can fail becomes an
    entry in ``errors`` rather than an exception, because the caller is a running assistant that must
    keep running.

    ``startup_text`` is the file the running config was read from, which a reload replaces, and
    ``process_text`` (``startup_text`` when omitted) the file this process started with. They differ once a
    reload has run, and ``process_level`` is diffed against the second: a reload leaves those keys as the
    process started, so one changed before any number of reloads still needs a restart.
    """
    # Imported here: core.agents reaches much of the package, and this module is imported by the
    # assistant that those modules sit under.
    from kokua.core.agents import build_command_map, validated_registry

    # Read before resolving, so a file edited in between reads as changed on the next check.
    now_text = read_text(running.config_path) or ""
    try:
        diff = _diff(running, startup_text, startup_text if process_text is None else process_text, now_text, flag_keys)
    except tomllib.TOMLDecodeError as error:
        return Prepared(None, (f"config.toml is not valid TOML: {error}",), ChangeReport(), None)

    installed = installed_toolset_names()
    report = ChangeReport(
        changed=diff.changed,
        locked=diff.locked,
        process_level=diff.process_level,
        flag_overridden=diff.flag_overridden,
        plugins_added=tuple(sorted(installed - pinned_toolsets)),
        plugins_removed=tuple(sorted(pinned_toolsets - installed)),
    )

    try:
        config = resolve()
        registry = validated_registry(config)
        build_command_map(config, registry)
    except (ConfigError, ToolsetError, OSError) as error:
        return Prepared(None, (str(error),), report, now_text)

    faults = _gate_faults(config, registry)
    if faults:
        return Prepared(None, tuple(faults), report, now_text)
    return Prepared(config, (), report, now_text)


@dataclass(frozen=True)
class Note:
    """What the next assistant tells the user about the reload or restart that built it.

    ``conversation_id`` is the conversation that asked, or None when nothing did (a restart from the
    command line, say), in which case the next assistant has no conversation to speak in.
    """

    conversation_id: Optional[str]
    text: str


def write_note(path: Path, note: Note) -> None:
    """Write the note atomically, so the next process reads all of it or none of it, or drop it with a warning.

    A restart replaces the process image right after this call, and a half-written file would be read
    by an assistant that cannot tell it from a corrupt one. A write that fails is not raised, by
    ``consume_note``'s rule that a note is a courtesy: raised, it would stop the restart it describes, or
    on the web fail the connection building on it, and every reconnect after, since the note is retried.
    """
    temporary = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps({"conversation_id": note.conversation_id, "text": note.text}), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as error:
        logger.warning("Dropped the lifecycle note, which could not be written to %s: %s", path, error)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def discard_note(path: Path) -> None:
    """Delete the note unread, for a front end whose build failed, so no later start delivers a false one."""
    path.unlink(missing_ok=True)


def consume_note(path: Path) -> Optional[Note]:
    """Read the note and delete it, so it is delivered once and never again on a later start.

    A malformed file is deleted and logged rather than raised: a note is a courtesy, and one that
    cannot be read must not keep the assistant from starting, or be retried on every start after.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    path.unlink(missing_ok=True)
    try:
        data = json.loads(raw)
        conversation_id = data["conversation_id"]
        text = data["text"]
        if not isinstance(text, str) or not (conversation_id is None or isinstance(conversation_id, str)):
            raise TypeError("wrong field types")
    except (ValueError, KeyError, TypeError) as error:
        logger.warning("Dropped an unreadable lifecycle note at %s: %s", path, error)
        return None
    return Note(conversation_id=conversation_id, text=text)
