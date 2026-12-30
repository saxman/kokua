# Set up a toolset

A *toolset* is one **named capability** an agent can ask for: a `Toolset` object carrying a name, a
description, and a `build(ctx)` that returns tool callables. Every toolset an install offers, wherever it
came from, lives in one namespace. An agent's `available` list names toolsets from that namespace, and the
tools the agent can call are whatever those toolsets built.

A toolset can also carry a `Workflow` instead of, or alongside, its tools: a turn strategy the user
invokes with a `/`-command (`/plan` is the shipped example; see
[Architecture](../explanation/architecture.md#workflows)). Declaring the toolset is what grants the
command, the same way declaring it grants its tools, and only the **entry** agent's declaration counts,
since a command arrives on the channel and only the entry agent has one. The command word must be a
single lowercase token with no whitespace, and cannot be `stop` or `diag`, which are the assistant's
own; two toolsets offering the same command is a startup error, not a silent shadowing.

So this guide covers declaring what an agent holds in `config.toml`, and writing a toolset of your own
to put something new in the namespace.

## The rule that decides everything

> **A capability is declared, never defaulted. Nothing reaches an agent until its
> `[agents.<name>.tools]` table names it in `available`, or declares `available = "all"`.**

There is no code path that adds a tool an agent did not name, and no flag that can disagree with a
declaration. An installed plugin toolset does nothing on its own. A connected MCP server does nothing.
Neither does the clock: `time` is a toolset like any other, so an agent that wants to know what day it is
declares it. Kokua refuses to start with no `[agents.*]` tables at all, because an agent is the only
route from a capability to the model.

One capability reaches past the rule while staying inside it. An agent whose table names `capabilities`
can call `compose_subagent` to build a sub-agent from anything installed except `skills` (entry-agent
only) and `capabilities` itself (which would hand it a fresh composition budget), chosen per
task rather than declared: the exception is entered by declaration, and what it grants dies with the
task rather than widening any agent your config describes.

## One namespace

Ask your install what it accepts:

```bash
uv run kokua --list-toolsets      # every name, grouped by what provides it
uv run kokua --list-frontends     # the other plugin group
```

`--list-toolsets` reads your config file, since the registry depends on it (which servers are configured,
whether plugins are loaded), so run `kokua config init` first if you have no config yet. The output groups
names by provider, because an `available` list does not say where a name comes
from (`"stocks"`, not `"mcp:stocks"`), so this command is the one place provenance is visible:

| Provider | What is in it |
| --- | --- |
| **built-in toolset** | all 26 `Toolset`s Kokua's own distribution registers under the `kokua.toolsets` entry-point group, one file each under `src/kokua/toolsets/` and named for the toolset. Wrappers over AIMU's tool groups and its two stores (`web`, `fs`, `fs_write`, `compute`, `time`, `misc`, `audio`, `speech`, `transcription`, `memory`, `documents`, `skills`); one per Kokua subsystem (`capabilities`, `config`, `conversations`, `lifecycle`, `mcp`, `messaging`, `scheduling`); the `/plan` workflow and nothing else (`planning`); and Kokua's own standalone capabilities (`aimu_agents`, `benchmark`, `github_backup`, `image`, `paper_search`, `profile`) |
| **skill** | one entry per skill in your skills folder, so an individual skill is declarable by name (see [add skills](add-skills.md)) |
| **plugin** | every other `Toolset` installed under the `kokua.toolsets` entry-point group, i.e. one a third party's package registered |
| **MCP server** | one per `[[mcp.server]]` table, named by its required `name` |

Because a name carries no provider prefix, a name must be unique: **two providers claiming one name is a
startup error** that names both sides and their descriptions, rather than one silently shadowing the
other. That is also why AIMU's own `image` group is deliberately not registered: Kokua's `image` plugin
toolset provides `generate_image` writing into the servable `data/images/`, and registering both would
let deduplication quietly pick one.

What the AIMU-provided toolsets hold:

| Toolset | Tools | Notes |
| --- | --- | --- |
| `web` | `web_search`, `get_web_content`, `get_webpage_html`, `wikipedia`, `get_weather`, `fetch_page`, `read_page`, `find_in_page` | `get_web_content` returns a page whole as Markdown, converting a PDF as well; `fetch_page` stores the page under `data/pages` and returns only the passages that match a question, with `read_page` and `find_in_page` reaching the rest. They trade off differently: see [Reading pages](#reading-pages-fetch_page-or-get_web_content) below. `get_webpage_html` is the raw-HTML escape hatch. |
| `fs` | `list_directory`, `read_file` | **Read-only**, and read-only by construction: AIMU's `fs` group holds the two writers below as well, and this toolset is that group with `builtin.unscoped` excluded. `read_file` returns 2,000 lines per call and names the offset that continues the read. Gated by default, asking only outside the folders [`[fs]`](../reference/configuration.md#fs) leaves free. |
| `fs_write` | `write_file`, `edit_file` | both approval-gated by default. Neither confines a write to any root, so this reaches any path Kokua's own account can write. A separate name from `fs` so an agent can be given the read and not the write. |
| `compute` | `calculate`, `execute_python`, `run_command` | both execution tools are approval-gated by default; `[compute] command_env_passthrough` decides what a command's environment holds |
| `time` | `get_current_date_and_time`, `convert_time` | not implicit; declare it |
| `misc` | `echo` | |
| `memory` | `remember`, `search_topics`, `read_topic`, `edit_topic` | one folder of topic files, shared by every agent that declares it |
| `documents` | `save_document`, `read_document`, `edit_document`, `delete_document`, `list_documents`, `search_documents` | likewise, over Kokua's own folder and every [`[[documents.collection]]`](../reference/configuration.md#documentscollection) you declare; name one collection (`work`, or `work_write` to write it) instead of `documents` to grant only that one, and see [Retrieval](../explanation/retrieval.md) for how search ranks passages. `read_document` windows a long document; change one with `edit_document`, since `save_document` replaces the whole thing and refuses to replace one it has not shown the model in full. `delete_document` moves the file to the collection's `.trash` folder. All three ask first in the shipped config |
| `skills` | `author_skill`, `add_skill_script` | entry agent only; see [Add a skill](add-skills.md) |
| `audio` | `generate_audio` | needs `$AIMU_AUDIO_MODEL` |
| `speech` | `generate_speech` | needs `$AIMU_SPEECH_MODEL` |
| `transcription` | `transcribe_audio` | needs `$AIMU_TRANSCRIPTION_MODEL` |

The three generative groups have no default model, so they raise at call time rather than downloading
weights you did not ask for; see AIMU's
[environment variables](https://saxman.info/aimu/reference/env-vars/) for the accepted values.

### Searching papers: `search_papers`

The `paper_search` toolset answers one question: which recent papers in these categories mention any of these terms?

```
search_papers(source="arxiv", categories=["cs.AI", "cs.MA"], terms=["agent harness", "epidem"],
              since="2026-12-16", until="2026-12-23")
```

`source` is `arxiv`, `medrxiv`, or `biorxiv`. The tool reads every paper in the range, matches your terms against
titles and abstracts from the start of a word (`epidem` finds "epidemiology"), and lists each match with its link,
date, and the start of its abstract. Add `"paper_search"` to an agent's `available` list to grant it; an agent with
`available = "all"` already holds it.

It is not gated, so a [scheduled task](../how-agents-work/proactive-work.md) can call it. A task that writes Python to filter a listing is
refused, because `execute_python` asks first and nobody is there to answer. This tool can go unasked because it
contacts only those sites, and runs and writes nothing. To be asked anyway, add `"paper_search"` to
`[assistant.tools].confirm`.

- **A partial search says so.** One call stops at 3,000 papers or about 60 seconds. If it stops early, or a request fails
  partway, the result starts with `INCOMPLETE:` and gives what was scanned and why it stopped. If nothing could be
  searched, it starts with `Error:`.
- **Category names differ by site.** arXiv uses codes (`q-bio.PE`), medRxiv and bioRxiv use subject names
  (`infectious diseases`). A name the site does not know is reported, not searched.
- **arXiv dates are submission dates, and papers appear later.** A paper submitted on Friday evening is announced after
  the weekend, so a daily task that searches only since its last run can miss it. Start a few days earlier and drop
  what was already reported.
- **medRxiv and bioRxiv revisions are skipped**, and counted in the first line.

### Reading pages: `fetch_page` or `get_web_content`

An agent holding `web` has two ways to read a page, and the toolset's guidance tells the model to prefer
`fetch_page`. Both stay because neither is right for every read.

- **`get_web_content(url)`** returns the page itself, up to 20,000 characters a call, with an offset to
  continue. Nothing is left out of what it returns, but all of it stays in the conversation and is resent
  with every later request, so an agent that reads several pages fills its context window with them.
- **`fetch_page(url, question)`** stores the page and returns its outline plus the few passages that best
  match the question (five at most, about 6,000 characters), verbatim and with their offsets.
  `read_page(handle, offset)` and `find_in_page(handle, text)` reach the rest of the stored page without
  fetching it again. The handle names this copy of the page: a page that changed since gets a new one.

What `fetch_page` costs you:

- **It can miss an answer worded differently from the question.** Passages are ranked by the words they
  share with the question (BM25, from AIMU), ignoring common English words. A question about a "refund
  policy" will not find a section titled "Returns" that never says "refund". The guidance tells the model
  to search with `find_in_page` or read on before concluding a page does not say something; a capable
  model does that, and smaller local models often do not. If an answer drawn from the web looks
  incomplete, check the trace for a `fetch_page` result whose passages did not contain it.
- **Every agent holding `web` sends three more tool schemas**, plus the longer guidance: roughly 2,500
  characters, or about 600 tokens, on every request, whether or not it reads a page that turn.
- **There is no switch to leave the page tools out.** An agent's `available` list names toolsets, not
  tools, so an agent that holds `web` holds all eight.
- **Every page it reads stays on disk.** `data/pages/` holds one `<handle>.md` (the page's text) and one
  `<handle>.json` (its URL and fetch time) per page, as plain text files only your account can read, and nothing
  prunes it. They are a record of what your agents have read. A page whose content changes on every load (a timestamp, a rotating token) adds a
  copy on every fetch. Delete the directory or any file in it whenever you like: a handle in an older
  conversation then reads as unknown, and the model fetches the page again.
- **It is not backed up.** The [GitHub backup](back-up-to-github.md) leaves `data/pages/` out, since it is
  a cache of pages that are still on the web.

## Declare an agent

Every agent is one `[agents.<name>]` table, and `[assistant].agent` says which of them you talk to. Four
keys, all optional individually; anything else is a startup error naming the key.

```toml
[assistant]
agent = "assistant"          # the entry agent, and the root of the delegation graph

[agents.assistant]
description = "The assistant the user talks to."
system_message = "You are a personal assistant running on the user's own machine. Be concise and helpful."
delegates_to = ["researcher", "report-writer"]

[agents.assistant.tools]
available = ["memory", "documents", "skills", "config", "mcp", "scheduling", "conversations", "planning", "capabilities", "time"]

[agents.researcher]
description = "Research specialist: gather and verify information from the web."
system_message = """\
You are a research sub-agent. Investigate the task with web search and page lookups, verify claims \
against sources rather than memory, and return a concise findings summary that names its sources."""

[agents.researcher.tools]
available = ["web", "misc", "time", "messaging"]

[agents.report-writer]
description = "Builds and emails PDF reports."

[agents.report-writer.tools]
available = ["markdown-to-pdf", "email-report", "fs", "time"]
```

- **`[agents.<name>.tools].available`** is the whole capability declaration, in one flat list over the one
  namespace. (The same subtable can also carry a `resident` subset, the toolsets in the agent's context
  from its first turn with the rest loaded on demand, and the agent's own `confirm` and `review`; see
  [Tool access](../explanation/tool-access.md).) A built-in
  group, a core capability, a plugin toolset, and an MCP server are all named the same way. Instead of a
  list, an agent can declare `available = "all"`, every installed toolset, which then requires a
  `resident` list; see [the reference](../reference/configuration.md#available-all).
- **`delegates_to`** is itself the switch: a non-empty list gives that agent a
  `spawn_subagent(agent_type, task)` tool offering **exactly** the agents it names, each built from its
  own table. There is no separate "enable sub-agents" setting to disagree with it. The nesting is
  Kokua's, not AIMU's: an agent you delegate to that delegates in turn gets its own menu of its own
  targets, so each level offers only what its table declares. The graph must be acyclic.
- **`description`** is the label a delegator sees in its worker menu (it becomes the first line of that
  agent's system message), so write it as the basis on which a worker is chosen.
- **`system_message`** is the agent's opener. Omit it and the agent falls back to
  `[assistant].system_message`, then to the built-in default. For the entry agent only, `--system`
  overrides whichever of those it would otherwise use, for that run; it never touches a worker's own
  declared opener.

Two agents declaring the same toolset share the state behind it: one memory store, one set of live MCP
connections, one skill directory. If two resident toolsets an agent declares contribute the same tool
name, the one declared **first** wins, so declared order is meaningful, and for an agent startup builds
(the entry agent and every worker it reaches by `delegates_to`) startup raises an alert naming the tool
and both toolsets. An agent declaring `available = "all"` has no written order, so it uses trust
order instead (Kokua's own toolsets, then plugins, then skills, then MCP servers), which keeps a remote
server's tool from shadowing one Kokua ships. See [Tool
access](../explanation/tool-access.md#which-of-two-same-named-tools-wins).

Restart Kokua after editing. Agents are read at startup and the new declaration takes effect there.

### Guidance travels with the capability

A toolset can carry a `guidance` string, and it is appended to the system message of **any** agent that
declares that toolset. Declaring `memory` therefore brings the paragraph that tells the model to call
`remember` for lasting facts, and names the topics there are; undeclaring it takes that paragraph away. There is no prompt constant
listing capabilities that has to be kept in step by hand.

Three of the toolsets wrapping AIMU's built-in groups carry guidance, and all three exist for one
failure: a model answering from itself when it holds a tool that would answer better. `web` tells whoever
declares it to look an answer up rather than recall it whenever that answer could have moved since
training or you could check it against a source. `compute` tells it to work out every figure that
matters with a tool rather than in prose, since a conversion written into a reply looks the same as a
computed one. `time` tells it that its sense of today's date comes from training, so it should read the
clock before anything depending on the present and convert timezones with `convert_time` rather than by
adding an offset. `fs` carries none, because a model asked about a file has nothing to answer from but
the file.

An agent's full system message is: its own opener, then its toolsets' guidance in declared order, then
the delegation instructions if `delegates_to` is non-empty, and finally a "you are a lean supervisor,
you MUST delegate" clause only when *every* toolset it declares is marked cross-cutting (something an
agent holds to manage itself: memory, documents, skills, config, `mcp`, scheduling,
conversations, `planning`, `capabilities`, the clock). Give that agent one domain toolset and the lean clause disappears, since it
would then contradict the tools the model can see.

Note what `cross_cutting` is **not**: it is not a permission boundary. An agent whose table says
`available = ["config"]` does get `update_config`. See
[design principles](../explanation/design-principles.md#corollary-a-capability-is-declared-never-defaulted)
for why that is the intended shape, and what the actual security boundary is.

### `[agents.*]` is locked by default

The assistant holds `update_config`, so a writable agent table would let it widen its own reach.
`[security].locked_config_keys` ships locking the whole section by prefix; removing `agents.*` from
that list is the hand-edit that hands the assistant its own capability table. Which capability an agent
gets stays a human decision by default, made in the file. See [the configuration
reference](../reference/configuration.md#who-may-change-which-key) for the full policy.

## Where mistakes surface

Every wrong *name* is now a startup error, and every failing check below runs before Kokua opens the
session store or connects to anything, so a bad config fails with nothing written and nothing connected:

| Mistake | What happens |
| --- | --- |
| Unknown name in an agent's `available` list | **Startup fails**, naming the agent, the name, and every available toolset. |
| `skills` on any agent but the entry agent | **Startup fails.** Spawned workers are plain AIMU agents and cannot host it. |
| Unknown key in an `[agents.*]` table | **Startup fails**, naming the key. Only `description`, `system_message`, `tools`, `delegates_to`, `model`, `thinking`, `generation`, and `max_iterations` are accepted. |
| An old per-role key (`groups`, `tool_packs`, `mcp_servers`) | **Startup fails**, telling you to list it in `[agents.<name>.tools].available` instead. |
| `[assistant].agent` naming no table | **Startup fails**, listing the agents you did configure. |
| `delegates_to` naming an unknown agent | **Startup fails**, listing the agents you did configure. |
| A delegation cycle | **Startup fails**, printing the cycle as a path. |
| No `[agents.*]` tables at all | **Startup fails**, pointing at `config.example.toml` to copy from, or `kokua config init --force` to overwrite this file with it. |
| Two providers claiming one toolset name | **Startup fails**, naming both providers and their descriptions. |
| A third-party plugin toolset or MCP server no agent names | Starts fine, silently. `kokua --list-toolsets` lists it, and `kokua agents` shows no agent holding it. |
| A toolset that fails to import, or whose `build` raises | **Startup fails**, naming the module. No source is exempt: a build failure is a bug in whoever wrote the toolset, and a log line nobody reads is not how you should find out an agent lost a capability. |
| Two resident toolsets sharing a tool name | The one declared first (for `"all"`, first in trust order) wins, and for an agent startup builds, startup raises an alert naming both. A deferred toolset loaded later keeps the tool the agent already holds, and the load result says so. |
| `available = "all"` without `resident`, or written as `["all"]` or `"All"` | **Startup fails**, saying how to write it. |
| An `"all"` agent's `resident` naming a toolset outside the expansion | **Startup fails**, saying whether nothing installs it or it is `skills` on a worker. |

The most direct check that an agent got what you meant is to ask the assistant to delegate to it and
report its tools.

## Write your own toolset

A toolset is a `kokua.plugins.Toolset` whose `build(ctx)` returns
[`@aimu.tool`](https://saxman.info/aimu/how-to/add-custom-tool/) callables. Kokua discovers it through
the `kokua.toolsets` entry-point group, so your package needs no change to Kokua's core.

```python
# my_weather_toolset/__init__.py
from aimu.tools import tool

from kokua.plugins import Toolset, ToolsetContext


def build(ctx: ToolsetContext) -> list:
    """Return this toolset's tools. `ctx.config` is the resolved AssistantConfig."""

    @tool
    def current_conditions(city: str) -> str:
        """Report the current weather for a city.

        Args:
            city: City name, e.g. "Seattle".
        """
        return f"It is raining in {city}."

    return [current_conditions]


TOOLSET = Toolset(
    name="weather",
    description="Current conditions and forecasts.",
    build=build,
    guidance=" When the user asks about weather, call `current_conditions` rather than guessing.",
)
```

```toml
# in your package's pyproject.toml
[project.entry-points."kokua.toolsets"]
weather = "my_weather_toolset:TOOLSET"
```

`pip install` it, confirm with `kokua --list-toolsets`, then name it in an agent's `[agents.<name>.tools].available`.
Installing it is not enough, for the reason at the top of this guide.

**Every toolset Kokua ships is written this way**: the shape above is not a
simplified illustration, it is what is in the repository. Kokua's own 24 are one file each under
[`src/kokua/toolsets/`](https://github.com/saxman/kokua/tree/main/src/kokua/toolsets/), named for the toolset, with one line each in
[Kokua's own `pyproject.toml`](https://github.com/saxman/kokua/blob/main/pyproject.toml) in the same `kokua.toolsets` table your package
writes into. So the useful thing to do next is read one:

- [`toolsets/benchmark.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/benchmark.py) is the smallest complete one that does useful
  work: one tool, no arguments, no dependencies beyond what Kokua already has.
- [`toolsets/image.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/image.py) shows a `build` that returns *nothing* when its
  prerequisite is missing, so the model is never offered a tool it cannot satisfy, and offers only the\n  arguments the configured image model honours (`reference_image`, `strength`).
- [`toolsets/github_backup.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/github_backup.py) shows a toolset that owns
  `config.toml` settings of its own, via `Setting` declarations in its `[github_backup]` section.
- [`toolsets/aimu_agents.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/aimu_agents.py) shows the same shape carrying a
  whole AIMU agent rather than a plain function.
- [`toolsets/web.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/web.py) is the whole of a wrapper over an existing tool
  group: a docstring, an import, and a `Toolset`.

If you add one to Kokua itself rather than to your own package, note that
`tests/toolsets/test_registration.py` will fail until the file, the entry-point line, and
`TOOLSET.name` all agree, which is what keeps that table accurate as the only index.

When you write `build`:

- **It creates closures, not process state.** `build` runs once per agent, so anything it constructs is
  constructed once per agent: two agents declaring your toolset would get two of whatever it opened.
  Shared state belongs on `LiveState` and reaches you through the context, where it is a lazy property
  built at most once (`ctx.state.memory_store`, for one, is opened only because some agent declared the
  toolset that needs it). A toolset that needs its own expensive object should build it inside the
  tool call, as [`toolsets/aimu_agents.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/aimu_agents.py) does and explains.
- **`ctx.agent` is the live agent, and is `None` for a spawned worker.** A toolset that needs
  the agent object should be marked `entry_point_only=True`, which makes declaring it on any other agent
  a startup error instead of a `None` at build time. `skills` is the one built-in in that position.
- **`ctx.agent_name` names the agent you are being built for, always.** Unlike the object it is never
  `None`, so a toolset can scope itself to its own holder rather than to the session: `benchmark` reads
  `config.model_for(ctx.agent_name)` so a worker declaring it is told about the model it actually runs
  on. Ask the config, not the agent: a live model client does not retain the model string it was built
  from.
- **Failure is contained, not reported loudly.** An exception from a *plugin's* `build` is caught,
  logged, and the toolset contributes nothing; the assistant still starts. Nothing in the UI says so.
- **`guidance` is optional and appended to every agent that declares you**, so write it as instructions
  that make sense wherever the toolset lands, not as a description of one agent's job.

### Own a config section

A toolset can also own a whole `[<name>]` section of `config.toml`, by declaring
`settings=(Setting(key, kind, default, hot=...), ...)` on itself, the way
[`toolsets/planning.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/planning.py) owns `[planning]`. The section is never
named separately: it is always the toolset's own name, so the namespace's existing duplicate-name check
also keeps two toolsets from claiming one section, and a name that collides with a section Kokua's own
core already parses (`assistant`, `email`, `security`, and the rest) is refused at startup rather than
silently taking over the core setting behind it.

`hot=True` marks a setting the user can change without restarting, and the change reaches whatever reads
it in the same session. `update_config` is the one path that does this, and it works off the declared
table rather than any hand-written markup, so a third party's hot setting is live the moment it is
declared, with nothing to add to a front end. (The web UI has no settings window; the theme button in its
header is a per-browser preference, not a `RuntimeSetting`.) Leave `hot` off (the default) for a
value read once, with no live surface to offer it;
`[planning].review_rounds` is that case, since a round budget is read once per turn. A `Setting`'s
`kind` must be `bool`, `int`, or `str`; anything else fails at startup, naming the toolset and the
unsupported type.

How you read a declared value back depends on what you are writing. A workflow gets
`WorkflowContext.settings`, attribute access over its carrying toolset's section
(`ctx.settings.review_rounds`), always complete because every declared default is seeded before any
workflow or toolset runs. A plain toolset's `build(ctx)` has no view of its own that way (a
`ToolsetContext` is one agent's handle onto the tools it builds, not onto one toolset's settings), so
it reads `ctx.config.toolset_settings["<name>"]` directly, the same dict a workflow's view wraps.

### Or carry a workflow instead of tools

Set `workflow=` on your `Toolset` and `build` can return no tools at all: the toolset exists solely to
grant a turn strategy, the way [`toolsets/planning.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/planning.py) does for
`/plan`. A workflow's `build` returns an `aimu.aio.AsyncRunner`. **Base tier** is any `AsyncRunner`, so
AIMU's own `aimu.aio.workflows` (`Chain`, `Parallel`, `Router`, `EvaluatorOptimizer`,
`PlanExecuteEvaluator`) work with just the declaration above and no adapter: Kokua streams `run()`
into the reply. **Rich tier** additionally implements `run_turn()` and is handed the channel, a slot for
a human decision, and control of the agent's transcript, which is what deep planning needs to show
phases and reviewer cards and save a clean turn.

Before choosing a tier, note that a base-tier turn is **not persisted** when the runner is
self-contained: it appends nothing to the agent's own transcript, so the exchange is gone after a
reload (a runner that closes over `ctx.agent` and calls it directly is the exception; see
`_drive_base_tier` in [`core/turns.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/turns.py)). Reaching the model as a
callable tool via `AsyncRunner.as_tool()` needs your runner to actually *inherit* `aio.AsyncRunner`, not
merely match its shape: `as_tool()` is a concrete method the base class provides, not a name Kokua
looks up. And `WorkflowContext.settings` is attribute access over the carrying toolset's own `[<name>]`
section (see [own a config section](#own-a-config-section) above for how to declare what is in it). See
[`workflows/protocol.py`](https://github.com/saxman/kokua/blob/main/src/kokua/workflows/protocol.py) for the full contract.

Kokua's own three toolsets register the same way in its
[`pyproject.toml`](https://github.com/saxman/kokua/blob/main/pyproject.toml). If the built-in path and the plugin path ever diverge, the
plugin path is the broken one.

- [`toolsets/image.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/image.py) is the template, and also shows a
  `build` that returns no tools when its prerequisite is absent, so the model never sees a tool it cannot
  satisfy.
- [`skills/dice-roller/`](https://github.com/saxman/kokua/tree/main/skills/dice-roller/) is the equivalent template for a skill, which is the
  lighter path when your capability does not need live process state. Kokua's own `markdown-to-pdf` and
  `email-report` ship that way. See [add skills](add-skills.md).
- [`toolsets/aimu_agents.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/aimu_agents.py) carries a whole AIMU agent instead
  of a plain function: any `Runner` exposes `.run(task) -> str`, so a toolset is the entire bridge and
  the core learns nothing new.

## See also

- [Install a third-party toolset](install-a-third-party-toolset.md): the other side of this page, for a
  toolset someone else already wrote: installing the package, declaring it, configuring it, and gating
  its expensive tools, with jobme as the worked example.
- [Add an MCP service](add-mcp-services.md): a server is a toolset too, named in the same list.
- [Add a skill](add-skills.md): the one toolset only the entry agent can hold.
- [Architecture](../explanation/architecture.md#how-an-agents-tools-resolve): how a declaration becomes
  tools, and the shipped entry agent's full inventory, pinned by a test.
- [Design principles](../explanation/design-principles.md): why capability arrives as a plugin, and why
  it is declared rather than defaulted.
- AIMU: [add a custom tool](https://saxman.info/aimu/how-to/add-custom-tool/) for the `@tool` decorator
  rules, and [built-in tools](https://saxman.info/aimu/reference/api/tools/) for what each group holds.
