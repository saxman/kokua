# Add a sub-agent

Kokua ships as one agent. `kokua config init` writes a single `[agents.assistant]` that searches the web,
reads and writes files, and runs code itself, and that can compose a sub-agent when a task calls for one.
This guide is about the second half: when delegating pays, what it costs, and how to declare a
specialist of your own when composing one per task is not enough.

## What ships

The shipped assistant holds the `capabilities` and `messaging` toolsets, both deferred: they are named in
its prompt and loaded only when it decides to use them. While `capabilities` is unloaded, the assistant's
prompt carries one sentence from it, the rule for when to delegate:

> Answer directly by default. Load `capabilities` to compose a sub-agent only when a task's material is
> too large to bring into your own context, splits into independent subtasks, or needs a capability you
> do not hold; never for a single lookup or a short task, since each sub-agent costs extra model calls and
> tokens.

The same rule is in the shipped `system_message`, and the note comes from the toolset rather than the
config, so the rule holds even if you rewrite the system message. When the
assistant does delegate, it calls `list_capabilities`, then `compose_subagent` with the toolsets the task
needs, and you see a sub-agent card with the worker's own reasoning and tool calls inside it. A composed
worker runs on [`[assistant].max_iterations`](../reference/configuration.md#max_iterations) (default 10),
not on the assistant's own `25`. To watch the decision, ask for something broad ("compare the pricing
pages of these five vendors") and something narrow ("what is on this page?") and read the reasoning
before each reply.

## When delegation pays, and when it does not

A sub-agent is a way to spend context on a subtask without spending the caller's
([Delegation](../how-agents-work/delegation.md)). That makes it a good fit for:

- **Material too large for one context.** A worker can read twenty pages or a whole exported transcript
  and return a paragraph. The pages never enter the caller's conversation.
- **Independent subtasks.** Five lookups that do not depend on each other can run as five workers, and
  their results come back as five tool results.
- **Risk isolation.** A worker holding a risky capability can be given only what its task needs (see
  [below](#isolating-a-risky-capability)).

It is a poor fit for work whose steps depend on each other, work that needs the conversation's context
(the worker starts knowing nothing you did not write into its task), a task small enough to answer
directly, and most coding, which tends to be one dependent chain rather than parallel pieces.

## What it costs

Two measurements, and what each can and cannot say.

**AIMU's [notebook 30](https://github.com/saxman/aimu/blob/main/notebooks/30-agent-architectures.qmd)**
ran the two shapes Kokua can take, one agent with deferred tool groups against an orchestrator delegating
to specialists, on the same research, design, and coding task with local `qwen3.8:27b`, three runs each.
The orchestrator spent about five times the tokens (857k against 174k) and took about four times as long
(3,224 s against 790 s); every orchestrator run was costlier and slower than every single-agent run.
Answer quality could not be told apart (4.58 against 4.25 out of 5, overlapping ranges). The task's steps
depended on each other, so the orchestrator delegated one at a time and never ran workers in parallel.
That is one task, one model, and three runs per side, and the single agent ran with a cap of 40 rounds.

**Anthropic's [multi-agent research system](https://www.anthropic.com/engineering/multi-agent-research-system)**
write-up reports that agents use about 4 times the tokens of a chat and multi-agent systems about 15
times, that token usage alone explained 80% of the performance variance on its browsing evaluation, and
that its speedup came from parallelism: three to five workers at once, each making several tool calls at
once. It names domains needing shared context, many dependencies between agents, and most coding as poor
fits today.

Read together: delegation buys quality by spending more tokens on broad, independent work, and buys
speed only when workers run in parallel. On sequential work it pays the tokens and gets nothing
back. These savings are per task. Today the assistant's own conversation is not compacted, so everything
a tool returns to it stays in the conversation and is sent again on every later turn; long research is
where a sub-agent's discarded context is worth the most.

### Parallel workers on one local server

With `[assistant].concurrent_tools = true` (the shipped value), workers spawned in the same round are
dispatched concurrently, but whether they overlap is up to the model server. Ollama processes at most
`OLLAMA_NUM_PARALLEL` requests per model at once: unset, that is 1 on most backends, and on MLX (Apple
silicon) a conservative number Ollama chooses from free memory, and each parallel slot multiplies the
memory the model's context needs ([Ollama FAQ](https://docs.ollama.com/faq)). A large local model that
already fills memory will usually serve workers one after another. Set `OLLAMA_NUM_PARALLEL` and give the
server that memory if you want them to overlap; otherwise the case for delegating is the caller's
context, not time.

### Running a worker in the background

`compose_subagent(..., background=True)` returns a handle at once and delivers the result later, so a long
task does not hold the conversation ([how that works](../how-agents-work/delegation.md#work-that-outlives-its-turn)).
Use it for work you do not need before you can go on: a long survey, a slow lookup. Do not use it for
a result the next step depends on. Know the limits before relying on it:

- **A single local model server makes chat wait behind the worker.** Ollama or mlx-lm serving one model
  handles one request at a time by default, so your next message queues behind the worker's rounds.
  Backgrounding frees the turn, not the server.
- **A web disconnect cancels running workers** ([#62](https://github.com/saxman/kokua/issues/62)).
  Closing the tab loses the work, and the cancelled worker leaves an owed "stopped" outcome; finished results already owed are kept.
- **The round cap is the global `[assistant].max_iterations`**
  ([#66](https://github.com/saxman/kokua/issues/66)), not a per-worker value.
- **Its model cost is not counted in any turn's metrics.**
- **Images it generates are saved but not shown**; the worker is told to name where they are.
- **Only the assistant itself can start one.** It is refused to a composed worker and to a declared
  worker holding `capabilities`, in a scheduled (unattended) turn, in the turn that reports another
  background result, and while a reload or restart is pending. `list_background_tasks` and
  `stop_background_task` manage what is running.

## When to declare a specialist instead

Composing builds a worker per call from whatever the assistant writes in the moment. Declare one in
`config.toml` when the role recurs and deserves to be written down once:

- **Its own instructions**, written carefully once rather than improvised per task.
- **Its own model, reasoning effort, round cap, or generation settings**, such as a bigger model for
  research only.
- **Its own approval policy**, a `confirm` / `review` pair in its tools table.
- **A scheduled fan-out**, where a task names the role it spawns.
- **One step fewer per delegation**: `spawn_subagent` over a declared role skips `list_capabilities`.

A declared agent is an `[agents.<name>]` table plus its name in the assistant's `delegates_to`, which is
what gives the assistant `spawn_subagent`. Nothing is inherited down that edge
([configuration reference](../reference/configuration.md#model-thinking-generation-max_iterations)).

## Example: a researcher for a market watch

The shipped config carries this one commented out, without the two optional lines: uncomment the block,
and the `delegates_to` line already waiting in `[agents.assistant]` above its tools table:

```toml
[agents.assistant]
delegates_to = ["researcher"]
# ...the rest of the shipped table...

[agents.researcher]
description = "Research specialist: gather and verify information from the web."
system_message = """\
You are a research sub-agent. Verify claims against sources rather than memory, and return a concise \
findings summary that names its sources."""
# model = "ollama:qwen4:35b-a3b" # a bigger model for this role alone
# max_iterations = 25            # search-heavy work needs rounds
[agents.researcher.tools]
available = ["web", "misc", "time", "messaging"]
```

`messaging` lets the worker reach the agent that spawned it mid-turn
([Agent messaging](../how-agents-work/agent-messaging.md)). With it in place, a scheduled task such as
*"Every weekday at 4:30, check my positions, flag anything that moved more than 3%, and email me the
digest"* can fan out one `researcher` per ticker: independent lookups, which is the case delegation is
for.

## Example: an introspector

The other good reason to delegate is input too large for the caller. A whole exported conversation is
that, and evaluating one is a role worth writing down. This is the table Kokua shipped before its
single-agent default:

```toml
# Can read (and rename) any saved conversation, and read any file on this machine, though it writes none.
[agents.introspector]
description = "Evaluates a past conversation against the criteria you specify: what was reasoned, called, delegated, and cost."
system_message = """\
You are an introspection sub-agent. Your subject is one of the user's own conversations and your job is \
to evaluate it against the criteria you were given.

Find the conversation with `search_conversations` or `list_conversations` if you were given a \
description rather than an id. Then call `export_conversation` on it and read the file it names with \
`read_file`. Do not evaluate from `read_conversation` alone: it returns only what was said, and the \
reasoning, the tool calls, their results, and the sub-agent activity you are being asked about are in \
the exported file and nowhere else.

Report against each criterion in turn, quoting the lines from the transcript that each judgment rests \
on, so the user can check your reading against the evidence. Three things to be strict about, because \
an evaluation that overstates its own reach is worse than a narrow one. A criterion the transcript \
cannot settle is reported as unassessable, naming what would have settled it, rather than guessed at. \
If `read_file` reports the file was truncated, it names the offset that continues the read: page \
through the rest before reporting, and if you stop early say which part of the run you saw, because an \
answer drawn from the opening turns must never be reported as an answer about the whole run. And if you were \
given no criteria, evaluate whether the run reached what the user asked for, how much it spent doing \
so, and where it went wrong if it did, saying up front that those are the criteria you chose."""
[agents.introspector.tools]
available = ["conversations", "fs", "time", "messaging"]
```

Add `"introspector"` to the assistant's `delegates_to`. It holds `fs`, not `fs_write`, so it reads an
export and writes nothing ([Export a conversation](export-a-conversation.md)).

There is deliberately no `coder` example. The assistant holds `fs`, `fs_write`, and `compute` itself,
and coding is the work the evidence above says splits worst.

## Isolating a risky capability

One agent holding everything means one context holding everything:

- **Injected text sits beside the tools.** A fetched page is in the same context as `compute`,
  `fs_write`, `memory`, and `config`. The shipped approval policy puts `run_command`, `execute_python`,
  and the `fs_write` tools in `review`, so those still ask first, and `edit_topic` asks you; `remember`, which only adds to
  memory, does not. The old
  researcher split was weaker protection than it looked, because the worker's summary of a page entered
  the delegator's context anyway.
- **Files can leave in a URL.** Ungated `read_file` (any file this process can read) and ungated web
  fetches (any URL) in one context mean a file's contents could be sent out as part of a request. This
  was possible before through a delegation's task string; holding `fs` on the assistant widens what could
  leave to every readable file.

If you want the boundary, move the capability, do not copy it: declare `web` on a `researcher` and
*remove* it from the assistant's `available`. A specialist that holds a risky toolset the assistant also
holds buys no isolation. And remove `capabilities` from the assistant too (or set
`[capabilities] max_depth = 0`), because composition, below, can still build a worker holding `web`
beside `fs` and `compute`, which puts fetched content next to readers and writers again inside that
worker. With both gone, fetched content only ever reaches the `researcher`, which holds nothing else. See
[Tool access](../explanation/tool-access.md) for the three axes this uses.

Composition has a reach of its own to know about: `compose_subagent` can give a worker any installed
toolset except entry-point-only ones, not just those the assistant declares. With the shipped config
the extra reach is MCP servers, skills, and plugin toolsets the assistant does not name, and every
composed worker runs under the default `[assistant.tools]` approval policy as `composed:<label>`.

## Turning delegation off, or tuning it

- **Off:** remove `capabilities` and `messaging` from the assistant's `available` (and leave
  `delegates_to` unset). That also removes the pre-load note. `[capabilities] max_depth = 0` refuses
  every composition while keeping the catalogue readable, but the note stays in the prompt, so a model
  may still spend a round loading `capabilities` before it reads that composing is switched off; prefer
  removing the toolset when you mean "never".
- **More or less eager:** edit the delegation sentence in `[agents.assistant].system_message`.
  `capabilities`' own pre-load note stays as it is.
- **How deep:** `[capabilities] max_depth` (default 1) bounds how many levels of composed workers may
  nest.

## Making the change

`[agents.*]` is locked against the assistant's own `update_config`, because a writable agent table
would let it widen its own reach. So the edit is yours: ask the assistant to draft the table if you like,
then paste it into `config.toml` yourself, and run `/reload` from the chat (or restart). Check the result
with:

```bash
kokua agents
```

which prints each agent's available, resident, and approval lists as the config declares them.
