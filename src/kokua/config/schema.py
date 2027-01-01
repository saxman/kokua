"""Assistant configuration and the default prompts.

`AssistantConfig` is plain data describing one assistant: which model, where its state lives,
which agents exist and what each one holds, which MCP servers to load, and how it presents itself.
The CLI builds one of these from flags; tests build them directly.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Union

from kokua.config import paths as paths

#: The default approval tier's name, used as a policy's source label. No agent can have it: brackets and
#: dots cannot appear in a TOML bare key.
DEFAULT_POLICY_SOURCE = "[assistant.tools]"
#: The default tier's ``confirm`` entries when ``config.toml`` declares no ``[assistant.tools]`` pair. Named
#: so a notice advising an entry can tell this case apart: a table naming only that entry would replace
#: every one of these (see ``core.approval.UngatedProfileWrites``).
DEFAULT_CONFIRM: tuple[str, ...] = (
    "skills.add_skill_script",
    "mcp.add_mcp_server",
    "compute.execute_python",
    "compute.run_command",
    "fs_write",
    "config.update_config",
    "documents.save_document",
    "documents.edit_document",
    "documents.delete_document",
    "documents.add_document_collection",
)
#: The tools no reviewer may approve when ``config.toml`` declares no ``[security].never_auto_approve``
#: list. Named beside ``DEFAULT_CONFIRM``, and for the same reason: a notice advising one of these
#: entries has to be able to tell a list the user wrote from the built-in one, which a list naming only
#: the missing entry would replace whole.
DEFAULT_NEVER_AUTO_APPROVE: tuple[str, ...] = (
    "config.update_config",
    "skills.add_skill_script",
    "mcp.add_mcp_server",
    "documents.add_document_collection",
)
DEFAULT_SYSTEM_MESSAGE = "You are a personal assistant running on the user's own machine. Be concise and helpful."

#: The write policy Kokua ships with, and the default of ``[security].locked_config_keys``. A pattern is
#: ``"*"``, ``"<section>.*"`` (that section and every descendant, any key), or ``"<section>.<key>"``.
#: Declared here rather than beside the matcher in ``config/store.py`` because the dataclass field below
#: needs it and ``store`` sits above this module; see ``store.locked_by`` for what the forms mean.
DEFAULT_LOCKED_CONFIG_KEYS: tuple[str, ...] = (
    "security.*",
    "email.to",
    "paths.data_dir",
    "agents.*",
    # The default approval tier decides which calls reach the user at all, so it is locked for the reason
    # `security.*` locked `confirm_tools` before the gate moved here.
    "assistant.tools.*",
    # A reviewer's prompt and model decide how the assistant's own work is judged, including whether a
    # gated tool call is waved through, so it is locked for the reason [agents.*] is: update_config is a
    # tool the assistant holds.
    "reviewers.*",
    "scheduling.task.*",
    # decides which environment variables a run_command child can see; the assistant naming its own
    # API key here would hand a shell child the credential the allowlist exists to keep out of reach.
    "compute.command_env_passthrough",
    # names the model that embeds every passage of every document collection, so pointing it at a remote
    # endpoint would send the user's whole vault there on the next restart's indexing.
    "documents.embedding_model",
    # widens what a gated `fs` reads without asking, unattended turns included.
    "fs.folders",
    # names the other websites whose pages may open the chat socket, which carries the whole assistant.
    "web.allowed_origins",
)


class AllToolsets:
    """The declaration ``available = "all"``: every installed toolset, which config cannot enumerate.

    ``config/`` is the bottom layer and cannot see the toolset registry, so it keeps the declaration
    as this sentinel and leaves expansion to a caller that can. Iterating it raises rather than
    yielding, so a reader that forgot to expand it fails loudly instead of walking the letters of
    ``"all"`` or silently treating the agent as holding nothing. There is one instance,
    ``ALL_TOOLSETS``, compared by identity.
    """

    def __iter__(self):
        raise TypeError('available = "all" must be expanded with core.agents.available_for')

    def __repr__(self) -> str:
        return "all"

    # Copying or pickling a config must hand back this same instance, since every reader asks
    # `is ALL_TOOLSETS`.
    def __copy__(self) -> AllToolsets:
        return self

    def __deepcopy__(self, memo: dict) -> AllToolsets:
        return self

    def __reduce__(self) -> str:
        return "ALL_TOOLSETS"


ALL_TOOLSETS = AllToolsets()


@dataclass
class AgentConfig:
    """One agent, declared whole in ``config.toml``.

    An agent's tool access is declared whole in its ``[agents.<name>.tools]`` subtable. ``available``
    names toolsets in the single registry namespace, so an entry may be an AIMU built-in group, a
    plugin, or a configured MCP server, and the agent does not say which. ``confirm`` and ``review``
    are its approval pair: the calls that ask the user, and the calls that ask a reviewer first. Both
    ``None`` means the agent inherits ``[assistant.tools]``; the parser never leaves exactly one of
    them ``None``, so a pair is declared or inherited whole (see ``AssistantConfig.approval_entries_for``).
    A non-empty
    ``delegates_to`` is what makes this agent a delegator: there is no separate switch that could
    disagree with it.

    ``model`` overrides ``[assistant].model`` for this agent alone; unset, the agent runs on that
    default (see ``AssistantConfig.model_for``). ``thinking`` does the same for reasoning effort
    (see ``AssistantConfig.thinking_for``), and is ``None`` rather than ``False`` when unset because
    ``False`` is itself a declaration -- "do not reason" -- that must be able to override a default.

    ``generation`` overrides ``[assistant.generation]`` *per key* (see ``AssistantConfig.generation_for``),
    so an agent that wants only a colder temperature keeps the default's context length.

    ``max_iterations`` overrides ``[assistant].max_iterations`` for this agent alone (see
    ``AssistantConfig.max_iterations_for``): the most real model calls one of its turns may make before
    AIMU forces a wrap-up. A search-heavy worker is what wants it raised.
    """

    description: str = ""
    system_message: str = ""
    model: Optional[str] = None
    thinking: Optional[Union[bool, str]] = None
    generation: dict = field(default_factory=dict)
    available: Union[list[str], AllToolsets] = field(default_factory=list)
    confirm: Optional[list[str]] = None
    review: Optional[list[str]] = None
    # The subset of `available` whose tool schemas are sent from the first turn. None means every
    # available toolset is resident. The parser checks a declared list against a declared `available`
    # list; against "all", which only the registry can expand, `core.agents.validate_agents` checks it.
    resident: Optional[list[str]] = None
    delegates_to: list[str] = field(default_factory=list)
    # This agent's tool-loop cap, overriding [assistant].max_iterations for it alone (see
    # AssistantConfig.max_iterations_for). None means undeclared. The parse layer rejects anything
    # below 1, so every value that reaches here is a real cap.
    max_iterations: Optional[int] = None


@dataclass
class ReviewerConfig:
    """One reviewer, declared whole in ``config.toml``.

    A reviewer is a context-free model call whose answer code consumes: a plan critic's verdict, or
    the approval gate's three booleans. It takes the five fields that describe *how a model is asked*
    and none of the three that give an agent reach. What tools a reviewer holds is fixed in code by
    whatever consumes it, and this table has no key to change them: the approval gate asks its reviewer
    with tools off, and a plan critic runs the curated verification toolset
    ``workflows.critics.REVIEWER_TOOLS``. Nothing delegates to a reviewer and nothing spawns it, and its
    tool-loop cap is fixed in code like its tools (the approval reviewer makes one tool-less call; a plan
    critic loops over its verification tools for at most six rounds), so ``tools``, ``delegates_to``, and
    ``max_iterations`` are rejected by name at parse time rather than accepted and ignored.

    The approval reviewer's own call is tool-less (``use_tools=False``), which is the structural reason
    that gate cannot recurse into itself: a reviewer making no tool call has no call for the gate to be
    asked about while it is reviewing one.

    ``model``, ``thinking``, and ``generation`` resolve exactly as an agent's do, against the
    ``[assistant]`` tiers (see :meth:`AssistantConfig.reviewer_for`). Before this table existed those
    tiers were the *only* ones a reviewer had, which is why deep planning's critics ran on
    ``[assistant].model`` at ``[assistant].thinking`` whatever the plan needed.
    """

    description: str = ""
    system_message: str = ""
    model: Optional[str] = None
    thinking: Optional[Union[bool, str]] = None
    generation: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedReviewer:
    """One reviewer with every tier already applied, ready to build a client from.

    Total rather than optional, for the reason ``AssistantConfig.model_for`` is: "nothing declared
    anywhere" is a question answered once, here, instead of by each caller again. ``system_message``
    is the exception and is ``""`` when no table declared one, because what an undeclared prompt means
    is the consumer's to decide: deep planning falls back to its own prompt constant, and the approval
    gate refuses to start, since a security reviewer with no stated standard reviews nothing.
    """

    name: str
    model: str
    thinking: Optional[Union[bool, str]]
    generation: dict
    system_message: str
    request_timeout_seconds: float
    model_keep_alive_seconds: Optional[int]


#: The collection every install has: the documents the assistant itself saves under ``documents_path``.
#: Reserved so a declared ``[[documents.collection]]`` cannot take the name of the built-in one.
BUILTIN_COLLECTION = "kokua"


@dataclass
class DocumentCollectionConfig:
    """A folder of the user's own documents (an Obsidian vault, a paper folder) the assistant may search.

    ``name`` enters the toolset namespace as parts of the ``documents`` toolset (``<name>`` reads it,
    ``<name>_write`` reads and writes it), so an agent declares a collection as it declares any other
    capability. ``writable`` is false unless declared, because a folder the user keeps outside Kokua is
    theirs to protect: reading it is the default and writing it is a separate, explicit grant.
    ``description`` is shown beside the name in ``list_documents``, where the model decides which
    collection a question belongs to.
    """

    name: str
    path: Path
    writable: bool = False
    description: Optional[str] = None


@dataclass
class MCPServerConfig:
    """An MCP server to connect at startup: remote (``url``) or a local process (``command``).

    Exactly one of ``url`` and ``command`` is set. A command server is one Kokua launches as a child
    process speaking MCP over stdio, with ``args`` as its arguments. It can only come from a hand edit to
    config.toml, never from ``add_mcp_server``: a server the model could add would let it run any
    program it liked with no gate in front of it. ``cwd`` is the directory it starts in (Kokua's own when
    unset), already expanded and absolute; for a server like Claude Code's it decides which project the
    server's file and shell tools act on.

    ``name`` is how the server enters the toolset namespace, so an agent declares it exactly as it
    declares any other capability. It is required: a server no agent can name reaches no agent, not even
    one declaring ``available = "all"``, which holds every server registered by name at startup.

    ``token_env`` (remote only) names an environment variable holding a bearer token, and ``env``
    (command only) names variables passed through to the child process. Both are names resolved at
    connect time, so no secret is ever written to the config file. ``token_env`` is unset for an
    unauthenticated server, or one using the OAuth flow that triggers on an auth challenge.

    ``description`` is the catalogue line for the server's toolset, which an agent reads to decide
    whether to load it; unset, the catalogue says only where the server is.
    """

    name: str
    url: Optional[str] = None
    command: Optional[str] = None
    args: tuple[str, ...] = ()
    env: tuple[str, ...] = ()
    cwd: Optional[str] = None
    token_env: Optional[str] = None
    description: Optional[str] = None

    @property
    def source(self) -> str:
        """Where the server's tools come from, for logs and the catalogue: its URL, or its command line."""
        if self.command is not None:
            return shlex.join((self.command, *self.args))
        return self.url or ""


@dataclass
class AssistantConfig:
    model: Optional[str] = None
    # The reasoning effort every agent runs at unless its own [agents.<name>].thinking overrides it.
    # AIMU's four value forms: None emits nothing (its own default), False asks the model not to reason
    # (and selects the model card's instruct-mode sampling profile where it declares one), True reasons
    # at the model's own default effort, and a level string requests that effort. A level is advisory on
    # a model whose card does not declare thinking_levels: AIMU warns once and reasoning is still on.
    thinking: Optional[Union[bool, str]] = None
    # Generation parameters every agent runs with, each overridable per key by an agent's own
    # [agents.<name>.generation] table. Only the keys config.toml declares are here: this dict becomes
    # `client.default_generate_kwargs`, which sits ABOVE the model card in AIMU's precedence chain, so
    # a key filled in with a default would shadow a card's own tuned profile. Empty is the normal case.
    generation: dict = field(default_factory=dict)
    system_message: str = DEFAULT_SYSTEM_MESSAGE
    # Set only by `--system` (never by config.toml, which has no key for it). `system_message` above
    # already has a value whether or not anyone set it -- its own default -- so "was --system passed"
    # cannot be answered by looking at that field; this one is None exactly when it wasn't. Wins over the
    # entry agent's declared `system_message` in assemble_system_message, since a prompt is not the
    # capability this design made [agents.*] the single source of; a worker's declared opener is untouched.
    system_message_override: Optional[str] = None
    # Each toolset's own config section, by toolset name: every key the toolset declared, seeded with its
    # declared default and overlaid with what config.toml sets. A toolset (and a workflow) therefore
    # always reads a complete view, and Kokua's own dataclass carries no field for a capability that may
    # not be installed. Deep planning's flags are the first case, and the reason there is no plan_review
    # or review_rounds field above: they are the planning toolset's [planning] section, declared in
    # toolsets.planning.PLANNING_SETTINGS and read by the workflow through its context.
    toolset_settings: dict[str, dict] = field(default_factory=dict)
    # The toolset sections config.toml actually contained, captured before the declared defaults were
    # seeded. After seeding there is a bucket for every declared setting, so this is the only record of
    # which sections the user wrote -- which is what a startup warning about a section no installed
    # toolset owns has to know.
    configured_sections: tuple[str, ...] = ()
    # Remote MCP servers to connect at startup; each may name an env var holding its bearer token.
    mcp_servers: list[MCPServerConfig] = field(default_factory=list)
    # Folders of the user's own documents, declared as [[documents.collection]]; paths are only
    # expanded here, and checked against the filesystem at startup by core.agents.
    document_collections: list[DocumentCollectionConfig] = field(default_factory=list)
    # Where an MCP server's OAuth approval is sent back to. The defaults are FastMCP's own (loopback,
    # a fresh port per process) and assume the browser runs on the same machine as Kokua; set both
    # when it does not, and see kokua.mcp.auth.OAuthSettings for why the port is worth pinning either
    # way. Applied when a connection is made, so a change takes effect on the next start.
    mcp_oauth_callback_host: str = "localhost"
    mcp_oauth_callback_port: Optional[int] = None
    # Email (SMTP send). Recipients are LOCKED to email_to: the send_email tool takes no recipient, so
    # the assistant can only ever email the user. The password is read from KOKUA_EMAIL_PASSWORD (env),
    # never TOML. The email toolset self-gates: it offers no tool unless host + email_to are set and
    # that env var is present.
    email_host: Optional[str] = None
    email_port: int = 587
    email_username: Optional[str] = None  # SMTP login user; falls back to email_from, then email_to
    email_from: Optional[str] = None  # From: header; falls back to email_to
    email_to: Optional[str] = None  # the ONLY recipient the tool will ever send to
    # True -> SMTP_SSL (implicit TLS, usually port 465); False -> plain connect + STARTTLS (usually 587).
    email_use_ssl: bool = False
    # Every agent, keyed by name, read whole from [agents.*]. Nothing is defaulted in code: an agent's
    # capability is exactly what its table declares, and a capability no agent names reaches nothing.
    agents: dict[str, AgentConfig] = field(default_factory=dict)
    # Every reviewer, keyed by name, read whole from [reviewers.*]. Locked by default like [agents.*]
    # (see DEFAULT_LOCKED_CONFIG_KEYS): a reviewer's prompt is a declaration about how the assistant is
    # judged, and update_config is a tool the assistant holds.
    reviewers: dict[str, ReviewerConfig] = field(default_factory=dict)
    # The agent the user talks to, and the root of the delegation graph.
    entry_agent: str = "assistant"
    # Run independent tool calls in one turn concurrently, so several delegations overlap.
    concurrent_tools: bool = True
    # The tool-loop cap every agent runs under unless its own [agents.<name>].max_iterations overrides
    # it: the most real model calls one turn may make, the forced wrap-up excepted. Startup-only, like
    # the model and the effort above, since the value is baked into an Agent at construction and into
    # each spawn tool, so a live field could only report a change it had not made.
    #
    # This restates AIMU's own Agent default rather than being Optional, so the four construction sites
    # can pass it unconditionally instead of each guarding a None. Safe to restate only because there is
    # no tier beneath it (unlike [assistant.generation], where a defaulted value would shadow a model
    # card's tuned profile), and tests/test_aimu_compat.py pins the two so a change upstream is caught
    # rather than silently overridden.
    max_iterations: int = 10
    # The longest a model request may go without receiving anything, on every model client (agents, workers,
    # titles, reviewers, critics). Without it, Ollama's client waits forever on a stalled server and holds the
    # turn, and with it every exclusive gate hold, since a turn ends only when its request does. A *stall*
    # timeout rather than a total one, because Kokua streams and httpx times each read: a long answer that keeps
    # arriving never trips it. Sized for a local model's cold start and a long prompt's prefill, where nothing
    # arrives for minutes. 600 is the OpenAI and Anthropic SDKs' own default, so the shipped value changes only
    # the providers that had none. Startup-only: a client is built with it.
    request_timeout_seconds: float = 600.0
    # How long an Ollama server keeps a model loaded after each request: -1 for indefinitely, 0 to unload at
    # once. None sends nothing, leaving it to the server's OLLAMA_KEEP_ALIVE. See core/keep_alive.py.
    model_keep_alive_seconds: Optional[int] = None
    # Whether a new conversation's title is written by the model (core/titles.py) rather than left as
    # the first message truncated. Runtime-mutable, so it is also a CORE_RUNTIME_SETTINGS entry: the
    # spawn reads it per conversation, which is what makes a change apply with no restart.
    generate_titles: bool = True
    # Hot: one of ``CORE_RUNTIME_SETTINGS`` (config/table.py); read once per turn by ``TurnRunner``.
    capture_requests: bool = True
    # The default tier of tools that require interactive confirmation before each call, for every agent
    # that does not declare its own pair in [agents.<name>.tools] ([assistant.tools].confirm); see the
    # per-agent gate, core.interaction.HumanGate.approve. These run with full machine access. Emptying
    # both this and default_review turns default approvals off. Proactive turns auto-deny them.
    # Each entry names the toolset providing the tool: "<toolset>" or "<toolset>.*" for all of them,
    # "<toolset>.<tool>" for one, with "core" reserved for the tools no toolset provides. Resolved to
    # tool names at startup by core.approval.resolve_approval_policies, which rejects an entry gating nothing.
    # `fs_write` is named bare where the others name a tool, and the asymmetry is the point: that toolset
    # is `select(builtin.fs, include=builtin.unscoped)`, so it holds every writer AIMU puts in that group
    # and nothing else. Naming its two tools would gate today's writers and leave tomorrow's ungated on
    # an upgrade, which is the drift `toolsets/fs.py` selects by reach to avoid, reappearing one layer up.
    # `compute` cannot be named bare for the same reason in reverse: it carries `calculate`, which no gate
    # should stop.
    default_confirm: list[str] = field(default_factory=lambda: list(DEFAULT_CONFIRM))
    # Tools no reviewer may ever approve, whatever a review list names, in the same
    # vocabulary a confirm list uses. These change what may act *later* rather than acting once, so
    # the arguments a review was about stop constraining anything the moment the write lands: a waved
    # `update_config` can widen this very list, a waved `add_skill_script` writes a script that becomes a
    # tool, a waved `add_mcp_server` adds a tool source, and a waved `add_document_collection` grants a
    # folder. Naming one in a review list is a startup error. Editable, like every control in this section,
    # and only by hand: the shipped `security.*` lock pattern keeps update_config out of here.
    never_auto_approve: list[str] = field(default_factory=lambda: list(DEFAULT_NEVER_AUTO_APPROVE))
    # Whether a declared reviewer may approve a gated tool call in place of the user; which tools it may
    # be asked about is the `review` list of [assistant.tools] and [agents.<name>.tools]. Off by default, and
    # startup-only: the whole table is locked by `security.*`, so only a hand-edit changes it, and a hand-edit
    # can restart. A reviewer is named here and declared in
    # [reviewers.<name>]; naming more than one requires all of them to agree.
    auto_approval_enabled: bool = False
    auto_approval_reviewers: list[str] = field(default_factory=list)
    # The default tier of tools a reviewer is asked about before the user is ([assistant.tools].review).
    default_review: list[str] = field(default_factory=list)
    # Past this, the review escalates rather than being waited on any longer.
    auto_approval_timeout_seconds: float = 10.0
    # Most auto-approvals one turn may collect. A loop calling one tool twenty times must not collect
    # twenty approvals, and the cap bounds what the feature can cost per turn at the same time. Sized for
    # a delegating turn, since sub-agents spend from the same budget: one shell-heavy worker can use up a
    # smaller allowance by itself, and the rest of the turn then asks the user as if the feature were off.
    auto_approval_max_per_turn: int = 10
    # Which config keys update_config refuses. The user's to set: see store.locked_by for the pattern
    # forms, and store.LOCK_AXIOM for the one key no list can unlock.
    locked_config_keys: list[str] = field(default_factory=lambda: list(DEFAULT_LOCKED_CONFIG_KEYS))
    # Front end to run and, for the web front end, its bind address.
    frontend: str = "cli"
    host: str = "127.0.0.1"
    port: int = 8000
    # Origins whose pages may connect besides the page's own, for a proxy that rewrites the Host header.
    allowed_origins: list[str] = field(default_factory=list)
    # Logging level for the rotating file log under logs_path (configure_logging in logging_setup.py).
    log_level: str = "INFO"
    # Max per-conversation agents kept live in memory (AgentRegistry LRU cap). Evicted agents rebuild
    # from persisted state on next access, so the cap bounds memory, not correctness.
    agent_cache_cap: int = 8
    # Single root for all transient and user-provided content; the leaf paths below derive from it.
    data_dir: Path = field(default_factory=paths.data_dir)
    # The config.toml this assistant reads and writes. The add_mcp_server tool and the assistant's own
    # update_config tool both persist here; set from --config / $KOKUA_CONFIG by the CLI, else the
    # default $KOKUA_HOME/config.toml.
    config_path: Path = field(default_factory=paths.config_path)
    # Tasks declared in [scheduling.task.<name>], keyed by name, validated at startup so a bad table
    # fails here rather than becoming a task that quietly never fires. TaskService does not read this:
    # it re-reads the file on every operation, because a cancel between arming and firing must win over
    # any snapshot.
    scheduled_tasks: dict = field(default_factory=dict)
    # `default_model`'s answer, resolved on first use. Not an init argument: it is not a setting,
    # it is the one resolution of `model` this process performs.
    _resolved_default_model: Optional[str] = field(default=None, init=False, repr=False, compare=False)

    @property
    def default_model(self) -> str:
        """The model every agent runs on unless its own ``[agents.<name>].model`` names one.

        ``[assistant].model`` when the file sets it, and otherwise AIMU's own default, which is
        ``AIMU_LANGUAGE_MODEL`` if that is exported and a locally available model if it is not.
        Resolving it here rather than leaving it None is what keeps one answer in the process: the
        alternative is to hand None to AIMU at client construction and then ask the built client what
        it became, and the client cannot say. ``client.model`` is a resolved ``Model`` enum, which
        names a catalogued id and carries nothing else, so the ``@base_url`` in a default like
        ``ollama:qwen3.8:27b@http://gpu-box:11434`` is gone by the time anything reads it back. Every
        sub-agent Kokua rebuilt from that answer therefore ran against the provider default while the
        entry agent talked to the override, silently whenever a local server happened to be up.

        ``include_hf_cache=False`` matches what ``aio.client`` asks for, and is required rather than
        cosmetic: the aio surface cannot construct an in-process ``hf:`` model from a string, so a
        default resolved with the HuggingFace cache included could name a model no agent here can be
        built on.

        Raises ``ValueError`` (AIMU's, naming the remedies) when nothing is configured and nothing is
        locally available. That is the same failure the first client build already produced, arriving
        at the same moment, since this is what that build now asks for.

        Imported inside the property for the reason ``toolsets/capabilities.py`` gives for its own
        deferred AIMU import: config is resolved before ``aimu_compat.require_aimu`` runs, so a
        module-scope import here would turn a stale AIMU into a bare ImportError on invocations that
        precede the preflight, instead of the fix the preflight prints.
        """
        if self.model:
            return self.model
        if self._resolved_default_model is None:
            from aimu.models import resolve_default_text_model

            self._resolved_default_model = resolve_default_text_model(include_hf_cache=False)
        return self._resolved_default_model

    def model_for(self, agent_name: str) -> str:
        """The model ``agent_name`` runs on: its own declaration, else ``default_model`` above.

        Resolution is per agent and never inherited down the delegation graph, so a delegator that pins
        a model does not drag its workers onto it: a worker declaring nothing runs on the same default
        every other undeclared agent does. Total, never None: "nothing declared anywhere" is a question
        ``default_model`` answers rather than one every caller answers again for itself.
        """
        agent = self.agents.get(agent_name)
        return (agent.model if agent else None) or self.default_model

    def thinking_for(self, agent_name: str) -> Optional[Union[bool, str]]:
        """The reasoning effort ``agent_name`` runs at: its own declaration, else the ``[assistant]`` default.

        Resolved on ``is None`` rather than truthiness, which ``model_for`` above can afford but this
        cannot: ``thinking = false`` is a real declaration ("do not reason"), and an ``or`` would let a
        ``"high"`` default swallow it. This matches how AIMU's own per-run override tests the argument.

        Per agent and never inherited down the delegation graph, for the same reason the model is not:
        a delegator that reasons hard does not drag its workers up with it.
        """
        agent = self.agents.get(agent_name)
        declared = agent.thinking if agent else None
        return self.thinking if declared is None else declared

    def approval_entries_for(self, agent_name: str) -> tuple[list[str], list[str], str]:
        """``(confirm, review, source)`` for ``agent_name``: its own pair, else the ``[assistant.tools]`` pair.

        The pair is inherited whole, never per key. A per-key merge could hand an agent that declared only
        ``confirm`` an inherited ``review`` naming the same tool, and a tool in both lists has no single
        meaning. ``source`` names the table the entries came from so a startup error can point at the
        line to edit. A name not in ``agents`` (a composed worker) takes the default tier.
        """
        agent = self.agents.get(agent_name)
        if agent is not None and agent.confirm is not None and agent.review is not None:
            return agent.confirm, agent.review, f"[agents.{agent_name}.tools]"
        return self.default_confirm, self.default_review, DEFAULT_POLICY_SOURCE

    def generation_for(self, agent_name: str) -> dict:
        """The generation parameters ``agent_name`` runs with: ``[assistant.generation]``, per-key
        overridden by its own ``[agents.<name>.generation]``.

        Merged per key rather than table-for-table, so a context length set once at the top still
        applies to an agent that only wanted a colder temperature. Per agent and never inherited down
        the delegation graph, for the reason ``model_for`` and ``thinking_for`` are not: a delegator's
        tuning is not its workers'.

        An empty dict is the normal case, and the invariant the design rests on: **a key absent from
        the file is absent from the request**, which is what leaves a model card's own tuned profile in
        force. This tier sits above that profile in AIMU's precedence chain, so anything defaulted here
        would silently replace a card's recommendation.

        A fresh dict every call: the caller assigns it to a live client's ``default_generate_kwargs``,
        which that client may then mutate.
        """
        agent = self.agents.get(agent_name)
        return {**self.generation, **(agent.generation if agent else {})}

    def max_iterations_for(self, agent_name: str) -> int:
        """The tool-loop cap ``agent_name`` runs under: its own declaration, else the ``[assistant]`` default.

        Per agent and never inherited down the delegation graph, for the reason ``model_for`` and
        ``thinking_for`` are not: a delegator given a long leash does not drag its workers along. What
        makes that hold at the spawn sites is that they are built with ``self.max_iterations`` rather
        than with this method's answer for the delegator; see ``core.agents._spawn_tool``.

        Resolved on ``is None`` for the field's type, not because a falsy declaration is meaningful. That
        is the difference from ``thinking_for``, where ``thinking = false`` is a real declaration an
        ``or`` would swallow. Here the parse layer rejects ``0``, so every declared value is truthy and
        an ``or`` would behave identically today. ``is None`` simply does not depend on that floor
        staying in place.
        """
        agent = self.agents.get(agent_name)
        declared = agent.max_iterations if agent else None
        return self.max_iterations if declared is None else declared

    def reviewer_for(self, name: str) -> ResolvedReviewer:
        """The persona reviewer ``name`` runs with: its own ``[reviewers.<name>]`` table over the
        ``[assistant]`` tiers.

        Each field resolves by the same rule its agent counterpart does, and for the same reasons:
        ``model`` on truthiness, ``thinking`` on ``is None`` (because ``thinking = false`` is a real
        declaration an ``or`` would swallow), and ``generation`` merged per key so a reviewer that
        wanted only a colder temperature keeps the default's context length. A fresh ``generation``
        dict every call, because the caller assigns it to a live client's
        ``default_generate_kwargs``, which that client may then mutate.

        Answers for an undeclared name rather than raising: a consumer that requires a table says so
        itself with an error naming the config fix, which is a better message than a KeyError from here.
        """
        reviewer = self.reviewers.get(name)
        declared_thinking = reviewer.thinking if reviewer else None
        return ResolvedReviewer(
            name=name,
            model=(reviewer.model if reviewer else None) or self.default_model,
            thinking=self.thinking if declared_thinking is None else declared_thinking,
            generation={**self.generation, **(reviewer.generation if reviewer else {})},
            system_message=(reviewer.system_message if reviewer else ""),
            request_timeout_seconds=self.request_timeout_seconds,
            model_keep_alive_seconds=self.model_keep_alive_seconds,
        )

    @property
    def skills_dir(self) -> Path:
        return self.data_dir / "skills"

    @property
    def profile_path(self) -> Path:
        return self.data_dir / "profile.md"

    @property
    def sessions_path(self) -> Path:
        return self.data_dir / "sessions.json"

    @property
    def lifecycle_note_path(self) -> Path:
        return self.data_dir / "lifecycle-note.json"

    @property
    def topics_path(self) -> Path:
        """What the `memory` toolset remembers: one Markdown file per topic."""
        return self.data_dir / "topics"

    @property
    def memory_path(self) -> Path:
        """The vector store `memory` used before topic files. Read once, to import it, and never changed."""
        return self.data_dir / "memory"

    @property
    def memory_import_path(self) -> Path:
        """Records that `memory_path` was imported, and whether the user has been told."""
        return self.data_dir / "memory-import.json"

    @property
    def documents_path(self) -> Path:
        return self.data_dir / "documents"

    @property
    def index_dir(self) -> Path:
        """Each document collection's search index, at ``<name>/``, and the topic files', at ``memory/`` (which
        no collection can be called, since it is a toolset's name). A cache derived from the folder it
        indexes, so it lives here and never inside a collection, where a vault would sync and show it."""
        return self.data_dir / "index"

    @property
    def pages_path(self) -> Path:
        """Pages the `web` toolset's `fetch_page` stored, as plain files. Never pruned automatically."""
        return self.data_dir / "pages"

    @property
    def downloads_path(self) -> Path:
        """Generated artifacts (PDFs, exported conversation Markdown) the web UI serves at /download.
        Kept out of ``documents_path`` because every PDF and Markdown file there is indexed and searched
        as a document in the built-in collection, and these are Kokua's output, not the user's documents."""
        return self.data_dir / "downloads"

    @property
    def images_path(self) -> Path:
        """Uploaded and generated images the web UI serves at /images. Sessions store only a
        ``/images/<name>`` reference into this folder (never inline base64), so ``sessions.json`` stays
        small; the bytes are re-read here and base64-inlined only when a turn is sent to the model. Kept
        out of ``documents_path``, which holds documents only."""
        return self.data_dir / "images"

    @property
    def attachments_path(self) -> Path:
        """Documents attached to a message, served by the web UI at /attachments. Kept out of
        ``documents_path`` because they belong to the message they rode, not to a collection, and are
        never indexed or searched; see ``kokua/attachments.py``."""
        return self.data_dir / "attachments"

    @property
    def payloads_path(self) -> Path:
        """Oversized sub-agent tool responses the web UI serves at /payloads. Sessions store a short
        ``/payloads/<name>`` reference plus a preview, never the whole response, so ``sessions.json``
        stays small; see ``payloads.py``. Kept out of ``documents_path``, which holds documents only, and
        these are not documents the user wrote."""
        return self.data_dir / "payloads"

    @property
    def task_runs_path(self) -> Path:
        """Each scheduled task's recent runs. State the app records, not a declaration a user writes, so
        it lives under ``data/`` rather than in config.toml."""
        return self.data_dir / "task_runs.json"

    @property
    def logs_path(self) -> Path:
        """Directory for the rotating diagnostic log (kokua.log). See logging_setup.configure_logging."""
        return self.data_dir / "logs"
