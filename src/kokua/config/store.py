"""Programmatic reads and comment-preserving writes to config.toml.

The config file is both hand-authored and app-written (the ``add_mcp_server`` tool and the assistant's
own ``update_config`` tool both write it). stdlib ``tomllib`` only reads TOML,
so writes go through ``tomlkit``, which patches the parsed document in place and so keeps the user's
comments and formatting. ``settings.py`` still owns config reads and validation; this module owns the
write path and the policy that guards it.

When the file does not exist yet, the first write seeds it from the shipped example (``config init``'s
content) so a fresh file keeps its documentation rather than becoming a bare one-key stub.

Single-user app: writes are last-writer-wins. A hand-edit made while the app is also writing can be
clobbered; that is accepted rather than guarded with file locking.

Nothing here formats a sentence. ``apply_setting`` returns what it did or raises; the ``config``
toolset in ``toolsets/config.py`` words it for the model.
"""

from __future__ import annotations

import logging
import os
import secrets
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Collection, Optional, Sequence
from urllib.parse import urlparse

import tomlkit
import tomlkit.exceptions
from tomlkit import TOMLDocument
from tomlkit.container import Container
from tomlkit.items import Comment, InlineTable, Key, Null, Table, Whitespace

from kokua.config import file as settings

# Re-exported (the redundant `as` tells ruff this is deliberate) so a test or caller that wants the
# shipped policy can reach it as `store.DEFAULT_LOCKED_CONFIG_KEYS`, next to `locked_by`/`is_locked`,
# the functions that apply it, rather than having to know it actually lives in `schema`.
from kokua.config.schema import DEFAULT_LOCKED_CONFIG_KEYS as DEFAULT_LOCKED_CONFIG_KEYS

logger = logging.getLogger(__name__)


def name_from_url(url: str) -> str:
    """A server name derived from its host, for a server added without one.

    Names are the namespace an agent declares against, so every server needs one. A host is stable,
    readable, and already unique per server in practice.
    """
    host = urlparse(url).hostname or "mcp"
    return host.replace(".", "-")


def disambiguate_name(base: str, used: set[str]) -> str:
    """``base``, or ``base-2``, ``base-3``, ... -- the first not already in ``used``.

    Two servers on one host (a service exposing several MCP endpoints under one domain) derive the same
    ``name_from_url`` base; shared by every caller that turns a URL into a registry name (the
    ``add_mcp_server`` config write and the ``--mcp`` CLI flag), so a config that names two collides the
    same way regardless of which of them derived the name.

    These two live with the write that mints the name rather than in ``mcp/servers.py``, where they used
    to: ``config`` is the bottom layer and imports nothing above it, which is what lets
    ``mcp/servers.py`` record a runtime-added server here.
    """
    if base not in used:
        return base
    suffix = 2
    while f"{base}-{suffix}" in used:
        suffix += 1
    return f"{base}-{suffix}"


def _load(path: Path) -> TOMLDocument:
    """Parse the file for editing, seeding from the shipped example if it does not exist yet.

    That seed includes the shipped example's ``[agents.*]`` tables: if the file is deleted mid-session,
    the next write here (from ``update_config`` or ``add_mcp_server``) recreates it, default agents and
    all. The content is exactly what ``kokua config init`` would write, so this is not a way to grant a
    capability beyond what a hand-edit already could -- but it is a path by which ``[agents.*]`` reappears
    on disk without a human typing it.

    A file that is not valid TOML raises ``ConfigError``, the same conversion ``load_tasks`` makes and for
    the same reason: every write path runs through here, ``update_config`` among them, and tomlkit's own
    ``ParseError`` is not in the vocabulary any caller handles, so a stray bracket in a hand-edit would
    escape a tool call as an unhandled exception rather than becoming a refusal the assistant can report.
    Only the file is guarded; the shipped example beneath it is this package's own content, and a parse
    failure there is a broken install rather than a user's typo.
    """
    if not path.exists():
        return tomlkit.parse(settings.example_text())
    try:
        return tomlkit.parse(path.read_text(encoding="utf-8"))
    except tomlkit.exceptions.ParseError as error:
        raise settings.ConfigError(f"{path} is not valid TOML: {error}") from error


class TargetReadOnly(settings.ConfigError, PermissionError):
    """The file to be replaced is not writable by this process.

    Both kinds of error on purpose: a tool that answers a refused write catches ``ConfigError`` (as
    ``update_config`` does) or ``OSError`` (as ``add_document_collection`` does), and either turns this into a
    sentence rather than a traceback.
    """


def write_atomically(path: Path, text: str) -> None:
    """Replace the file whole or not at all, so a crash mid-write cannot leave a truncated file.

    A symlink is followed rather than replaced: a ``config.toml`` linked into a dotfiles repository keeps
    being a link, and the target receives the write. The data is flushed to disk before the rename, so a
    power loss cannot leave the new name pointing at unwritten blocks.

    The temp file is created with ``os.open`` and mode 0666 rather than ``mkstemp`` (which makes 0600 and
    would carry that over the file's own mode): the kernel applies the umask, so a new file gets what a plain
    write would have made, with no process-wide umask flip that a concurrent thread could trip over. An
    existing file's mode is copied onto the temp file before anything is written to it, so the content is never
    readable under a looser mode than the file had.

    A file the process cannot write is refused, as a plain write would have refused it: a rename needs only the
    directory's permission, so without the check a read-only ``config.toml`` would be silently replaced.
    """
    path = Path(os.path.realpath(path))
    if path.exists() and not os.access(path, os.W_OK):
        raise TargetReadOnly(f"{path} is read-only, so it was not changed.")
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        temporary = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            descriptor = os.open(temporary, flags, 0o666)
            break
        except FileExistsError:
            continue
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            try:
                os.fchmod(file.fileno(), stat.S_IMODE(path.stat().st_mode))
            except FileNotFoundError:
                pass
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _write(path: Path, doc: TOMLDocument) -> None:
    write_atomically(path, tomlkit.dumps(doc))


def _section_table(doc: TOMLDocument, section: str, *, create: bool):
    """The table at a (possibly dotted) ``section`` path, walked segment by segment.

    ``doc["assistant.generation"] = table`` writes a *quoted* header -- a top-level key whose name
    contains a dot -- which is not the sub-table of ``[assistant]`` the reader looks in. Walking the
    segments is what makes the write land where ``load`` reads. Returns ``None`` for a missing path
    when ``create`` is False.
    """
    table = doc
    for segment in section.split("."):
        nested = table.get(segment)
        if nested is None:
            if not create:
                return None
            nested = tomlkit.table()
            table[segment] = nested
        table = nested
    return table


def set_value(path: Path, section: str, key: str, value) -> None:
    """Set ``[section].key = value``, creating the section if absent, preserving everything else."""
    doc = _load(path)
    _section_table(doc, section, create=True)[key] = value
    _write(path, doc)


def unset_value(path: Path, section: str, key: str) -> None:
    """Remove ``[section].key`` if present; a missing section or key is a no-op."""
    doc = _load(path)
    table = _section_table(doc, section, create=False)
    if table is not None and key in table:
        del table[key]
        _write(path, doc)


def _server_array(doc: TOMLDocument):
    """The ``[[mcp.server]]`` array-of-tables, created (with its ``[mcp]`` parent) if absent."""
    mcp = doc.get("mcp")
    if mcp is None:
        mcp = tomlkit.table()
        doc["mcp"] = mcp
    servers = mcp.get("server")
    if servers is None:
        servers = tomlkit.aot()
        mcp["server"] = servers
    return servers


def _unique_name(servers, url: str, taken: Collection[str]) -> str:
    """A name derived from ``url``, disambiguated against every name already in ``servers`` and ``taken``.

    Appending a numeric suffix until the name is free (see ``disambiguate_name``) keeps a successful
    ``add_mcp_server`` call from producing a config the registry's collision check would later reject at
    boot, deferred past the point where the tool could still report the problem usefully.
    """
    used = {entry.get("name") for entry in servers} | set(taken)
    return disambiguate_name(name_from_url(url), used)


def add_mcp_server(
    path: Path, url: str, token_env: str | None = None, *, name: str | None = None, taken: Collection[str] = ()
) -> None:
    """Append (or, by URL, replace) an ``[[mcp.server]]`` entry.

    A runtime-added server (OAuth or unauthenticated) is recorded with just its URL and a name derived
    from it, so it reconnects on the next restart; ``token_env`` is written only for a bearer-token
    server declared explicitly. The derived name reaches no agent in this session. After a restart it
    reaches an agent declaring ``available = "all"``, and any other agent only once a human names it in
    ``[agents.*]``, which is locked by default, so this write cannot grant capability within the session
    that made it.

    Replacing an existing entry for the same URL keeps that entry's ``name`` rather than re-deriving
    one, since a human may have hand-edited it to match an ``[agents.*]`` reference that this write
    cannot see or repair. A brand-new entry gets a freshly derived name, disambiguated against every
    name already on file and every name in ``taken`` (the caller's registry: toolsets, skills, parts, and
    the reserved names, which this layer cannot see), so this call can never write a name collision the
    registry would reject later.

    ``name`` is for a server the running config already names, being put back after its entry was removed:
    it is kept unless another entry took it meanwhile, since the config's lists still refer to it.
    """
    doc = _load(path)
    servers = _server_array(doc)
    existing_name = None
    for i, entry in enumerate(servers):
        if entry.get("url") == url:
            existing_name = entry.get("name")
            del servers[i]
            break
    if name is not None and any(entry.get("name") == name for entry in servers):
        name = None
    table = tomlkit.table()
    table["url"] = url
    table["name"] = existing_name or name or _unique_name(servers, url, taken)
    if token_env is not None:
        table["token_env"] = token_env
    servers.append(table)
    _write(path, doc)


class CollectionNameTaken(Exception):
    """The name already means something: a toolset, a part, a reserved word, or another collection."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class CollectionNameInvalid(Exception):
    """The name could not be parsed back at startup (its characters, or a ``_write`` suffix)."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class CollectionFolderRefused(Exception):
    """The folder cannot be a collection. ``reason`` is one of:

    ``missing``, ``not_a_directory``, ``not_absolute`` (neither absolute nor ``~``-relative, which the startup
    parse refuses), ``too_broad`` (the filesystem root, the home directory, or any folder holding it),
    ``unresolvable`` (the path holds a NUL byte or the OS cannot resolve it), and the three overlaps startup
    validation refuses: ``overlaps_data`` (Kokua's own state), ``duplicate`` (a folder another collection
    already holds), and ``inside_writable`` (a read-only folder inside a hand-declared writable one, where
    read-only would protect nothing).
    """

    def __init__(self, folder: str, reason: str) -> None:
        super().__init__(folder, reason)
        self.folder = folder
        self.reason = reason


def _resolve_folder(folder: str) -> Path | None:
    """``folder`` resolved the way startup reads it, or ``None`` for a form startup would not accept.

    Only an absolute path, ``~``, or ``~/...`` is accepted. The home part is joined segment by segment, as
    ``Path.expanduser`` does, so ``~//etc`` is ``~/etc`` here as it is at startup, and a ``~user`` form
    (whose meaning depends on the machine's accounts) is refused rather than expanded.
    """
    if folder.startswith("~"):
        if folder != "~" and not folder.startswith("~/"):
            return None
        return Path.home().joinpath(*Path(folder).parts[1:]).resolve()
    candidate = Path(folder)
    return candidate.resolve() if candidate.is_absolute() else None


def _resolve_held(raw: str) -> Path | None:
    """An existing entry's path resolved the way startup reads it, or ``None`` when it does not resolve.

    Unlike ``_resolve_folder`` this accepts ``~user``, since a hand-written entry may use it and startup
    expands it; an unknown user (``RuntimeError``) or a path the OS cannot resolve claims no folder.
    """
    try:
        return Path(raw).expanduser().resolve()
    except RuntimeError, ValueError, OSError:
        return None


def _collection_array(doc: TOMLDocument):
    """The ``[[documents.collection]]`` array-of-tables, created (with its ``[documents]`` parent) if absent."""
    documents = doc.get("documents")
    if documents is None:
        documents = tomlkit.table()
        doc["documents"] = documents
    collections = documents.get("collection")
    if collections is None:
        collections = tomlkit.aot()
        documents["collection"] = collections
    return collections


def add_document_collection(
    path: Path,
    name: str,
    folder: str,
    description: str,
    *,
    taken: Collection[str],
    data_dir: Path,
) -> Path:
    """Append a read-only ``[[documents.collection]]`` entry and return the folder it resolves to.

    There is deliberately no ``writable`` argument. The entry agent holds ``/reload``, so a tool that could
    declare a writable collection would let it widen its own write reach within one session: write, reload,
    write to the folder. Read-only can only widen what is read, and the call asks first. Making a folder
    writable stays a hand edit.

    Everything startup would refuse is refused here instead, before the write: an entry the next start cannot
    parse or validate would leave Kokua unable to boot, with the tool call long over. ``taken`` is the
    caller's registry names (toolsets, parts, reserved words), which this layer cannot see; ``data_dir`` is
    Kokua's own state folder, which a collection may not overlap and which is required so no caller can skip
    that check. The ``path`` key is written as given, so a
    ``~`` stays portable.
    """
    if not settings.valid_collection_name(name):
        raise CollectionNameInvalid(name)
    try:
        resolved = _resolve_folder(folder)
    except (ValueError, OSError) as error:
        raise CollectionFolderRefused(folder, "unresolvable") from error
    if resolved is None:
        raise CollectionFolderRefused(folder, "not_absolute")
    home = Path.home().resolve()
    if resolved == Path(resolved.anchor) or resolved == home or resolved in home.parents:
        raise CollectionFolderRefused(folder, "too_broad")
    if not resolved.exists():
        raise CollectionFolderRefused(folder, "missing")
    if not resolved.is_dir():
        raise CollectionFolderRefused(folder, "not_a_directory")
    state = data_dir.resolve()
    if resolved == state or state in resolved.parents or resolved in state.parents:
        raise CollectionFolderRefused(folder, "overlaps_data")

    doc = _load(path)
    collections = _collection_array(doc)
    if {name, f"{name}_write"} & set(taken) or name in {entry.get("name") for entry in collections}:
        raise CollectionNameTaken(name)
    for entry in collections:
        existing = entry.get("path")
        if not isinstance(existing, str):
            continue
        held = _resolve_held(existing)
        if held is None:
            continue
        if held == resolved:
            raise CollectionFolderRefused(folder, "duplicate")
        if entry.get("writable") is True and held in resolved.parents:
            raise CollectionFolderRefused(folder, "inside_writable")
    table = tomlkit.table()
    table["name"] = name
    table["path"] = folder
    table["description"] = description
    collections.append(table)
    _write(path, doc)
    return resolved


def _persisted_names(path: Path, section: str, key: str) -> list[str]:
    """The ``name`` of every ``[[<section>.<key>]]`` entry on file, or none when there is no file yet.

    Entries without a string name are skipped: the startup parse refuses them, so they claim nothing.
    Raises ``ConfigError`` for a file that is not valid TOML.
    """
    text = read_text(path)
    if text is None:
        return []
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise settings.ConfigError(f"{path} is not valid TOML: {error}") from error
    table = document.get(section)
    entries = table.get(key) if isinstance(table, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry["name"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("name"), str)]


def mcp_server_names(path: Path) -> list[str]:
    """The ``name`` of every ``[[mcp.server]]`` entry on file.

    Read from the file rather than the live config because ``add_mcp_server`` persists a server the running
    session's registry never learns, and the next start registers it.
    """
    return _persisted_names(path, "mcp", "server")


def collection_claims(path: Path) -> set[str]:
    """Every name the ``[[documents.collection]]`` entries on file take in the toolset namespace.

    Each collection is a part of ``documents`` named ``<name>``, and startup also refuses a collection whose
    ``<name>_write`` twin is taken, so both are claimed. Read from the file for the reason
    ``mcp_server_names`` is: ``add_document_collection`` persists one the running registry never learns, so a
    skill or MCP server named the same would stop the next start.
    """
    names = _persisted_names(path, "documents", "collection")
    return {*names, *(f"{name}_write" for name in names)}


def remove_mcp_server(path: Path, url: str) -> bool:
    """Remove the ``[[mcp.server]]`` entry with this URL. Returns whether one was removed."""
    doc = _load(path)
    servers = _server_array(doc)
    for i, entry in enumerate(servers):
        if entry.get("url") == url:
            del servers[i]
            _write(path, doc)
            return True
    return False


def _task_tables(doc: TOMLDocument, *, create: bool):
    """The ``[scheduling.task]`` table holding one sub-table per task, or ``None`` when absent.

    Walked segment by segment for the same reason ``_section_table`` is: assigning a dotted key would
    write a quoted top-level header rather than the sub-table the reader looks in.
    """
    scheduling = doc.get("scheduling")
    if scheduling is None:
        if not create:
            return None
        scheduling = tomlkit.table(is_super_table=True)
        doc["scheduling"] = scheduling
    tables = scheduling.get("task")
    if tables is None:
        if not create:
            return None
        tables = tomlkit.table(is_super_table=True)
        scheduling["task"] = tables
    return tables


def load_tasks(path: Path) -> list[dict]:
    """Every ``[scheduling.task.*]`` table as a record, each validated by ``file.parse_task``.

    Raises ``ConfigError`` rather than returning ``[]`` for an unreadable file, unlike the tolerant
    read the JSON registry used to do. ``TaskService`` treats "no such task" as "it was cancelled" and
    drops it, so swallowing a parse error would let a syntax slip anywhere in config.toml silently
    delete a recurring task. The caller decides what to do with the failure instead.
    """
    text = read_text(path)
    if text is None:
        return []
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise settings.ConfigError(f"{path} is not valid TOML: {error}") from error
    scheduling = data.get("scheduling")
    tables = scheduling.get("task") if isinstance(scheduling, dict) else None
    if tables is None:
        return []
    if not isinstance(tables, dict):
        raise settings.ConfigError("[scheduling.task] must hold one table per task name")
    return [settings.parse_task(name, spec) for name, spec in tables.items()]


def write_task(path: Path, name: str, record: dict) -> None:
    """Upsert ``[scheduling.task.<name>]``, leaving every other section and comment alone.

    An existing table is patched key by key rather than replaced, so a comment the user wrote against
    one of its keys survives a write the app makes for an unrelated one. ``name`` is not written into
    the table: it is the key. ``enabled`` is written only when false, since an absent key already means
    enabled and a line saying so on every task is noise.

    A key whose parsed value already equals the incoming one is left untouched rather than
    reassigned. tomlkit's own containers compare equal to the plain dict/scalar ``parse_task``
    produces, so this is a real value comparison, not a formatting one -- but reassigning even an
    unchanged value replaces tomlkit's *rendering* of it (an inline ``schedule = { ... }`` becomes a
    nested ``[...schedule]`` table) and detaches any comment written directly above that line. Only a
    key whose value actually changed needs a new rendering.
    """
    doc = _load(path)
    tables = _task_tables(doc, create=True)
    table = tables.get(name)
    if table is None:
        table = tomlkit.table()
        tables[name] = table
    written = {
        key: value
        for key, value in record.items()
        if key != "name" and value is not None and not (key == "enabled" and value is True)
    }
    for key, value in written.items():
        if key in table and table[key] == value:
            continue
        table[key] = value
    for stale in [key for key in table if key not in written]:
        del table[stale]
    _write(path, doc)


# --- Which task a comment belongs to -----------------------------------------------------------------
#
# tomlkit does not store the comment lines written above a ``[header]`` next to that header. It appends
# them to whatever precedes the header in the document: the previous sibling table's own body when
# there is one, and the enclosing section's body when the header opens its section. So deleting or
# re-appending a task's table leaves those lines behind, where they become the comment of whichever
# task now occupies the slot. A comment reading "do not disable" silently retitling a different task is
# the one failure that would contradict the point of keeping tasks in a file the user can annotate, so
# the helpers below move a task's comment deliberately.
#
# The rule they implement: a task's own comment is the unbroken run of comment lines directly above its
# header. A blank line ends the run, so a comment separated from the header by one reads as a note on
# whatever is above it and stays where it is. That separated case is genuinely ambiguous; this is the
# reading a person scanning the file would give it.
#
# They edit ``Container.body`` in place, and blank a removed slot with ``Null`` (which renders as
# nothing) instead of shortening the list, because a container keys its lookup map by body index. What
# they do not repair is that map's *keys*, which a rename leaves naming the old table. That is safe only
# because rendering reads the body and nothing else, and every caller here writes and discards the
# document immediately: look a task up again after one of these and the lookup answers from before.


def _indices_in(body: list, name: str) -> list[int]:
    """Every position in ``body`` holding a table named ``name``, in document order.

    An inline table counts: ``task.nightly = { prompt = ... }`` is a task ``load_tasks`` reads, so a
    remove or rename that skipped it would report success and leave the task on disk. One name can
    occupy several positions in one body when a hand edit writes a task as dotted keys
    (``nightly.prompt`` on one line, ``nightly.schedule`` on another), which tomlkit keeps as one entry
    per line.
    """
    return [
        index
        for index, (key, item) in enumerate(body)
        if key is not None and key.key == name and isinstance(item, (Table, InlineTable))
    ]


def _task_sections(doc: TOMLDocument) -> list[tuple[Container, list[tuple[list, int]]]]:
    """Every ``[scheduling.task]`` container, each with the path of ``(body, index)`` steps reaching it.

    The path is what lets ``_comment_slot`` find the body a task's comment lines actually live in.
    A hand-edited file may split the section (``[scheduling.task.a]``, some other section, then
    ``[scheduling.task.b]``), which tomlkit keeps as separate fragments, so this collects all of them
    rather than the first.

    Descending into an inline table (``task = { nightly = { ... } }``) starts the path over, because
    TOML forbids a comment line inside one: no comment found outside it can belong to an entry within
    it, so ``_comment_slot`` must not reach out past the inline table to claim one.
    """
    frontier: list[tuple[Container, list[tuple[list, int]]]] = [(doc, [])]
    for segment in ("scheduling", "task"):
        deeper: list[tuple[Container, list[tuple[list, int]]]] = []
        for container, chain in frontier:
            body = container.body
            for index, (key, item) in enumerate(body):
                if key is None or key.key != segment:
                    continue
                if isinstance(item, Table):
                    deeper.append((item.value, [*chain, (body, index)]))
                elif isinstance(item, InlineTable):
                    deeper.append((item.value, []))
        frontier = deeper
    return frontier


def _find_task(doc: TOMLDocument, name: str) -> list[tuple[Container, list[tuple[list, int]]]]:
    """Every fragment of task ``name``: its container, and the ``(body, index)`` steps down to it.

    A task normally has exactly one fragment, but a hand edit can spread one task's keys over several
    (``[scheduling.task.a]`` here, ``[scheduling.task.a.schedule]`` after an intervening section, or one
    dotted line per key). ``load_tasks`` reads those as a single task, so a remove that took only the
    first would leave the rest behind and turn the next read into a ``ConfigError`` about a task missing
    a required key.
    """
    return [
        (container, [*chain, (container.body, index)])
        for container, chain in _task_sections(doc)
        for index in _indices_in(container.body, name)
    ]


def _comment_run_start(body: list, position: int) -> int:
    """Where the run of comment lines ending at ``position`` begins.

    Walks back over ``Comment`` items only, so a blank line (a ``Whitespace``) or any real content ends
    the run. Returns ``position`` itself when nothing there is a comment.
    """
    start = position
    while start > 0 and body[start - 1][0] is None and isinstance(body[start - 1][1], Comment):
        start -= 1
    return start


def _comment_slot(chain: list[tuple[list, int]]) -> Optional[tuple[list, int]]:
    """The body list and position rendered immediately above the item ``chain`` ends at.

    Walks outward for as long as the item is the first thing in its container, since that is exactly
    when its comment lines were appended to the enclosing section instead of to a previous sibling.
    Returns ``None`` when nothing at all precedes the item, which is to say it opens the file.
    """
    for body, index in reversed(chain):
        if index > 0:
            previous = body[index - 1][1]
            if isinstance(previous, Table):
                return previous.value.body, len(previous.value.body)
            return body, index
    return None


def _take_comment_run(body: list, position: int) -> list:
    """Blank the comment run ending at ``position`` out of ``body`` and return its items."""
    start = _comment_run_start(body, position)
    taken = [item for _, item in body[start:position]]
    for index in range(start, position):
        body[index] = (None, Null())
    return taken


def _as_one_item(items: list) -> Whitespace:
    """The run as a single item, since one body slot holds exactly one.

    ``Whitespace`` is the carrier because its two behaviors are the two wanted here: tomlkit emits its
    string verbatim, so joining the run's own rendering reproduces the original lines exactly, and it
    does not count as content, so a super table holding one still declines to print a header of its own.
    """
    return Whitespace("".join(item.as_string() for item in items))


def _delete_task(container: Container, chain: list[tuple[list, int]]) -> None:
    """Remove the task ``chain`` ends at, taking its own comment with it and leaving the next task's.

    The trailing comment run inside the deleted table is the *next* table's comment, so it is re-homed
    into the slot the deleted table vacated, which renders in the same place. The run leading the
    deleted table is this task's own, and is taken out of wherever tomlkit put it. An inline table has
    neither: it is one line with no body of its own, and the comment above that line is found by the
    same walk, so no special case is needed for it here.

    The slot can already be blank when one task has several fragments in a single container (dotted
    keys, one per line): tomlkit maps that name to every one of its positions and blanks them all on the
    first removal, so a later fragment of the same task is already gone by the time it is reached.
    """
    body, index = chain[-1]
    key, table = body[index]
    if key is None:
        return
    successor_comment = _take_comment_run(table.value.body, len(table.value.body))
    slot = _comment_slot(chain)
    if slot is not None:
        _take_comment_run(*slot)
    container.remove(key)
    if successor_comment:
        body[index] = (None, _as_one_item(successor_comment))


def remove_task(path: Path, name: str) -> bool:
    """Delete ``[scheduling.task.<name>]`` and the comment lines above it. Returns whether one was found.

    A comment directly above the header is read as this task's and leaves with it; one separated from
    the header by a blank line stays, along with every neighbouring task's.

    Every fragment of the task goes, not just the first. Deletion blanks a body slot in place rather
    than shortening the list, so the positions of the fragments still to be reached stay valid.
    """
    doc = _load(path)
    fragments = _find_task(doc, name)
    if not fragments:
        return False
    for fragment in fragments:
        _delete_task(*fragment)
    _write(path, doc)
    return True


def _renamed_key(old: Key, new: str) -> Key:
    """``new`` as a key rendered the way ``old`` was, dotted or not.

    tomlkit records dottedness on the key, not on the table it points at, and decides from it whether to
    render the table as a ``task.<name>.prompt = ...`` line or as a ``[task.<name>]`` header. A plain
    ``tomlkit.key(new)`` is never dotted, so swapping one into a dotted line rewrites it as a header,
    and a task split across two dotted lines becomes two headers of the same name: a file that no longer
    parses. tomlkit exposes no setter for the flag, hence the direct assignment.
    """
    key = tomlkit.key(new)
    key._dotted = old.is_dotted()
    return key


def rename_task(path: Path, old: str, new: str) -> None:
    """Rename a task's table where it stands, contents, position, and comment intact.

    The key is swapped in place rather than the table being deleted and re-appended at the end of the
    section, so nothing else in the file moves and no comment changes hands. ``invalidate_display_name``
    is what makes the header print the new key: a parsed table remembers the header text it came from
    and would otherwise keep rendering the old name. It applies to a table with a header of its own;
    an inline table has none, and renaming its key is the whole edit.

    Every fragment of a task split across several is renamed, so the file still reads back as one task.

    A missing ``old`` is a no-op. An existing ``new`` is deleted first, since two tables of one name is
    not a file that can be read back.
    """
    doc = _load(path)
    fragments = _find_task(doc, old)
    if not fragments:
        return
    if new != old:
        for collision in _find_task(doc, new):
            _delete_task(*collision)
    for _, chain in fragments:
        body, index = chain[-1]
        key, table = body[index]
        body[index] = (_renamed_key(key, new), table)
        if isinstance(table, Table):
            table.invalidate_display_name()
    _write(path, doc)


# --- The programmatic-write policy and the apply path ------------------------------------------------

#: The one key no lock list can unlock. Without it, an assistant holding ``update_config`` needs a single
#: call to disable every other lock, and a policy the app can rewrite for itself is not a policy. Note the
#: narrowness: only this key is axiomatic, not the ``[security]`` section around it. A list of
#: ``["email.to"]`` leaves ``[assistant.tools]`` writable, because the shipped ``assistant.tools.*`` pattern was the
#: only thing locking it.
LOCK_AXIOM: tuple[str, str] = ("security", "locked_config_keys")


class SettingLocked(Exception):
    """This key may only be changed by hand-editing config.toml. Carries the section, key, and pattern.

    ``pattern`` is the ``[security].locked_config_keys`` entry that matched, or None when the key is
    :data:`LOCK_AXIOM`, which no list entry is responsible for.
    """

    def __init__(self, section: str, key: str, pattern: Optional[str] = None):
        super().__init__(f"[{section}].{key}")
        self.section = section
        self.key = key
        self.pattern = pattern


class HotApplyFailed(Exception):
    """A hot-appliable setting could not be applied to the running session, so nothing was written.

    Its message is the underlying failure's, so a caller can report the cause without unwrapping.
    """

    def __init__(self, section: str, key: str, cause: BaseException):
        super().__init__(str(cause))
        self.section = section
        self.key = key
        self.cause = cause


@dataclass(frozen=True)
class AppliedSetting:
    """What :func:`apply_setting` did. ``hot`` says it also took effect in the running session."""

    section: str
    key: str
    value: object
    hot: bool


def locked_by(section: str, key: str, patterns: Sequence[str]) -> Optional[str]:
    """The pattern in ``patterns`` that refuses a programmatic write to ``[section].key``, or None.

    Returned rather than a bool so a refusal can tell the caller which rule caught it, which is the
    difference between "security-critical" and a sentence naming the line to edit.

    Three pattern forms. ``"*"`` matches everything. ``"<section>.*"`` matches that section and every
    descendant section, any key, which is what covers the per-agent (``agents.<name>``) and per-task
    (``scheduling.task.<name>``) sections that cannot be enumerated ahead of time. Anything else is an
    exact ``"<section>.<key>"``: keys never contain dots and sections do, so reading the last segment as
    the key is unambiguous.

    ``patterns`` is required and has no default. Defaulting it to ``DEFAULT_LOCKED_CONFIG_KEYS`` would let
    a caller that forgot to thread the user's list through silently enforce the shipped policy instead,
    which is the one failure this function must not have.
    """
    for pattern in patterns:
        if pattern == "*":
            return pattern
        if pattern.endswith(".*"):
            prefix = pattern[:-2]
            if section == prefix or section.startswith(prefix + "."):
                return pattern
        else:
            head, _, last = pattern.rpartition(".")
            if head == section and last == key:
                return pattern
    return None


def is_locked(section: str, key: str, patterns: Sequence[str]) -> bool:
    """Whether only a hand-edit or a dedicated tool may change this key.

    :data:`LOCK_AXIOM` is locked whatever ``patterns`` says, including when it is empty. Everything else
    is the user's to remove, ``agents.*`` included; see the configuration reference for what removing it
    actually permits.
    """
    if (section, key) == LOCK_AXIOM:
        return True
    return locked_by(section, key, patterns) is not None


def read_text(path: Path) -> str | None:
    """The config file's contents, or ``None`` when it does not exist yet."""
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8")


async def apply_setting(
    path: Path,
    section: str,
    key: str,
    raw: str,
    apply_hot: Callable[[str, str, object], Awaitable[None]],
    *,
    table,
    locked: Sequence[str],
    extra_schema: Optional[dict] = None,
) -> AppliedSetting:
    """Coerce, apply, and persist one setting. Raises rather than reporting.

    A hot-appliable change (whatever the installed toolsets declared as hot; Kokua's own core declares
    none) is applied to the live session BEFORE it is written, so a value that coerces but cannot be applied is
    not persisted and left to break the next startup. That ordering is the whole reason this is one
    function rather than a coerce call and a write call at the call site.

    The model is *not* among the hot settings, despite being the setting a reader expects to find there:
    no live client is ever rebound, so ``[assistant].model`` is startup-only and takes the cold path
    below. Nothing here can tell whether the string it writes names a real model -- that answer needs
    AIMU, which this layer cannot import -- so the caller supplies the check as a schema converter
    (``toolsets.config._resolvable_model``). The caller is told which path a change took, via
    :attr:`AppliedSetting.hot`.

    ``table`` is the live :class:`~kokua.config.table.SettingsTable`: it decides both what a value coerces
    to and whether the change is hot, so both questions are answered by the same declaration. ``table``
    alone is not the whole schema, though: it holds only hot settings, so ``extra_schema`` carries the
    *cold* keys the installed toolsets declared, without which this refuses one as an unknown key.

    ``locked`` is the user's ``[security].locked_config_keys``, passed in rather than read because this
    module is the bottom layer and holds no config object. See :func:`locked_by` for the pattern forms
    and :data:`LOCK_AXIOM` for the one key the list cannot reach.

    Raises :class:`SettingLocked`, ``ConfigError`` (from coercion), or :class:`HotApplyFailed`.
    """
    if (section, key) == LOCK_AXIOM:
        raise SettingLocked(section, key)
    pattern = locked_by(section, key, locked)
    if pattern is not None:
        raise SettingLocked(section, key, pattern)
    coerced = settings.coerce_config_string(section, key, raw, table=table, extra_schema=extra_schema)

    if table.is_hot(section, key):
        try:
            await apply_hot(section, key, coerced)
        except Exception as error:
            logger.warning("Could not apply [%s].%s live", section, key, exc_info=True)
            raise HotApplyFailed(section, key, error) from error
        set_value(path, section, key, coerced)
        return AppliedSetting(section, key, coerced, hot=True)

    set_value(path, section, key, coerced)
    return AppliedSetting(section, key, coerced, hot=False)


def declares_key(path: Path, section: str, key: str) -> bool:
    """Whether the file at ``path`` writes ``[section].key``, whatever its value.

    Read from the file because the effective config cannot answer it: every key has a built-in default,
    so a field holding one says nothing about whether anyone wrote it, and a flag can fill the same field
    a table does. That distinction is what a notice advising an entry needs, since adding one entry to a
    list nobody wrote replaces the built-in list whole. A missing or unparseable file declares nothing.
    """
    try:
        text = read_text(path)
        if text is None:
            return False
        entries = tomllib.loads(text).get(section, {})
    except OSError, tomllib.TOMLDecodeError:
        return False
    return isinstance(entries, dict) and key in entries


def declares_assistant_tools(path: Path) -> bool:
    """Whether the file at ``path`` has an ``[assistant.tools]`` table, whatever it holds."""
    return declares_key(path, "assistant", "tools")
