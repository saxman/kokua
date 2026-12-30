"""The ``capabilities`` toolset: the registry an agent can read, and a sub-agent it can compose from it.

No registry is defined here. ``ToolsetRegistry`` already indexes every capability by name with a
description and a provider label, and reaches this module as ``ctx.state.registry``; what was missing
was a view of it a model can read and a way to act on what the view shows.

Discovery never calls ``Toolset.build``. Building has real side effects -- ``memory`` opens a
store and creates its folder, an MCP toolset touches live connections, a
plugin's build may fail -- and none of them should be paid to answer a question about what exists. That
is also why ``Toolset`` grows no field listing its tool names: a second declaration of what a toolset
contains could drift from what ``build`` returns, and the description is what the model picks by
anyway, exactly as it picks a skill from its catalogue.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Callable, Mapping, Optional

from aimu.tools import tool
from aimu.tools.context import ToolContext

from kokua.config import ConfigError
from kokua.registry.registry import Setting, Toolset, ToolsetError, build_tools, select

if TYPE_CHECKING:
    from kokua.config.schema import AssistantConfig
    from kokua.registry.context import LiveState, ToolsetContext

#: The registry name this toolset is installed under. Defined once so `TOOLSET` and the guard in
#: `_compose_spec` that refuses to hand a composed sub-agent this name cannot drift apart.
TOOLSET_NAME = "capabilities"

DEFAULT_MAX_DEPTH = 1

#: The ``[capabilities]`` section of config.toml, owned here rather than by ``AssistantConfig``. Hot
#: because a runaway composition is something a user wants to rein in mid-session, without a restart.
CAPABILITIES_SETTINGS: tuple[Setting, ...] = (Setting("max_depth", int, DEFAULT_MAX_DEPTH, hot=True),)

DEFAULT_SUBAGENT_NAME = "composed"

DEFAULT_SUBAGENT_INSTRUCTIONS = (
    "You are a sub-agent composed for one task. Complete it with the tools you have been given and "
    "return a single, complete answer."
)

# Prefixed so the string can never equal an agent name from config.toml. `select` rejects an
# entry_point_only toolset by comparing its `agent` argument to the entry point, and the sub-agent's
# name is chosen by the model: an unprefixed "assistant" would resolve `skills` for it and then reach
# `build` with agent=None, where the skill script tool needs a live agent. A colon cannot appear in a
# TOML bare key, so the two namespaces cannot meet.
_SELECT_LABEL = "composed:{name}"


def _compose_spec(
    name: str,
    tools: list[str],
    instructions: str,
    state: "LiveState",
    *,
    extra_tools: list | None,
    model: str | None,
) -> dict:
    """Kokua's worker dict for one composed sub-agent, which ``build_worker`` turns into an agent.

    Not what AIMU is handed: ``aimu_spec`` projects the label, model, and generation parameters out of it.

    Raises ``ToolsetError`` when a name does not resolve, or resolves to a toolset that builds no tools,
    which the calling tool turns into text rather than letting it propagate: a raising tool breaks the
    agent's tool loop. Naming this toolset itself
    among ``tools`` is one such rejection, checked before ``select`` runs so the message is specific
    rather than a generic resolution error: it is also the escape hatch that would defeat the depth
    cap, since a sub-agent handed a fresh ``compose_subagent`` of its own would read the cap again from
    scratch instead of spending down the budget the caller already holds. That check strips and
    lowercases each name, because a variant spelling falling through to ``select`` would be answered
    with a list of available toolsets that names ``capabilities``, re-advertising the one name this
    refuses.

    ``extra_tools`` is placed, not built. Whether a composed sub-agent may compose another, and look
    itself up in
    the catalogue to do so, is a question about the depth budget, which belongs to the tool that owns the
    recursion; keeping it out of here means these two functions are not mutually recursive and this
    one stays a pure translation from names to a spec.
    """
    # Function-scope like its neighbours below, and load-bearing for the same reason: importing this
    # module alone (which is all `discover_toolsets` does to find `TOOLSET`) leaves `kokua.core` out
    # of `sys.modules` entirely, since nothing at this module's own top level reaches for it. A
    # module-scope import here would pull in `kokua.core.__init__`, which imports `assistant.py`, which
    # (through `core/build.py`) reaches back into `toolsets/` -- the same cycle `make_worker_spawn_tool`'s
    # import below is deferred to dodge.
    from kokua.core.messaging import WORKER_SOURCE
    from kokua.core.server_status import server_refusal
    from kokua.registry.context import ToolsetContext

    if any(requested.strip().lower() == TOOLSET_NAME for requested in tools):
        raise ToolsetError(
            f"{TOOLSET_NAME!r} cannot be given to a composed sub-agent: how deep composition may nest is "
            "governed by [capabilities].max_depth, not by naming this toolset, and a composed sub-agent "
            "receives its own discovery and composition tools when depth remains."
        )
    config = state.config
    selected = select(tools, state.registry, agent=_SELECT_LABEL.format(name=name), entry_point=config.entry_agent)
    # agent=None is what a spawned sub-agent always gets. The one toolset needing a live agent object is
    # entry-point-only, and `select` above has already rejected it here. The ad-hoc label is the honest
    # value for `agent_name`: it names no `[agents.*]` table, so every per-agent accessor answers with
    # the `[assistant]` defaults, which is the tier this sub-agent actually runs on.
    context = ToolsetContext(state=state, agent=None, agent_name=name)
    # Before any build: a server still connecting would build empty and read below as one with no tools.
    for toolset in selected:
        refusal = server_refusal(state, toolset.name)
        if refusal is not None:
            raise ToolsetError(str(refusal))
    # Built one toolset at a time so a toolset that yields nothing can be named. Some do that on purpose
    # when unconfigured (`image` without AIMU_IMAGE_MODEL, `github_backup` without its token), and
    # `planning` always does for a worker, which has no channel to run its command on. Composing anyway
    # hands the model a worker without the tool its task depends on and no word of why, so it
    # delegates the same request again a level down until the depth cap runs out.
    built_by_toolset = [(toolset, build_tools([toolset], context)) for toolset in selected]
    empty = [toolset for toolset, tools in built_by_toolset if not tools]
    if empty:
        named = "; ".join(f"{toolset.name!r} ({toolset.description})" for toolset in empty)
        raise ToolsetError(
            f"these capabilities provide no tools on this machine right now, so a sub-agent given them could "
            f"not use them: {named}. Do not compose another sub-agent for them; compose without them, or tell "
            "the user what they need."
        )
    # First wins on a shared tool name, matching what `build_tools` does across a list.
    built = []
    seen: set[str] = set()
    for _, tools in built_by_toolset:
        for fn in tools:
            if fn.__name__ not in seen:
                seen.add(fn.__name__)
                built.append(fn)
    if extra_tools:
        built = built + list(extra_tools)
    opener = instructions.strip() or DEFAULT_SUBAGENT_INSTRUCTIONS
    spec: dict = {
        "system_message": "".join([opener] + [text for toolset in selected if (text := toolset.guidance_for(config))]),
        "tools": built,
    }
    # Written unconditionally, the same way `build_agent_specs` writes it for a declared worker (see
    # `core/agents.py`): a composed worker is a worker, and without a reader of its own it never mints
    # an address, so `core/messaging.py`'s `current_address` is left holding whatever this call's own
    # caller set, and `send_message` would attribute a composed worker's message to the agent that
    # composed it. `WORKER_SOURCE`, never `ENTRY_SOURCE`, for the same reason it is a worker's choice
    # there: this is an independent run, not the conversation's own cursor.
    spec["inbox"] = WORKER_SOURCE
    # The label cannot equal a declared agent's name (validate_agents refuses ':' in one), so a composed
    # worker always gets the default tier.
    spec["tool_approval"] = state.gate_for(_SELECT_LABEL.format(name=name))
    if model:
        spec["model"] = model
    # Resolved rather than declared, for the reason `build_agent_specs` resolves them: a missing
    # key means "no tier" to `build_worker` and to AIMU's client build, so an undeclared agent would skip the
    # [assistant] defaults instead of inheriting them. Both accessors fall back to those defaults for a name
    # absent from [agents.*], which a composed sub-agent's always is.
    thinking = config.thinking_for(name)
    if thinking is not None:
        spec["thinking"] = thinking
    generation = config.generation_for(name)
    if generation:
        spec["generate_kwargs"] = generation
    return spec


def _catalogue(registry: Mapping[str, Toolset], filter_text: str) -> str:
    """One line per registry entry except this toolset's own, sorted by name: name, provider,
    description. A toolset granted in parts gets a second line naming them, since a part is a name
    ``compose_subagent`` accepts and a model can only pass the names it has been shown.

    ``providers`` is read defensively because ``LiveState.registry`` is typed as a plain dict and a
    state built by hand may carry one; a missing provider map should degrade to an unlabeled line
    rather than break discovery. This toolset's own entry is left out: the agent reading the catalogue
    already holds it, so listing it back is noise, and naming it to ``compose_subagent`` only earns a
    rejection.
    """
    providers = getattr(registry, "providers", {})
    parts_of: dict[str, list[str]] = {}
    for part, (owner, _) in getattr(registry, "parts", {}).items():
        parts_of.setdefault(owner, []).append(part)
    needle = filter_text.strip().lower()
    lines = []
    for name in sorted(registry):
        parts = sorted(parts_of.get(name, []))
        searched = [name, registry[name].description, *parts]
        if name == TOOLSET_NAME or (needle and not any(needle in text.lower() for text in searched)):
            continue
        lines.append(f"{name} [{providers.get(name, 'unknown')}]: {registry[name].description}")
        if parts:
            lines.append(f"  parts: {', '.join(parts)} (name one instead of {name!r} to grant only that part)")
    if not lines:
        return f"No capability matches {filter_text!r}. Call list_capabilities with no filter to see them all."
    return "\n".join(lines)


def max_depth(config: "AssistantConfig") -> int:
    """The configured composition cap, floored at zero.

    Read from ``toolset_settings`` at call time rather than closed over at build time: ``build`` runs
    once per conversation agent, so a build-time read would leave a hot change stranded until restart.
    """
    configured = config.toolset_settings.get(TOOLSET_NAME, {}).get("max_depth", DEFAULT_MAX_DEPTH)
    return max(0, int(configured))


def _make_list_tool(state: "LiveState") -> Callable:
    """``list_capabilities``, factored out so the real agent and a composed sub-agent with depth remaining
    share one definition rather than each holding a copy that could drift.
    """

    @tool
    async def list_capabilities(filter: str = "") -> str:
        """List every capability installed on this machine other than this one, whether or not you
        currently hold it.

        Each line is a capability name, the kind of provider it came from, and what it does. A
        capability that can be granted in narrower parts lists them on the line beneath it. Use this
        when a task needs something none of your own tools and none of your named sub-agent roles
        cover, or when its output would flood your context, then pass the names you need to
        compose_subagent.

        Args:
            filter: Optional. Show only capabilities whose name or description contains this text.
        """
        return _catalogue(state.registry, filter)

    return list_capabilities


def _make_compose_tool(
    state: "LiveState", *, remaining_depth: int | None, model: str | None, backgrounds: bool = False
) -> Callable:
    """``compose_subagent`` with ``remaining_depth`` compositions left to the agent holding it.

    ``None`` means "read the cap when called", which is what the tool given to a real agent is built
    with. A nested tool carries a concrete count instead, so lowering the cap mid-turn cannot extend a
    chain that is already running.

    ``backgrounds`` is true only for the entry agent's tool: a declared worker holding ``capabilities`` gets the
    same unspent depth, but neither it nor a nested composer has a conversation of its own to report back into.

    The recursion lives here and only here. Since a composed sub-agent refers to no declared agent, there
    is no graph for ``validate_agents`` to prove acyclic, so this decrement is the whole termination
    argument, and it is a closure variable precisely so nothing the model writes can influence it. That
    is also why a composed sub-agent is never handed this toolset's own name to select on its own
    behalf: naming it would let it rebuild a fresh, full-budget ``compose_subagent``, bypassing the
    count entirely; ``_compose_spec`` refuses that name outright, and one that still has budget is
    instead handed the pair of tools directly, below.
    """

    @tool
    async def compose_subagent(
        name: str,
        task: str,
        tools: list[str],
        instructions: str,
        background: bool = False,
        ctx: Optional[ToolContext] = None,
    ) -> str:
        """Build a sub-agent with exactly the capabilities a task needs, run one task on it, and return
        its answer.

        If one of your named sub-agent roles fits, prefer spawn_subagent with that role: it costs one
        fewer step and carries instructions already written for its job. Use this when no role fits.
        Call list_capabilities first to see what the names are. The sub-agent shares no history with
        you, so the task must be self-contained, and it is discarded afterwards.

        Args:
            name: A short kebab-case label for this sub-agent, used in the logs and the sub-agent
                card, e.g. "quote-checker".
            task: The complete, self-contained task for it to carry out.
            tools: The capability names to give it, from list_capabilities, e.g. ["web", "compute"].
                A part listed beneath a capability grants only that part of it.
            instructions: Its standing instructions: its role, and how to report back.
            background: Set true to start the sub-agent and return at once, without waiting for its answer.
                It keeps working after this reply ends, and its result arrives later as a message beginning
                "[Background task ...". Use it for work that takes many rounds and that your current reply
                does not depend on, such as researching a topic while you carry on with the user. Leave it
                false when you need the answer to reply, or for a short task. After starting one, tell the
                user it is running and carry on; do not wait for it or poll it. The user can stop it, and
                so can you with stop_background_task.
        """
        label = name.strip() or DEFAULT_SUBAGENT_NAME
        review_context = None
        if background:
            # Imported here for the cycle the other function-scope imports in this module dodge.
            from kokua.core.auto_approval import current_review_context

            # Sub-agents first: the worker inherits this call's spawn contextvars, which is safe only because
            # a worker that could itself start background work is never built.
            if not backgrounds:
                return "Background work can only be started by the agent the user talks to, not by a sub-agent."
            review_context = current_review_context.get()
            if review_context is None:
                return (
                    "This is an unattended run, so a background sub-agent is refused: nobody could approve its "
                    "tool calls or hear its result. Run it in the foreground instead."
                )
            if review_context.completion:
                return (
                    "This turn reports a background task's result, and background work starts only from a turn "
                    "the user typed. Run it in the foreground, or tell the user and let them ask for it."
                )
            if review_context.model_written:
                return (
                    "This conversation opened with a message you wrote, and background work starts only from a turn "
                    "the user typed. Run it in the foreground, or wait for the user to reply."
                )
            if state.background is None:
                return "Background sub-agents are not available in this session. Run it in the foreground instead."
        if not tools:
            return (
                f"No capabilities named for {label!r}. Call list_capabilities to see what is installed, "
                "then pass the names this task needs."
            )
        depth = max_depth(state.config) if remaining_depth is None else remaining_depth
        if depth <= 0:
            return "Composing a sub-agent is switched off: [capabilities].max_depth is 0. Ask the user to raise it."
        # A call spends one, so the sub-agent gets discovery and a composition tool of its own only
        # while a composition would remain after this one; the two are handed together because a
        # compose_subagent with no way to look up names is useless to whatever holds it.
        nested = _make_compose_tool(state, remaining_depth=depth - 1, model=model) if depth > 1 else None
        extra_tools = [_make_list_tool(state), nested] if nested is not None else None
        try:
            spec = _compose_spec(label, tools, instructions, state, extra_tools=extra_tools, model=model)
        except ToolsetError as error:
            return f"Could not compose {label!r}: {error}"
        except ConfigError as error:
            # The approval hook refusing a build: a gate entry that matches nothing once its toolset
            # built. It is the user's config to fix, so the user is told, as for a refused load.
            if state.alert_soon is not None:
                state.alert_soon(f"Composing {label} failed: {error}")
            return f"Could not compose {label!r}: {error}"
        # Function-scope because core/build.py reaches toolsets/, so a module-scope import of core.agents
        # here would close that cycle.
        from kokua.core.agents import make_worker_spawn_tool
        from kokua.core.subagents import spawn_call
        from kokua.core.transcripts import COMPOSE_SUBAGENT_TOOL_NAME

        # `build_worker` falls back to the global cap and window: a composed worker is built per call and
        # no [agents.*] table describes it.
        spawn = make_worker_spawn_tool(state.config, state, model, {label: spec})
        # The worker's card stands in for this call's own tool block, so it carries what the call
        # was given, the capability names above all, which nothing else on the card would show.
        arguments = {"name": name, "tools": tools, "instructions": instructions, "task": task}
        if review_context is not None:
            from kokua.channels.web import streaming_conversation
            from kokua.core.background import BackgroundRefused

            async def run(handle: str) -> str:
                # Set inside the worker's own context, which is a copy of this call's, so the card learns
                # which handle to offer a stop control for.
                background_token = spawn_call.set(
                    {"tool": COMPOSE_SUBAGENT_TOOL_NAME, "arguments": {**arguments, "background": handle}}
                )
                try:
                    return await spawn(label, task, ctx=ctx)
                finally:
                    spawn_call.reset(background_token)

            try:
                handle = state.background.start(
                    streaming_conversation.get(), label, task, request=review_context.request, run=run
                )
            except BackgroundRefused as refused:
                return f"Not started: {refused} Run it in the foreground or try again afterwards."
            return (
                f"Started background task {handle} ({label}). Its result will arrive later as a message; tell the "
                "user it is running and carry on. Do not wait for it or poll for it."
            )
        token = spawn_call.set({"tool": COMPOSE_SUBAGENT_TOOL_NAME, "arguments": arguments})
        try:
            # `ctx` is the run that called this tool, injected by the loop and invisible to the model.
            # Handing it on parents the worker's run to it, the way AIMU's spawn tool does when the loop
            # calls that tool itself; called directly from here, the spawn tool would otherwise start an
            # unparented run, and a run with no parent never reaches the card standing in for it.
            return await spawn(label, task, ctx=ctx)
        finally:
            spawn_call.reset(token)

    return compose_subagent


def _make_background_tools(state: "LiveState") -> list[Callable]:
    """``list_background_tasks`` and ``stop_background_task``, scoped to the conversation being served."""
    from kokua.channels.web import streaming_conversation

    @tool
    async def list_background_tasks() -> str:
        """List the background sub-agents still running in this conversation: handle, name, how long each
        has run, and its task. Finished ones are not listed; their results arrive as messages."""
        if state.background is None:
            return "There are no background tasks."
        workers = state.background.running(streaming_conversation.get())
        if not workers:
            return "There are no background tasks running in this conversation."
        now = time.monotonic()
        lines = []
        for worker in workers:
            seconds = int(now - worker.started)
            elapsed = f"{seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"{seconds}s"
            lines.append(f"{worker.handle} ({worker.label}, running {elapsed}): {worker.task[:120]}")
        return "\n".join(lines)

    @tool
    async def stop_background_task(handle: str) -> str:
        """Stop a background sub-agent started with compose_subagent(background=True). Its work so far is
        lost, and you will receive a message saying it was stopped.

        Args:
            handle: The handle compose_subagent returned, e.g. "bg-1".
        """
        unknown = f"There is no running background task {handle!r} in this conversation."
        if state.background is None:
            return unknown
        mine = {worker.handle for worker in state.background.running(streaming_conversation.get())}
        if handle not in mine or not state.background.stop(handle):
            return unknown
        return f"Stopping background task {handle}. You will receive a message when it has stopped."

    return [list_background_tasks, stop_background_task]


def make_capability_tools(ctx: "ToolsetContext") -> list:
    state = ctx.state
    # The one default the process resolved, which is also what `make_delegation_tool` builds its spawn
    # tool with: a composed worker and a declared one run on the same model. Read from the config and
    # not from `ctx.agent`'s client, which answers with a resolved enum and so cannot report the
    # endpoint a default may carry. See `AssistantConfig.default_model`.
    model = state.config.default_model
    # Background work is the entry agent's alone, so a declared worker holding this toolset gets no controls for it.
    entry = ctx.agent_name == state.config.entry_agent
    tools = [_make_list_tool(state), _make_compose_tool(state, remaining_depth=None, model=model, backgrounds=entry)]
    return tools + (_make_background_tools(state) if entry else [])


# Ranked deliberately. `spawn_subagent`'s roles and `compose_subagent` are two routes to the same place,
# and a model given both with nothing to choose between them picks arbitrarily. A declared role wins by
# default because its instructions were written for its job, where a composed sub-agent's are written
# in the moment.
CAPABILITIES_GUIDANCE = (
    " You can see every capability installed on this machine, not only the ones you hold. Answer directly with "
    "your own tools by default: a sub-agent costs extra model calls and tokens, and it starts knowing nothing "
    "you know. Compose one only when its tool output would flood your context (many pages, long files, "
    "verbose command output), when the task splits into independent subtasks that do not need each other's "
    "results, or when it needs a capability you do not hold; never for a single lookup or a short task. First "
    "check whether one of your `spawn_subagent` roles already covers it. If none does, call "
    "`list_capabilities` to find the capability names, then `compose_subagent` to build a sub-agent holding "
    "exactly those and give it a self-contained task."
)

# The one sentence an agent deferring this toolset reads before deciding whether to load it, since a deferred
# toolset is otherwise only a name in the prompt. Context isolation leads and speed is not mentioned: on one
# local model server, workers usually run one after another, so the case for delegating is the caller's
# context, not wall time.
CAPABILITIES_DEFERRED_GUIDANCE = (
    " Answer directly by default. Load `capabilities` to compose a sub-agent only when a task's material is too "
    "large to bring into your own context, splits into independent subtasks, or needs a capability you do not "
    "hold; never for a single lookup or a short task, since each sub-agent costs extra model calls and tokens."
)

TOOLSET = Toolset(
    name=TOOLSET_NAME,
    description=(
        "Compose a sub-agent from any installed capability, for material too large for your own context, for "
        "independent subtasks, or for a capability you do not hold; not for a lookup or a short task."
    ),
    build=make_capability_tools,
    guidance=CAPABILITIES_GUIDANCE,
    deferred_guidance=CAPABILITIES_DEFERRED_GUIDANCE,
    settings=CAPABILITIES_SETTINGS,
    # Discovering and composing is how an agent manages its own work rather than a domain capability,
    # so a lean supervisor declaring only it still reads as lean to the delegation guidance.
    cross_cutting=True,
)
