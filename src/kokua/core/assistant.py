"""The assistant core: wires AIMU primitives into a single-user, always-on assistant.

    Channel.receive()  ->  SkillAgent.run()  ->  Channel.send()
              Scheduler  ->  proactive SkillAgent.run()  ->  Channel.send()
              a TinyDBSessionStore persists conversations across restarts
              author_skill / add_skill_script let the assistant grow its own skills
              memory tools give it persistent facts + documents
              plugin toolsets contribute extra capabilities an agent can declare

Kept transport-agnostic (it takes a `Channel`), so the CLI and web front ends share it
unchanged. The CLI/web entry points live in `kokua.cli` / `kokua.frontends`.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, Literal, Optional

from aimu import aio
from aimu.aio import Channel, ModelConnectionError, ModelRefusalError, RunHandle, Scheduler
from aimu.aio.channels.base import ChannelMessage
from aimu.memory import DocumentStore
from aimu.models import PROVENANCE_KEY
from aimu.sessions import Session, TinyDBSessionStore

from kokua import attachments, images
from kokua.config.settings_sources import build_settings_table
from kokua.core.agent_registry import AgentRegistry
from kokua.channels.ui import ChannelUI
from kokua.channels.web import proactive_turn, streaming_conversation
from kokua.core.build import (
    ModelClientError,
    build_model_client,
    entry_agent_system_message,
    make_agent_builder,
    model_record,
)
from kokua.config import AssistantConfig
from kokua.config.schema import BUILTIN_COLLECTION, DEFAULT_CONFIRM
from kokua.core import conversation_commands, lifecycle_commands, welcome
from kokua.core.auto_approval import resolve_auto_approval
from kokua.core.conversations import UNTITLED, ConversationBook, TurnInFlight
from kokua.core.diagnostics import diag_report
from kokua.core.interaction import DecisionWaiting, HumanGate
from kokua.core.lifecycle import (
    Action,
    AlreadyPending,
    Answer,
    ChangeReport,
    LifecycleHost,
    LifecyclePending,
    Prepared,
    Refused,
    Request,
    Scheduled,
    Unsupported,
    consume_note,
    prepare,
)
from kokua.core.messages import (
    PROVENANCE_OPENING,
    OpeningRefused,
    first_user_text,
    message_text,
    normalized_title,
)
from kokua.core.messaging import EVERYONE, USER
from kokua.core.subagents import SubagentReporter
from kokua.core import titles
from kokua.mcp.auth import OAuthSettings
from kokua.mcp.servers import ServerConnection, reconnect_mcp_servers
from kokua.plugins import pinned_toolset_names
from kokua.core.settings_runtime import SettingsApplier
from kokua.core.turn_gate import TurnGate
from kokua.core.turns import TurnRunner
from kokua.core.turn_registry import TurnInfo, TurnTracker
from kokua.registry.context import DOCUMENT_EXTENSIONS, LiveState
from kokua.registry.registry import RESERVED_GATE_NAMESPACE

if TYPE_CHECKING:
    from kokua.core.approval import UnattendedReach

logger = logging.getLogger(__name__)

# Re-exported so front ends can keep catching `assistant.ModelClientError` (build-time, from build),
# `assistant.ModelConnectionError` (runtime server-unreachable, from AIMU), and
# `assistant.ModelRefusalError` (the model was reached and declined, also from AIMU).
__all__ = [
    "Assistant",
    "DecisionWaiting",
    "ImagesUnavailable",
    "LifecyclePending",
    "ModelClientError",
    "ModelConnectionError",
    "ModelRefusalError",
    "StartupProgress",
    "StartupStep",
    "WorkflowUnavailable",
]


# The metadata key on a conversation Kokua opened that still owes its opening turn, naming the skill to
# begin with. Popped as that turn is submitted, so it never runs twice.
OPENING_SKILL = "opening_skill"


@dataclass(frozen=True)
class PendingOpening:
    """A conversation a turn asked Kokua to open once that turn has ended (see `Assistant.schedule_opening`)."""

    title: str
    skill: str


@dataclass
class _OpeningSlot:
    """Where one reactive turn's request to open a conversation waits for that turn to end.

    One per `Assistant._handle` call, reached through `_opening_slot`, rather than one per conversation:
    two `_handle` calls on the same conversation can overlap (a turn queued on the gate behind another,
    or one that runs whole while the first waits to run its follow-up turn), and a slot keyed by
    conversation would let the one finishing first take the other's request and open it before the
    turn that asked had ended. A contextvar reaches every place a tool runs inside the turn: the turn's
    own task, a child task, and a worker thread all copy the context, and the slot is a mutable object
    they all share.
    """

    conversation_id: str
    opening: Optional[PendingOpening] = None


_opening_slot: ContextVar[Optional[_OpeningSlot]] = ContextVar("kokua_opening_slot", default=None)


def _confirm_advice(source: str, entry: str, *, on_code_default: bool) -> str:
    """How to gate ``entry``, for a startup notice that found it ungated.

    On the code default the short advice is a trap: a ``confirm`` list holding only ``entry`` replaces the
    default whole, so following it would stop asking before ``update_config``, ``fs_write``, and the rest.
    That case gets the full list to write instead.
    """
    if not on_code_default:
        return f'To be asked first, add "{entry}" to {source}.confirm.'
    lines = "\n".join(f'    "{name}",' for name in (*DEFAULT_CONFIRM, entry))
    return (
        f"{source} is the built-in default here, and a confirm list naming only that entry would replace the "
        f"default whole, so every other call it asks about would stop asking. To be asked first, write the "
        f"full list to config.toml:\n{source}\nconfirm = [\n{lines}\n]"
    )


@dataclass(frozen=True)
class StartupStep:
    """A step :meth:`Assistant.start` has begun, reported so a front end can say what startup is waiting on.

    A record rather than a sentence, because the terminal and the page each word it for themselves.
    ``connecting`` is the remote MCP handshakes, ``servers`` naming them; ``building`` is wiring the entry
    agent, which builds every resident toolset synchronously, on the event loop.
    """

    kind: Literal["connecting", "building"]
    servers: tuple[str, ...] = ()


StartupProgress = Callable[[StartupStep], Awaitable[None]]


class WorkflowUnavailable(Exception):
    """A retry was refused because the turn ran through a workflow this assistant no longer offers.

    Raised before anything is deleted. Rerunning the turn as a plain one would quietly change what was
    asked, and the workflow can be gone for an ordinary reason: the entry agent's config stopped naming
    the toolset that carries it. ``command`` is the word, so a front end can name it.
    """

    def __init__(self, command: str):
        super().__init__(f"The /{command} workflow is not offered by this assistant.")
        self.command = command


class ImagesUnavailable(Exception):
    """A retry was refused because the turn was images alone and none of their files survive.

    Raised before anything is deleted: with no text and no image left there is nothing to send, and an
    empty user message is one most providers reject, after the turn it replaced is already gone.
    """

    def __init__(self):
        super().__init__("None of this turn's images are still on disk.")


def _slash_command(raw: str) -> tuple[str, str]:
    """Read a typed message as (command word, everything after it), both empty when it is not a command.

    One split serves every command the serve loop dispatches, rather than each re-slicing `raw` by
    `len(word)`: that used to assume exactly one character (the slash) precedes the word, but split()
    (unlike partition(" ")) also skips any whitespace *before* the word, so a length-based slice
    undercounted whenever a user typed more than one space after the slash, e.g. "/  plan hello" ran
    the workflow on "an hello".
    """
    stripped = raw.strip()
    if not stripped.startswith("/"):
        return "", ""
    parts = stripped[1:].split(maxsplit=1)
    if not parts:
        return "", ""
    return parts[0].lower(), parts[1].strip() if len(parts) > 1 else ""


def _folder_counts(path: Path, store: Optional[DocumentStore], *, missing_is_empty: bool) -> dict:
    """A collection folder's document and unreadable counts, or the reason there are none.

    Counted with ``DocumentStore.listing``, which walks the folder and opens no file, rather than
    ``index_status``, which would start building the passage index and load the embedding model. The cost is
    that ``unreadable`` counts only files some earlier read found unreadable, and a fresh store has made none.
    ``store`` is the shared one when a documents toolset has built it, for exactly that knowledge.

    Kokua's own folder is created by its first save, so ``missing_is_empty`` reads its absence as empty.

    The folder is opened once before the walk because the walk cannot report failing to: ``os.walk`` skips a
    folder it cannot open without raising, so a locked folder would count as empty. ``Path.is_dir`` cannot
    stand in either, since it answers False for a folder behind an unsearchable parent, which exists but
    cannot be reached. A locked *subfolder* is still skipped in silence, so a count can run low.
    """
    try:
        with os.scandir(path):
            pass
    except FileNotFoundError:
        if missing_is_empty:
            return {"documents": 0, "unreadable": 0, "error": None}
        return {"documents": None, "unreadable": None, "error": "missing"}
    except OSError:
        logger.warning("Could not open the document folder %s.", path, exc_info=True)
        return {"documents": None, "unreadable": None, "error": "unlistable"}
    try:
        listing = (store or DocumentStore(persist_path=str(path), extensions=DOCUMENT_EXTENSIONS)).listing()
    except OSError:
        logger.warning("Could not list the document folder %s.", path, exc_info=True)
        return {"documents": None, "unreadable": None, "error": "unlistable"}
    return {"documents": len(listing.paths), "unreadable": len(listing.unreadable), "error": None}


class Assistant:
    """A single-user personal assistant wired from AIMU primitives."""

    def __init__(
        self,
        channel: Channel,
        scheduler: Scheduler,
        store: TinyDBSessionStore,
        config: AssistantConfig,
    ):
        # The entry agent's own streams are the only ones reaching the channel as chunks, so the label
        # the channel puts on a tool call is resolved for that agent.
        self._ui = ChannelUI(channel, toolset_of=lambda tool: self._toolset_of(config.entry_agent, tool))
        # The live settings table: Kokua's own entries plus whatever the installed toolsets declared.
        # Built here because the applier below needs it, and shared with the config toolset through
        # LiveState so a hot `update_config` resolves against the same table `apply_settings` does.
        self._settings_table = build_settings_table()
        # One reporter for this connection (Assistant.create runs once per WebSocket connection): every
        # conversation's spawn_subagent reports through it, and it resolves the turn to record into
        # from a contextvar rather than from construction.
        self._subagent_reporter = SubagentReporter(
            self._ui,
            model_for=config.model_for,
            thinking_for=config.thinking_for,
            payloads_path=config.payloads_path,
            toolset_of=self._toolset_of,
        )
        self._scheduler = scheduler
        self._store = store
        self._config = config
        # A per-conversation agent cache. Assigned by create() once the registry's builder can bind
        # self._gate_for; agents are built lazily, by which point it exists.
        self._registry: Optional[AgentRegistry] = None
        # Live remote-MCP connections (startup + runtime-added) kept alive for their lifetime
        # and closed on shutdown. Assigned by create().
        self._mcp_servers: list[ServerConnection] = []
        # Every toolset's shared live state (memory/document stores, connections, the registry, ...).
        # Assigned by create(); the ``_memory_store`` / ``_document_store`` properties read through it.
        self._state: Optional[LiveState] = None
        # Whether `aclose` has released what this assistant opened, so a second call is a no-op.
        self._closed = False
        # The readers-writer gate: turns on different conversations run concurrently (each is its own
        # "reader", serialized per-conversation by the registry's per-conversation lock); a config
        # mutation is the exclusive "writer" that waits for in-flight turns to drain. Constructed with
        # a lambda (not `self._registry.lock` directly) because `self._registry` is still None here;
        # it is assigned by create() well before any turn or exclusive hold runs.
        self._gate = TurnGate(lambda conversation_id: self._registry.lock(conversation_id))
        # The store, the agent cache, and the active-conversation pointer, kept together so that a
        # switch moves all three atomically. Its registry is bound by create().
        self._book = ConversationBook(store, self._gate, config, on_active_change=self._ui.set_active_conversation)
        # Each reactive turn runs as a background task (a RunHandle) so the serve loop stays free to
        # receive a `/stop` while a turn is in flight. Tracks at most one running turn per conversation
        # (the gate enforces that invariant); backs /stop, /diag, and shutdown cancellation.
        self._tracker = TurnTracker()
        # A per-turn sequence id for the lifecycle log lines.
        self._turn_seq: int = 0
        # The workflow commands this assistant answers, by command word. Built by create() from the
        # entry agent's declared toolsets; empty until then, which no serve loop can observe.
        self._workflows: dict[str, object] = {}
        # Commands an *installed* workflow-bearing toolset offers that the entry agent did not declare,
        # by command word, mapping to the toolset's name. Built by create() alongside self._workflows.
        # Kept distinct from it because the two need opposite handling in the serve loop: one runs the
        # workflow, the other must not run a plain turn on the literal "/word ..." text.
        self._undeclared_workflow_commands: dict[str, str] = {}
        # Tool approval and a workflow's own decision, which the serve loop resolves with the user's
        # reply. Each gated call waits under its own prompt id, so concurrent tool calls are all asked at
        # once; a workflow decision is a lock-guarded single slot, so concurrent workflow turns can never
        # clobber the slot the serve loop is about to resolve.
        self._policies_lock = threading.Lock()
        self._human = HumanGate(
            self._ui,
            active_id=lambda: self._book.active_id,
            is_proactive=proactive_turn.get,
            turn_conversation=streaming_conversation.get,
            toolset_of=self._toolset_of,
            title_of=self._title_if_known,
        )
        # Reads, applies, and persists the runtime-mutable settings. Reaches the live state through a
        # callback rather than holding it, since it does not exist yet (see create()).
        self._settings = SettingsApplier(
            config,
            self._gate,
            table=self._settings_table,
            state=lambda: self._state,
        )
        # Turn execution, reactive and proactive. Reaches the store and the agent cache through the
        # conversation book, which already owns both.
        self._turns = TurnRunner(
            self._book,
            self._ui,
            self._gate,
            config,
            tracker=self._tracker,
            decide=self._human.decide,
            push_conversations=self._maybe_push_conversations,
            delete_conversation=self._delete_conversation,
            spawn_title=self._spawn_title,
            reporter=self._subagent_reporter,
            toolset_of=self._toolset_of,
        )
        # The background title writers still in flight (see `core/titles.py`). Held so shutdown can
        # end them: a task that outlives `self._store.close()` writes to a closed file, out of a task
        # nobody is watching -- the same failure invariant 7 in `core/turns.py` describes for turns.
        self._title_tasks: set[asyncio.Task] = set()
        # The conversations being opened on a finished turn's request (see `_handle`), held for the same
        # two reasons as the title writers, and cancelled at shutdown before the turns are (see `run`).
        self._opening_tasks: set[asyncio.Task] = set()
        # Set by `run`'s teardown before it cancels the openings, and never cleared. A turn still running
        # then can finish while that cancellation settles, and its `_handle` reads this to open nothing.
        self._closing = False
        # The event loop `start()` ran on, and the frames scheduled onto it from synchronous code (see
        # `_frame_soon`). Held so an unreferenced task is not collected before it runs, and so shutdown
        # can cancel them (see `_cancel_frames`).
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._frame_tasks: set[asyncio.Task] = set()
        # Whether `start()` has run. Set before its body rather than after, so a failed start is
        # terminal for this assistant instead of leaving a retry that would connect every MCP server
        # a second time. Both front ends abort on that failure, which is what makes terminal the
        # right shape: the user has a config to fix, not a transient to retry.
        self._started = False
        # What a reload or restart needs: the front end's seam for carrying one out, and what checking
        # config.toml takes (see `lifecycle.prepare`). Assigned by create(); no host means unsupported.
        self._lifecycle: Optional[LifecycleHost] = None
        self._resolve: Optional[Callable[[], AssistantConfig]] = None
        self._startup_text = ""
        self._process_text: Optional[str] = None
        self._flag_keys: frozenset[str] = frozenset()
        # The request waiting for the turns in flight to drain, and the task doing the waiting. Set
        # together by `request_lifecycle`; while `_pending` is set, nothing starts a new turn.
        self._pending: Optional[Request] = None
        self._carry_out_task: Optional[asyncio.Task] = None
        # Set once the drain has finished and the serve loop is being ended, after which the request can
        # no longer be withdrawn: the front end is about to carry it out.
        self._ending = False
        # The serve loop's task inside `run`, which a carried-out request cancels to end it.
        self._serve_task: Optional[asyncio.Task] = None

    @classmethod
    async def create(
        cls,
        config: AssistantConfig,
        channel: Channel,
        *,
        client=None,
        client_factory=None,
        lifecycle: Optional[LifecycleHost] = None,
        resolve: Optional[Callable[[], AssistantConfig]] = None,
        startup_text: str = "",
        flag_keys: frozenset[str] = frozenset(),
        process_text: Optional[str] = None,
    ) -> "Assistant":
        """Build the assistant from local state: the registry validated, no agent built, no server reached.

        The registry and its command map are built and validated first, before anything else touches
        state: opening the session store here, and connecting to a remote server later, in
        :meth:`start`. An unknown toolset name, a missing entry agent, or a delegation cycle therefore
        fails naming the offending value before either half of boot writes or connects anything.

        Returns an assistant that has read every local source it needs and reached no network. The
        remote half of boot (MCP servers, the entry agent's model) is :meth:`start`, which `run`
        awaits, so a front end can display a conversation list before paying for it.

        ``lifecycle`` is the front end's seam for a reload or restart; without one, both are refused as
        unsupported. A front end supplying it supplies the rest of what checking config.toml takes (see
        ``lifecycle.prepare``): ``resolve``, its own path from file to config, ``startup_text``, the file
        as this process read it, and ``flag_keys``, the keys its command-line flags override. A front end
        that reloads in place also passes ``process_text``, the file as the process first read it, since
        ``startup_text`` is then the file the last reload read (see ``lifecycle.prepare``).
        """
        if lifecycle is not None and resolve is None:
            raise ValueError("A lifecycle host needs a resolve callable to check config.toml before acting.")
        # Imported here, not at module level: kokua.core.agents pulls in kokua.toolsets.core, which
        # pulls in kokua.core.transcripts -- a submodule of this package -- and importing it triggers
        # kokua/core/__init__ to run, which imports this module. A top-level import here would close
        # that cycle.
        from kokua.core.agents import build_command_map, undeclared_workflow_commands, validated_registry

        # Built and validated before anything else in this method, because everything else touches
        # something: the next statements open a session store (which mints and persists an empty
        # session); connecting to a remote server is later still, in start(). An unknown toolset name, a
        # missing entry agent, or a delegation cycle therefore fails naming the offending value, before
        # either half of boot writes or connects anything.
        # Before the registry, which scans the skills folder: a first run (no sessions file yet) has the setup
        # skills in its catalogue from the first turn. Called through the module so a test can patch it.
        if not config.sessions_path.exists():
            welcome.install_setup_skills(config)
        registry = validated_registry(config)
        # Built here rather than in __init__ because it needs the validated registry, and here rather
        # than after the store is opened so a collision fails before anything is written.
        commands = build_command_map(config, registry)
        undeclared_commands = undeclared_workflow_commands(config, registry)

        connections: list[ServerConnection] = []
        oauth = OAuthSettings(
            storage_dir=config.data_dir / "mcp-oauth",
            callback_host=config.mcp_oauth_callback_host,
            callback_port=config.mcp_oauth_callback_port,
        )

        # Multiple conversations live in a session store. The active conversation is the most
        # recently updated (a fresh empty one if there are none).
        store = TinyDBSessionStore(str(config.sessions_path))

        scheduler = Scheduler()
        # Construct the assistant first so the registry's builder can bind its approval gate: agents are
        # built lazily (on first get), by which point assistant._gate_for exists.
        assistant = cls(channel, scheduler, store, config)
        assistant._workflows = commands
        assistant._undeclared_workflow_commands = undeclared_commands
        assistant._lifecycle = lifecycle
        assistant._resolve = resolve
        assistant._startup_text = startup_text
        assistant._process_text = process_text
        assistant._flag_keys = flag_keys
        initial_id = assistant._book.adopt_most_recent(welcome=lambda: welcome.build_welcome(config, registry))
        assistant._mcp_servers = connections  # same list the MCP tools append to / remove from

        # Per-conversation model clients: an explicit factory wins; else the injected client backs the
        # initial conversation (single-conversation tests) and further conversations build their own;
        # else every conversation builds its own from config.
        if client_factory is not None:
            raw_factory = client_factory
        elif client is not None:

            def raw_factory(conversation_id: str, _client=client, _initial=initial_id):
                if conversation_id == _initial:
                    return _client
                return build_model_client(config, entry_agent_system_message(config, state), config.entry_agent)
        else:

            def raw_factory(conversation_id: str):
                return build_model_client(config, entry_agent_system_message(config, state), config.entry_agent)

        assistant._settings.set_client_factory(raw_factory)

        # Fan a global tool mutation (MCP add/remove) out across every live conversation's agent. Reads
        # the registry lazily: it is set just below and only ever called at runtime (add/remove) or by the
        # boot reconnect, by which point the registry exists and is populated.
        def for_each_agent(apply: Callable[[object], None]) -> None:
            for agent in assistant._registry.live_agents():
                apply(agent)

        # Every toolset's shared live state, built once here (the composition root) rather than threaded
        # through build.py's functions by hand.
        state = LiveState(
            config=config,
            notify=assistant._ui.alert,
            retire_alert=assistant._ui.retire_alert,
            oauth=oauth,
            connections=connections,
            scheduler=scheduler,
            proactive=assistant._proactive,
            conversation_book=assistant._book,
            turn_running=assistant.turn_running,
            schedule_rename=assistant.schedule_rename,
            schedule_opening=assistant.schedule_opening,
            stop_task_runs=assistant.stop_task_runs,
            unattended_reach=assistant.unattended_reach,
            gate_for=assistant._gate_for,
            reapply_config=assistant._settings.apply_one,
            observer=assistant._subagent_reporter,
            registry=registry,
            settings_table=assistant._settings_table,
        )
        # Assigned after construction because it closes over assistant._registry, which is built below it.
        state.for_each_agent = for_each_agent
        state.toolset_built = assistant._on_toolset_built
        state.alert_soon = assistant._alert_soon
        state.tasks_changed = assistant._push_tasks_soon
        state.collections_changed = assistant._push_collections_soon
        state.request_lifecycle = assistant.request_lifecycle
        state.lifecycle_pending = lambda: assistant._pending is not None
        assistant._state = state
        assistant._tasks = state.tasks
        # The workflow context needs the shared toolset state, which does not exist until here.
        assistant._turns.state = state

        assistant._registry = AgentRegistry(
            make_agent_builder(
                config,
                state,
                client_factory=lambda cid: assistant._settings.client_factory(cid),
                store=store,
                images_path=config.images_path,
            ),
            cap=config.agent_cache_cap,
        )
        assistant._book.bind_registry(assistant._registry)

        return assistant

    async def start(self, progress: Optional[StartupProgress] = None) -> None:
        """Connect the remote servers and build the entry agent. Idempotent.

        Split from :meth:`create` because the two halves cost wildly different amounts. Everything in
        `create` reads local state and takes well under a second; everything here waits on a remote
        MCP handshake or resolves a model, which on a real config is most of startup and is dominated
        by round trips Kokua does not control. A front end that can display something calls `create`,
        paints what it already knows (a conversation list, a history, the current settings, none of
        which touch an agent), and calls this afterwards, so a browser reload no longer shows an empty
        sidebar while two remote servers are asked for their tool lists. See
        `docs/explanation/architecture.md`.

        :meth:`run` awaits this before serving, so an assistant cannot serve a turn unstarted. A front
        end still calls it explicitly when it wants the failure reported somewhere of its choosing:
        both of Kokua's do, because a bad model string and an `[agents.*]` table naming a since
        renamed toolset are user mistakes whose message has to reach the person, not a traceback.

        ``progress`` hears each :class:`StartupStep` as it begins, which is how both front ends say what a
        slow startup is waiting on. One that raises is logged and startup carries on.
        """
        if self._started:
            return
        self._started = True
        self._loop = asyncio.get_running_loop()
        # Imported here, not at module level, for the cycle `create` documents above.
        from kokua.core.agents import configured_but_undeclared, shadowed_tools
        from kokua.core.approval import (
            COLLECTION_ADD_ENTRY,
            DOCUMENT_WRITE_ENTRIES,
            PROFILE_WRITE_ENTRY,
            resolve_approval_policies,
            ungated_collection_adds,
            ungated_document_writes,
            ungated_profile_writes,
        )

        config, state = self._config, self._state
        if config.mcp_servers:
            await self._report_startup(progress, StartupStep("connecting", tuple(s.name for s in config.mcp_servers)))
        # Reconnect MCP servers BEFORE building the first agent, so `connections` is populated when that
        # agent is built: the entry agent's spawn_subagent snapshots `connections` at build time to give
        # MCP-backed workers their tools. The fan-out is a no-op here (no agents are live yet); it just
        # fills `connections`.
        await reconnect_mcp_servers(
            state.for_each_agent,
            state.connections,
            config,
            notify=state.notify,
            retire_alert=state.retire_alert,
            oauth=state.oauth,
        )
        for name in configured_but_undeclared(config, state.registry):
            logger.warning(
                "config.toml has a [%s] section, but no agent declares the %r toolset, so its settings are "
                "read only if a composed worker builds it, and any command it offers does not exist. "
                "Add %r to [agents.%s.tools].available.",
                name,
                name,
                name,
                config.entry_agent,
            )

        # Build the active conversation's agent.
        await self._report_startup(progress, StartupStep("building"))
        entry_agent = self._registry.get(self._active_id)
        # Last of the startup checks, because it is the first point where every tool this config builds
        # exists: the entry agent's own, and each worker's, built when the delegation tool above was.
        # It both validates and resolves: a policy entry names a toolset, and the gate matches a tool
        # name, so no gate can answer at all until this has run (see `HumanGate.policies`).
        with self._policies_lock:
            policies = resolve_approval_policies(config, state, entry_agent)
            # Resolved from the same policies, because a review entry is itself a gate: the reviewer can
            # only be asked about tools a policy already stops. In the same lock so a deferred build
            # never sees one assigned without the other.
            self._human.auto_approval = resolve_auto_approval(config, state, entry_agent, policies)
            self._human.policies = policies

        # After every startup build, since only then does `tools_by_toolset` hold what each resident
        # toolset offered. Once, here, because a shadow is a fact about the declaration, not about a turn.
        # Guarded per notice, because `_started` is already set: a channel that raises here must not leave
        # scheduled tasks unarmed with a retry of `start` a no-op. A notice is never worth that.
        shadows = shadowed_tools(
            config, state.registry, state.tools_by_toolset, entry_skills=bool(state.skill_manager.skills)
        )
        for shadow in shadows:
            if shadow.kept == RESERVED_GATE_NAMESPACE:
                reason = "is shadowed by a core tool of the same name, so it was dropped."
            else:
                reason = f"is shadowed by {shadow.kept!r} (the earlier resident toolset keeps the name)."
            try:
                await self._ui.alert(f"{shadow.agent}: {shadow.tool} from {shadow.shadowed!r} {reason}")
            except Exception:
                logger.warning("Could not raise the shadowed-tool notice for %s.", shadow, exc_info=True)

        # Guarded per notice for the shadow notices' reason. The lines are spelled out because the usual
        # way here is an [assistant.tools] table older than document gates, which only an edit fixes.
        lines = "\n".join(f'    "{entry}",' for entry in DOCUMENT_WRITE_ENTRIES)
        for ungated in ungated_document_writes(config, state.registry):
            agents = ", ".join(repr(agent) for agent in ungated.agents)
            collections = ", ".join(repr(collection) for collection in ungated.collections)
            try:
                await self._ui.alert(
                    f"Document writes are not gated for {agents}: each can write the writable collection(s) "
                    f"{collections} without asking, since {ungated.source} names neither document writer. "
                    f"To be asked first, add these lines to {ungated.source}.confirm:\n{lines}"
                )
            except Exception:
                logger.warning("Could not raise the ungated-document-writes notice for %s.", ungated, exc_info=True)

        for ungated in ungated_profile_writes(config, state.registry):
            agents = ", ".join(repr(agent) for agent in ungated.agents)
            advice = _confirm_advice(ungated.source, PROFILE_WRITE_ENTRY, on_code_default=ungated.on_code_default)
            try:
                await self._ui.alert(
                    f"Profile writes are not gated for {agents}: each can change the profile, which is written "
                    f"into every later system message, without asking, since {ungated.source} does not name "
                    f"it. {advice}"
                )
            except Exception:
                logger.warning("Could not raise the ungated-profile-writes notice for %s.", ungated, exc_info=True)

        for ungated in ungated_collection_adds(config, state.registry):
            agents = ", ".join(repr(agent) for agent in ungated.agents)
            try:
                await self._ui.alert(
                    f"Adding document collections is not gated for {agents}: each can add a read-only folder "
                    f"to config.toml without asking, since {ungated.source} does not name it. "
                    + _confirm_advice(ungated.source, COLLECTION_ADD_ENTRY, on_code_default=ungated.on_code_default)
                )
            except Exception:
                logger.warning("Could not raise the ungated-collection-adds notice for %s.", ungated, exc_info=True)

        state.tasks.arm_all()
        await self._deliver_lifecycle_note()

    async def _deliver_lifecycle_note(self) -> None:
        """Tell the user, once, about the reload or restart that built this assistant.

        Last in :meth:`start`, after the tasks are armed, for three reasons. It is the first point at which
        nothing is left that can fail: a note saying the new config loaded must not be consumed by an
        assistant whose start then fails, since a front end falling back to the old config reports that
        outcome itself. It is past the point where both the store and the channel are usable, which the
        note needs. And on the web it lands after the front end has painted the history, which would wipe
        a message sent before it.

        The record is what a later visit to the conversation replays; the live copy is what the user sees
        now, and goes out even when the conversation is gone, since the user still asked for the outcome.
        It is sent into the conversation on screen only when that is the one that asked: the new assistant
        opens on whichever conversation it adopts, which need not be the asker (a tool's request from a
        backgrounded conversation, say). Otherwise it is an alert, linked to the asker where a front end
        can link one, rather than a line in a conversation it is not about.
        """
        note = consume_note(self._config.lifecycle_note_path)
        if note is None:
            return
        exists = note.conversation_id is not None and self._book.exists(note.conversation_id)
        if exists:
            # Display-only: a store error here must not fail `start()` after everything else succeeded.
            try:
                self._book.record_lifecycle(note.conversation_id, note.text)
            except Exception:
                logger.warning("Could not record the lifecycle note.", exc_info=True)
        elif note.conversation_id is not None:
            logger.info("The conversation %s a lifecycle note was for is gone; sending it only.", note.conversation_id)
        try:
            if note.conversation_id is None or note.conversation_id == self._active_id:
                await self._ui.send(note.text)
            else:
                await self._ui.alert(note.text, conversation_id=note.conversation_id if exists else None)
        except Exception:
            logger.warning("Could not send the lifecycle note.", exc_info=True)

    @property
    def _agent(self) -> aio.SkillAgent:
        """The active conversation's agent (built on demand by the registry)."""
        return self._book.agent

    @property
    def _session(self) -> Session:
        """The active conversation's persisted session (fetched fresh each access)."""
        return self._book.session

    @property
    def _active_id(self) -> str:
        return self._book.active_id

    @property
    def active_id(self) -> str:
        """The conversation currently being viewed. Public accessor so a front end doesn't need to
        reach into the conversation book directly."""
        return self._book.active_id

    def turn_running(self, conversation_id: str) -> bool:
        """Whether `conversation_id` has an in-flight turn right now. Public accessor so a front end
        doesn't need to reach into `_tracker` directly (e.g. to decide whether to show a "working"
        indicator on switching into a conversation)."""
        return self._tracker.running(conversation_id)

    def turn_elapsed(self, conversation_id: str) -> Optional[float]:
        """Seconds `conversation_id`'s in-flight turn has been running, or None when none is.

        What a front end's working indicator counts up from, so switching into a turn that started
        minutes ago says so instead of restarting from zero. A duration rather than a start time
        because the tracker keeps a monotonic clock reading, which is meaningless as a timestamp.
        """
        info = self._tracker.get(conversation_id)
        if info is None or info.handle.done:
            return None
        return time.monotonic() - info.started

    @property
    def _memory_store(self):
        """The shared semantic memory store, or None when no agent declared the memory toolset.

        Read through ``LiveState`` rather than cached here, so merely asking whether a store exists does
        not force it into existence."""
        return self._state.__dict__.get("memory_store") if self._state else None

    @property
    def _document_store(self):
        """Kokua's own document collection's store, or None until some agent's documents toolset builds.

        Read through ``LiveState.built_document_stores`` rather than ``document_store``, so merely asking
        whether a store exists does not force every collection's store into existence."""
        stores = self._state.built_document_stores if self._state else None
        return stores[BUILTIN_COLLECTION] if stores else None

    def history_view(self) -> tuple[list[dict], dict]:
        """The active conversation's messages (OpenAI-format) and metadata (e.g. the ``subagent``
        map), from one store read.

        A method returning both rather than two properties, because the two are halves of one
        snapshot: a front end repainting the view needs the metadata that goes with the messages it
        is showing. Read separately they are two snapshots, and a background turn's save landing
        between them would repaint messages from before it with metadata from after.
        """
        session = self._session
        return session.messages, session.metadata

    def list_conversations(self) -> list[dict]:
        """All conversations as {id, title, updated_at, active, task_id, running}, most-recently-updated
        first.

        ``running`` is decorated on here rather than reported by ``ConversationBook.list`` because the
        book has no view of turn bookkeeping and does not need one: which turns are in flight is this
        object's own state, and the two readers of the flag (the page's spinner and the task panel's Stop
        button) both reach the list through here.
        """
        return [{**item, "running": self._tracker.running(item["id"])} for item in self._book.list()]

    def resolve_conversation(self, conversation_id: str) -> Optional[Session]:
        """The stored session `conversation_id` names (a full id or a unique leading fragment), or
        ``None`` when it names none or more than one.

        Public accessor so a front end doesn't need to reach into `_book` directly. Unlike
        `select_conversation`, this does not move the active pointer: a caller that wants to read a
        conversation without switching the view onto it (e.g. to export one while another stays on
        screen) needs exactly this and nothing else.
        """
        return self._book.resolve(conversation_id)

    @staticmethod
    async def _report_startup(progress: Optional[StartupProgress], step: StartupStep) -> None:
        # Guarded for the shadowed-tool notices' reason in `start`: a notice is never worth a failed start.
        if progress is None:
            return
        try:
            await progress(step)
        except Exception:
            logger.warning("Reporting the startup step %s raised.", step, exc_info=True)

    async def _cancel_current_turn(self) -> None:
        """Cancel the viewed conversation's in-flight turn (if any) and let it settle, so its partial
        state persists to the conversation it belongs to before we switch its agent's client (a model
        switch, unlike a conversation switch, replaces the client under it, so the in-flight turn
        cannot be left running)."""
        info = self._tracker.get(self._active_id)
        if info is not None and not info.handle.done:
            info.handle.cancel()
            try:
                await info.handle.task
            except Exception:
                pass

    async def _move_view[T](self, move: Callable[[], T]) -> T:
        """Leave the viewed conversation, then run ``move``, the book operation that switches the view.

        Leaving comes first because a prompt left up while another conversation is drawn would be
        answered from the wrong transcript. A ``move`` that raises (a model client that cannot be built,
        a branch point that is not saved) leaves the pointer where it was, and nothing repaints there,
        so the conversation is shown again at once: otherwise the calls ``leave`` withdrew would wait
        with nothing on screen and no card, since the user never went anywhere for a card to point back
        from.
        """
        leaving = self._active_id
        self._human.leave(leaving)
        try:
            return move()
        except Exception:
            await self.show_waiting_prompts(leaving)
            raise

    async def show_waiting_prompts(self, conversation_id: str) -> None:
        """Ask whatever waits on the user in ``conversation_id``, the conversation just repainted.

        A front end that repaints the view calls this after the repaint, never before it: the repaint
        replaces the transcript, so a prompt drawn ahead of it is wiped unseen. Until it is called, a
        conversation the user left and came back to draws no prompt (see ``HumanGate.show_waiting``).

        The caller names the conversation whose history it sent rather than this reading the active
        one, since another move can land between that send and this call; a conversation no longer in
        view is then shown nothing, and its own repaint, which that move brings, asks its prompts.
        """
        await self._human.show_waiting(conversation_id)

    async def new_conversation(self) -> str:
        """Start and switch to a new, empty conversation; returns its id."""
        return await self._move_view(self._book.create)

    async def select_conversation(self, conversation_id: str) -> None:
        """Switch the active conversation to an existing one; its agent (re)builds from the store.

        A conversation Kokua opened while the user was elsewhere runs its opening turn here, on its
        first select, which is when the user is first there to see it (see `_open_pending`). A start that
        lands on one runs it too, in `_serve_channel`.
        """
        await self._move_view(lambda: self._book.select(conversation_id))
        # The user is here now, so a card that pointed them here (an opened conversation's "is ready", a
        # background turn's completion) has done its job. Its "Open" button retires itself, but a click
        # on the sidebar would otherwise leave it standing.
        await self._ui.retire_alert(conversation_id)
        self._start_opening(conversation_id)

    async def branch_conversation(self, conversation_id: str, message_index: int) -> str:
        """Fork a conversation at one of its turns and switch to the copy; returns the copy's id.

        Takes the left conversation's prompts down the way ``new_conversation`` and
        ``select_conversation`` do: they belong to the conversation being left, and wait for it.
        """
        return await self._move_view(lambda: self._book.branch(conversation_id, message_index))

    async def duplicate_conversation(self, conversation_id: str) -> str:
        """Copy a whole conversation into a new one, leaving the view where it is; returns the copy's id.

        Takes no prompt down, unlike ``branch_conversation``: the question belongs to the
        conversation the user is still looking at, and copying another row is no reason to hide it.
        """
        return self._book.duplicate(conversation_id)

    async def truncate_conversation(self, conversation_id: str, message_index: int) -> int:
        """Delete a turn and everything after it from a conversation; returns messages removed.

        Refuses while that conversation has a turn in flight, and what the refusal is for is worth
        stating in two halves, because one tempting summary of it is false and another is incomplete.

        The false one first: a turn holds this conversation's turn slot across its own ``persist`` (see
        ``core/turns.py``), and ``ConversationBook.truncate`` takes the same slot, so a truncation can
        only land before a turn starts or after its save. It can never be silently undone by a turn's
        save, and a later reader must not "fix" the refusal by leaning on that.

        What the refusal actually buys is a bounded wait, an unsurprised user, and one thing the hold
        does not cover. The web front end applies controls in arrival order on a single task, so waiting
        out a local model's turn leaves every control behind it, ``/stop`` included, queued until it
        returns. The socket is read on a separate task, which makes that a delay rather than a wedge (see
        ``frontends/web.py``), but it is still the queueing cost that moved ``delete`` off the gate's
        exclusive hold. A deletion that applied minutes later would also take a turn that arrived in
        between with it, which is not what the user was looking at when they asked. Beyond the user's
        experience, though, ``TurnRunner.reactive`` fetches its agent before taking the gate, so a turn
        queued behind a truncation holds a reference to the agent the truncation then drops. It runs to
        completion on that orphaned agent and streams an answer that ``ConversationBook.persist``
        discards, because persist re-fetches the agent and snapshots the rebuilt one. Refusing keeps that
        turn from being started behind a cut in the first place. See GitHub issue #1 for the deeper fix,
        which belongs to the turn runner rather than here.

        ``turn_running`` is handed to the book so the same question is re-asked inside the gate hold: the
        check here is made before an ``await``, and a turn already in flight when it ran could otherwise
        slip through the window between the check and the hold.

        Unlike the conversation operations around it, this withdraws no waiting prompt and switches no
        conversation (they take the left conversation's prompts down, to be asked again when it is shown).
        A waiting question belongs to a turn in flight, which this refuses outright, and the conversation
        being edited is the one already in view.

        Raises ``LifecyclePending`` while a reload or restart waits, for the reason
        :meth:`_refuse_while_pending` gives.
        """
        self._refuse_while_pending()
        if self.turn_running(conversation_id):
            raise TurnInFlight(f"Conversation {conversation_id} has a turn in flight.")
        return await self._book.truncate(conversation_id, message_index, turn_running=self.turn_running)

    async def retry_turn(self, conversation_id: str, message_index: int, *, token: Optional[str] = None) -> None:
        """Delete a turn and everything after it, then send its opening message again as a new turn.

        For a turn whose answer was built on a result that failed for reasons outside the request (an
        MCP server or a local service that was down): the whole turn reacted to the bad result, so it is
        rerun rather than patched. The request is rebuilt here from the store rather than by the front
        end, because the page keeps neither a turn's images nor its workflow once it has drawn it.

        Everything is read before anything is cut, so every refusal lands with nothing deleted:
        ``TurnInFlight`` and ``TurnNotFound`` / ``ConversationNotFound`` as ``truncate_conversation``
        raises them, and ``WorkflowUnavailable`` for a turn whose recorded workflow this assistant no
        longer offers, since rerunning it as a plain turn would change what was asked, and
        ``ImagesUnavailable`` for an image-only turn none of whose files survive, which would leave
        nothing to send. A turn stored before workflows were recorded has no record and reruns as a plain
        turn. The window between the read and the cut is covered by the truncation's own re-validation
        inside its hold.

        What is resent is the opening message alone: messages typed into the turn while it ran steered
        a run that is being discarded. Its images are the stored ``/images/`` references resolved back to
        files, which is what a typed turn carries; one whose file is gone is dropped rather than failing
        the retry, and an alert says how many were. Its reasoning effort is reused as recorded, turned back into the form a request takes
        (``config.file.thinking_request``): a level as itself, and ``False`` as ``"off"``, which is how
        the composer's "Think: off" is recorded. ``True`` is left out, because no request spells it: it
        was the configured effort, which applies again on its own.

        The agent is rebuilt here, after the cut dropped it, rather than left to the turn. A build that
        fails inside the turn's task fails before the turn opens its own catch-up record or reports
        anything, so the record opened below would outlive it, showing a bubble the store does not hold,
        and the user would see the turn deleted and nothing sent. Built here, the failure
        (``ModelClientError``) reaches the caller to report instead.

        The catch-up record is opened here, before the submit, as well as by the turn itself. The front
        end repaints from it right after this returns, possibly before the turn's task has first run,
        and it is the only route a turn the server started has to put its user bubble on the page;
        ``token`` rides it so ``turn_saved`` can stamp the turn's controls on that bubble.

        ``LifecyclePending`` is raised first, before anything is read: a front end's retry starts a turn
        from outside the serve loop, so it needs the same refusal the serve loop gives a typed message
        while a reload or restart waits (invariant 11 in ``core/turns.py``).
        """
        self._refuse_while_pending()
        if self.turn_running(conversation_id):
            raise TurnInFlight(f"Conversation {conversation_id} has a turn in flight.")
        message, metadata = self._book.opening_message(conversation_id, message_index)
        key = str(message_index)
        command = metadata.get("workflow", {}).get(key)
        workflow = None
        if command is not None:
            workflow = self._workflows.get(command)
            if workflow is None:
                raise WorkflowUnavailable(command)
        content = message.get("content")
        text = message_text(content)
        # Only the attached blocks: `transcripts.image_refs_of` also finds a reference mentioned in the
        # text, which the user typed rather than attached.
        image_paths = []
        attached = 0
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "image_url":
                attached += 1
                path = images.reference_to_path(self._config.images_path, block.get("image_url", {}).get("url", ""))
                if path is not None:
                    image_paths.append(str(path))
        if not text.strip() and not image_paths:
            raise ImagesUnavailable()
        request: dict = {} if token is None else {"token": token}
        if message.get(PROVENANCE_KEY) == PROVENANCE_OPENING:
            # Kokua's words, resent as Kokua's: without the key the turn would tag them as the user's.
            request["opening"] = True
        recorded_effort = metadata.get("thinking", {}).get(key)
        if workflow is None and isinstance(recorded_effort, str):
            request["thinking"] = recorded_effort
        elif workflow is None and recorded_effort is False:
            request["thinking"] = "off"  # the word the composer and `/think` send, which reads back as False
        msg = ChannelMessage(text=text, images=image_paths or None, metadata=request)
        await self.truncate_conversation(conversation_id, message_index)
        self._book.agent_for(conversation_id)
        self._ui.begin_catch_up(conversation_id, text, image_paths, token=token, opening=bool(request.get("opening")))
        self._submit_turn(msg, conversation_id, workflow)
        dropped = attached - len(image_paths)
        if dropped:
            # The retry has already been sent, so a channel that raises here must not make it look failed.
            try:
                await self._ui.alert(
                    f"{dropped} of {attached} images from that turn are no longer on disk, "
                    "so the retry was sent without them."
                )
            except Exception:
                logger.warning("Could not raise the dropped-images notice for a retry.", exc_info=True)

    async def delete_conversation(self, conversation_id: str) -> None:
        """Delete a conversation, switching away from it if it was the one being viewed.

        Raises ``LifecyclePending`` while a reload or restart waits, for the reason
        :meth:`_refuse_while_pending` gives.
        """
        self._refuse_while_pending()
        await self._delete_conversation(conversation_id)

    async def _delete_conversation(self, conversation_id: str) -> None:
        """Delete without the pending refusal, for a caller that is not a front end: a scheduled task
        pruning its old runs, which runs on its own job task and so has no socket to block.

        Every turn on the conversation is cancelled, displaced ones included, not only the newest the
        tracker's entry names: an older turn can hold the conversation's slot while its gated call waits
        for the user, the book's delete waits on that slot, and on the web the select that would show the
        call queues behind the delete on the same task, so sparing it would wedge the page. The book's
        wait on the slot is what awaits them. The gate forgets the conversation once they have settled,
        so no waiting call of it is left to raise a card the forgetting would miss. In a ``finally``
        because a replacement that fails to build raises after the delete has happened.
        """
        if conversation_id == self._active_id:
            self._human.leave(conversation_id)
        try:
            await self._book.delete(conversation_id, cancel_turn=self._cancel_every_turn)
        finally:
            if not self._book.exists(conversation_id):
                await self._human.forget(conversation_id)

    async def rename_conversation(self, conversation_id: str, title: str, *, replacing: Optional[str]) -> bool:
        """Give a conversation a title someone asked for. Returns whether it wrote.

        *replacing* is the title the caller was showing when the rename was asked for, and it is what
        makes this safe to do from a sidebar that may be a moment out of date: a generated title that
        landed in between, or a conversation deleted in between, wins over the row the user was
        looking at. Pass None for a caller with no such title to compare against, which
        ``ConversationBook.retitle`` documents along with both races.

        An empty title writes nothing rather than clearing the one there. A cleared input is a
        cancelled rename in every editor a user has met, and a conversation with no title at all is
        already reachable by other means (``truncate`` drops one when no user turn survives).

        Raises ``LifecyclePending`` while a reload or restart waits, for the reason
        :meth:`_refuse_while_pending` gives.
        """
        self._refuse_while_pending()
        return await self._rename_conversation(conversation_id, title, replacing=replacing)

    async def _rename_conversation(self, conversation_id: str, title: str, *, replacing: Optional[str]) -> bool:
        """Rename without the pending refusal, for the rename a tool queued (see :meth:`schedule_rename`),
        which is written from a background task rather than a front end's."""
        title = normalized_title(title)
        if not title:
            return False
        written = await self._book.retitle(conversation_id, title, replacing=replacing)
        if written:
            await self._maybe_push_conversations()
        return written

    def regenerate_title(self, conversation_id: str) -> None:
        """Start rewriting a conversation's title from the whole of what it now holds.

        Returns immediately, for the reason ``truncate_conversation`` gives for refusing rather than
        waiting: the web front end applies controls in arrival order on one task, so awaiting a local
        model here would leave every control behind it, ``/stop`` included, queued for the length of
        the call. The new title reaches the page the way a generated one does, by repainting the
        sidebar when it lands.

        Unlike ``_spawn_title`` this does not consult ``[assistant] generate_titles``. That setting
        governs the title nobody asked for; this one was asked for, and a user who turned the
        automatic titles off has not thereby declined the button they just pressed.

        Raises ``LifecyclePending`` while a reload or restart waits: the write takes the gate, so it would
        queue behind the drain and then be cancelled with the assistant, a title the user asked for and
        never got.
        """
        self._refuse_while_pending()
        self._track_title(self._rewrite_title(conversation_id))

    def schedule_rename(self, conversation_id: str, title: str) -> None:
        """Queue a rename to be written after the calling turn releases its gate hold.

        What the ``rename_conversation`` tool calls, and the reason it exists rather than the tool
        awaiting ``rename_conversation`` directly. A tool runs inside its turn, the turn holds that
        conversation's turn slot for its whole length, and ``ConversationBook.retitle`` takes the same
        slot: awaiting it from inside the turn would wait on a lock the awaiting task itself holds.
        Handing the write to a separate task turns that deadlock into an ordinary wait, since the gate's
        per-conversation lock is an ``asyncio.Lock`` with no owning task. Invariant 1 in
        ``core/turns.py`` is the rule, and ``_spawn_title`` is the precedent.

        The consequence the tool has to state out loud is the timing: the write lands after the turn,
        so a ``read_conversation`` later in the same turn still shows the old title.

        Written with no title to replace (``replacing=None``), unlike the two renames above, because
        there is no honest value to pass: the only title readable when this is queued is the one from
        before the turn's own ``persist``, and on a conversation's first turn that is the placeholder
        ``persist`` is about to derive over. So a rename asked for during a turn wins over the title
        that turn produced, which is the order the user asked for them in.
        """
        self._track_title(self._deferred_rename(conversation_id, title))

    def schedule_opening(self, calling_id: str, title: str, skill: str) -> bool:
        """Ask for a conversation titled ``title`` to be opened once the calling turn has ended.

        What the ``start_conversation`` tool calls. It cannot open the conversation itself: switching
        the view mid-turn would take the user away from the reply they are reading, and a turn started
        from inside a tool would overlap the one that asked. So the request waits in the calling turn's
        slot (see `_OpeningSlot`) and `_handle` acts on it once ``reactive`` returns. A second call in
        the same turn replaces the first, and the return value says whether it did, so a tool can tell the
        model its earlier request is gone.

        ``skill`` names the skill the opening turn begins with; an empty string opens the conversation
        with no turn at all. Raises ``OpeningRefused`` outside a reactive turn on ``calling_id``: a
        scheduled firing has no slot, since it never moves the view (invariant 4 in `core/turns.py`).
        """
        slot = _opening_slot.get()
        if slot is None or slot.conversation_id != calling_id:
            raise OpeningRefused(f"No reactive turn on {calling_id} is running to open a conversation after.")
        replaced = slot.opening is not None
        slot.opening = PendingOpening(title=normalized_title(title), skill=skill)
        return replaced

    def _track_opening(self, coroutine) -> None:
        """Run an opening in the background, held so shutdown can cancel it (see `_track_title`)."""
        task = asyncio.create_task(coroutine)
        self._opening_tasks.add(task)
        task.add_done_callback(self._opening_tasks.discard)

    async def _open_pending(self, calling_id: str, opening: PendingOpening) -> None:
        """Create the conversation a finished turn asked for, and move the user into it if they stayed.

        Runs as its own task, started by `_handle` as the calling turn's task ends, so by the time it
        runs that task is done: the switch headline and the sidebar then report the calling
        conversation as idle, which it is, rather than as a turn left running. It takes no gate hold,
        and the opening turn it starts is an ordinary submitted turn taking its own (invariant 1).

        A user still on the calling conversation, with no other turn running there, is switched to the
        new one and the opening turn starts there. A user who has moved elsewhere, or who is watching
        another turn on the calling conversation, is told it is ready instead, and the opening turn waits
        for their first select of it (`select_conversation`): moving the view for a turn nobody is
        watching is what invariant 4 refuses a scheduled firing, for the same reason. Nothing awaits
        this, so nothing escapes it, as for `_write_title`.
        """
        # Checked here, when the opening runs, rather than where the turn ended: a request arriving in
        # between would otherwise see a conversation minted and a turn queued behind its drain
        # (invariant 11). The opening is dropped rather than kept, since a restart would lose it anyway.
        if self._pending is not None:
            logger.info("Discarded the opening of %r: a %s is pending.", opening.title, self._pending.action)
            return
        try:
            extra = {OPENING_SKILL: opening.skill} if opening.skill else None
            session = self._book.new_session(title=opening.title, extra=extra)
            new_id = session.key
            # A turn still running (or queued) on the calling conversation is one the user is watching: an
            # image message or a workflow command sent during the calling turn is submitted as its own
            # turn and takes the gate as the caller releases it. Switching would take the user off its
            # live reply and background it, so its gated calls would wait off screen. The tracker entry is
            # added at submit time, so `turn_running` covers a turn still waiting on the gate too.
            if self._active_id != calling_id or self.turn_running(calling_id):
                await self._announce_ready(opening.title, new_id)
                return
            # Leaves the calling conversation (the one in view, as just checked) as `select_conversation`
            # does. It has no prompts to take down, having no turn running, but leaving still counts it
            # unshown until a show, which a failed build here gives it before the announcement.
            try:
                await self._move_view(lambda: self._book.select(new_id))
            except ModelClientError:
                logger.warning("Could not build the agent for an opened conversation", exc_info=True)
                await self._announce_ready(opening.title, new_id)
                return
            # Submitted before the repaint, so the history frame carries the opening's user bubble from
            # its catch-up record: the same order `retry_turn` uses for a turn the server starts.
            self._start_opening(new_id, session)
            await self._report_switch(f"Opened '{opening.title}'.", leaving=calling_id)
        except Exception:
            logger.warning("Could not open the conversation %r", opening.title, exc_info=True)

    async def _announce_ready(self, title: str, conversation_id: str) -> None:
        """Say that an opened conversation is waiting, without moving the view onto it.

        An alert rather than a completion notice: a notice is silence on a channel that cannot
        background a turn, so the terminal's user would never learn the conversation exists.
        """
        await self._ui.push_conversations(self.list_conversations())
        await self._ui.alert(f"'{title}' is ready.", conversation_id=conversation_id, group=conversation_id)

    def _start_opening(self, conversation_id: str, session: Optional[Session] = None) -> bool:
        """Submit a conversation's opening turn if it still owes one, clear the debt, and say whether it did.

        Owed while ``OPENING_SKILL`` is set and the conversation holds no message and runs no turn;
        anything else means it already ran, or the user spoke there first. Left owed while a reload or
        restart is pending, which refuses every new turn (invariant 11), so a later select, or the next
        start (`_serve_channel`), still runs it. The catch-up record is opened here, as `retry_turn` opens one, because the page draws no
        bubble for a message it did not send itself.

        ``session`` is the stored session when the caller just wrote or read it, which spares a read of the
        store (a whole-file parse). Nothing but this method touches the metadata between that and here.
        """
        if session is None:
            session = self._book.get(conversation_id)
        skill = session.metadata.get(OPENING_SKILL)
        if not skill or session.messages or self.turn_running(conversation_id):
            return False
        if self._pending is not None:
            logger.info("Left %s's opening for later: a %s is pending.", conversation_id, self._pending.action)
            return False
        del session.metadata[OPENING_SKILL]
        self._book.save(session)
        text = f"Use the `{skill}` skill to begin."
        self._ui.begin_catch_up(conversation_id, text, opening=True)
        self._submit_turn(ChannelMessage(text=text, metadata={"opening": True}), conversation_id)
        return True

    async def _deferred_rename(self, conversation_id: str, title: str) -> None:
        """Write a queued rename. Catches everything, for the reason ``_write_title`` documents."""
        try:
            await self._rename_conversation(conversation_id, title, replacing=None)
        except Exception:
            logger.warning("Could not rename a conversation; keeping its current title", exc_info=True)

    def unattended_reach(self) -> UnattendedReach:
        """What a scheduled task's run can reach right now; see ``core.approval.unattended_reach``.

        Refuses before ``start`` resolves the policies rather than reporting every agent as ungated,
        which is the one wrong answer this exists to prevent.
        """
        with self._policies_lock:
            policies = self._human.policies
        if policies is None:
            raise RuntimeError("the approval policies are not resolved until Assistant.start has finished wiring.")
        # Imported here, not at module level, for the cycle `create` documents.
        from kokua.core.approval import unattended_reach

        state = self._state
        return unattended_reach(state.config, state.registry, policies, state.skill_manager.skills)

    def stop_task_runs(self, task_id: str) -> tuple[int, bool]:
        """Cancel every in-flight firing of ``task_id``; returns (how many were cancelled, whether one
        of them was the run this call is being made from).

        The mechanism behind ``TaskService.stop``, injected there the way ``_proactive`` is: which runs
        are in flight is the tracker's knowledge, and the tracker lives here. The task's schedule is
        untouched -- stopping a run is not disabling a task.

        A firing is never cancelled from inside itself. A task whose own prompt leads the model to stop it
        would otherwise cut its turn off mid-tool-call, leaving a transcript that reads like a crash and
        no room to say why, so the skip is reported back for the caller to explain instead.
        """
        current = streaming_conversation.get()
        stopped = 0
        skipped_self = False
        for conversation_id, info in self._tracker.for_task(task_id):
            if conversation_id == current:
                skipped_self = True
                continue
            info.handle.cancel()
            stopped += 1
        return stopped, skipped_self

    def _cancel_turn(self, conversation_id: str) -> None:
        """Cancel a conversation's in-flight turn without awaiting it."""
        info = self._tracker.get(conversation_id)
        if info is not None and not info.handle.done:
            info.handle.cancel()

    def _cancel_every_turn(self, conversation_id: str) -> None:
        """Cancel every turn still running on a conversation, displaced ones included, without awaiting."""
        for handle in self._tracker.live_on(conversation_id):
            handle.cancel()

    def current_settings(self) -> dict:
        """The effective runtime settings, in the wire shape a settings client reads."""
        return self._settings.current()

    def current_models(self) -> dict:
        """Which models this session runs on, as fields for a front end that renders its own words.

        Startup-only, unlike ``current_settings`` above: ``[assistant].model`` and each
        ``[agents.<name>].model`` are read as the agents are built, so this answer holds for the life of
        the process and a front end can paint it once. Safe to call only once ``start()`` has returned
        (see ``build.model_record``).
        """
        return model_record(self._config)

    async def apply_settings(self, incoming: dict) -> None:
        """Apply an incoming settings payload at runtime and persist it to config.toml.

        Raises ``LifecyclePending`` while a reload or restart waits, for the reason
        :meth:`_refuse_while_pending` gives: the apply takes the exclusive hold, which the drain owns.

        Raises ``DecisionWaiting`` while any approval or workflow decision waits on the user, in any
        conversation, for the same shape of reason: the hold drains every turn, a turn waiting on the
        user does not finish until they answer, and their answer would queue behind this save. Both
        refusals precede the hold, so neither waits.

        The waiting check is a snapshot, not a guarantee. A call still under review is not yet waiting
        on the user and is not counted, and a turn can reach a gate while the drain waits on it; either
        can still leave the save waiting on an answer that queues behind it, which a page reload breaks.
        Letting a save apply without draining turns at all is the real fix, filed as saxman/kokua#61.
        """
        self._refuse_while_pending()
        waiting = self._human.waiting_conversations()
        if waiting:
            raise DecisionWaiting([self._conversation_title(conversation) for conversation in waiting])
        await self._settings.apply_and_persist(incoming)

    def list_tasks(self) -> list[dict]:
        """The scheduled tasks as fields, for a front end that renders its own task rows."""
        return self._tasks.list()

    async def list_collections(self) -> list[dict]:
        """Every document collection as fields, Kokua's own first, for a front end that renders its own rows.

        Answers "what can the assistant read?", so ``held`` and ``writable`` are the entry agent's actual
        reach (:func:`~kokua.core.agents.collections_held`), not what ``[[documents.collection]]`` declares.
        Counted in a worker thread, since it walks every folder. ``error`` is ``"missing"`` or
        ``"unlistable"``, and the counts are None exactly when it is set.
        """
        return await asyncio.to_thread(self._collection_records)

    def _collection_records(self) -> list[dict]:
        from kokua.core.agents import collections_held

        config = self._config
        held = collections_held(config, self._state.registry, config.entry_agent)
        # Shared stores only if a documents toolset already built them, never built here: building one creates
        # its folder, which would turn a collection deleted since startup into an empty one.
        shared = self._state.built_document_stores or {}
        folders = [(BUILTIN_COLLECTION, config.documents_path, "")]
        folders += [(entry.name, entry.path, entry.description or "") for entry in config.document_collections]
        return [
            {
                "name": name,
                "description": description,
                "path": str(path),
                "builtin": name == BUILTIN_COLLECTION,
                "held": name in held,
                "writable": held.get(name, False),
                **_folder_counts(path, shared.get(name), missing_is_empty=name == BUILTIN_COLLECTION),
            }
            for name, path, description in folders
        ]

    def task_action(self, action: str, name: str) -> None:
        """Run one task lifecycle action on behalf of a front end.

        The action name reaches this from a front end, so it is looked up in a table rather than
        dispatched on the string. Raises ``ValueError`` for anything not in it, and ``TaskError`` for a
        name that does not resolve. Nothing is returned: a front end shows the refreshed task list,
        not a sentence, and the sentences the tools return are written for a model.

        ``run`` raises ``LifecyclePending`` while a reload or restart waits: the firing it starts would
        queue behind the drain and be cancelled with the assistant, a run the user asked for and never
        got. The other actions touch no turn and stay available.
        """
        if action == "run":
            self._refuse_while_pending()
        actions: dict[str, Callable[[], object]] = {
            "enable": lambda: self._tasks.set_enabled(name, True),
            "disable": lambda: self._tasks.set_enabled(name, False),
            "run": lambda: self._tasks.run_now(name),
            "stop": lambda: self._tasks.stop(name),
            "delete": lambda: self._tasks.cancel(name),
        }
        run = actions.get(action)
        if run is None:
            raise ValueError(f"unknown task action {action!r}")
        run()

    async def _maybe_push_conversations(self) -> None:
        """If the channel supports it, send a refreshed conversation list (e.g. after a new title)."""
        await self._ui.push_conversations(self.list_conversations())

    def _spawn_title(self, conversation_id: str) -> None:
        """Start writing a generated title for a conversation that just derived a placeholder one.

        In the background, deliberately: the reply is what the user is waiting for, and a title is
        worth neither a round-trip added to the end of their first turn nor a failure they have to
        read about. It runs outside the turn's gate hold (a separate task), which is what lets
        `ConversationBook.retitle` take that conversation's slot for the write.

        `[assistant] generate_titles` is read here rather than held anywhere, which is what makes it
        hot: the next conversation asks again.
        """
        if not self._config.generate_titles:
            return
        self._track_title(self._write_title(conversation_id))

    def _track_title(self, coroutine) -> None:
        """Run background work nobody awaits (a title writer, a rewrite) in a task shutdown can cancel.

        The set is what keeps the task from being garbage collected mid-flight and what shutdown
        cancels rather than awaits (see `run`), so every such task goes through here. The name predates
        the non-title work that now shares it.
        """
        task = asyncio.create_task(coroutine)
        self._title_tasks.add(task)
        task.add_done_callback(self._title_tasks.discard)

    async def _write_title(self, conversation_id: str) -> None:
        """Ask the model for a title for `conversation_id` and, if it answers, show it.

        Nothing awaits this, so nothing escapes it: an error here would surface only as an unretrieved
        exception on the event loop, which is the rule invariant 6 in `core/turns.py` states for the
        other work no user is waiting on. `titles.summarize_title` already handles its own failures;
        what this catches is everything around it, including a `model_for` that resolves to nothing on
        a machine with no model configured.
        """
        try:
            session = self._book.get(conversation_id)
            placeholder = session.metadata.get("title") or ""
            opening = first_user_text(session.messages)
            if not placeholder or not opening:
                return
            title = await titles.summarize_title(self._config.model_for(self._config.entry_agent), opening)
            if title and title != placeholder:
                if await self._book.retitle(conversation_id, title, replacing=placeholder):
                    await self._maybe_push_conversations()
        except Exception:
            logger.warning(
                "Could not title a conversation; keeping the one derived from its first message", exc_info=True
            )

    async def _rewrite_title(self, conversation_id: str) -> None:
        """Ask the model to retitle `conversation_id` from its whole transcript, and show the answer.

        Catches everything for the reason `_write_title` does: nothing awaits this either. The
        conversation that no longer exists needs no branch of its own, because `ConversationBook.get`
        answers a missing key with an empty session, which condenses to an empty transcript, which
        `titles.summarize_conversation_title` declines without a model call.

        The sidebar goes out however this ends, which is the one thing that differs from `_write_title`
        and the reason for the nested `finally`. A generated title nobody asked for can decline in
        silence; this one was asked for by a button, and the page holds that button disabled until a
        conversation list arrives. A model that declined has to be as visible as one that answered, or
        the control never comes back.
        """
        try:
            try:
                session = self._book.get(conversation_id)
                current = session.metadata.get("title") or ""
                transcript = titles.condense_transcript(session.messages)
                title = await titles.summarize_conversation_title(
                    self._config.model_for(self._config.entry_agent), transcript
                )
                if title and title != current:
                    await self._book.retitle(conversation_id, title, replacing=current)
            finally:
                await self._maybe_push_conversations()
        except Exception:
            logger.warning("Could not rewrite a conversation's title; keeping the current one", exc_info=True)

    async def request_lifecycle(
        self,
        action: Action,
        *,
        source: Literal["tool", "command"],
        conversation_id: Optional[str],
        force: bool = False,
    ) -> Answer:
        """Schedule a reload or restart for once every turn in flight has finished, and return at once.

        ``Scheduled.waiting`` leaves out the asking conversation only when ``source`` is ``"tool"``.

        Returning at once is what lets the lifecycle tool call this from inside its own turn. The wait is
        an exclusive gate hold, and a turn holds a reader for its whole length, so taking the hold here
        would wait on the very turn awaiting it (invariant 1 in ``core/turns.py``). It is taken instead by
        :meth:`_carry_out`, a task outside every turn, which is invariant 11.

        Checked before anything is held: config.toml is validated now (unless ``force``) so a broken file
        is refused while the asker can still be told why, and validated again when the drain finishes,
        because the file can change during the wait. No ``await`` comes between the pending check and
        setting ``_pending``, so two requests cannot both pass it.
        """
        host = self._lifecycle
        if host is None or action not in host.supports:
            return Unsupported(action)
        if self._pending is not None:
            return AlreadyPending(self._pending.action)
        report = ChangeReport(computed=False)
        if not force:
            prepared = self._prepare()
            if prepared.errors:
                return Refused(prepared.errors)
            report = prepared.report
        request = Request(action=action, source=source, conversation_id=conversation_id, force=force, report=report)
        host.hold(request)
        self._pending = request
        self._carry_out_task = asyncio.create_task(self._carry_out(request))
        # A tool's own turn is waited on by design, so naming it says nothing. A typed command names every
        # conversation with a turn in flight, the one in view included.
        waiting = tuple(cid for cid in self._tracker.live_conversations() if source != "tool" or cid != conversation_id)
        return Scheduled(report=report, waiting=waiting)

    @property
    def ending(self) -> bool:
        """Whether a reload or restart has drained the turns and this assistant is tearing down for it.

        Set before the serve loop is cancelled and never cleared, so it covers the whole teardown, the
        closing of the store included. A front end that hands this assistant work on a path of its own
        (the web page's controls) reads it to stop doing so, since that work would meet what is closing.
        """
        return self._ending

    def withdraw_lifecycle(self) -> bool:
        """Call off the pending reload or restart and let turns start again. Returns whether one was called off.

        ``False`` once the drain has finished, as well as when nothing is pending: by then the serve loop
        is ending and the front end is about to carry the request out.
        """
        if self._pending is None or self._ending:
            return False
        # Waiting on the gate, so cancelling it withdraws the writer and lets queued turns through.
        self._carry_out_task.cancel()
        self._pending = None
        self._lifecycle.withdraw()
        return True

    def _refuse_while_pending(self) -> None:
        """Raise ``LifecyclePending`` while a reload or restart waits; the front-end operations' shared guard.

        Each operation calling this takes the turn gate, a conversation's reader or the exclusive hold,
        and writer preference queues either behind the drain. The web front end awaits these on the one
        task reading its socket, so a queued one would leave every frame behind it unread, an approval
        reply included, and a drain waiting on a turn that waits on that approval would never finish.
        Refusing at once keeps the socket read (invariant 11).
        """
        if self._pending is not None:
            raise LifecyclePending(self._pending.action)

    def _prepare(self) -> Prepared:
        """Check config.toml as it is now against the toolsets this process started with."""
        return prepare(
            self._config,
            self._resolve,
            startup_text=self._startup_text,
            process_text=self._process_text,
            flag_keys=self._flag_keys,
            # Pinned by `discover_toolsets`, cached for the process, so these are the names it started with.
            pinned_toolsets=pinned_toolset_names(),
        )

    async def _carry_out(self, request: Request) -> None:
        """Wait for every turn to finish, check config.toml again, then end the serve loop or stand down.

        The exclusive hold is the wait: it is granted once the reader count reaches zero, which includes
        the turn that asked, so that turn's reply is saved first. Writer preference keeps any turn queued
        behind it (a scheduled firing) from starting meanwhile.

        On success the scheduler is stopped and the serve loop's task cancelled, so `run` returns through
        its usual teardown and the front end carries the request out. The hold is kept
        until that teardown cancels this task, so a firing queued on the gate is cancelled with the
        scheduler rather than let through onto an assistant being torn down.

        On failure the assistant keeps serving the config it has, and says why. The record's text is
        the check's errors as they are; the asker was already told the request was scheduled, so this
        is the one place the failure can be reported.
        """
        async with self._gate.exclusive():
            if request.force:
                errors: tuple[str, ...] = ()
            else:
                try:
                    errors = self._prepare().errors
                except Exception as error:
                    # `prepare` reports a config fault as an error rather than raising, so this is a bug;
                    # standing down keeps it from leaving every message refused for the life of the process.
                    logger.exception("The config check before a %s raised", request.action)
                    errors = (str(error) or type(error).__name__,)
            if not errors:
                self._ending = True
                # Stopped here as well as by the serve loop's `finally`, which never runs for a serve task
                # cancelled before its first step; `run` cancels one created after this point itself.
                self._scheduler.stop()
                if self._serve_task is not None:
                    self._serve_task.cancel()
                await asyncio.Event().wait()  # never set: `run`'s teardown cancels this task
            # Only a failed check reaches here.
            self._pending = None
            try:
                self._lifecycle.withdraw()
            except Exception:
                logger.warning("The front end could not withdraw a failed %s.", request.action, exc_info=True)
            text = lifecycle_commands.failure_text(errors)
            if request.conversation_id is not None:
                try:
                    self._book.record_lifecycle(request.conversation_id, text)
                except Exception:
                    logger.warning("Could not record a failed %s.", request.action, exc_info=True)
        logger.warning("A %s was called off, config.toml no longer loads: %s", request.action, text)
        try:
            await self._ui.alert(text, conversation_id=request.conversation_id)
        except Exception:
            logger.warning("Could not raise the failed-%s notice.", request.action, exc_info=True)

    async def _end_carry_out(self) -> None:
        """Cancel the carry-out task, whether it holds the gate or is still waiting for it, and let it settle.

        Still waiting means the channel closed on its own during the drain (a web page disconnecting).
        The request stays held by the front end, which carries it out once this teardown finishes.
        A no-op once the task has ended, so `run`'s teardown can call it at both of the points it needs.
        """
        task = self._carry_out_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def run(self) -> None:
        """Serve the channel and run the scheduler concurrently until the channel closes.

        Or until a reload or restart has drained the turns and cancelled the serve loop (see
        :meth:`_carry_out`). A child task cancelled from outside the group does not cancel a
        ``TaskGroup``, so that ending returns from here normally, through the same teardown.
        """
        await self.start()  # a no-op when the front end already paid for it
        try:
            async with asyncio.TaskGroup() as tg:
                self._serve_task = tg.create_task(self._serve_channel())
                if self._ending:  # carried out while `start` was still running, before the loop existed
                    self._serve_task.cancel()
                tg.create_task(self._scheduler.run())
        finally:
            # A request still waiting on the gate (the channel closed during the drain) stops waiting
            # before the turns it waits on are cancelled below; otherwise it would take the hold as they
            # end and run its check against a store being closed. The front end still holds it.
            if not self._ending:
                await self._end_carry_out()
            # Cancel every turn still running at shutdown and let the cancellations settle (each turn
            # persists its partial state on stop), so no task is left pending. Read from `live()`, not
            # from the per-conversation entries: a turn submitted while another was running on its
            # conversation holds no entry, and one left running here is cancelled by the event loop
            # after the `close()` below, part way through the record it makes on its way down.
            # Openings first: one still to run would submit a turn after the list below was read, which
            # would then outlive the store (invariant 7 in `core/turns.py`). `_closing` is set before they
            # are cancelled, because a turn still running can finish while that cancellation settles, and
            # it would otherwise start an opening nothing here cancels; `_handle` drops it instead.
            self._closing = True
            for task in list(self._opening_tasks):
                task.cancel()
            if self._opening_tasks:
                await asyncio.gather(*list(self._opening_tasks), return_exceptions=True)
            turns = self._tracker.live()
            for handle in turns:
                handle.cancel()
            if turns:
                await asyncio.gather(*(handle.task for handle in turns), return_exceptions=True)
            # Titles go the same way, and are cancelled rather than awaited: a title is disposable and
            # the call behind it is a model request, so waiting one out would let an unresponsive
            # endpoint hold up the whole shutdown. What must not happen is the task outliving the
            # store it writes to. After the turns, not before: a cancelled turn still persists on its
            # way down, so it can spawn a title task from inside the drain above.
            for task in list(self._title_tasks):
                task.cancel()
            if self._title_tasks:
                await asyncio.gather(*list(self._title_tasks), return_exceptions=True)
            await self.aclose()
            # A carried-out request's hold is released last, once nothing queued on the gate (a firing,
            # a title write, a follow-up turn) is left to be let through (invariant 11).
            await self._end_carry_out()

    async def aclose(self) -> None:
        """Release what this assistant opened: its MCP connections, its toolsets' stores, and the session store.

        The release half of :meth:`run`'s teardown, which calls it, and public so a front end can release
        an assistant that never ran: one whose :meth:`start` failed holds an open session store, and
        whatever MCP servers it reached first, and a front end falling back to another config would
        otherwise open a second handle on the same sessions file beside it. Safe on an assistant that was
        created but never started, and safe to call twice. Alerts and other frames still waiting to be sent
        are cancelled first, as the teardown always did, since one must not outlive what it reports on.
        """
        if self._closed:
            return
        self._closed = True
        await self._cancel_frames()
        for conn in self._mcp_servers:
            try:
                await conn.client.aclose()
            except Exception:
                logger.debug("Error closing MCP client", exc_info=True)
        if self._state is not None:
            await self._state.aclose()
        self._store.close()

    async def _serve_channel(self) -> None:
        # Once, at entry: only a first start (or one retried after a failed first start) opens on a
        # conversation holding a note and nothing else, and the moment the user writes in, it is spent.
        session = self._book.session
        if "welcome" in session.metadata and not session.messages:
            await self._ui.offer_welcome(session.metadata["welcome"])
        # The web front end builds an assistant per connection, so a page reload is a start too, and it lands
        # on the newest conversation with no select: an opening still owed there would never run. The repaint
        # is what puts the opening's user bubble on a page that drew its history before this loop began.
        if self._start_opening(self._active_id):
            await self._ui.show_history(*self.history_view())
            await self._ui.show_working(self.turn_elapsed(self._active_id))
        try:
            async for msg in self._ui.receive():
                raw = msg.text or ""
                text = raw.strip().lower()
                if text == "/stop":
                    # While a reload or restart waits, every turn in flight is what it is waiting on, so a
                    # stop reaches all of them rather than only the viewed conversation's.
                    if self._pending is not None:
                        self._stop_waited_turns()
                    else:
                        self._stop_active_turn()
                    continue
                # /diag reports live state (and the wedged turn's async stack) without touching the
                # turn gate, so it still answers when a hung turn is holding it. Handled here, like /stop.
                if text == "/diag":
                    await self._ui.send(self._diag_report())
                    continue
                word, argument = _slash_command(raw)
                # Above the pending-answer check, as `/stop` is: `/reload cancel` is how a pending request is
                # called off, and typing `/reload` again is answered with what is already pending.
                if word in lifecycle_commands.COMMANDS:
                    await self._run_lifecycle_command(word, argument)
                    continue
                # The conversation commands sit above the pending-answer check for the reason `/stop`
                # does: someone who types `/new` while a question is on screen is asking to leave that
                # question behind, and switching takes it down (`HumanGate.leave`) exactly as the
                # web UI's sidebar does. These three words are reserved from a workflow
                # for the same reason `/stop` is (`core/agents.py`'s `RESERVED_COMMANDS`).
                if word in conversation_commands.COMMANDS:
                    await self._run_conversation_command(word, argument)
                    continue
                # While an approval or a workflow decision is outstanding, the next message is its
                # answer, not a new turn. (A `/stop` above still takes priority, cancelling the waiting
                # turn.) A web button's reply names the approval it answers; a typed one does not.
                if self._human.resolve_reply(raw, text, approval_id=msg.metadata.get("approval")):
                    continue
                # Below the reply check, since a turn being waited on may itself be waiting on an approval,
                # and above every branch that starts a turn or joins one (a workflow, a plain turn, a
                # message for the running turn): a turn started now would extend a wait that has no
                # timeout, and a message queued now would be lost to a restart (invariant 11).
                if self._pending is not None:
                    await self._ui.send(lifecycle_commands.pending_reply(self._pending.action))
                    continue
                # A workflow command runs this one turn through that workflow (the web UI's Plan
                # toggle sends "/plan <task>", which is exactly this path). Any other message runs a
                # plain turn. Which commands exist follows from what the entry agent declares, so a
                # capability the config did not grant has no command here.
                workflow = None
                if word:
                    candidate = self._workflows.get(word)
                    if candidate is not None:
                        task = argument
                        if not task:
                            await self._ui.send(f"Usage: {candidate.usage}")
                            continue
                        msg = replace(msg, text=task)
                        workflow = candidate
                    elif word in self._undeclared_workflow_commands:
                        # An installed toolset offers /word, just not to this entry agent -- e.g. a
                        # config that predates naming "planning" in [agents.<entry>.tools].available. Answered
                        # here instead of falling through to a plain turn, which would otherwise run
                        # the model on the literal "/word <task>" string and persist that into history.
                        # Deliberately narrow to a word some installed workflow actually offers: a
                        # "/"-word nothing offers still falls through below, since a bare first-word
                        # heuristic would also swallow an ordinary message that starts with a path, like
                        # "/usr/local/bin is missing".
                        toolset_name = self._undeclared_workflow_commands[word]
                        await self._ui.send(
                            f"The {toolset_name!r} toolset offers /{word}, but no agent declares it. "
                            f"Add {toolset_name!r} to [agents.{self._config.entry_agent}.tools].available in "
                            "your config.toml."
                        )
                        continue
                # Attached documents become part of the message's text here, once a workflow has taken
                # its command word off it and before anything else reads it, so a workflow turn and a
                # plain one see the same words and the turn's review context can describe them.
                documents = (msg.metadata or {}).get("documents")
                if documents:
                    msg = replace(msg, text=attachments.compose(msg.text or "", documents))
                # A plain message typed while this conversation's turn is running joins that turn
                # instead of queuing behind it on the gate. Below every branch above, so nothing they
                # could have answered changes: /stop still cancels, the conversation commands still
                # switch, and a pending approval or decision still consumes the reply. A workflow
                # command still starts a workflow turn, which queues as it always has.
                if workflow is None and self._offer_message(msg, self._active_id):
                    # Reported here rather than inside `_offer_message`, which stays a decision and
                    # nothing else. A front end that drew this message is now waiting to hear which
                    # fate it met, and a message joining a running turn normally produces no turn of
                    # its own, so without this nothing would name it. The exception is a message this
                    # turn accepts and never reads, which `TurnRunner._resubmit_messages` runs as a
                    # follow-up turn carrying the same token (see `ChannelUI.message_taken`).
                    await self._ui.message_taken(msg.text or "", token=(msg.metadata or {}).get("token"))
                    continue
                # The target conversation is captured now, at submit time, so the turn persists to it
                # even if the user switches _active_id away before the turn finishes.
                self._submit_turn(msg, self._active_id, workflow)
        finally:
            self._scheduler.stop()  # channel closed -> stop the scheduler so run() returns

    def _submit_turn(self, msg: ChannelMessage, conversation_id: str, workflow=None) -> None:
        """Start a reactive turn as a background task and track it.

        Background, so the serve loop keeps reading and a `/stop` can arrive mid-turn. The gate still
        serializes same-conversation turns (a proactive turn on this conversation can't interleave);
        different conversations' turns don't block each other. Tracked, so `/stop`, the page's spinner,
        and a destructive edit's refusal all see it. The one route a reactive turn starts by, shared by a
        typed message and a retried one, so the two cannot differ in how they are tracked or stopped.
        """
        tid = self._turn_seq
        self._turn_seq += 1
        preview = (msg.text or "").strip()[:120]
        logger.info("turn %d submitted for %s: %r", tid, conversation_id, preview)
        handle = RunHandle.start(self._handle(msg, conversation_id=conversation_id, workflow=workflow, tid=tid))
        self._tracker.add(conversation_id, TurnInfo(handle=handle, started=time.monotonic(), preview=preview))
        handle.task.add_done_callback(lambda _t, cid=conversation_id, h=handle: self._tracker.remove_if(cid, h))

    def _offer_message(self, msg: ChannelMessage, conversation_id: str) -> bool:
        """Hand this message to a turn already running on ``conversation_id``, if one will take it.

        ``False`` means it should run as an ordinary turn: no turn is in flight, its bus has
        already closed, or the message carries an image or a document, neither of which has a defined
        place inside a loop, so it goes down the path that has always handled an image. Blank text is refused for a smaller
        reason: AIMU discards whitespace at the drain, so accepting it would be accepted, never
        delivered, handed back by ``close``, and then run as an empty follow-up turn.

        The ``bus is None`` check is load-bearing rather than defensive. A burst the channel
        delivers in one loop step adds both turns' tracker entries before either turn's body runs,
        so a live entry whose bus has not been published yet is reachable from here. So does a
        message typed just after a retry, whose turn ``retry_turn`` submits from a front end's control
        task rather than from this loop.
        """
        if msg.images or (msg.metadata or {}).get("documents") or not (msg.text or "").strip():
            return False
        info = self._tracker.get(conversation_id)
        if info is None or info.bus is None or info.handle.done:
            return False
        # The front end's own id for the bubble it drew rides along, so a message this turn accepts and
        # never reads can still be named by the follow-up turn it becomes (see `Message`). Sent from
        # the user to every reader on the bus, since a channel has no way yet to address a single run.
        return info.bus.send(msg.text or "", sender=USER, to=EVERYONE, token=(msg.metadata or {}).get("token"))

    async def _run_lifecycle_command(self, word: str, argument: str) -> None:
        """Run `/reload`, `/restart`, or either one's `cancel`, and report the outcome on the channel.

        Always available, independent of any declared toolset (see ``core/lifecycle_commands.py``). The
        request names the viewed conversation, so the outcome of a restart lands where the user typed it.
        """
        parsed = lifecycle_commands.parse(word, argument)
        if parsed is None:
            await self._ui.send(lifecycle_commands.USAGE)
            return
        action, mode = parsed
        if mode == "cancel":
            pending = self._pending
            if self.withdraw_lifecycle():
                await self._ui.send(lifecycle_commands.called_off(pending.action))
            else:
                await self._ui.send(lifecycle_commands.nothing_to_cancel(action))
            return
        answer = await self.request_lifecycle(
            action, source="command", conversation_id=self._active_id, force=mode == "force"
        )
        if isinstance(answer, Scheduled):
            await self._ui.send(lifecycle_commands.scheduled(action, answer, force=mode == "force"))
        else:
            await self._ui.send(lifecycle_commands.describe(answer))

    async def _run_conversation_command(self, word: str, argument: str) -> None:
        """Run `/new`, `/conversations`, or `/switch`, and report what happened on the channel.

        Here rather than in `channels/cli.py` because a conversation is a core concept and a channel
        has no route to the book that owns one; the terminal is only where the missing command was
        noticed. Every channel carrying typed text therefore gets all three, and one that draws a whole
        conversation at a time is repainted through `ChannelUI.show_history` so a command typed at its
        composer leaves it showing what the core switched to.

        Nothing here cancels a turn. Switching backgrounds one instead (see `ConversationBook.create`
        and `select`), which is what `_report_switch` explains when the conversation being left has one
        still running.
        """
        if word == conversation_commands.LIST:
            await self._ui.send(conversation_commands.conversation_list(self.list_conversations()))
            return

        leaving = self._active_id
        if word == conversation_commands.NEW:
            # A build failure is caught rather than allowed out: this runs on the task reading the
            # channel, so an escaping error would end the serve loop and take the session with it. The
            # active pointer has already reverted by then (`ConversationBook._activate`).
            try:
                await self.new_conversation()
            except ModelClientError:
                logger.warning("Could not build the agent for a new conversation", exc_info=True)
                await self._ui.send("Sorry, that conversation could not be created.")
                return
            await self._report_switch(conversation_commands.started_new(self._active_id), leaving)
            return

        if not argument:
            await self._ui.send(conversation_commands.SWITCH_USAGE)
            return
        session = self._book.resolve(argument)
        if session is None:
            await self._ui.send(conversation_commands.no_such_conversation(argument, self._book.matching_ids(argument)))
            return
        title = self._conversation_title(session.key)
        if session.key == leaving:
            await self._ui.send(conversation_commands.already_here(title, session.key))
            return
        try:
            await self.select_conversation(session.key)
        except ModelClientError:
            logger.warning("Could not build the agent for a conversation switch", exc_info=True)
            await self._ui.send("Sorry, that conversation could not be opened.")
            return
        await self._report_switch(conversation_commands.switched(title, session.key), leaving)

    def _conversation_title(self, conversation_id: str) -> str:
        """A conversation's title as a user sees it, placeholder included."""
        return self._book.get(conversation_id).metadata.get("title") or UNTITLED

    def _title_if_known(self, conversation_id: Optional[str]) -> Optional[str]:
        """:meth:`_conversation_title`, or None for no conversation or one no longer stored, for the gate's
        off-screen cards, which fall back to wording that names no conversation."""
        if conversation_id is None or not self._book.exists(conversation_id):
            return None
        return self._conversation_title(conversation_id)

    async def _report_switch(self, headline: str, leaving: str) -> None:
        """Announce a conversation change, say what became of any turn left running, and repaint.

        One list read serves all three: the notice needs to know whether the conversation being left
        has a turn in flight, and the sidebar needs the same list with its active marker moved.

        The three frames mirror what a front end sends itself when its own controls move the view
        (`frontends/web.py`'s `_sync_view`), because a switch the core made is one the front end did not
        initiate. The working indicator is not optional among them: `show_history` clears it as it
        repaints, so leaving it out would have a typed `/switch` into a conversation with a live turn
        report it as idle. That repaint is also why the notice is sent where it is, in the middle, and
        why the waiting prompts are asked last (:meth:`show_waiting_prompts`), as `_sync_view` asks
        them: a prompt sent before the history frame is wiped by it.
        """
        items = self.list_conversations()
        left = next((item for item in items if item["id"] == leaving), None)
        if left is not None and left["running"]:
            headline += conversation_commands.left_running(
                self._conversation_title(leaving), leaving, muted=self._ui.mutes_background_turns
            )
        await self._ui.push_conversations(items)
        # Read together, with no await between, so the id passed on below names the history sent.
        repainted, history = self._active_id, self.history_view()
        await self._ui.show_history(*history)
        # The notice goes between the two, and the order is load-bearing at both ends. A page replaces
        # its whole transcript on a history frame, so a notice sent before it is wiped unseen, taking
        # with it the warning that the left turn's gated calls will wait; and a page treats an ordinary
        # message as the end of a turn and clears the working indicator, so the notice has to precede
        # the frame that re-lights it. A channel that prints as it goes has neither behavior and reads
        # the same in any order.
        await self._ui.send(headline)
        await self._ui.show_working(self.turn_elapsed(repainted))
        await self.show_waiting_prompts(repainted)

    def _stop_active_turn(self) -> None:
        """Cancel the viewed conversation's tracked turn (if any); the /stop branch's helper."""
        self._cancel_turn(self._active_id)

    def _stop_waited_turns(self) -> None:
        """Cancel every turn still running, displaced ones included; the /stop branch's helper while a
        reload or restart drains. Each cancelled turn saves its partial state, which is what lets the
        drain finish."""
        for handle in self._tracker.live():
            handle.cancel()

    def _gate_for(self, agent_name: str) -> Callable:
        """The approval hook for one agent: the shared gate with that agent's name bound in.

        A partial rather than a closure so the binding is visible on the object (``.args``), and so
        every agent, delegated or composed, reaches the same ``HumanGate.approve`` and differs only in
        whose policy it is judged by.
        """
        return functools.partial(self._human.approve, agent_name)

    def _toolset_of(self, agent_name: Optional[str], tool: str) -> Optional[str]:
        """Which toolset gave ``agent_name`` the tool called ``tool``; see ``core.agents.toolset_of``.

        ``None`` before ``create`` has built the live state, which no tool call can precede.
        """
        # Imported here, not at module level: see the comment on the import in `create`.
        from kokua.core.agents import toolset_of

        return toolset_of(self._state, agent_name, tool) if self._state is not None else None

    def _frame_soon(self, send: Callable[[], Awaitable[None]], description: str) -> None:
        """Run ``send()`` on the channel's loop from synchronous code on any thread, doing nothing until
        ``start`` has captured the loop.

        Dropping the frame before ``start`` is deliberate: every caller reports on something the serve
        path does, so a caller outside it has nobody to tell.
        """
        loop = self._loop
        if loop is None:
            return

        def schedule() -> None:
            task = loop.create_task(send())
            self._frame_tasks.add(task)
            task.add_done_callback(self._frame_tasks.discard)

        try:
            loop.call_soon_threadsafe(schedule)
        except RuntimeError:
            # The loop has closed (shutdown). Raising would replace whatever the caller was doing with an
            # error about a frame nobody can see, such as a group build's error in the text the model reads.
            logger.debug("Dropping %s, the event loop is closed", description)

    def _alert_soon(self, text: str) -> None:
        """Raise ``text`` as an alert from any thread.

        A deferred toolset builds in a worker thread, where ``ChannelUI.alert`` (a coroutine) cannot be
        awaited, so the call is handed to the loop that owns the channel.
        """
        self._frame_soon(lambda: self._ui.alert(text), f"alert: {text}")

    def _push_tasks_soon(self) -> None:
        """Redraw the task list after a task write, which ``TaskService`` makes from synchronous code."""
        self._frame_soon(self._push_tasks, "task list")

    async def _push_tasks(self) -> None:
        # Read when the frame is sent, not when the write announced itself, so writes landing together
        # each push the list as it stands rather than a list a later write has already changed.
        try:
            items = self.list_tasks()
        except Exception:
            # An unreadable hand-edit raises rather than reading as "no tasks"; sending nothing leaves the
            # last list on screen instead of one that looks like every task was cancelled.
            logger.warning("Could not list tasks for the task list", exc_info=True)
            return
        await self._ui.push_tasks(items)

    def _push_collections_soon(self) -> None:
        """Redraw the collection list after an add the model made mid-chat, outside the page's own controls."""
        self._frame_soon(self._push_collections, "collection list")

    async def _push_collections(self) -> None:
        try:
            items = await self.list_collections()
        except Exception:
            # Leaves the last list on screen, with its refresh button, rather than ending the frame task loudly.
            logger.warning("Could not list document collections for the collection list", exc_info=True)
            return
        await self._ui.push_collections(items)

    async def _cancel_frames(self) -> None:
        """Cancel frames still waiting to be sent: one must not outlive the channel it would write to."""
        for task in list(self._frame_tasks):
            task.cancel()
        if self._frame_tasks:
            await asyncio.gather(*list(self._frame_tasks), return_exceptions=True)

    def _on_toolset_built(self, toolset: str, tool_names: frozenset[str]) -> None:
        """Resolve the approval entries waiting on ``toolset``, now that it has built its tools.

        Called from ``build_tools`` before the tools reach any agent, so a gate holds from the first
        moment a tool can be called, whoever built it. A no-op until ``start`` has resolved the policies:
        every build before that is a startup build, and the startup resolution covers it. A deferred
        build runs in a worker thread, so the swap is under a lock that also covers the read: two
        builds finishing together each resolve against the other's result instead of overwriting it.
        """
        with self._policies_lock:
            current = self._human.policies
            if current is None:
                return
            updated = current.with_built(toolset, tool_names)
            # Both are computed before either is assigned, so a build the floor refuses leaves the old
            # policies and the old auto-approval state exactly as they were.
            auto = self._human.auto_approval
            updated_auto = auto.with_built(updated, toolset, tool_names) if auto is not None else None
            self._human.policies = updated
            self._human.auto_approval = updated_auto

    async def _handle(
        self, msg: ChannelMessage, *, conversation_id: str, workflow=None, tid: Optional[int] = None
    ) -> None:
        """Run a submitted turn, then act on a conversation it asked to open (`schedule_opening`).

        The opening is never carried out inside the calling turn's gate hold: ``reactive`` has released
        the hold before it returns, and its follow-up turn (invariant 9) has taken and released its own.
        It is handed to a task of its own rather than awaited here, because a task started now runs
        once this one is done, so the calling turn is no longer reported as running when the view
        moves (see `_open_pending`). A turn that failed, was stopped, or raised opens nothing: the user
        asked for the opening as part of a turn that did not happen.
        """
        slot = _OpeningSlot(conversation_id)
        slot_token = _opening_slot.set(slot)
        try:
            succeeded = await self._turns.reactive(msg, conversation_id=conversation_id, workflow=workflow, tid=tid)
        finally:
            _opening_slot.reset(slot_token)
        if slot.opening is None:
            return
        if not succeeded:
            logger.info("Discarded the opening of %r: the turn that asked for it did not finish.", slot.opening.title)
            return
        if self._closing:
            logger.info("Discarded the opening of %r: the assistant is shutting down.", slot.opening.title)
            return
        self._track_opening(self._open_pending(conversation_id, slot.opening))

    def _diag_report(self) -> str:
        return diag_report(
            self._tracker,
            self._gate,
            config=self._config,
            models=self.current_models(),
            pending_approvals=self._human.approval.count,
            pending_decision=self._human.decision.pending,
        )

    async def _proactive(
        self,
        prompt: str,
        *,
        task_name: Optional[str] = None,
        task_id: Optional[str] = None,
        max_conversations: int = 0,
    ) -> None:
        # Refused before `proactive` resolves a target, which would mint a conversation for a run that the
        # drain then cancels at teardown (invariant 11 in `core/turns.py`).
        if self._pending is not None:
            logger.info("Skipped a scheduled firing: a %s is pending.", self._pending.action)
            await self._report_skipped_firing(self._pending.action, task_name, task_id)
            return
        try:
            await self._turns.proactive(
                prompt, task_name=task_name, task_id=task_id, max_conversations=max_conversations
            )
        except asyncio.CancelledError:
            # A firing already queued on the gate when the request arrived, cancelled at teardown with the
            # scheduler. A firing that was running when the request arrived was waited on, not cancelled.
            if self._pending is not None:
                await self._report_skipped_firing(self._pending.action, task_name, task_id)
            raise

    async def _report_skipped_firing(self, action: Action, task_name: Optional[str], task_id: Optional[str]) -> None:
        """Say that a scheduled task came due during a reload or restart and did not run.

        The scheduler's bookkeeping runs afterward as for any firing, so a one-shot is retired as spent
        although it never ran; this alert is the only sign of that. Grouped by task as every task's alert is.
        Nobody awaits a firing, so a channel that cannot take the alert must not fail the scheduler's job.
        """
        try:
            await self._ui.alert(lifecycle_commands.skipped_firing(action, task_name), group=task_id)
        except Exception:
            logger.warning("Could not raise the skipped-firing notice for %s.", task_name, exc_info=True)
