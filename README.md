<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/saxman/kokua/main/docs/assets/kokua-horizontal-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/saxman/kokua/main/docs/assets/kokua-horizontal-light.svg">
  <img alt="Kokua: understandable agents" src="https://raw.githubusercontent.com/saxman/kokua/main/docs/assets/kokua-horizontal-light.svg" width="275">
</picture>

**A personal AI assistant built to be understood and extended.**

[![PyPI](https://img.shields.io/pypi/v/kokua)](https://pypi.org/project/kokua/) [![CI](https://github.com/saxman/kokua/actions/workflows/ci.yml/badge.svg)](https://github.com/saxman/kokua/actions/workflows/ci.yml) ![GitHub License](https://img.shields.io/github/license/saxman/kokua) ![Python Version from PEP 621 TOML](https://img.shields.io/python/required-version-toml?tomlFilePath=https%3A%2F%2Fraw.githubusercontent.com%2Fsaxman%2Fkokua%2Frefs%2Fheads%2Fmain%2Fpyproject.toml) [![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv) [![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

[Docs](https://saxman.info/kokua/) · [How AI assistants work](https://saxman.info/kokua/how-agents-work/) · [How-to](https://saxman.info/kokua/how-to/) · [Configuration](https://saxman.info/kokua/reference/configuration/) · [Architecture](https://saxman.info/kokua/explanation/architecture/) · [Changelog](https://saxman.info/kokua/changelog/)

</div>

**[Kokua](https://en.wiktionary.org/wiki/k%C5%8Dkua#Hawaiian)** is an always-on personal assistant, built so people can learn how agentic assistants work by using one. It chats with you, writes and runs its own skills, connects to MCP servers, delegates subtasks to isolated sub-agents, schedules its own work, and remembers facts and documents across conversations. Every one of those mechanisms, and the [AIMU](https://saxman.info/aimu/) library underneath them, is meant to be read, run, and extended.

```bash
kokua                      # chat in the terminal
kokua --frontend web       # or in the browser at http://127.0.0.1:8000
kokua agents               # what each agent can call, and what asks you first
kokua config check         # is your config.toml valid, and behind the shipped defaults?
kokua --list-toolsets      # every capability this install offers
```

It runs as a single user in a single process, and can run code and call remote services with your privileges (see [Security](#security)).

## Why Kokua

You only learn what an agent costs in tokens, time, failures, and risk by running one on real tasks, so Kokua is a working assistant, and every part of it is open to inspection. You **read it**: the core is small enough to hold in your head, and each module opens by saying why it is shaped as it is. You **run it**: reasoning, tool calls and their results, sub-agent cards, and plan phases are on screen by default, so you watch the loop instead of inferring it. You **extend it**: capability arrives through the same plugin interface Kokua's own capabilities use, so the code you read is the code you would write.

Six principles keep it that way: a transport-agnostic core, growth by plugin, `config.toml` as the single source of settings (which the app itself writes), all state under one directory you own, one user and one process with the concurrency rules written down, and security that is explicit and under your control. They sit on top of [AIMU's own](https://saxman.info/aimu/explanation/design-principles/), and the reasoning behind each is on the [design principles](https://saxman.info/kokua/explanation/design-principles/) page.

## Install

```bash
uv tool install --python 3.14 'kokua[web]'      # or: pip install 'kokua[web]'
```

Kokua needs Python 3.14 and [AIMU](https://github.com/saxman/aimu) 0.51.0 or newer, which installs with it. The `web` extra adds the browser front end; without it the CLI works alone.

Python 3.15 is not supported yet: Kokua installs AIMU's `memory` extra, whose ChromaDB dependency needs `onnxruntime`, and onnxruntime publishes no Python 3.15 wheels so far. `--python 3.14` makes `uv` use 3.14 (downloading it if needed) even when 3.15 is your default; with pip, run it from a Python 3.14 environment.

The bundled skills that `kokua skills install` copies ship with the repository, not the package. To get them, or to read and change the code while you run it, install from a checkout:

```bash
git clone https://github.com/saxman/kokua && cd kokua
uv sync --python 3.14 --all-extras --no-sources   # AIMU from PyPI; see CONTRIBUTING to develop both together
```

## Quick start

```bash
kokua config init                   # scaffold ~/.kokua/config.toml, every key documented
kokua --model ollama:qwen3:8b
```

`--model` takes AIMU's [`provider:model_id`](https://saxman.info/aimu/how-to/switch-providers/) string, so any provider AIMU supports works. Leave it out and AIMU [resolves a default](https://saxman.info/aimu/how-to/switch-providers/#use-whatever-model-is-already-available-locally): `$AIMU_LANGUAGE_MODEL` if set, else the first running local model it finds. It never picks a cloud model for you.

A first start opens a "Welcome to Kokua" conversation, written without a model call, that says what this install holds and suggests three requests: learn about you, set up daily tasks, and explain how Kokua works. Each is handled by a setup skill, so you watch the agent do the setup work. [Getting started](https://saxman.info/kokua/explanation/getting-started/) maps each step to its mechanism.

In a conversation:

- `/new`, `/conversations`, `/switch <id>`: start, list, and move between conversations. Switching never cancels a reply that is still running.
- `/stop`: cancel a streaming reply and keep the partial turn.
- `/plan <task>`: draft a plan before acting on it.
- `/think <level>`: set the reasoning effort for the messages that follow.
- `/authorize <address>`: finish connecting an MCP server when the page you were sent to after approving did not load. The web UI has a field for this on the authorization card.
- `/diag`: report the running turn, each MCP server's state, the turn gate, and a stuck turn's stack. It answers even when a turn hangs.
- `/reload`, `/restart`: apply a `config.toml` edit without a shell, once running turns finish. A reload rebuilds the assistant in place; a restart replaces the process, for the five keys a reload cannot apply. [Reload and restart](https://saxman.info/kokua/explanation/lifecycle/) says what each waits for.

Logs rotate under `~/.kokua/data/logs/`, and `kill -USR1 <pid>` dumps every thread's stack there.

## Start exploring

1. **[How AI assistants work](https://saxman.info/kokua/how-agents-work/)**: the turn loop, tool calling, declared capability, context and memory, looking things up on the web, searching your documents, reaching outside, delegation, agent messaging, workflows, approvals, scheduled work, watching a run, failure, and choosing a model, each shown in a captured run before the code that did it.
2. **Read the core**, in this order: [`core/assistant.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/assistant.py) (which AIMU primitives an assistant is made of), [`core/turns.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/turns.py) (what a turn is; it opens with fourteen concurrency invariants, each naming the bug it prevents), [`registry/registry.py`](https://github.com/saxman/kokua/blob/main/src/kokua/registry/registry.py) then [`toolsets/image.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/image.py) (how a capability becomes a tool), [`channels/ui.py`](https://github.com/saxman/kokua/blob/main/src/kokua/channels/ui.py) (how a core that knows no transport still renders richly), and [`workflows/planning/runner.py`](https://github.com/saxman/kokua/blob/main/src/kokua/workflows/planning/runner.py) (a loop with more structure than chat). `tests/` mirrors `src/kokua/`, so a module's tests are its second explanation.
3. **[Architecture](https://saxman.info/kokua/explanation/architecture/)**: the whole map, and the concurrency model.
4. **Extend it**: [`toolsets/image.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/image.py) is a complete toolset, and [`skills/dice-roller/`](https://github.com/saxman/kokua/tree/main/skills/dice-roller/) is the same idea with no packaging. [Set up a toolset](https://saxman.info/kokua/how-to/set-up-toolsets/) walks through both.

## What people run it for

None of these is a mode. Each is the same declared machinery pointed at a different job.

- **A market watch.** *"Every weekday at 4:30, check my positions, flag anything that moved more than 3%, and email me the digest."* A scheduled task fans out to sub-agents, one per ticker (independent lookups, the case delegation is for; declare a [`researcher`](https://saxman.info/kokua/how-to/add-a-sub-agent/) to give them a fixed role), delivers through the [`email-report`](https://github.com/saxman/kokua/tree/main/skills/email-report/) skill, and can have an independent reviewer check its numbers first. A scheduled run denies every gated tool, so it reaches only what you granted.
- **A job hunt.** *"Here is the posting. Tailor my resume and draft the cover letter."* [jobme](https://github.com/saxman/jobme) is a separate package that registers a Kokua toolset through the same entry point Kokua's own 26 use. [Install a third-party toolset](https://saxman.info/kokua/how-to/install-a-third-party-toolset/) uses it as the worked example.
- **A machine that looks after itself.** *"Check disk every morning, and back yourself up nightly."* Running commands and writing files ask first, while [`github_backup`](https://saxman.info/kokua/how-to/back-up-to-github/) takes no arguments at all, which is what lets it run ungated on a schedule.
- **A reading desk that remembers.** *"Read these six papers and tell me where they disagree."* Search your own folders by passage, keep what it learns about you in files you can edit, and pull in past conversations. The [`synthesize-documents`](https://github.com/saxman/kokua/tree/main/skills/synthesize-documents/) skill reads past the first page of each paper.

## Key features

### The turn loop, in the open

- **The loop is the interface.** A turn arrives as typed frames: reasoning, each tool call and its result, a card per sub-agent, a header per plan phase. Each frame degrades once, in `ChannelUI`, so the CLI shows the same loop with less decoration.
- **Turns run in the background.** A turn is an AIMU `RunHandle` while the channel keeps reading, so `/stop` cancels mid-stream and an Allow/Deny click reaches the tool call waiting on it.
- **Redirect a turn mid-flight.** A message typed while the assistant works reaches the running turn, and its workers, at the next model call, instead of queueing behind it.
- **Agents can message each other** over the same per-turn bus, by address, by label, or to everyone. [Agent messaging](https://saxman.info/kokua/how-agents-work/agent-messaging/) shows which directions can carry anything, and why.
- **Switching conversations does not cancel a turn.** Each conversation owns its agent: a reply you walk away from finishes, saves, and alerts you, and switching back catches you up.
- **See what the model saw.** In the web UI each model call has an ⓘ button that opens the exact request and response, downloadable as JSON.
- **Tool calls, live and named.** A card appears when a tool starts and fills in with its result, shown as plain text because a tool result is untrusted. Each call is named `toolset.tool`, the same name you grant or gate.
- **Transcripts replay and export.** Reloading replays reasoning and tool calls, and [`kokua export`](https://saxman.info/kokua/how-to/export-a-conversation/) writes a conversation to Markdown, even with the model server down.

### Tools, and how an agent gets one

- **A capability is declared, never defaulted.** Every capability is a named toolset in one namespace (AIMU's tool groups, Kokua's own, plugins, skills, and MCP servers), and an agent holds exactly what its `available` list names. Even `available = "all"` is written down. [Tool access](https://saxman.info/kokua/explanation/tool-access/) explains why.
- **Load on demand.** An agent's `resident` list says which toolsets are in context from the first turn, and it loads the rest with `load_tools` when a turn needs them. That cuts the shipped entry agent's tool block by 46.8%.
- **[Self-authored skills](https://saxman.info/aimu/how-to/use-skills/).** The assistant writes and revises `SKILL.md` skills with runnable scripts, so it takes on capabilities it did not ship with.
- **[MCP services](https://saxman.info/kokua/how-to/add-mcp-services/).** Connect a remote server by flag, by config, or with the assistant's own `add_mcp_server` tool, or launch a local stdio server (Claude Code's `claude mcp serve`, say) from config. OAuth links arrive in the chat, and bearer tokens come from an environment variable, never the config file.

### Agents and delegation

- **[Every agent is declared](https://saxman.info/kokua/how-to/set-up-toolsets/).** One `[agents.<name>]` table each: a description, a system message, and optionally its own model, reasoning effort, iteration cap, generation parameters, tools, and `delegates_to`. Nothing is inherited down the delegation graph. `kokua config init` writes one agent, `assistant`, which does its own research and coding and composes a sub-agent when a task calls for one; the config carries a commented specialist to start from.
- **[Sub-agents](https://saxman.info/aimu/how-to/spawn-subagents/).** A non-empty `delegates_to` gives an agent `spawn_subagent` over exactly those agents. Delegation nests (a cycle fails at startup), spawns run concurrently, and each gets its own card in the web UI.
- **Composed on the spot.** When no declared role fits, `compose_subagent` builds a worker with only the capabilities a task needs, then discards it, and can run it in the background so a long task does not hold the conversation.
- **Effort per message.** The composer's **Think** picker or `/think` sets the reasoning effort for the messages you send, without touching `config.toml`. The picker starts on the effort your config sets.

### Memory and context

- **Persistent memory.** Facts about you are kept in Markdown files, one per topic, that the assistant searches and corrects and you can open and edit. Documents hold longer texts. Both are shared across conversations and agents, under `~/.kokua/data/`.
- **Your folders, searched by passage.** Declare a folder (an Obsidian vault, say) as a `[[documents.collection]]` and `search_documents` ranks passages across it with hybrid keyword and embedding search, citing file and heading. [Retrieval](https://saxman.info/kokua/explanation/retrieval/) explains the machinery.
- **Context is a budget.** Every tool schema is resent on every model call, so the shipped agent you talk to holds only what it uses on most turns and loads the rest on demand, and it hands work to a sub-agent with a fresh context only when the material would flood its own, since delegating costs several times the tokens ([why](https://saxman.info/kokua/how-to/add-a-sub-agent/#what-it-costs)).
- **It looks things up.** Anything that could have changed since training (prices, releases, who holds a role) goes to the web or a worker, "even when you think you know".

### Knowing and changing itself

- **It reads and analyzes its own history.** `search_conversations` answers "what did we decide last week?", and `export_conversation` hands a sub-agent (the [`introspector`](https://saxman.info/kokua/how-to/add-a-sub-agent/#example-an-introspector), once declared) a whole run to evaluate.
- **It names its own gaps.** `list_capabilities` lists what is installed but not held, which is what `compose_subagent` fills.
- **It changes its own settings, below a ceiling.** `update_config` edits `config.toml` and keeps your comments, but cannot touch locked keys such as `[agents.*]`, so it never widens its own reach.
- **It times its own model.** `benchmark_model` reports time to first token and decoding speed separately.

### Planning and self-review

- **[Plan before doing](https://github.com/saxman/kokua/tree/main/src/kokua/workflows/planning/).** The **Plan** toggle or `/plan <task>` drafts a plan first, which you can approve, edit, or reject.
- **Adversarial review.** An independent reviewer with no conversation context can critique the plan and the final answer, checking dates and numbers with its own small, read-only toolset.
- **Show all reasoning** streams every model call in a planned turn under a labeled phase.

### Acting without you

- **[Scheduled tasks](https://github.com/saxman/kokua/tree/main/src/kokua/scheduling/).** Ask for something on a schedule and the assistant writes a `[scheduling.task.*]` table you can read and edit. Tasks run once, at an interval, daily, or weekly; each firing gets its own conversation, runs exactly its stored prompt, and can look up the task's earlier runs. Gated tools are denied since nobody is there to approve them.
- **[Waiting](https://saxman.info/kokua/how-agents-work/proactive-work/#waiting-without-holding-a-turn).** A conversation can end its turn and wake itself later, to check on a coding agent it started or to report how a task's run went. It stops after 20 checks without a message from you.
- **Managed in place.** Pause, resume, run now, stop a run, or edit a task, from the assistant or the sidebar. Deleting one in the sidebar asks whether to delete its conversations too.

### Reaching outside the chat

- **Images in and out.** Attach an image for a vision model. Set `$AIMU_IMAGE_MODEL` and the assistant can generate and refine images, and see what it made.
- **Attach a document.** The web UI's paperclip (or the CLI's `/attach <path>`) takes a PDF, `.txt`, or `.md` file too, and the model answers from its text in that conversation.
- **PDFs and email**, as skills: [`markdown-to-pdf`](https://github.com/saxman/kokua/tree/main/skills/markdown-to-pdf/) and [`email-report`](https://github.com/saxman/kokua/tree/main/skills/email-report/), which can only email you.
- **[AIMU agents](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/aimu_agents.py)** mounts AIMU's prebuilt orchestrators as tools, the worked example of bringing an AIMU agent into Kokua.
- **[Paper search](https://saxman.info/kokua/how-to/set-up-toolsets/#searching-papers-search_papers)** reads arXiv, medRxiv, and bioRxiv listings by date and keeps what mentions your terms. It needs no approval, so a scheduled digest can use it.
- **[Backup](https://saxman.info/kokua/how-to/back-up-to-github/)** commits Kokua's own state to a private GitHub repository.

### In the browser

- A conversation sidebar with model-written titles, rename, duplicate, and export, your scheduled tasks below it with their runs, and the document collections the assistant can read, with what it may write and how many documents each holds.
- Each turn can be branched into a new conversation, retried, or deleted along with everything after it.
- Replies render as Markdown while they stream, and LaTeX once the turn completes. The page reconnects on its own when the server restarts.

## Configuration

Settings live in `~/.kokua/config.toml` (or wherever `--config`, `$KOKUA_CONFIG`, or `$KOKUA_HOME` points). A command-line flag beats the file, which beats the built-in default. The file is required, because agents exist nowhere else: `kokua config init` writes one with every key documented.

```toml
[assistant]
agent = "assistant"          # which table below is the agent you talk to

[agents.assistant]
description = "The assistant the user talks to."
system_message = "You are a personal assistant running on the user's own machine. ..."
max_iterations = 25

[agents.assistant.tools]
available = ["memory", "documents", "skills", "config", "mcp", "scheduling", "conversations", "planning", "capabilities", "time", "benchmark", "messaging", "lifecycle", "web", "fs", "fs_write", "compute"]
resident = ["memory", "config", "conversations", "planning", "time", "web"]   # the rest load on demand
```

One agent does the work and composes a sub-agent when a task calls for one. To declare a specialist of your own, see [Add a sub-agent](https://saxman.info/kokua/how-to/add-a-sub-agent/).

The app writes this file too (`update_config`, `add_mcp_server`), keeping your comments. `[security] locked_config_keys` lists what the assistant may not change, and `[agents.*]` is on it by default. The [configuration reference](https://saxman.info/kokua/reference/configuration/) covers every key.

`kokua config check` reads a file and reports on it without starting anything: whether it is valid, what it leaves ungated that a fresh install would ask about, and which safety entries later releases added that your file never got, since Kokua never rewrites your config. It exits 0 when there is nothing to say or only drift, 1 with a safety gap, and 2 when the file would not start. It is read-only, and there is no automatic migration.

All state lives under `~/.kokua`:

```
~/.kokua/
  config.toml            # all settings, hand-edited and app-written
  data/
    sessions.json        # conversations
    task_runs.json       # each scheduled task's recent runs
    skills/              # authored skills
    topics/              # what it remembers about you, one Markdown file per topic
    documents/           # saved documents
    index/               # search indexes for documents and topics, rebuilt from the files
    downloads/           # generated files, served at /download
    images/              # uploaded and generated images, served at /images
    attachments/         # documents attached to a message, served at /attachments
```

## Extending Kokua

Front ends and toolsets are plugins, discovered through the `kokua.frontends` and `kokua.toolsets` entry-point groups. Kokua's own register the same way.

```toml
# in your package's pyproject.toml
[project.entry-points."kokua.toolsets"]
weather = "my_weather_pack:TOOLSET"
```

`pip install` it and `kokua --list-toolsets` shows it, but no agent holds it until an `available` list names it. For something smaller, [add a skill](https://saxman.info/kokua/how-to/add-skills/): a directory with a script needs no packaging. [Set up a toolset](https://saxman.info/kokua/how-to/set-up-toolsets/) is the full walkthrough.

## Security

Kokua runs scripts as real subprocesses with your privileges (no sandbox) and calls whatever tools a connected MCP server exposes. A prompt-injected or mistaken model can do real damage, so run it only with models, inputs, and servers you trust.

- **Risky tools ask first.** Each agent's approval policy (`confirm` and `review` in `[assistant.tools]`, or its own table) gates calls by `toolset.tool`. The shipped default gates running code, writing files and documents, reading files outside the folders you have declared, editing config, adding skill scripts or MCP servers, and reloading or restarting. An entry that would gate nothing fails startup, and an unattended turn denies gated calls outright.
- **A reviewer can approve for you, off by default.** `[security.auto_approval]` lets a model reviewer turn a prompt into an approval, including while you are in another conversation, when each approval raises a card. It cannot deny, and it never approves the tools that grant capability, or a reload or restart. Read [Auto-approval](https://saxman.info/kokua/explanation/auto-approval/) before switching it on.
- **You can switch away while a call waits.** A turn you leave keeps running, and a gated call it makes waits for you: a card names the conversation and the tool, and opening the conversation shows the prompt there. A reply only answers a call in the conversation you are looking at. Every decision, yours or the reviewer's, is saved with the conversation and shown beside its call afterwards, after a reload too.
- **Capability is granted by hand.** `[agents.*]` is locked against `update_config`, so the assistant cannot widen its own reach through it. The lock binds that one tool: a file write or a shell command can still rewrite `config.toml`, which is why both ask first. Reading and writing files are separate toolsets, so you can grant one without the other.
- **Other websites cannot connect.** The web UI has no login, so it refuses connections opened by any page but its own. Behind a proxy that rewrites the `Host` header, list your address in `[web].allowed_origins`.
- **Injection crosses conversations.** The assistant can read every saved conversation, so injected text in one can influence another. Gate the `conversations` tools if that matters to you.

[Tool access](https://saxman.info/kokua/explanation/tool-access/) explains the whole model.

## Development

```bash
uv sync --all-extras
uv run ruff check . && uv run ruff format --check .
uv run pytest -q              # mock-only: no model, network, or keys
uv run pytest -m e2e          # opt-in browser tests
```

[Contributing](https://saxman.info/kokua/contributing/) covers working against a sibling AIMU checkout, where a new module goes, and the conventions. The stable public import surface is `kokua.plugins`, `kokua.config`, `kokua.core`, `kokua.channels.web`, and `kokua.images`; everything else may move.

## Resources

- 🧭 [How AI assistants work](https://saxman.info/kokua/how-agents-work/): the mechanisms an AI assistant is made of, each shown in a captured run.
- 📘 [How-to guides](https://saxman.info/kokua/how-to/): set up a toolset, add a skill, add an MCP service, back up to GitHub, export a conversation.
- 💡 [Design principles](https://saxman.info/kokua/explanation/design-principles/) and [architecture](https://saxman.info/kokua/explanation/architecture/): why Kokua is shaped as it is, and how.
- ⚙️ [Configuration reference](https://saxman.info/kokua/reference/configuration/): every key, what it accepts, and who may write it.
- 🔌 AIMU: [switch providers](https://saxman.info/aimu/how-to/switch-providers/) · [personal-assistant primitives](https://saxman.info/aimu/how-to/build-personal-assistant/) · [tools](https://saxman.info/aimu/reference/api/tools/) · [model matrix](https://saxman.info/aimu/reference/model-matrix/) · [environment variables](https://saxman.info/aimu/reference/env-vars/).
- 📋 [Changelog](https://saxman.info/kokua/changelog/) · [Issues](https://github.com/saxman/kokua/issues).

## Contributing

See the [contributing guide](https://saxman.info/kokua/contributing/) for setup, checks, and conventions.

## License

Apache 2.0. See [LICENSE](https://github.com/saxman/kokua/blob/main/LICENSE).
