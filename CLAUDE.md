# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is for

**Kokua exists so people can learn how agentic systems work.** It is a working assistant, because you
only learn what an agent costs in tokens, time, failures, and risk by running one on real tasks, and
every part of it is open to inspection. People learn from it three ways, and the project depends on all
three. They **read it** (a core small enough to hold in your head, each module saying why it
is shaped as it is), they **run it** (reasoning, tool calls, results, sub-agent cards, and plan phases
on by default, so the loop is visible as it runs), and they **extend it** (capability arrives
through the same plugin interface Kokua's own capabilities use, so what you read is what you would write). The full
statement, and the six principles that serve it, are in
[docs/explanation/design-principles.md](docs/explanation/design-principles.md).

Consequences for work in this repository:

- **Docs are part of the change.** A behavior change that lands without its explanation is unfinished.
  `README.md`, `CHANGELOG.md`, and the relevant page under `docs/` go in the same commit as the code. A
  new page under `docs/` needs a `nav` entry in `mkdocs.yml`, or the strict build fails; a link out of
  `docs/` naming a repository path or a published-site slug that does not exist is caught by
  `tests/test_docs.py`, since the build does not check it.
- **Between two working designs, take the one a newcomer follows faster.** An abstraction that saves
  lines and costs a reader a jump is a bad trade here even when it is the tidier code.
- **Growth has to teach something.** A change that enlarges what a newcomer must hold in their head
  without demonstrating something new about agentic systems belongs in a plugin. The files in
  `docs/index.md`'s reading order have line caps in `tests/test_docs.py` (`READING_PATH_BUDGET`), prose
  included. Over a cap, cut history from docstrings or move a skippable concern out; raising a cap is a
  decision to put to the user, not a fix.

## Commands

```bash
uv sync --all-extras                     # install; pulls the editable sibling ../aimu (see below)
uv run pytest -q                         # full test suite (mock-only: no model, network, or keys; e2e deselected)
uv run pytest tests/frontends/test_web.py -q             # one module (tests/ mirrors src/kokua/)
uv run pytest -m e2e                      # opt-in browser UI tests (needs `playwright install chromium`)
uv run ruff check . && uv run ruff format --check .      # lint (format with `ruff format .`)
uv run mkdocs serve                       # preview the docs site (http://127.0.0.1:8000; same port as
                                          # `kokua --frontend web` below, so don't run both at once)
uv run mkdocs build --strict              # what CI builds; broken link or off-nav page fails
uv run kokua --frontend web              # run the web UI (or `kokua-web`); `kokua` alone is the CLI
uv run kokua config init                 # scaffold $KOKUA_HOME/config.toml from the documented example
uv run kokua config check                # read-only: is that file valid, and behind the shipped defaults?
uv run kokua skills list                 # skills bundled in ./skills (outside the package, not in the wheel)
uv run kokua skills install [name...]    # copy them into $KOKUA_HOME/data/skills
uv run kokua agents                      # each agent's availability, and what asks first, as the config declares it
uv run kokua export [id-or-prefix]       # write a saved conversation to Markdown; --full, -o, -o -
uv run --with build python -m build      # build sdist + wheel (what CI's `package` job verifies)
```

Line length is 120 (configured in `pyproject.toml`). Run lint + tests before committing; update
`CHANGELOG.md` and `README.md` when you change behavior or the public surface.

## AIMU dependency (important)

Kokua is built on the [AIMU](https://github.com/saxman/aimu) library and requires `aimu>=0.50.0`. That
floor is the requirement that ships in the wheel. Separately, `[tool.uv.sources]` points AIMU at
`{ path = "../aimu", editable = true }`, so `uv sync` here installs the sibling checkout live: the two
projects are developed together and architectural changes move code across the boundary.

Consequences for working in this repo:

- **The version floor does not constrain your sibling checkout.** uv installs a path source without
  checking it against the specifier (a declared `aimu>=0.99.0` installs a 0.13.1 sibling and locks it
  without complaint), so `>=0.50.0` governs an installed Kokua and nothing about your working copy.
- **So a sibling on an older branch is the failure mode to expect, and the startup preflight is what
  catches it.** `kokua.aimu_compat` checks the version floor plus one capability probe, and prints the
  fix. The floor catches capabilities that are not importable symbols (a changed default, a bug fix); the
  probe catches an editable checkout whose version string reads new enough while its code does not.
  AIMU 0.50.0 is the current floor, for `AsyncModelClient.model_keep_alive_seconds`, which is also
  the probe. Why each, and the rules for choosing a probe, are in `aimu_compat`'s
  docstring; what a probe cannot see is pinned by behavior in `tests/test_aimu_compat.py`.
- **If you add a Kokua feature needing a newer AIMU,** raise `MINIMUM_AIMU` and the `pyproject.toml`
  floor in the same commit, and move the probe only if `aimu_compat`'s rules say to.
  `tests/test_aimu_compat.py` pins `MINIMUM_AIMU` against the specifier, and against every floor stated
  in the present tense in this file, `README.md`, `docs/index.md`, `CHANGELOG.md`,
  `docs/explanation/architecture.md`, and `.github/workflows/ci.yml`. Past-tense history beside those
  claims stays as written.
- **Without `../aimu`** (CI, a fresh clone, or just running Kokua), `uv sync --no-sources` resolves AIMU
  from PyPI, with no edit to `pyproject.toml`.
- **Both console scripts route through `kokua.cli`** so they share that preflight. `kokua-web` is
  `cli:main_web`, not `frontends.web:main`, because importing the web front end pulls in the AIMU surface
  the preflight checks.

## Design principles

Six principles decide what belongs in this repository, and each of them serves the goal above: 1 and 2
keep Kokua readable, 3 and 4 keep it observable, 5 keeps it runnable by anyone who clones it, and 6
keeps its capability yours to bound.
Check a proposed change against them; a change that serves none probably belongs in a plugin. Full
rationale, with the code that backs each claim, is in
[docs/explanation/design-principles.md](docs/explanation/design-principles.md).

1. **A small, transport-agnostic core.** The assistant knows a `Channel`, not a terminal or a socket.
   Every optional rich frame degrades once, in `ChannelUI`, to a documented fallback. No
   `isinstance(channel, WebChannel)` in `core/` or `workflows/`.
2. **Grow by plugin, not by core change.** Capability arrives as a `FrontEnd` or a `Toolset`. A third
   party's arrives through the `kokua.frontends` / `kokua.toolsets` entry-point groups, and **every one of
   the 26 toolsets Kokua ships arrives the same way**, listed in `pyproject.toml`'s
   `[project.entry-points."kokua.toolsets"]` table beside where a third party's entry would go. There is no
   second route and no index in code: that table *is* the index, and
   `tests/toolsets/test_registration.py` pins it against `src/kokua/toolsets/` in both directions so a
   module nobody registered, or an entry naming no module, fails the suite instead of producing a toolset
   that silently does not exist. Each entry key must equal its module name and its `TOOLSET.name`
   (`register` keys on the last of those, and the key feeds only the provenance label, so a mismatch is
   otherwise silent). A `Toolset` may also carry a `Workflow`, a named turn strategy: an agent gets the
   workflow's `/`-command the same way it gets the toolset's tools, by naming the toolset in
   `[agents.<name>.tools].available`. `planning` is the one toolset that does that and contributes no tools at all.
   A `Toolset` may also declare *parts* (`parts` / `build_parts`), narrower grants its config derives:
   `documents` has `<collection>` (read) and `<collection>_write` per `[[documents.collection]]`. `select`
   resolves a part back into the one toolset, so residency is per toolset and an approval entry names the
   toolset, never a part ([docs/explanation/retrieval.md](docs/explanation/retrieval.md) says why).
   Its corollary: **a capability is declared, never defaulted**, which in the terms of
   [docs/explanation/tool-access.md](docs/explanation/tool-access.md) is *availability is declared, never
   defaulted*: availability is one of three axes (what an agent may call, what is in its context, what
   asks first), each its own key, and only the approval pair may be inherited. An agent holds exactly
   the toolsets its `[agents.<name>.tools].available` names, plus the delegate a non-empty `delegates_to` earns it; no code path
   grants a capability the table did not declare, and no flag can disagree with one. **`available = "all"`
   is one value a declaration can take,** not a default: every installed toolset, expanded by
   `agents.available_for` in `TRUST_ORDER` (Kokua's own, plugins, skills, MCP servers) so a remote tool
   never shadows a shipped one among toolsets built together (a deferred load keeps whichever tool
   arrived first), minus `entry_point_only` toolsets on a worker, never the `core` tools, and
   always with a `resident` list. Skills written mid-session reach an `"all"` worker on its next spawn
   (`build.refresh_skills`); MCP servers added at runtime wait for a reload or restart, because a new server is a new
   trust path and a skill is not. The config holds it as the sentinel `ALL_TOOLSETS`, which raises if
   iterated, so every reader goes through `available_for`. `compose_subagent` is
   the one code path that draws from the whole registry, and even it is entered by declaration: only
   an agent whose own table names `capabilities` holds it at all. What the rule protects is a
   *persistent* agent's reach, and a sub-agent composed for one task is not an agent the config
   describes: it is built per call and discarded with the call. (Another exception: the entry
   agent is an `aio.SkillAgent`, so AIMU gives it the skill catalogue, `activate_skill`, and each
   `{skill}__{stem}` script tool whether or not it declares the `skills` toolset, which only adds
   `author_skill` / `update_skill` / `add_skill_script`. A spawned worker is a plain `aio.Agent` and gets
   none of it.)
3. **`config.toml` is the single source of settings, and the app writes it.** No parallel store. Kokua's
   own runtime-mutable settings are one entry each in `config/table.py`'s `CORE_RUNTIME_SETTINGS`; a
   toolset's are one `Setting` on the toolset itself, in its own `[<name>]` section. `SettingsTable`,
   built at startup from both, is what still drives the schema, the sanitizer, the hot-apply set, the
   live-apply loop, and the persist path from one place. `CORE_RUNTIME_SETTINGS` holds exactly **two**
   entries, `[assistant].generate_titles` and `[assistant].capture_requests`, and an addition has to answer both of
   the questions it did: does the *core* read it (everything a capability reads is that capability's declaration,
   which is where the `[planning]` flags live), and does a change apply without a restart? `generate_titles` passes
   because `TitleWriter.spawn` is its only reader and reads it per conversation, and `capture_requests` passes
   because `TurnRunner` is its only reader and reads it as each turn opens, so a change applies from the next turn;
   `[assistant].model` passes the first and fails the second, which is why it is startup-only. The entries before it
   were `[display]`'s `show_thinking` / `show_tools`, retired along with `RuntimeSetting.mirror_on_channel` and
   `ChannelUI.display_flag` once what reaches a channel stopped being a user setting: a channel now relays
   reasoning and tool calls unconditionally (AIMU's `stream_thinking` / `stream_tools`, both defaulting
   on), and what to *show* is the front end's call to make with the frame in hand. `[agents.*]` is locked by default (matched by
   `config/store.py`'s `locked_by(section, key, patterns)`, which answers with the pattern that refused
   the write), because `update_config` is a tool the assistant holds and a writable agent table would
   let it widen its own reach; granting it that table takes a hand-edit removing the pattern from
   `[security].locked_config_keys`. `[assistant.tools]` is locked as `assistant.tools.*` for the reason
   `security.*` once locked the old `confirm_tools`: its pair is the default gate every agent without its own
   policy inherits. `[reviewers.*]` is locked by prefix for the same reason one step
   over: a reviewer's prompt and model decide how the assistant's own work is judged, including whether
   a gated tool call reaches the user at all, so `update_config` refuses that section too.
   `[scheduling.task.*]` is locked by prefix too, but for routing: the assistant may change any task,
   only through the scheduling tools, since a bare `update_config` write would skip the scheduler
   (un)arming a task write has to be paired with.
4. **All state under one directory the user owns.** `$KOKUA_HOME`, default `~/.kokua`. Every leaf
   below `data/` is a derived `AssistantConfig` property, never a new function in `config/paths.py`.
   `index_dir` (`data/index`) is a cache of the user's document collections, which are their folders and
   not Kokua's state, so the index lives here and never inside one.
   Declared scheduled tasks are the one stated exception: they live in `config.toml`, outside `data/`,
   because a task is a declaration a user should be able to write and comment.
5. **A single user, one process, with concurrency rules written down.** The fourteen turn invariants live
   at the top of `core/turns.py`, each naming the bug it prevents. Update them in the same commit as
   any change to turn concurrency.
6. **Security is explicit and user controlled.** Kokua keeps its full capability; a control is added
   beside it and the control is yours. Every security control is a value in `config.toml` (an approval
   policy's `confirm` and `review` lists in `[assistant.tools]` or an agent's own `[agents.<name>.tools]`,
   `[security] locked_config_keys`, an agent's `available` list), never a constant in the source. A control that would do nothing, a gate that would hold nothing back or a lock pattern
   matching no real key, is a hard startup error rather than a silent no-op, because nobody notices a
   prompt that never comes. You may loosen as well as tighten; only the key holding the lock list is
   unconditional. **A `confirm` or `review` entry speaks the same vocabulary an agent's `available` list does,** except parts, which an entry never names (it names their toolset):
   `<toolset>` (or `<toolset>.*`) for a whole capability, `<toolset>.<tool>` for one of its tools, with
   `core` reserved for the tools no toolset provides (`spawn_subagent`, `activate_skill`, AIMU's
   `available_tools` / `load_tools` once any agent defers a toolset, and AIMU's `get_message` once any
   declared window engages compaction, so a bare `core` covers all five)
   and refused as a toolset name at registration so nothing can shadow it (as `all` is, which
   `available = "all"` has spent). An entry naming a toolset an
   agent defers, and that is not built yet, cannot resolve at startup, since its tools do not exist
   yet. "Built" is `agents.built_toolsets`, the one answer the default tier, declared pairs, and the
   floor share: every toolset a build recorded, plus every skill the entry agent's `SkillAgent` holds
   (every skill when it declares `skills`, otherwise the skills it names), since AIMU builds that skills server outside `build_tools`. Startup checks a waiting
   entry's shape, and the build hook (`LiveState.toolset_built`, called by `build_tools` before it returns any tool)
   resolves it on whichever build comes first, refusing every build of that toolset while the entry
   matches nothing, so a misnamed gate fails closed. `core/approval.py`'s
   `resolve_approval_policies` turns those entries into one policy per agent, and the gate is bound
   to each agent's own name (a delegated worker's through `build_worker`, which hands it to the agent it builds, a
   composed worker as `composed:<label>` on the default tier), so `HumanGate.approve` matches the calling
   agent's own tool names, which is why a prefix cannot discriminate at call time and is not meant to. A
   pair is declared or inherited whole, never merged per key. Prefer the bare toolset where the
   toolset is exactly the risky set: the shipped default names `fs_write` bare, so a writer a later AIMU
   adds to that group is gated on arrival, and names `compute.execute_python` explicitly, because
   `compute` also carries `calculate`. A toolset may let some gated calls through by their arguments (`Toolset.asks_because`,
   which can never add a prompt): that is how the shipped `fs` gate asks only outside the agent's collections and `[fs].folders`. **`[security.auto_approval]` (off by default) is the one layer
   above that gate,** and it is a convenience layer rather than a boundary: a declared
   `[reviewers.<name>]` may answer the prompt for a call in a policy's `review` list in the user's place, and its whole security
   claim is that it can only turn a prompt into an approval. There is no deny verdict, so nothing it
   does changes what the user could have approved; `core/auto_approval.py`'s `decide` computes the
   outcome from three booleans, nine paths fail closed onto the same prompt, and an unattended turn is
   excluded both by ordering in `HumanGate.approve` and by opening no review context (invariant 8 in
   `core/turns.py`). **What a review can be about is an action, never a capability:** a review reasons
   about one call's arguments, which holds for `run_command` and `write_file` and breaks for a tool
   whose landing makes those arguments stop constraining anything, so `[security].never_auto_approve`
   floors `config.update_config`, `skills.add_skill_script`, `mcp.add_mcp_server`, and
   `documents.add_document_collection`, and naming one of
   them in a `review` list is a startup error once auto-approval is enabled. The whole argument, including what this design does not do (no
   sandbox, no shell parsing, an uncounted reviewer cost) and how other assistants build the same idea,
   is [docs/explanation/auto-approval.md](docs/explanation/auto-approval.md).

Kokua inherits AIMU's six library-level principles on top of these.

## Architecture

Kokua wraps AIMU primitives into a single-user, always-on personal assistant: a small core, with
capability pushed into plugins.

The full narrative (module-by-module layout, control flow, config layering, images, MCP, planning,
the web front end) lives in [docs/explanation/architecture.md](docs/explanation/architecture.md).
Keep it current there, not here; this section is only a map. Every `config.toml` key is documented in
[docs/reference/configuration.md](docs/reference/configuration.md); `config.example.toml` carries only a
line per key, because `read_config` hands the assistant the scaffolded file and its comments sit in the
model's context on every configuration question. A new or changed key goes in both.

```
src/kokua/
  cli.py  plugins.py  images.py  payloads.py  logging_setup.py  transcript_export.py  startup_notice.py
  config.example.toml  web_static/
  core/         assistant (composition root + serve loop), conversations, turns, interaction,
                approval (one resolved policy per agent), auto_approval (the optional model reviewer over the approval
                gate, and `decide`), artifacts (files a tool publishes for the user, per turn),
                settings_runtime, diagnostics, startup_notices (what the user is told once startup is done),
                memory_import (an older Kokua's memories into topic files, once), build, agents (build_registry, validate_agents, prompt assembly, delegation), agent_registry, turn_gate, turn_registry, messages,
                server_status (which MCP servers startup waits for, and what is said about one that is not ready),
                openings (a conversation the model asked to open, and the message it begins with),
                keep_alive (how long Ollama keeps a model loaded, set on every client),
                titles (the model calls and `TitleWriter`, which runs them in the background), frames
                (alerts and sidebar redraws from any thread), errors, transcripts, metrics (what a turn
                cost, accumulated from AIMU's run events), lifecycle (/reload and /restart: the check, the
                change report, the front-end seam), lifecycle_runner (the pending request and the drain),
                lifecycle_commands (what those two commands accept and print),
                background (sub-agents that outlive their turn, the outcome each hands back, and what is owed),
                wakeups (what a conversation is waiting for, and starting it again when that is ready),
                messaging (the per-turn message bus a message typed mid-turn reaches, its two sources,
                and the addresses an agent can send to)
  config/       schema, paths, file, store (writes + write policy), table, settings_sources (joins a
                toolset's declared settings into the table; the one module under config/ that imports
                upward, so the rest of the layer stays at the bottom)
  workflows/    protocol (Workflow, WorkflowContext, WorkflowResult, the two tiers), critics
                (the shared independent reviewer), planning/ (the /plan workflow)
  mcp/          servers (connect, attach, add, remove), startup (connecting the configured servers in the
                background, and each one's status), auth
  scheduling/   recurrence (pure math), tasks (TaskService, over config.toml's [scheduling.task.*])
  channels/     ui (ChannelUI), protocol (RichChannel), cli, web
  frontends/    cli, web           -- registered as plugins, exactly like a third party's
  registry/     registry (Toolset, Setting, select, with_parts, build_tools, register), context (LiveState,
                ToolsetContext) -- the machinery, and no toolsets
  toolsets/     audio, compute, documents, fs, fs_write, memory, misc, skills, speech, time,
                transcription, web
                -- wrappers over AIMU's groups and stores,
                capabilities, config, conversations, lifecycle, mcp, messaging, scheduling -- one Kokua
                subsystem each,
                planning -- a Workflow and no tools, aimu_agents, benchmark, github_backup, image, paper_search,
                profile -- Kokua's own, needing at most the config. One file per toolset, named for the toolset, each
                listed in pyproject.toml's kokua.toolsets table, and nothing else in the directory
```

`tests/` mirrors this layout. Public import surface: `kokua.plugins`, `kokua.config`, `kokua.core`,
`kokua.channels.web`, `kokua.images`. Everything else is internal.

Before changing the core:

- **`Assistant` delegates.** It is the composition root and the serve loop; conversations go to
  `ConversationBook`, turns to `TurnRunner`, human decisions to `HumanGate`, settings to
  `SettingsApplier`, the channel to `ChannelUI`, a reload or restart to `LifecycleRunner`, titles to
  `TitleWriter`, and frames sent from other threads to `FrameSender`.
- **A reactive turn runs as a background `aio.RunHandle`,** so the channel keeps reading during it.
  That is what lets `/stop` cancel an in-flight reply and a web approval reply reach the waiting tool
  call.
- **Switching conversations does *not* cancel the running turn.** Each conversation owns its agent and
  client; a backgrounded turn persists to its own conversation, streams muted, and notifies on
  completion. Only `delete_conversation` cancels, and only its own turn.
- **Turn concurrency has written invariants** at the top of `core/turns.py`. Read them first.

## Testing notes

Tests are mock-only: no model, no network, no keys. `tests/helpers.py` provides
`MockAsyncModelClient`; `tests/channels.py` and `tests/fakes.py` hold the shared channel and
MCP/client doubles; `tests/conftest.py` redirects `KOKUA_HOME` to a temp dir. The mock **fakes
tool-call rounds** rather than running AIMU's real dispatch, so features that hook dispatch are tested one
of two ways. The approval gate is asked directly: `assistant._gate_for("assistant")(tool_name, arguments)`
(see `tests/core/test_approval.py`). A tool that must run under AIMU's own dispatch, in a worker thread
inside a real turn, is called through `aimu.aio._tool_loop._AsyncToolLoop(client, [tool],
agent_name=...)._call_plain_tool(call, call_id)` from inside a client's `_chat` override (see
`test_start_conversation_through_real_dispatch_opens_the_conversation` in
`tests/toolsets/test_conversations.py`). Both reach into private AIMU names, so a failure there after an
AIMU bump is the first place to look.

`tests/` mirrors `src/kokua/`; a test goes where its module does. Client-side page JS is covered by
an **opt-in** end-to-end suite (`tests/frontends/test_web_e2e.py`, marked `e2e`, deselected by
default) driving the real `index.html` in headless Chromium. Run it with `uv run pytest -m e2e`
(needs the `web` extra + `uv run playwright install chromium`); it skips rather than errors when
those are absent, and it does not gate the default suite. Behaviors it doesn't cover still warrant a
manual browser check.

## Conventions

**No em dashes.** Not in prose, docstrings, comments, commit messages, or user-facing strings. Recast
the sentence with a comma, a colon, a semicolon, or parentheses; do not substitute a `--` for the dash
you wanted. (The docs are already converted. Existing `--` in code comments and docstrings predates
this rule; convert it when you are editing that text anyway.) Use inclusive terminology as well (allowlist/blocklist,
primary/replica, main branch). Keep the core small; prefer a plugin over a core change.

**Writing docs.** These apply to everything a reader sees (`README.md`, `docs/`, docstrings, and
user-facing strings). The docs were cleaned of AI-drafting habits once; do not reintroduce them.

- **Contrasts only when they prevent a misreading.** Do not write "X rather than Y", "X instead of Y",
  or "X, not Y" out of habit. Keep one when a reader would otherwise assume the wrong alternative (a
  default, raise vs. silently continue, a security property); otherwise state the positive claim.
- **No emphasis words.** Avoid "actually", "genuinely", "really", "truly", "simply", "plainly",
  "exactly", and "precisely" for emphasis. Keep "actually" for intended vs. actual and "exactly" for
  literal exactness.
- **No reflexive justification.** Use "deliberately", "by design", or "on purpose" only where the
  behavior would otherwise look like a bug.
- **No metaphorical "honest", and no "real" as emphasis** ("a real assistant"). Literal uses are fine.
- **Do not announce a list with its count** ("Three things to know:"); start the list. If a count is
  needed, it must match the list.
- **Avoid the pet metaphors** "seam", "load-bearing", and "legible". Say interface, extension point,
  hook, essential, or visible.
- **No dramatic closers** that restate the point ("and that gap is the whole point").
- **Keep second person** ("you") in user-facing docs.

**Agent tools live under `toolsets/`, and only there, one file per toolset named for the toolset.** A
module that defines an `@aimu.tool` is a toolset module; nothing else contains one, so
`grep -rl '@tool' src/kokua/` should only ever find files in that one directory. Each toolset module
exports a module-level `TOOLSET`, so a capability is declared next to the tools it wraps, and each has one
line in `pyproject.toml`'s `kokua.toolsets` table, which is the only index: adding a toolset means a new
file and that one line, and `tests/toolsets/test_registration.py` fails until both exist and agree.
Nothing else lives in that directory: the registry machinery is `registry/`, and namespace assembly is
`core/agents.py`. `toolsets/planning.py` is the one toolset carrying a `Workflow` and no tools.
`workflows/` itself defines no tools either. Even `workflows/critics.py`, which *mounts* AIMU's tool
callables (`REVIEWER_TOOLS`) for its reviewer agent to call, declares no `@aimu.tool` itself.

**A subsystem holds logic, not presentation.** `core/`, `config/`, `mcp/`, and `scheduling/` contain
only what agents *and* front ends need. They return records and raise typed errors
(`TaskNotFound`, `ConnectFailed`, `SettingLocked`); they never format a sentence, never shape a
signature to fit a tool schema, and never import `aimu.tools`. The toolset module wrapping one owns its
tool schemas, its model-facing docstrings, and every string a reader sees. Where the two readers want
different words, each renders its own: a task with no countdown is a `status` from `TaskService`,
"disabled" to the model, and "disabled" in the sidebar because app.js says so. The flat scalar
arguments of `schedule_task` are the clearest case of a signature that belongs to the tool surface,
which is why `_build_schedule` lives in `toolsets/scheduling.py`.

Two dependency rules follow from this: `config/` is the bottom layer and imports nothing above it (which
is why `name_from_url` lives in `config/store.py`, not `mcp/servers.py`), and a `toolsets/` module
annotating a `core/` type imports it under `TYPE_CHECKING`, since `core/build.py` reaches `toolsets/` and
a real import would close the cycle. `config/settings_sources.py` is the one exception to the first rule:
it reaches `toolsets.core` to collect what the installed toolsets declared, and does so inside the
function that needs it, because `toolsets/config.py` imports `settings_sources` at module level to build
its cold-key schema; hoisting the upward import to module scope would close that loop and break
`import kokua.toolsets.core` on a partially-initialized module.

Note the convention is only part of the answer: twenty-nine of the 63 tools the shipped entry agent can
reach come from AIMU and are not in this repo at all, and so do the `available_tools` / `load_tools` pair
it holds because its `resident` list defers eleven of its toolsets. That is why
[docs/explanation/architecture.md](docs/explanation/architecture.md#how-an-agents-tools-resolve) carries
the full inventory, marked resident or deferred, and `tests/core/test_build.py` pins it as exact sets:
the resident half plus the loaders at wiring, and the whole once every deferred toolset is loaded. That
inventory is whatever `config.example.toml`'s `[agents.assistant]` declares; add a tool to any toolset
that table names and the test fails until the table in the doc is updated in the same commit.

Docstrings explain *why*, and must stand on their own: no bare task or phase numbers ("Task 6",
"Phase B"), which reference a design history that isn't in the repository. Name the behavior or link
a doc under `docs/`.
