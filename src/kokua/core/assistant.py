"""The assistant core: wires AIMU primitives into a single-user, always-on assistant.

    Channel.receive()  ->  SkillAgent.run()  ->  Channel.send()
              Scheduler  ->  proactive SkillAgent.run()  ->  Channel.send()
              a TinyDBSessionStore persists conversations across restarts
              author_skill / add_skill_script let the assistant grow its own skills
              memory tools give it persistent facts + documents
              plugin toolsets contribute extra capabilities an agent can declare

`Assistant` is the composition root and the serve loop, and it delegates: conversations to
`ConversationBook`, turns to `TurnRunner`, human decisions to `HumanGate`, runtime settings to
`SettingsApplier`, and the channel to `ChannelUI`. It takes a `Channel`, not a transport, so the CLI and
web front ends (`kokua.cli`, `kokua.frontends`) share it unchanged. Read the turn invariants at the top of
`core/turns.py` before changing anything here that starts, cancels, or waits on a turn.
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
from kokua.config.schema import BUILTIN_COLLECTION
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

    One per `Assistant._handle` call, not per conversation: two turns on one conversation can overlap,
    and a per-conversation slot would let the one finishing first open the other's request early. It is
    reached through the `_opening_slot` contextvar, which the turn's task, its child tasks, and its worker
    threads all copy, so every tool in the turn shares this one mutable object.
    """

    conversation_id: str
    opening: Optional[PendingOpening] = None


_opening_slot: ContextVar[Optional[_OpeningSlot]] = ContextVar("kokua_opening_slot", default=None)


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

    Raised before anything is deleted, since rerunning it as a plain turn would change what was asked.
    ``command`` is the word, so a front end can name it.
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

    Every command the serve loop dispatches reads its argument from here. Do not re-slice `raw` by
    `len(word)`: `split()` skips whitespace after the slash, so "/  plan hello" would yield "an hello".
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

    Counted with ``DocumentStore.listing``, which opens no file; ``index_status`` would build the passage
    index and load the embedding model. So ``unreadable`` counts only files an earlier read found
    unreadable, which is why ``store`` is the shared one when a documents toolset has built it.
    ``missing_is_empty`` is for Kokua's own folder, which its first save creates.

    The folder is opened before the walk because ``os.walk`` skips a folder it cannot open without raising,
    and ``Path.is_dir`` answers False for one behind an unsearchable parent; either would count a locked
    folder as empty or missing. A locked *subfolder* is still skipped in silence, so a count can run low.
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
        # Kokua's own settings plus the installed toolsets'. Shared with the config toolset through LiveState,
        # so a hot `update_config` resolves against the same table `apply_settings` does.
        self._settings_table = build_settings_table()
        # One per assistant (the web front end builds one per connection), shared by every conversation's
        # spawn_subagent; it finds the turn to record into from a contextvar.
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
        # The per-conversation agent cache. Assigned by create(), since its builder binds self._gate_for.
        self._registry: Optional[AgentRegistry] = None
        # Remote MCP connections, from startup and added at runtime, closed on shutdown. Assigned by create().
        self._mcp_servers: list[ServerConnection] = []
        # Every toolset's shared live state. Assigned by create().
        self._state: Optional[LiveState] = None
        self._closed = False
        # Readers-writer: each turn is a reader, serialized per conversation by the registry's lock; a config
        # mutation or a reload is the exclusive writer. A lambda because `self._registry` is assigned later,
        # by create(), before any turn runs.
        self._gate = TurnGate(lambda conversation_id: self._registry.lock(conversation_id))
        # Holds the store, the agent cache, and the active pointer together, so a switch moves all three at once.
        self._book = ConversationBook(store, self._gate, config, on_active_change=self._ui.set_active_conversation)
        # Each reactive turn runs as a background RunHandle so the serve loop can still read a `/stop`. Backs
        # /stop, /diag, the page's spinner, and shutdown cancellation.
        self._tracker = TurnTracker()
        # A sequence id for the turn log lines.
        self._turn_seq: int = 0
        # The workflow commands the entry agent declares, by command word. Built by create().
        self._workflows: dict[str, object] = {}
        # Command words an installed toolset offers that the entry agent does not declare, mapped to the
        # toolset. The serve loop answers these with advice rather than running a plain turn on "/word ...".
        self._undeclared_workflow_commands: dict[str, str] = {}
        # Guards `HumanGate.policies` and `auto_approval`, which a deferred build resolves from a worker thread.
        self._policies_lock = threading.Lock()
        # Tool approvals and workflow decisions, which the serve loop resolves with the user's reply.
        self._human = HumanGate(
            self._ui,
            active_id=lambda: self._book.active_id,
            is_proactive=proactive_turn.get,
            turn_conversation=streaming_conversation.get,
            toolset_of=self._toolset_of,
            title_of=self._title_if_known,
        )
        # Reaches the live state through a callback because create() builds it after this.
        self._settings = SettingsApplier(
            config,
            self._gate,
            table=self._settings_table,
            state=lambda: self._state,
        )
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
        # Background work nobody awaits (title writers, openings, frames), held so a task is not collected
        # before it runs and so shutdown can cancel it: one that outlives `self._store.close()` writes to a
        # closed file (invariant 7 in `core/turns.py`).
        self._title_tasks: set[asyncio.Task] = set()
        self._opening_tasks: set[asyncio.Task] = set()
        # Set by `run`'s teardown before it cancels the openings, never cleared: a turn finishing during that
        # cancellation reads it in `_handle` and opens nothing.
        self._closing = False
        # The loop `start()` ran on, which `_frame_soon` schedules onto from synchronous code.
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._frame_tasks: set[asyncio.Task] = set()
        # Set at the top of `start()`, so a failed start is terminal rather than retried (which would connect
        # every MCP server twice). Both front ends abort on that failure: the user has a config to fix.
        self._started = False
        # What a reload or restart needs (see `lifecycle.prepare`). Assigned by create(); no host means
        # both are unsupported.
        self._lifecycle: Optional[LifecycleHost] = None
        self._resolve: Optional[Callable[[], AssistantConfig]] = None
        self._startup_text = ""
        self._process_text: Optional[str] = None
        self._flag_keys: frozenset[str] = frozenset()
        # The request waiting for the turns in flight to drain, and the task doing the waiting. While
        # `_pending` is set, nothing starts a new turn (invariant 11).
        self._pending: Optional[Request] = None
        self._carry_out_task: Optional[asyncio.Task] = None
        # Set once the drain has finished; the request can no longer be withdrawn.
        self._ending = False
        # Cancelled by a carried-out request to end `run`.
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

        The registry and command map are validated before the session store is opened (which persists an
        empty session), so an unknown toolset, a missing entry agent, a delegation cycle, or a command
        collision fails naming the value before boot writes or connects anything. The remote half (MCP
        servers, the entry agent's model) is :meth:`start`, so a front end can paint a conversation list
        before paying for it.

        ``lifecycle`` is the front end's seam for a reload or restart; without one, both are unsupported.
        A front end supplying it also supplies what checking config.toml takes (see ``lifecycle.prepare``):
        ``resolve``, its path from file to config; ``startup_text``, the file as last read; ``flag_keys``,
        the keys its command-line flags override; and, for one that reloads in place, ``process_text``,
        the file as the process first read it.
        """
        if lifecycle is not None and resolve is None:
            raise ValueError("A lifecycle host needs a resolve callable to check config.toml before acting.")
        # Imported here to break a cycle: kokua.core.agents reaches kokua.core.transcripts through
        # kokua.toolsets.core, and importing that runs kokua/core/__init__, which imports this module.
        from kokua.core.agents import build_command_map, undeclared_workflow_commands, validated_registry

        # Before the registry scans the skills folder, so a first run has the setup skills from its first
        # turn. Called through the module so a test can patch it.
        if not config.sessions_path.exists():
            welcome.install_setup_skills(config)
        registry = validated_registry(config)
        commands = build_command_map(config, registry)
        undeclared_commands = undeclared_workflow_commands(config, registry)

        connections: list[ServerConnection] = []
        oauth = OAuthSettings(
            storage_dir=config.data_dir / "mcp-oauth",
            callback_host=config.mcp_oauth_callback_host,
            callback_port=config.mcp_oauth_callback_port,
        )

        store = TinyDBSessionStore(str(config.sessions_path))

        scheduler = Scheduler()
        # Constructed before the registry, whose builder binds assistant._gate_for.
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

        # Fans an MCP add or remove out to every live conversation's agent. Reads the registry lazily, since
        # it is assigned below and this runs only at runtime or in start()'s reconnect.
        def for_each_agent(apply: Callable[[object], None]) -> None:
            for agent in assistant._registry.live_agents():
                apply(agent)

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
        state.for_each_agent = for_each_agent
        state.toolset_built = assistant._on_toolset_built
        state.alert_soon = assistant._alert_soon
        state.tasks_changed = assistant._push_tasks_soon
        state.collections_changed = assistant._push_collections_soon
        state.request_lifecycle = assistant.request_lifecycle
        state.lifecycle_pending = lambda: assistant._pending is not None
        assistant._state = state
        assistant._tasks = state.tasks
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

        Split from :meth:`create` because this half waits on remote MCP handshakes and model resolution,
        most of startup on a real config, while a front end can already paint a conversation list, a
        history, and settings without an agent (see `docs/explanation/architecture.md`).

        :meth:`run` awaits this before serving. Both front ends also call it explicitly, so a startup
        failure (a bad model string, an unknown toolset) reaches the user as a message, not a traceback.

        ``progress`` hears each :class:`StartupStep` as it begins; one that raises is logged and ignored.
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
            confirm_advice,
            resolve_approval_policies,
            ungated_collection_adds,
            ungated_document_writes,
            ungated_profile_writes,
        )

        config, state = self._config, self._state
        if config.mcp_servers:
            await self._report_startup(progress, StartupStep("connecting", tuple(s.name for s in config.mcp_servers)))
        # Before the first agent is built, because its spawn_subagent snapshots `connections` at build time to
        # give MCP-backed workers their tools. No agent is live yet, so the fan-out does nothing here.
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

        await self._report_startup(progress, StartupStep("building"))
        entry_agent = self._registry.get(self._active_id)
        # Here, because building the entry agent (and its delegation tool) is when every startup tool first
        # exists. Policy entries name toolsets and the gate matches tool names, so no gate can answer until
        # this resolves them (see `HumanGate.policies`).
        with self._policies_lock:
            policies = resolve_approval_policies(config, state, entry_agent)
            # From the same policies, since the reviewer is only asked about calls a policy already stops. In
            # the same lock so a deferred build never sees one assigned without the other.
            self._human.auto_approval = resolve_auto_approval(config, state, entry_agent, policies)
            self._human.policies = policies

        # After every startup build, when `tools_by_toolset` is complete. Each notice is guarded because
        # `_started` is already set: a channel that raises must not leave the tasks below unarmed with no
        # way to retry `start`.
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

        # Guarded per notice, as above. The lines to add are spelled out because only an edit fixes this.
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
            advice = confirm_advice(ungated.source, PROFILE_WRITE_ENTRY, on_code_default=ungated.on_code_default)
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
                    + confirm_advice(ungated.source, COLLECTION_ADD_ENTRY, on_code_default=ungated.on_code_default)
                )
            except Exception:
                logger.warning("Could not raise the ungated-collection-adds notice for %s.", ungated, exc_info=True)

        state.tasks.arm_all()
        await self._deliver_lifecycle_note()

    async def _deliver_lifecycle_note(self) -> None:
        """Tell the user, once, about the reload or restart that built this assistant.

        Last in :meth:`start`, once nothing left can fail, so an assistant whose start fails does not consume
        a note saying the new config loaded (a front end falling back to the old config reports that itself).
        On the web it also lands after the history is painted, which would wipe a message sent before it.

        The note is recorded in the asking conversation for later visits, and sent live even when that
        conversation is gone. It goes into the conversation on screen only if that is the asker, which need
        not be the conversation the new assistant opens on; otherwise it is an alert linked to the asker.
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
        """The conversation currently being viewed."""
        return self._book.active_id

    def turn_running(self, conversation_id: str) -> bool:
        return self._tracker.running(conversation_id)

    def turn_elapsed(self, conversation_id: str) -> Optional[float]:
        """Seconds `conversation_id`'s in-flight turn has been running, or None when none is.

        What a front end's working indicator counts up from when switching into a running turn. A
        duration because the tracker keeps a monotonic reading, which is meaningless as a timestamp.
        """
        info = self._tracker.get(conversation_id)
        if info is None or info.handle.done:
            return None
        return time.monotonic() - info.started

    @property
    def _memory_store(self):
        """The shared semantic memory store, or None until something has built it.

        Read from ``LiveState.__dict__`` so that asking does not build the store."""
        return self._state.__dict__.get("memory_store") if self._state else None

    @property
    def _document_store(self):
        """Kokua's own document collection's store, or None until some agent's documents toolset builds.

        Read from ``built_document_stores``, not ``document_store``, so that asking builds no store."""
        stores = self._state.built_document_stores if self._state else None
        return stores[BUILTIN_COLLECTION] if stores else None

    def history_view(self) -> tuple[list[dict], dict]:
        """The active conversation's messages (OpenAI format) and metadata, from one store read.

        One read, because a background turn's save landing between two reads would pair messages from
        before it with metadata from after.
        """
        session = self._session
        return session.messages, session.metadata

    def list_conversations(self) -> list[dict]:
        """All conversations as {id, title, updated_at, active, task_id, running}, most-recently-updated
        first.

        ``running`` is added here because which turns are in flight is this object's state, not the book's.
        """
        return [{**item, "running": self._tracker.running(item["id"])} for item in self._book.list()]

    def resolve_conversation(self, conversation_id: str) -> Optional[Session]:
        """The stored session `conversation_id` names (a full id or a unique leading fragment), or
        ``None`` when it names none or more than one.

        Unlike `select_conversation`, this leaves the view where it is (to export a conversation, say).
        """
        return self._book.resolve(conversation_id)

    @staticmethod
    async def _report_startup(progress: Optional[StartupProgress], step: StartupStep) -> None:
        # Guarded for the reason `start` guards its notices: a progress report is never worth a failed start.
        if progress is None:
            return
        try:
            await progress(step)
        except Exception:
            logger.warning("Reporting the startup step %s raised.", step, exc_info=True)

    async def _cancel_current_turn(self) -> None:
        """Cancel the viewed conversation's in-flight turn, if any, and wait for it to persist its partial
        state. For a model switch, which replaces the client under the turn and so cannot leave it running."""
        info = self._tracker.get(self._active_id)
        if info is not None and not info.handle.done:
            info.handle.cancel()
            try:
                await info.handle.task
            except Exception:
                pass

    async def _move_view[T](self, move: Callable[[], T]) -> T:
        """Leave the viewed conversation, then run ``move``, the book operation that switches the view.

        Leaving comes first, because a prompt left up while another conversation is drawn would be answered
        from the wrong transcript. A ``move`` that raises leaves the pointer where it was with nothing
        repainted, so the conversation's prompts are shown again at once; otherwise the calls ``leave``
        withdrew would wait with nothing on screen (invariant 12).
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

        Call it after the repaint, never before: the repaint replaces the transcript, wiping a prompt drawn
        ahead of it. Until it is called, a conversation the user came back to draws no prompt (invariant 12).
        The caller names the conversation whose history it sent, since another move can land in between;
        a conversation no longer in view is shown nothing here, and its own repaint asks its prompts.
        """
        await self._human.show_waiting(conversation_id)

    async def new_conversation(self) -> str:
        """Start and switch to a new, empty conversation; returns its id."""
        return await self._move_view(self._book.create)

    async def select_conversation(self, conversation_id: str) -> None:
        """Switch the active conversation to an existing one; its agent (re)builds from the store.

        A conversation Kokua opened while the user was elsewhere runs its opening turn on its first select,
        when the user is first there to see it (see `_open_pending`).
        """
        await self._move_view(lambda: self._book.select(conversation_id))
        # A card pointing the user here ("is ready", a background turn's completion) has done its job; a
        # sidebar click would otherwise leave it standing.
        await self._ui.retire_alert(conversation_id)
        self._start_opening(conversation_id)

    async def branch_conversation(self, conversation_id: str, message_index: int) -> str:
        """Fork a conversation at one of its turns and switch to the copy; returns the copy's id.

        Takes the left conversation's prompts down, as any move of the view does.
        """
        return await self._move_view(lambda: self._book.branch(conversation_id, message_index))

    async def duplicate_conversation(self, conversation_id: str) -> str:
        """Copy a whole conversation into a new one, leaving the view where it is; returns the copy's id.

        Takes no prompt down, since the view does not move.
        """
        return self._book.duplicate(conversation_id)

    async def truncate_conversation(self, conversation_id: str, message_index: int) -> int:
        """Delete a turn and everything after it from a conversation; returns messages removed.

        Refuses (``TurnInFlight``) while that conversation has a turn in flight, rather than waiting for it.
        The refusal is not what protects the cut from a turn's save: ``ConversationBook.truncate`` takes
        the turn slot a turn holds across its ``persist``, so the two never interleave either way. It exists
        because waiting would queue every web control behind it, ``/stop`` included, for the length of a
        model turn; because a cut applied minutes later would take a turn the user never saw with it; and
        because ``TurnRunner.reactive`` fetches its agent before taking the gate, so a turn queued behind
        the cut would run on the agent the cut drops and stream an answer ``persist`` then discards (GitHub
        issue #1 tracks the fix in the turn runner).

        ``turn_running`` is handed to the book so the question is asked again inside the hold, closing the
        window between this check and the ``await``. No prompt is withdrawn: a waiting prompt belongs to a
        turn in flight, which this refuses. Raises ``LifecyclePending`` while a reload or restart waits
        (see :meth:`_refuse_while_pending`).
        """
        self._refuse_while_pending()
        if self.turn_running(conversation_id):
            raise TurnInFlight(f"Conversation {conversation_id} has a turn in flight.")
        return await self._book.truncate(conversation_id, message_index, turn_running=self.turn_running)

    async def retry_turn(self, conversation_id: str, message_index: int, *, token: Optional[str] = None) -> None:
        """Delete a turn and everything after it, then send its opening message again as a new turn.

        For a turn whose answer reacted to a result that failed for reasons outside the request (an MCP
        server that was down, say), so it is rerun rather than patched. The request is rebuilt from the
        store, because the page keeps neither a turn's images nor its workflow once drawn.

        Everything is read before anything is cut, so every refusal deletes nothing: ``LifecyclePending``
        first (this starts a turn from outside the serve loop, so it needs the serve loop's refusal,
        invariant 11), then ``TurnInFlight``, ``TurnNotFound``, and ``ConversationNotFound`` as
        ``truncate_conversation`` raises them, ``WorkflowUnavailable``, and ``ImagesUnavailable``. A turn
        with no recorded workflow reruns as a plain turn. The truncation re-validates inside its hold, which
        covers the window between the read and the cut.

        Only the opening message is resent; messages typed into the turn steered a run being discarded. Its
        attached images are resolved back to files, and one whose file is gone is dropped with an alert
        rather than failing the retry. Its recorded reasoning effort is reused in request form
        (``config.file.thinking_request``): a level as itself, ``False`` as ``"off"``, and ``True`` left
        out, since it meant the configured effort, which applies on its own.

        The agent is rebuilt here, after the cut drops it, so a ``ModelClientError`` reaches the caller. A
        build failing inside the turn's task would leave the catch-up record below showing a bubble the
        store does not hold, with nothing sent. That record is opened before the submit because the front
        end repaints from it as soon as this returns, possibly before the turn's task first runs; it is
        the only way a server-started turn's user bubble reaches the page, and ``token`` rides it so
        ``turn_saved`` can stamp the turn's controls on that bubble.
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

        Raises ``LifecyclePending`` while a reload or restart waits (see :meth:`_refuse_while_pending`).
        """
        self._refuse_while_pending()
        await self._delete_conversation(conversation_id)

    async def _delete_conversation(self, conversation_id: str) -> None:
        """Delete without the pending refusal, for a scheduled task pruning its old runs on its own job task.

        Every turn on the conversation is cancelled, displaced ones included: an older turn can hold the
        slot the book's delete waits on while its gated call waits for the user, and on the web the select
        that would show that call queues behind the delete, wedging the page. The gate forgets the
        conversation only after they settle, so no waiting call is left to raise a card. In a ``finally``
        because a replacement conversation that fails to build raises after the delete has happened.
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

        *replacing* is the title the caller was showing, so a rename typed against a stale sidebar row does
        not overwrite a generated title that landed in between; None skips that comparison
        (``ConversationBook.retitle`` documents it and its other guards). An empty title writes nothing,
        since a cleared input reads as a cancelled rename. Raises ``LifecyclePending`` while a reload or
        restart waits.
        """
        self._refuse_while_pending()
        return await self._rename_conversation(conversation_id, title, replacing=replacing)

    async def _rename_conversation(self, conversation_id: str, title: str, *, replacing: Optional[str]) -> bool:
        """Rename without the pending refusal, for a rename a tool queued (:meth:`schedule_rename`)."""
        title = normalized_title(title)
        if not title:
            return False
        written = await self._book.retitle(conversation_id, title, replacing=replacing)
        if written:
            await self._maybe_push_conversations()
        return written

    def regenerate_title(self, conversation_id: str) -> None:
        """Start rewriting a conversation's title from the whole of what it now holds.

        Returns immediately, since awaiting a model here would queue every web control behind it, ``/stop``
        included; the title reaches the page by a sidebar repaint when it lands. Ignores ``[assistant]
        generate_titles``, which governs titles nobody asked for. Raises ``LifecyclePending`` while a reload
        or restart waits, since the write would queue behind the drain and be cancelled with the assistant.
        """
        self._refuse_while_pending()
        self._track_title(self._rewrite_title(conversation_id))

    def schedule_rename(self, conversation_id: str, title: str) -> None:
        """Queue a rename to be written after the calling turn releases its gate hold.

        What the ``rename_conversation`` tool calls. Awaiting ``rename_conversation`` from inside the turn
        would deadlock: ``ConversationBook.retitle`` takes the turn slot the calling turn holds (invariant
        1). So the write lands after the turn, and a ``read_conversation`` later in the same turn still
        shows the old title.

        Written with ``replacing=None``, because the only title readable now predates the turn's own
        ``persist`` (on a first turn, the placeholder it is about to derive). A rename asked for during a
        turn therefore wins over the title that turn produced.
        """
        self._track_title(self._deferred_rename(conversation_id, title))

    def schedule_opening(self, calling_id: str, title: str, skill: str) -> bool:
        """Ask for a conversation titled ``title`` to be opened once the calling turn has ended.

        What the ``start_conversation`` tool calls. Opening mid-turn would move the user off the reply they
        are reading and overlap the asking turn, so the request waits in the turn's `_OpeningSlot` and
        `_handle` acts on it once ``reactive`` returns. A second call in the same turn replaces the first;
        the return value says whether it did.

        ``skill`` names the skill the opening turn begins with; an empty string opens with no turn. Raises
        ``OpeningRefused`` outside a reactive turn on ``calling_id``: a scheduled firing never moves the view
        (invariant 4), so it has no slot.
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

        Runs as its own task, started by `_handle`, so the calling turn's task is done by then and the
        sidebar reports that conversation as idle. It takes no gate hold; the opening turn it submits takes
        its own (invariant 1).

        A user still on the calling conversation, with no other turn running there, is switched to the new
        one and the opening turn starts. Otherwise they are told it is ready, and the opening turn waits for
        their first select, since moving the view for a turn nobody is watching is what invariant 4 refuses.
        Nothing awaits this, so nothing escapes it.
        """
        # Checked when the opening runs, not when the turn ended, so a reload or restart requested in between
        # does not see a conversation minted behind its drain (invariant 11). Dropped, since a restart would
        # lose it anyway.
        if self._pending is not None:
            logger.info("Discarded the opening of %r: a %s is pending.", opening.title, self._pending.action)
            return
        try:
            extra = {OPENING_SKILL: opening.skill} if opening.skill else None
            session = self._book.new_session(title=opening.title, extra=extra)
            new_id = session.key
            # Another turn on the calling conversation (an image message or workflow command sent during the
            # calling turn, say) is one the user is watching, and switching would background it with its gated
            # calls off screen. `turn_running` also covers a turn still queued on the gate.
            if self._active_id != calling_id or self.turn_running(calling_id):
                await self._announce_ready(opening.title, new_id)
                return
            # Through `_move_view`, so a failed build shows the calling conversation again before the
            # announcement.
            try:
                await self._move_view(lambda: self._book.select(new_id))
            except ModelClientError:
                logger.warning("Could not build the agent for an opened conversation", exc_info=True)
                await self._announce_ready(opening.title, new_id)
                return
            # Submitted before the repaint, so the history frame carries the opening's user bubble from its
            # catch-up record, as in `retry_turn`.
            self._start_opening(new_id, session)
            await self._report_switch(f"Opened '{opening.title}'.", leaving=calling_id)
        except Exception:
            logger.warning("Could not open the conversation %r", opening.title, exc_info=True)

    async def _announce_ready(self, title: str, conversation_id: str) -> None:
        """Say that an opened conversation is waiting, without moving the view onto it.

        An alert rather than a completion notice, which a channel that cannot background a turn (the
        terminal) never shows.
        """
        await self._ui.push_conversations(self.list_conversations())
        await self._ui.alert(f"'{title}' is ready.", conversation_id=conversation_id, group=conversation_id)

    def _start_opening(self, conversation_id: str, session: Optional[Session] = None) -> bool:
        """Submit a conversation's opening turn if it still owes one, clear the debt, and say whether it did.

        Owed while ``OPENING_SKILL`` is set and the conversation holds no message and runs no turn. Left
        owed while a reload or restart is pending (invariant 11), so a later select or the next start
        (`_serve_channel`) still runs it. Opens a catch-up record, as `retry_turn` does, because the page
        draws no bubble for a message it did not send.

        ``session`` spares a whole-file store read when the caller just wrote or read it; nothing else
        touches its metadata in between.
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

        Raises before ``start`` resolves the policies rather than report every agent as ungated.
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

        Injected into ``TaskService.stop``, since which runs are in flight is the tracker's knowledge. The
        task's schedule is untouched: stopping a run is not disabling a task.

        A firing is never cancelled from inside itself, which would cut its turn off mid-tool-call with a
        transcript that reads like a crash; the skip is reported for the caller to explain instead.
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

        Startup-only settings, so a front end can paint this once. Safe to call only once ``start()`` has
        returned (see ``build.model_record``).
        """
        return model_record(self._config)

    async def apply_settings(self, incoming: dict) -> None:
        """Apply an incoming settings payload at runtime and persist it to config.toml.

        The apply takes the exclusive hold, which drains every turn, so it refuses at once rather than wait:
        ``LifecyclePending`` while a reload or restart owns the drain (see :meth:`_refuse_while_pending`), and
        ``DecisionWaiting`` while any conversation waits on the user, whose answer would queue behind this.

        The waiting check is a snapshot: a call still under review, or a turn reaching a gate during the
        drain, can still leave the save waiting on an answer queued behind it, which a page reload breaks.
        Applying without draining turns is the real fix (saxman/kokua#61).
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
        # Never built here: building a store creates its folder, turning a collection deleted since startup
        # into an empty one.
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

        The action name comes from a front end, so it is looked up in a table: ``ValueError`` for anything
        not in it, ``TaskError`` for a name that does not resolve. Returns nothing, since a front end shows
        the refreshed task list. ``run`` raises ``LifecyclePending`` while a reload or restart waits, since
        its firing would queue behind the drain and be cancelled; the other actions touch no turn.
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

        In the background, so a title costs the first turn no round trip and no visible failure, and so the
        write runs outside the turn's gate hold, where `ConversationBook.retitle` can take the slot.
        `[assistant] generate_titles` is read per call, which is what makes it apply without a restart.
        """
        if not self._config.generate_titles:
            return
        self._track_title(self._write_title(conversation_id))

    def _track_title(self, coroutine) -> None:
        """Run background work nobody awaits (a title writer, a rewrite) in a task shutdown can cancel.

        The set keeps the task from being garbage collected mid-flight, and `run` cancels it at shutdown
        rather than awaiting it, so every such task goes through here.
        """
        task = asyncio.create_task(coroutine)
        self._title_tasks.add(task)
        task.add_done_callback(self._title_tasks.discard)

    async def _write_title(self, conversation_id: str) -> None:
        """Ask the model for a title for `conversation_id` and, if it answers, show it.

        Nothing awaits this, so nothing escapes it (the rule invariant 6 states for unattended turns).
        `titles.summarize_title` handles its own failures; this catches everything around it, such as a
        `model_for` that resolves to nothing on a machine with no model configured.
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

        Catches everything, as `_write_title` does. A deleted conversation needs no branch: it reads as an
        empty session, which `titles.summarize_conversation_title` declines without a model call.

        The sidebar is pushed however this ends (the nested `finally`), because the page holds the button
        that asked for this disabled until a conversation list arrives.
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

        Returning at once is what lets the lifecycle tool call this from inside its own turn: the drain is
        taken by :meth:`_carry_out` on a task outside every turn (invariants 1 and 11).

        config.toml is validated now (unless ``force``), so a broken file is refused while the asker can be
        told why, and again after the drain, since the file can change meanwhile. No ``await`` comes between
        the pending check and setting ``_pending``, so two requests cannot both pass it.
        ``Scheduled.waiting`` leaves out the asking conversation only when ``source`` is ``"tool"``.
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

        Set before the serve loop is cancelled and never cleared, so it covers the whole teardown. A front
        end handing work in on a path of its own (the web page's controls) reads it to stop doing so.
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

        Each caller takes the turn gate, which writer preference queues behind the drain. The web front end
        awaits these on the task reading its socket, so a queued one would leave an approval reply unread,
        and a drain waiting on a turn that waits on that approval would never finish (invariant 11).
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

        The exclusive hold is the wait, granted once every turn (the asking one included) has saved; writer
        preference keeps a queued firing from starting meanwhile.

        On success the scheduler is stopped and the serve loop cancelled, so `run` returns through its usual
        teardown and the front end carries the request out. The hold is kept until that teardown cancels
        this task, so nothing queued on the gate reaches an assistant being torn down.

        On failure the assistant keeps its current config and reports the check's errors here, the only
        place left to: the asker was already told the request was scheduled.
        """
        async with self._gate.exclusive():
            if request.force:
                errors: tuple[str, ...] = ()
            else:
                try:
                    errors = self._prepare().errors
                except Exception as error:
                    # `prepare` reports config faults rather than raising, so this is a bug; standing down keeps
                    # it from leaving every message refused for the life of the process.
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

        Still waiting means the channel closed during the drain (a web page disconnecting); the front end
        still holds the request and carries it out after teardown. A no-op once the task has ended, so
        `run`'s teardown calls it at both points it needs.
        """
        task = self._carry_out_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def run(self) -> None:
        """Serve the channel and run the scheduler concurrently until the channel closes.

        Or until a reload or restart cancels the serve loop (see :meth:`_carry_out`). A child cancelled from
        outside does not cancel the ``TaskGroup``, so that ending returns normally, through the same teardown.
        """
        await self.start()  # a no-op when the front end already paid for it
        try:
            async with asyncio.TaskGroup() as tg:
                self._serve_task = tg.create_task(self._serve_channel())
                if self._ending:  # carried out while `start` was still running, before the loop existed
                    self._serve_task.cancel()
                tg.create_task(self._scheduler.run())
        finally:
            # A request still waiting on the gate (the channel closed during the drain) stops waiting before
            # the turns are cancelled; otherwise it would take the hold as they end and check against a store
            # being closed.
            if not self._ending:
                await self._end_carry_out()
            # Openings are cancelled before turns, since one still to run would submit a turn after `live()`
            # is read and outlive the store (invariant 7). `_closing` is set first so a turn finishing during
            # this cancellation opens nothing (see `_handle`).
            self._closing = True
            for task in list(self._opening_tasks):
                task.cancel()
            if self._opening_tasks:
                await asyncio.gather(*list(self._opening_tasks), return_exceptions=True)
            # Every live turn, not the tracker's per-conversation entries: a turn displaced by a newer one on
            # its conversation holds no entry, and one left running would be cancelled after `aclose`, part way
            # through persisting its partial state.
            turns = self._tracker.live()
            for handle in turns:
                handle.cancel()
            if turns:
                await asyncio.gather(*(handle.task for handle in turns), return_exceptions=True)
            # Titles are cancelled rather than awaited, so an unresponsive model endpoint cannot hold up
            # shutdown. After the turns, because a cancelled turn still persists and can spawn a title task.
            for task in list(self._title_tasks):
                task.cancel()
            if self._title_tasks:
                await asyncio.gather(*list(self._title_tasks), return_exceptions=True)
            await self.aclose()
            # A carried-out request's hold is released last, once nothing queued on the gate is left to be let
            # through (invariant 11).
            await self._end_carry_out()

    async def aclose(self) -> None:
        """Release what this assistant opened: its MCP connections, its toolsets' stores, and the session store.

        Called by :meth:`run`'s teardown, and public so a front end can release an assistant whose
        :meth:`start` failed before falling back to another config, which would otherwise open a second
        handle on the same sessions file. Safe unstarted and safe twice. Pending frames are cancelled first,
        since one must not outlive what it reports on.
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
        # Only a first start opens on a conversation holding a welcome note and no messages.
        session = self._book.session
        if "welcome" in session.metadata and not session.messages:
            await self._ui.offer_welcome(session.metadata["welcome"])
        # A start (on the web, every page reload) lands on a conversation with no select, so an opening owed
        # there runs here. The repaint puts its user bubble on a page that drew its history before this loop.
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
                # /diag never touches the turn gate, so it still answers when a hung turn holds it.
                if text == "/diag":
                    await self._ui.send(self._diag_report())
                    continue
                word, argument = _slash_command(raw)
                # Above the reply check, as `/stop` is: `/reload cancel` calls off a pending request.
                if word in lifecycle_commands.COMMANDS:
                    await self._run_lifecycle_command(word, argument)
                    continue
                # Above the reply check too: typing `/new` with a question on screen leaves the question
                # behind, as the sidebar does (`HumanGate.leave`). Reserved from workflows by `RESERVED_COMMANDS`.
                if word in conversation_commands.COMMANDS:
                    await self._run_conversation_command(word, argument)
                    continue
                # While an approval or workflow decision is outstanding, the next message is its answer. A web
                # button's reply names the approval it answers; a typed one does not.
                if self._human.resolve_reply(raw, text, approval_id=msg.metadata.get("approval")):
                    continue
                # Below the reply check, since a turn the drain waits on may be waiting on an approval, and
                # above everything that starts or joins a turn (invariant 11).
                if self._pending is not None:
                    await self._ui.send(lifecycle_commands.pending_reply(self._pending.action))
                    continue
                # A workflow command runs this one turn through that workflow (the web UI's Plan toggle sends
                # "/plan <task>"). Only workflows the entry agent declares have a command here.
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
                        # An installed toolset offers /word, but not to this entry agent. Answered here rather
                        # than running a plain turn on the literal "/word <task>". Only for words some workflow
                        # offers: any other "/"-word falls through, so "/usr/local/bin is missing" still runs.
                        toolset_name = self._undeclared_workflow_commands[word]
                        await self._ui.send(
                            f"The {toolset_name!r} toolset offers /{word}, but no agent declares it. "
                            f"Add {toolset_name!r} to [agents.{self._config.entry_agent}.tools].available in "
                            "your config.toml."
                        )
                        continue
                # Attached documents join the text after a workflow has taken its command word off it, so a
                # workflow turn and a plain one see the same words, as does the turn's review context.
                documents = (msg.metadata or {}).get("documents")
                if documents:
                    msg = replace(msg, text=attachments.compose(msg.text or "", documents))
                # A plain message typed while this conversation's turn runs joins that turn rather than queuing
                # on the gate (invariant 9). Last, so every branch above still answers first; a workflow
                # command still queues as its own turn.
                if workflow is None and self._offer_message(msg, self._active_id):
                    # The front end waits to hear what became of the message, and joining a turn produces no
                    # turn of its own to say so (see `ChannelUI.message_taken`).
                    await self._ui.message_taken(msg.text or "", token=(msg.metadata or {}).get("token"))
                    continue
                # The conversation is captured at submit, so the turn persists to it even after a switch.
                self._submit_turn(msg, self._active_id, workflow)
        finally:
            self._scheduler.stop()  # so run()'s task group can end

    def _submit_turn(self, msg: ChannelMessage, conversation_id: str, workflow=None) -> None:
        """Start a reactive turn as a background task and track it.

        Background, so the serve loop keeps reading and a `/stop` can arrive mid-turn; the gate still
        serializes turns on one conversation. Tracked, so `/stop`, the page's spinner, and a destructive
        edit's refusal all see it. Every reactive turn starts here (typed, retried, or an opening), so none
        can differ in how it is tracked or stopped.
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

        ``False`` means it runs as an ordinary turn: no turn is in flight, its bus has closed, or it carries
        an image or a document, which have no defined place inside a loop. Blank text is refused because
        AIMU discards whitespace at the drain, so it would come back from ``close`` as an empty follow-up turn.

        The ``bus is None`` check is load-bearing: a burst delivered in one loop step, or a message typed
        just after ``retry_turn`` submits from a control task, can find a live entry whose turn has not yet
        published its bus.
        """
        if msg.images or (msg.metadata or {}).get("documents") or not (msg.text or "").strip():
            return False
        info = self._tracker.get(conversation_id)
        if info is None or info.bus is None or info.handle.done:
            return False
        # The token names the bubble the front end drew, so a message accepted and never read can be named by
        # the follow-up turn it becomes (invariant 9). Addressed to every reader, since a channel cannot yet
        # address a single run.
        return info.bus.send(msg.text or "", sender=USER, to=EVERYONE, token=(msg.metadata or {}).get("token"))

    async def _run_lifecycle_command(self, word: str, argument: str) -> None:
        """Run `/reload`, `/restart`, or either one's `cancel`, and report the outcome on the channel.

        Always available, whatever the entry agent declares. The request names the viewed conversation, so
        a restart's outcome lands where the user typed it.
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

        In the core rather than a channel, because only the core reaches the conversation book, so every
        channel carrying typed text gets all three. Nothing here cancels a turn: switching backgrounds it,
        which `_report_switch` tells the user.
        """
        if word == conversation_commands.LIST:
            await self._ui.send(conversation_commands.conversation_list(self.list_conversations()))
            return

        leaving = self._active_id
        if word == conversation_commands.NEW:
            # Caught, because this runs on the task reading the channel and an escaping error would end the
            # serve loop. The active pointer has already reverted (`ConversationBook._activate`).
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

        Mirrors `frontends/web.py`'s `_sync_view`, since the front end did not initiate a switch the core
        made. One list read serves both the left-running notice and the sidebar. The working indicator is
        required because `show_history` clears it, and the waiting prompts go last because the history
        frame wipes a prompt sent before it.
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
        # The notice goes after the history frame, which would wipe it, and before the working indicator,
        # which a page clears on any ordinary message.
        await self._ui.send(headline)
        await self._ui.show_working(self.turn_elapsed(repainted))
        await self.show_waiting_prompts(repainted)

    def _stop_active_turn(self) -> None:
        self._cancel_turn(self._active_id)

    def _stop_waited_turns(self) -> None:
        """Cancel every turn still running, displaced ones included, for a /stop while a reload or restart
        drains. Each saves its partial state, which lets the drain finish."""
        for handle in self._tracker.live():
            handle.cancel()

    def _gate_for(self, agent_name: str) -> Callable:
        """The approval hook for one agent: the shared gate with that agent's name bound in.

        A partial so the binding is visible (``.args``). Every agent, delegated or composed, reaches the same
        ``HumanGate.approve`` and differs only in whose policy judges it.
        """
        return functools.partial(self._human.approve, agent_name)

    def _toolset_of(self, agent_name: Optional[str], tool: str) -> Optional[str]:
        """Which toolset gave ``agent_name`` the tool called ``tool``; see ``core.agents.toolset_of``.

        ``None`` before ``create`` has built the live state, which no tool call can precede.
        """
        # Imported here for the cycle `create` documents.
        from kokua.core.agents import toolset_of

        return toolset_of(self._state, agent_name, tool) if self._state is not None else None

    def _frame_soon(self, send: Callable[[], Awaitable[None]], description: str) -> None:
        """Run ``send()`` on the channel's loop from synchronous code on any thread, doing nothing until
        ``start`` has captured the loop.

        Dropping a frame before ``start`` is deliberate: every caller reports on serve-path work, so before
        it there is nobody to tell.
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
            # The loop has closed (shutdown). Raising would replace the caller's own result (a toolset build's
            # error text for the model, say) with an error about a frame nobody can see.
            logger.debug("Dropping %s, the event loop is closed", description)

    def _alert_soon(self, text: str) -> None:
        """Raise ``text`` as an alert from any thread.

        For a deferred toolset building in a worker thread, where ``ChannelUI.alert`` cannot be awaited.
        """
        self._frame_soon(lambda: self._ui.alert(text), f"alert: {text}")

    def _push_tasks_soon(self) -> None:
        """Redraw the task list after a task write, which ``TaskService`` makes from synchronous code."""
        self._frame_soon(self._push_tasks, "task list")

    async def _push_tasks(self) -> None:
        # Read when the frame is sent, so writes landing together each push the current list.
        try:
            items = self.list_tasks()
        except Exception:
            # An unreadable hand-edit raises; sending nothing leaves the last list on screen rather than one
            # that looks like every task was cancelled.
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

        Called from ``build_tools`` before the tools reach any agent, so a gate holds from the first moment
        a tool can be called. A no-op until ``start`` has resolved the policies, which covers every earlier
        build. The read and the swap share one lock, because a deferred build runs in a worker thread and two
        finishing together must each resolve against the other's result rather than overwrite it.
        """
        with self._policies_lock:
            current = self._human.policies
            if current is None:
                return
            updated = current.with_built(toolset, tool_names)
            # Both computed before either is assigned, so a build the floor refuses changes neither.
            auto = self._human.auto_approval
            updated_auto = auto.with_built(updated, toolset, tool_names) if auto is not None else None
            self._human.policies = updated
            self._human.auto_approval = updated_auto

    async def _handle(
        self, msg: ChannelMessage, *, conversation_id: str, workflow=None, tid: Optional[int] = None
    ) -> None:
        """Run a submitted turn, then act on a conversation it asked to open (`schedule_opening`).

        ``reactive`` has released its gate hold (and its follow-up turn's, invariant 9) before it returns,
        so the opening never runs inside one. It runs on its own task rather than awaited here, so this turn
        is done and no longer reported running when the view moves. A turn that failed or was stopped opens
        nothing, since the request was part of a turn that did not happen.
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
        # Refused before `proactive` mints a conversation for a run the drain would cancel (invariant 11).
        if self._pending is not None:
            logger.info("Skipped a scheduled firing: a %s is pending.", self._pending.action)
            await self._report_skipped_firing(self._pending.action, task_name, task_id)
            return
        try:
            await self._turns.proactive(
                prompt, task_name=task_name, task_id=task_id, max_conversations=max_conversations
            )
        except asyncio.CancelledError:
            # A firing queued on the gate behind the drain is cancelled at teardown; one already running was
            # waited on instead.
            if self._pending is not None:
                await self._report_skipped_firing(self._pending.action, task_name, task_id)
            raise

    async def _report_skipped_firing(self, action: Action, task_name: Optional[str], task_id: Optional[str]) -> None:
        """Say that a scheduled task came due during a reload or restart and did not run.

        The scheduler's bookkeeping still runs, so a one-shot is retired although it never ran; this alert
        is the only sign. Guarded, since a channel that cannot take it must not fail the scheduler's job.
        """
        try:
            await self._ui.alert(lifecycle_commands.skipped_firing(action, task_name), group=task_id)
        except Exception:
            logger.warning("Could not raise the skipped-firing notice for %s.", task_name, exc_info=True)
