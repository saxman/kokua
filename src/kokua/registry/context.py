"""The live state a toolset's ``build`` draws on, and the per-agent handle onto it.

Split in two deliberately. ``LiveState`` is one object per process and owns every shared singleton;
``ToolsetContext`` is one per agent being built and adds only ``agent``. A single class carrying both
would have to be copied per agent, and a copy computing a lazy singleton after the copy would give two
agents two memory stores over one directory.

Every singleton here is lazy, which is what lets a declaration be the only switch: a store is built
when some agent declares the toolset that needs it, and never otherwise. There is no configuration flag
that can disagree with the declaration.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Optional

from aimu.aio import Scheduler
from aimu.memory import DocumentStore
from aimu.models import EmbeddingClient
from aimu.skills import SkillManager

from kokua.config.schema import ALL_TOOLSETS, BUILTIN_COLLECTION, AssistantConfig, DocumentCollectionConfig
from kokua.mcp.auth import OAuthSettings
from kokua.config.table import SettingsTable
from kokua.registry.registry import ToolsetError, ToolsetRegistry

# The toolset that grants author_skill / add_skill_script. Declaring it opts an agent out of catalogue
# scoping, since an author has to see the skill it just wrote (see `skill_manager`).
_AUTHORING_TOOLSET = "skills"

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    # Not imported for real here, deliberately: aimu.aio.tools.builtin is the AIMU surface
    # aimu_compat.require_aimu probes for, and this module is reached from kokua.plugins (hence loaded at
    # `import kokua.cli` time, on every invocation including --help and `config init`) well before that
    # preflight ever runs. A real import here would turn an AIMU missing the newest surface into a bare
    # ImportError on those, defeating the preflight it would otherwise go through. core/agents.py
    # holds the real unconditional import that keeps this annotation honest -- it is only ever imported
    # lazily, after preflight has already run.
    from aimu.aio.tools.builtin import SubagentObserver

    # Under TYPE_CHECKING for the cycle `conversation_book` describes: kokua.core imports this module.
    from kokua.core.approval import UnattendedReach
    from kokua.core.lifecycle import Answer
    from kokua.mcp.startup import ServerConnector
    from kokua.scheduling.history import FiringResult


#: The file suffixes that are documents, in every collection. A vault keeps more than notes (Obsidian puts
#: canvases, attachments, and its own settings beside them), and a file that is not a document, listed and
#: reported unreadable on every search, crowds out the ones that are. Kokua's own folder takes the same set,
#: so a document saved there and one in a vault are the same kind of thing.
DOCUMENT_EXTENSIONS = (".md", ".markdown", ".txt", ".pdf")


def _unbuildable(model: str, reason: object) -> str:
    return (
        f"[documents].embedding_model {model!r} is not an embedding model AIMU can build ({reason}). "
        'Name one such as "hf:BAAI/bge-base-en-v1.5", or set it to "" to search by keyword alone.'
    )


def embedding_client_for(
    model: str, *, on_failure: Optional[Callable[[str], None]] = None
) -> Optional[LazyEmbeddingClient]:
    """The client ``[documents].embedding_model`` names, or None for an empty one: keyword search alone.

    The one place that setting becomes a model, which is why the test suite stubs it (see
    ``tests/conftest.py``): no test may download one. Only the setting's shape is checked here. Building
    AIMU's client loads no weights, but it imports the model's provider, and for ``hf:`` that is torch and
    sentence_transformers: about twelve seconds. A resident ``documents`` toolset builds while the entry
    agent is wired, on the event loop, so building the client here held the whole server for that long at
    every startup. The client returned is built on first use instead (see ``LazyEmbeddingClient``).
    """
    if not model:
        return None
    if ":" not in model:
        raise ToolsetError(_unbuildable(model, "it names no provider; write it as 'provider:model_id'"))
    return LazyEmbeddingClient(model, on_failure=on_failure)


class LazyEmbeddingClient:
    """AIMU's ``EmbeddingClient`` for one model, built the first time the index asks it for anything.

    The index's first question comes from the first search, which AIMU runs on a tool worker thread, so the
    import that building costs lands there rather than on the event loop. The surface is exactly what
    ``PassageIndex`` reads: ``spec``, ``dimensions``, and ``embed``.

    A build that fails is remembered and raised again on every later use without another attempt, and
    ``on_failure`` hears about it once, so the user is told once rather than per search. It is raised as a
    ``ToolsetError`` (a ``RuntimeError``) even when AIMU raised ``ImportError``, which is the usual case,
    a missing ``[hf]`` extra, because the message is Kokua's: it names the setting and both ways to fix
    it, where AIMU's names only the exception. AIMU 0.42.1 and later run keyword-only on either, and report
    it in the search's result as the embedding model's problem (see ``aimu_compat`` for what came before).
    """

    def __init__(self, model: str, *, on_failure: Optional[Callable[[str], None]] = None):
        self._model = model
        self._on_failure = on_failure
        self._client: Optional[EmbeddingClient] = None
        self._failure: Optional[str] = None
        # Two collections' indexes can ask at once, from two searches' threads; one build serves both.
        self._lock = threading.Lock()

    def _built(self) -> EmbeddingClient:
        with self._lock:
            if self._client is None and self._failure is None:
                try:
                    self._client = EmbeddingClient(self._model)
                except Exception as error:
                    logger.warning("Building the embedding client for %r failed.", self._model, exc_info=True)
                    self._failure = _unbuildable(self._model, error)
                    if self._on_failure is not None:
                        self._on_failure(self._failure)
            if self._failure is not None:
                raise ToolsetError(self._failure)
            return self._client

    @property
    def spec(self) -> Any:
        return self._built().spec

    @property
    def dimensions(self) -> Optional[int]:
        return self._built().dimensions

    def embed(self, texts: Any, **kwargs: Any) -> Any:
        return self._built().embed(texts, **kwargs)


@dataclass
class LiveState:
    """Process-wide state shared by every agent's toolsets.

    ``for_each_agent`` fans a global tool mutation (an MCP add or remove) across every live agent.
    ``notify`` is ``ChannelUI.alert``: a line raised outside whatever conversation the user is reading,
    which today is only the MCP authorization link (see ``mcp.auth.Notify`` for its shape), and
    ``retire_alert`` is ``ChannelUI.retire_alert``, which takes that link down once it is answered.
    ``proactive`` is the assistant's unprompted-turn entry point, which a due scheduled task fires.
    ``registry`` is the toolset registry, needed here because rebuilding an agent's delegation tool
    after an MCP change has to re-resolve names.
    """

    config: AssistantConfig
    notify: Optional[Callable] = None
    retire_alert: Optional[Callable] = None
    oauth: Optional[OAuthSettings] = None
    connections: list = field(default_factory=list)
    # What each configured MCP server is doing, connected or not. Unset on a LiveState built on its own.
    servers: Optional[ServerConnector] = None
    for_each_agent: Optional[Callable[[Callable], None]] = None
    reapply_config: Optional[Callable] = None
    scheduler: Optional[Scheduler] = None
    proactive: Optional[Callable[..., Awaitable[FiringResult]]] = None
    # Typed Any rather than kokua.core.conversations.ConversationBook: that class lives under kokua.core,
    # and importing it here would import kokua/core/__init__.py, which imports core/build.py, which
    # imports this module -- the same cycle resolve_system_message's docstring works around by importing
    # kokua.core.agents late. Left honestly untyped rather than worked around, unlike observer below.
    conversation_book: Optional[Any] = None
    # Typed Any for the reason conversation_book is: kokua.core.background is under kokua.core.
    background: Optional[Any] = None
    wake_ups: Optional[Any] = None  # a kokua.core.wakeups.WakeUps, Any for the same reason
    turn_running: Optional[Callable[[str], bool]] = None
    # Queues a conversation rename to be written once the calling turn's gate hold is released. A
    # callable rather than the book's own ``retitle`` because a tool runs inside a turn and ``retitle``
    # takes that conversation's turn slot, which invariant 1 in ``core/turns.py`` forbids taking twice
    # on one task; the composition root owns the background-task bookkeeping that gets around it.
    schedule_rename: Optional[Callable[[str, str], None]] = None
    # Asks for a conversation to be opened once the calling turn has ended, as (calling conversation id,
    # title, skill, opening message). Deferred for ``schedule_rename``'s reason and one more: switching the view mid-turn
    # would take the user away from the reply they are reading. Assigned by the composition root.
    schedule_opening: Optional[Callable[[str, str, str, str], bool]] = None
    # Cancels a scheduled task's in-flight firings, returning (how many, whether one was the run the call
    # came from). Assigned by the composition root, which owns the turn bookkeeping this reads.
    stop_task_runs: Optional[Callable[[str], tuple[int, bool]]] = None
    # What a scheduled task's run can reach, from the live declarations and approval policies. Assigned by
    # the composition root, which holds the policies (on its HumanGate) this reads.
    unattended_reach: Optional[Callable[[], "UnattendedReach"]] = None
    # A gate per agent name, so each agent's calls are judged by its own approval policy. Called with the
    # name and returning the hook AIMU runs before that agent's tool calls. A callable rather than a
    # fixed gate because the policies it consults exist only after every agent is wired, and the gate
    # looks them up at call time.
    gate_for: Optional[Callable[[str], Callable[[str, dict], Awaitable[bool]]]] = None
    observer: Optional[SubagentObserver] = None
    # A ToolsetRegistry rather than a bare dict: wiring and approval read its `providers` to tell a skill
    # from any other toolset. Empty by default so a LiveState built on its own (as unit tests do) works.
    registry: ToolsetRegistry = field(default_factory=lambda: ToolsetRegistry({}, {}))
    # Every tool name `registry.build_tools` has produced so far, under the toolset that produced it,
    # accumulated as agents are wired. It is the vocabulary the approval-entry startup check
    # matches against, and that check reads a `toolset.tool` grammar, so provenance is the point rather
    # than a bonus: a flat set could not tell `compute.execute_python` from `web.execute_python`. It
    # lives here rather than being returned by a builder because the names arrive from several builds at
    # different depths (the entry agent's, each declared worker's, each nested worker's) and the check
    # needs their union. A toolset that built nothing is recorded with an empty set, which is what lets
    # a gate naming it say so instead of reading as a misspelled toolset name.
    tools_by_toolset: dict[str, set[str]] = field(default_factory=dict)
    # Rebuilds one agent's delegate after a runtime MCP change. Assigned by the composition root rather
    # than imported by the toolsets that need it, since it lives in core.build and core.build imports
    # them.
    refresh_workers: Optional[Callable[[Any], None]] = None
    # Re-reads the skills on disk into `registry` (and into `skill_tools` when called with
    # `tools_changed=True`, a keyword argument), then rebuilds every live agent's delegate, so a skill
    # written mid-session reaches an "all" worker on its next spawn. Called by the skills toolset after
    # each write; assigned by the composition root for the reason `refresh_workers` is. Raises
    # ToolsetError when a skill on disk now collides with another toolset's name.
    refresh_skills: Optional[Callable[..., None]] = None
    # Makes a collection `add_document_collection` just wrote to config.toml one the running assistant holds
    # (``core.build.add_collection``), so it is searchable without a reload. Assigned by the composition root
    # for the reason `refresh_workers` is; unset, the collection waits for a reload. Raises, leaving the
    # running state unchanged, when the running config would refuse it.
    add_collection: Optional[Callable[[DocumentCollectionConfig], Awaitable[None]]] = None
    # Announces that the running collections changed, so a front end showing a collection list redraws it.
    # Synchronous, as `tasks_changed` is; the composition root schedules the push onto its loop.
    collections_changed: Optional[Callable[[], None]] = None
    # Every runtime-mutable setting this process knows, so the config toolset's update_config resolves a
    # key against the same declarations the applier uses. Assigned by the composition root,
    # which builds one table and shares it with the applier.
    settings_table: Optional[SettingsTable] = None
    # Called by `registry.build_tools` with each toolset's name and tool names once they are recorded,
    # before any of those tools is returned to the builder. Approval entries for a toolset built later
    # resolve here, so a gate holds however late or by whomever the toolset is built. It may raise,
    # which refuses the build.
    toolset_built: Optional[Callable[[str, frozenset[str]], None]] = None
    # Raises a user-facing alert from any thread. A deferred toolset builds in a worker thread, off the
    # event loop the channel lives on, so its failure cannot call ``notify`` (a coroutine) directly: the
    # composition root schedules the alert onto its loop instead. Unset, or called before the loop is
    # known, it does nothing, because a failure still reaches the model as the load's result.
    alert_soon: Optional[Callable[[str], None]] = None
    # Schedules a reload or restart, called as ``(action, source=..., conversation_id=..., force=...)``. It
    # returns at once and the wait happens elsewhere, which is what makes it safe to await from a tool
    # inside its own turn (invariant 11 in ``core/turns.py``). Assigned by the composition root, which owns
    # the turn gate the wait is taken on.
    request_lifecycle: Optional[Callable[..., Awaitable["Answer"]]] = None
    # Whether a reload or restart is waiting for the turns to finish. A run started now would queue behind the
    # drain and be cancelled at teardown, so ``tasks`` refuses it up front.
    lifecycle_pending: Optional[Callable[[], bool]] = None
    # Announces that a scheduled task's table was written, so a front end showing a task list redraws it.
    # Synchronous, since ``TaskService`` writes from plain methods; the composition root schedules the
    # push onto its loop.
    tasks_changed: Optional[Callable[[], None]] = None
    # Every skills MCP client `skill_tools` has built, not only the current one: a worker spawned before a
    # refresh may still be calling the old client's callables, so a client is closed only by close(). The
    # list grows by one per script-changing skill write (an authored skill or an added script) whose map
    # some agent then reads, and is held until close(); a prose edit adds none.
    _skills_clients: list = field(default_factory=list, init=False, repr=False)
    _skill_tools: Optional[dict[str, list]] = field(default=None, init=False, repr=False)
    # Guards building and dropping `_skill_tools`. A deferred skill group builds in a worker thread while a
    # refresh runs on the event loop, and without it a build that read the skills before a refresh could
    # store its map after one, handing every worker the pre-refresh skills until the next write.
    _skill_tools_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _document_stores: Optional[dict[str, DocumentStore]] = field(default=None, init=False, repr=False)
    _memory_store: Optional[DocumentStore] = field(default=None, init=False, repr=False)
    # Guards building `_document_stores`, `_memory_store`, and the embedding client they share, for
    # `_skill_tools_lock`'s reason: a deferred toolset builds in a worker thread, and two first builds
    # racing would open two stores over one folder, each with an index writer of its own.
    _documents_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _embedding_client: Optional[LazyEmbeddingClient] = field(default=None, init=False, repr=False)
    # Its own flag, since None is a client's value when the setting asks for keyword search alone.
    _embedding_client_made: bool = field(default=False, init=False, repr=False)
    # Held by the add tool across its config.toml write and `core.build.add_collection`, so adds run whole and
    # one at a time: two overlapping would lose one's entry from the file, or both pass the running-state
    # check and open two stores over one folder.
    collection_add_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    @property
    def memory_store(self) -> DocumentStore:
        """The topic files, built on the first read and shared by every agent that declares ``memory``."""
        # Before the lock, which `document_stores` holds while it opens every collection's folder: agents are
        # built on the event loop, and one folder on a hung network drive would stop every conversation.
        if self._memory_store is not None:
            return self._memory_store
        with self._documents_lock:
            if self._memory_store is None:
                self._memory_store = DocumentStore(
                    persist_path=str(self.config.topics_path),
                    index_path=str(self.config.index_dir / "memory"),
                    embedding_client=self._shared_embedding_client(),
                    extensions=(".md",),
                )
            return self._memory_store

    @property
    def built_memory_store(self) -> Optional[DocumentStore]:
        """The topic files' store if something has built it, else None, without building it."""
        return self._memory_store

    def _shared_embedding_client(self) -> Optional[LazyEmbeddingClient]:
        """The client ``[documents].embedding_model`` names, made once for the topic files and every collection,
        including one added later, so one model is loaded. Call it holding ``_documents_lock``."""
        if not self._embedding_client_made:
            from kokua.toolsets.documents import DEFAULT_EMBEDDING_MODEL, TOOLSET_NAME

            # The fallback covers a config built without ``resolve_config``, the only thing that seeds a
            # section for every declared toolset, as `tasks` does for its own.
            settings = self.config.toolset_settings.get(TOOLSET_NAME, {})
            self._embedding_client = embedding_client_for(
                settings.get("embedding_model", DEFAULT_EMBEDDING_MODEL), on_failure=self._alert_embedding_failure
            )
            self._embedding_client_made = True
        return self._embedding_client

    def document_stores(self) -> Mapping[str, DocumentStore]:
        """Every document collection's store by name: Kokua's own first, then each declared one in order.

        Built together on the first call, which is the first build of a documents toolset, and shared by
        every agent after it, whatever part of them each was granted: one store per folder, so one index
        per folder. Building a store opens no index, embeds nothing, and builds no embedding client; all three
        wait for the first search.

        The order is the order ``list_documents`` lists collections in, and breaks ties in search.
        """
        with self._documents_lock:
            if self._document_stores is None:
                folders = [(BUILTIN_COLLECTION, self.config.documents_path)]
                folders += [(collection.name, collection.path) for collection in self.config.document_collections]
                self._document_stores = {name: self._document_store_for(name, path) for name, path in folders}
            return self._document_stores

    def _document_store_for(self, name: str, path: Path) -> DocumentStore:
        return DocumentStore(
            persist_path=str(path),
            index_path=str(self.config.index_dir / name),
            embedding_client=self._shared_embedding_client(),
            extensions=DOCUMENT_EXTENSIONS,
        )

    def add_document_collection(self, entry: DocumentCollectionConfig) -> None:
        """Add one collection to the running state: its store, if the stores are built, and its config entry.

        Both under ``_documents_lock``, so a first build racing this in a worker thread sees neither or both,
        never a config entry without its store or a store built twice. The store goes last, which is where a
        restart would list it. The stores mapping is replaced rather than changed in place, so a reader
        holding the old one keeps a mapping that does not move under it.

        Checks only the name. Whether the folder may be a collection at all is the caller's to settle first
        (``core.build.add_collection``), because that needs the disk and the registry, and this lock must not
        wait on either.
        """
        with self._documents_lock:
            held = {BUILTIN_COLLECTION, *(collection.name for collection in self.config.document_collections)}
            if entry.name in held:
                raise ValueError(f"A collection named {entry.name!r} is already held.")
            if self._document_stores is not None:
                self._document_stores = {
                    **self._document_stores,
                    entry.name: self._document_store_for(entry.name, entry.path),
                }
            self.config.document_collections.append(entry)

    def _alert_embedding_failure(self, text: str) -> None:
        """Tell the user the embedding model could not be built, from the search thread that found out.

        ``alert_soon`` is read here, at failure time, because the composition root assigns it after this
        state is built. Search still answers, keyword-only, and says why in its result; this is for the
        user, who would otherwise learn it only by reading a tool result.
        """
        if self.alert_soon is not None:
            self.alert_soon(f"Semantic search of documents and memory is off, so search matches keywords only: {text}")

    @property
    def built_document_stores(self) -> Optional[Mapping[str, DocumentStore]]:
        """The document stores if a documents toolset has built them, else None, without building them."""
        return self._document_stores

    @property
    def document_store(self) -> DocumentStore:
        """Kokua's own collection, the folder the assistant saves documents in."""
        return self.document_stores()[BUILTIN_COLLECTION]

    @cached_property
    def all_skills(self) -> SkillManager:
        """Every skill on disk, unscoped: the discovery authority the other two accessors build on.

        Separate from ``skill_manager`` because that one may be narrowed to what the entry agent
        declares, while a worker can declare any skill and so needs the full set resolvable.
        """
        return SkillManager(skill_dirs=[str(self.config.skills_dir)])

    @cached_property
    def skill_manager(self) -> SkillManager:
        """The SkillManager the entry agent's ``SkillAgent`` reads, scoped to what that agent declares.

        One instance shared by every conversation's agent -- deliberately, the same reasoning
        ``memory_store`` and ``document_store`` apply above. Skills are files in one user-owned
        directory, and a skill the user teaches in one conversation should be usable in every other one,
        not just the conversation that happened to author it. A manager per agent was the accident this
        replaces: it gave each conversation its own catalog cache, so a skill authored in one was
        invisible to another until that one happened to refresh on its own. Every conversation's agent is
        the entry agent, so one scope fits them all.

        **An agent that can author skills sees all of them.** Narrowing an author's catalogue would hide
        the skill it just wrote: ``add_skill_script`` tells the model its script is callable in the same
        turn, which cannot be true if the new skill falls outside an ``include`` set fixed at startup.
        So holding the authoring toolset opts out of scoping entirely, and only a non-authoring entry
        agent gets a catalogue limited to its declaration.

        Turns on different conversations run concurrently, and both ``author_skill`` and
        ``add_skill_script`` call ``manager.refresh()`` on this one shared instance. That is safe without
        a lock: ``refresh()`` only invalidates the cached catalog, and the next read rebuilds it by
        re-scanning the skills directory on disk, which is idempotent. Two concurrent refreshes therefore
        race at worst to assign an equivalent map, never a torn or corrupt one.
        """
        entry = self.config.agents.get(self.config.entry_agent)
        if entry is None:
            # Nothing to scope by. A real run cannot reach here: `validate_agents` rejects a config
            # whose [assistant].agent names no table, and owns that error. This keeps a LiveState
            # usable on its own, which is how the unit tests exercise the accessors above.
            return self.all_skills
        declared = entry.available
        # "all" on the entry agent always holds the authoring toolset, so it is unscoped for that reason.
        if declared is ALL_TOOLSETS or _AUTHORING_TOOLSET in declared:
            return self.all_skills
        known = self.all_skills.skills
        return SkillManager(
            skill_dirs=[str(self.config.skills_dir)],
            include=[name for name in declared if name in known],
        )

    @property
    def skill_tools(self) -> dict[str, list]:
        """Each skill's callable tools by skill name: its own scripts plus the shared ``activate_skill``.

        This is how a skill reaches an agent that is not a ``SkillAgent``. A spawned worker is a plain
        AIMU ``Agent``, so it has no skill machinery to hook, and the registry is its only route: a
        skill's toolset returns that skill's entry from this map.

        Built from the unscoped manager, so every declarable skill is present regardless of which agent
        asks, and built again after ``refresh_skill_tools`` drops it. The sync ``MCPClient`` runs its
        in-process server through an anyio blocking portal on a background thread, so building this from
        the event-loop thread is safe; it is one in-process ``list_tools`` round-trip, paid on first
        access rather than per agent.

        A property over a lock rather than a ``cached_property``, which takes no lock on Python 3.12 and
        later: see ``_skill_tools_lock``. Holding the lock through the build also means two first reads
        in different threads build one server, not two.
        """
        with self._skill_tools_lock:
            if self._skill_tools is None:
                self._skill_tools = self._build_skill_tools()
            return self._skill_tools

    def _build_skill_tools(self) -> dict[str, list]:
        from aimu.skills import build_skills_server
        from aimu.tools import MCPClient

        manager = self.all_skills
        # Held until close(): the callables close over this client, and it owns a blocking portal that
        # must be released explicitly. Left to garbage collection it is released during interpreter
        # finalization, where stopping the portal cannot complete and blocks the process from exiting.
        client = MCPClient(server=build_skills_server(manager, env=self.script_env()))
        self._skills_clients.append(client)
        by_name = {fn.__name__: fn for fn in client.as_tools()}
        activate = [by_name["activate_skill"]] if "activate_skill" in by_name else []
        return {
            skill.name: activate + [by_name[tool] for tool in skill.script_tool_names() if tool in by_name]
            for skill in manager.skills.values()
        }

    def refresh_skill_tools(self) -> None:
        """Re-read the skills directory, so the next ``skill_tools`` access includes what was written since.

        The built map is dropped rather than rebuilt here, so a refresh no agent ever reads pays for no
        server. Its client is retired, not closed (see ``_skills_clients``). Waits for a build already
        under way, so that build cannot store its map after this drops it.
        """
        with self._skill_tools_lock:
            self.all_skills.refresh()
            self._skill_tools = None

    def script_env(self) -> dict[str, str]:
        """The host context every skill script gets, from this config.

        Public because both routes to a skill script need it and they are built in different modules:
        ``skill_tools`` above, for a spawned worker, and ``core.build.wire_agent``, which hands it to the
        entry agent's ``SkillAgent`` (that class builds its own skills server, so nothing else can reach
        the env it passes). A route that misses this is not a failure anyone sees: the script simply runs
        without the settings and reports itself unconfigured.

        A script cannot discover where Kokua serves downloads from or which address it may mail, and
        deriving it would mean re-implementing the config and path resolution in ``config/paths.py``
        and drifting from it. Passing it means one source of truth stays one.

        ``KOKUA_EMAIL_PASSWORD`` is deliberately absent: it is already in this process's environment,
        which a subprocess inherits, so copying it here would duplicate a secret for no gain. Only
        settings that come from ``config.toml`` are passed.
        """
        env = {
            "KOKUA_DOWNLOADS_DIR": str(self.config.downloads_path),
            "KOKUA_IMAGES_DIR": str(self.config.images_path),
            "KOKUA_EMAIL_PORT": str(self.config.email_port),
            "KOKUA_EMAIL_USE_SSL": "1" if self.config.email_use_ssl else "0",
        }
        for key, value in (
            ("KOKUA_EMAIL_HOST", self.config.email_host),
            ("KOKUA_EMAIL_TO", self.config.email_to),
            ("KOKUA_EMAIL_USERNAME", self.config.email_username),
            ("KOKUA_EMAIL_FROM", self.config.email_from),
        ):
            if value:
                env[key] = value
        return env

    def close(self) -> None:
        """Release what this state owns that outlives garbage collection. Idempotent.

        Two things need it. Each skills MCP client owns a blocking portal on a background thread, and a
        portal released during interpreter finalization cannot be stopped, so the process never exits.
        Each document collection's index, and the topic files', runs a background worker, which is stopped
        and its database released (a store closed this way stays usable, and its next search reopens the
        index). The web front end builds a state per connection, so unclosed ones would pile up for the life
        of the process. Everything else here is either a plain object or holds no OS resource of its own.

        Blocks until all are done. On an event loop, call :meth:`aclose` instead.
        """
        self._close_skills_clients()
        self._close_document_stores()

    async def aclose(self) -> None:
        """:meth:`close`, with the document stores closed off the event loop.

        A store's close joins its index worker for as long as the file or batch it is on takes, up to
        AIMU's ten-second limit, and a first build of a large vault keeps one busy. The web front end
        holds a ``LiveState`` per connection on the server's one loop, so closing stores there on a
        reload would stall every other connection for that long. The skills clients close here, on the
        loop, as they always have: stopping one is quick.
        """
        self._close_skills_clients()
        await asyncio.to_thread(self._close_document_stores)

    def _close_skills_clients(self) -> None:
        with self._skill_tools_lock:
            clients, self._skills_clients = self._skills_clients, []
        for client in clients:
            client.close()

    def _close_document_stores(self) -> None:
        """Close the topic files' store and every document store, each on a thread of its own, so the waits
        overlap rather than add."""
        with self._documents_lock:
            stores = list((self._document_stores or {}).values())
            if self._memory_store is not None:
                stores.append(self._memory_store)
                self._memory_store = None
        if not stores:
            return
        with ThreadPoolExecutor(max_workers=len(stores), thread_name_prefix="kokua-store-close") as pool:
            # Consumed so a failing close raises here, after the pool has waited for every other one.
            list(pool.map(lambda store: store.close(), stores))

    @cached_property
    def tasks(self) -> Any:
        """The scheduled-task lifecycle, shared by the ``scheduling`` toolset and the web task panel.

        One instance per process: it pairs each config write with the matching scheduler (un)arming,
        so two of them over one config file would let the panel disable a task the agent's copy keeps
        firing. The assistant reaches for ``arm_all`` at boot whether or not any agent declares the
        scheduling toolset, since a persisted task must still fire.
        """
        from kokua.scheduling import TaskService
        from kokua.toolsets.scheduling import DEFAULT_MAX_TASK_CONVERSATIONS

        return TaskService(
            self.scheduler,
            self.config.config_path,
            self.proactive,
            history_path=self.config.task_runs_path,
            # A lambda rather than the value: read at fire time, so a change to the setting reaches the
            # next firing. The fallback covers a config built without ``resolve_config``, which is the
            # only thing that seeds a section for every declared toolset.
            default_max_conversations=lambda: self.config.toolset_settings.get("scheduling", {}).get(
                "max_task_conversations", DEFAULT_MAX_TASK_CONVERSATIONS
            ),
            stop_run=self.stop_task_runs,
            # Read per call rather than captured: this property can be first reached before the assistant
            # has assigned `lifecycle_pending`, and a captured None would refuse nothing for the process.
            run_refused=lambda: bool(self.lifecycle_pending and self.lifecycle_pending()),
            rename_conversations=(
                (lambda old, new: self.conversation_book.retag_task(old, new)) if self.conversation_book else None
            ),
            release_conversations=lambda name: (
                self.conversation_book.release_task(name) if self.conversation_book else 0
            ),
            # Read per call for the reason `run_refused` is: the hook is assigned after construction.
            on_change=lambda: self.tasks_changed and self.tasks_changed(),
        )


@dataclass(frozen=True)
class ToolsetContext:
    """One agent's view of ``LiveState``, passed to every ``Toolset.build``.

    Two fields describe the same agent, and they are not interchangeable. ``agent`` is the live object
    and exists only where Kokua constructs the agent itself, so it is ``None`` for a spawned worker and
    for a composed sub-agent, which are AIMU specs rather than objects Kokua holds. ``agent_name`` is
    always known, at every construction site, which is what lets a toolset scope itself to its own
    holder: ``benchmark`` asks the config what model ``agent_name`` runs on, a question the live object
    could not answer even where it is present, since nothing on a model client retains the model string
    it was built from.

    ``agent_name`` has no default deliberately. A construction site that forgot it would otherwise
    produce a plausible answer about the wrong agent, which is the failure nobody notices.
    """

    state: LiveState
    agent: Any
    agent_name: str

    @property
    def config(self) -> AssistantConfig:
        return self.state.config
