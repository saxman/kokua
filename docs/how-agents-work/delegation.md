# Delegation

**A sub-agent is a way to spend context on a subtask without spending the caller's.**

## The idea

Delegation is a tool call whose implementation is another agent's entire turn loop. The caller emits an
ordinary request, code outside the model builds or looks up a second agent, that agent runs its own
rounds against its own tools, and its final answer is appended to the caller's conversation as one tool
result. From the caller's side nothing is unusual: a tool was called and a string came back.

What makes it worth doing is what happens to the rounds in between. A worker can read ten pages, run
four searches, and get two things wrong before correcting them, and the caller pays only for the
paragraph it returns. Everything the worker looked at was in the worker's window and never entered the
caller's. That is the trade in one sentence: you buy isolation of context, and you pay for it in tokens
spent somewhere you cannot see.

Isolation cuts both ways, and the second direction is the one that bites. A worker starts with an empty
conversation. It does not know who you are, what was decided three turns ago, what "the file we were
looking at" refers to, or what the caller already tried. It has its own instructions, its own tools, and
the task string. Nothing else crosses.

So the interface is two pieces of text and there is no third. The task going in has to be
self-contained, because anything the caller knew and did not write down is absent. The answer
coming back is a message, which means it arrives with no provenance: the caller cannot tell a
well-grounded answer from a fluent invention, and neither can you unless the run itself is shown.

The other gain is specialization. A worker with four tools chooses better than one with thirty,
and its system message can be written for one job rather than for every job. And because independent
subtasks have no shared state by construction, several can run concurrently, which a single agent's
sequential rounds cannot do.

Delegating is the wrong call in a few cases. When the task depends on the caller's context and the
caller cannot write it all down, the worker guesses. When the task is small, the round trip (a spawn, a
worker's several model calls, a relay) costs more than answering would have. And when the caller cannot
verify the answer more cheaply than it could have produced it, delegation has not saved work, it has
only moved it somewhere unaudited and added a relay that sounds confident.

## Watch it

We asked for a sub-agent by name, over a folder of three short notes (`anthropic:claude-opus-5-5`, Kokua commit
`4b3297a`; startup messages and some of the reasoning and answer are left out):

```text
> Use a sub-agent to find out which of my notes mention a temperature, and tell me what it found.
[turn 1]
[tool] core.available_tools()
[tool] core.load_tools(name='capabilities')
[tool] capabilities.list_capabilities()

[thinking] I'm guessing "notes" refers to the notes section of documents, so I'll give read-only access to that.

[tool] capabilities.compose_subagent(name='temperature-note-finder', tools=['notes'], instructions="You search the user's notes collection read-only. Report findings precisely ..., task='Find every note in the user\'s notes collection that mentions a temperature ...)
[subagent-temperature-note-finder] ended: answered at round 3 of 10

The sub-agent found that **2 of your 3 notes** mention a temperature:

**1. `/flat.md`, Heating section**
> "The thermostat drops the radiators to 14 degrees at 23:00 and brings them back to 19 at 06:30."
[...]
**2. `/reading.md`, Sleep section**
> "A cool bedroom helps most people fall asleep faster. The book suggests 16 to 18 degrees."
[...]
The search index for your notes was still being built, so the searches missed things. Even a search for "temperature" came up empty. Because of that, the sub-agent read all three notes in full, so this list is complete.
[assistant] ended: answered at round 5 of 25
```

**The caller wrote the worker's whole world.** It chose a name, instructions, a task, and one tool grant: `notes`, which
is read-only access to a single folder. The worker had no web access, no memory, and no way to write. It received nothing
from the conversation except the text of the call.

**The work is not in the transcript.** Between the `compose_subagent` line and its `ended:` line, the worker ran three
rounds of its own: it listed the folder, tried six searches, found the index unfinished, and read all three files. None of
that entered the caller's context. The terminal shows only the ending. The web UI draws a card for each worker, with its
reasoning, tool calls, and answer.

**The answer carried its own evidence.** The worker quoted the lines it relied on, named what it ruled out, and said how it
had checked. The caller could pass that on because the instructions had asked for exact quotes. A worker told only "find
temperatures in the notes" could have sent back "two notes mention one", and nothing in that sentence would say whether it
had read them. The interface is text, so an answer is only as checkable as the caller asked it to be.

**This was too small a job to delegate.** Three short files would have fitted in the caller's own context, and setting up
the worker took three rounds before it began. Delegation pays when the reading would be large, or when several independent
pieces can run at once.

## In Kokua

There are two routes, and the difference between them is the whole design.

**`delegates_to` names declared agents.** A non-empty list earns the agent
`spawn_subagent(agent_type, task)` over exactly the agents it names, and each of those is a full
`[agents.<name>]` table with its own tools, model, reasoning effort, and system message. The shipped
config declares none; this is the example it carries commented out:

```toml
[agents.assistant]
...
delegates_to = ["researcher"]

[agents.researcher]
description = "Research specialist: gather and verify information from the web."

[agents.researcher.tools]
available = ["web", "misc", "time", "messaging"]
```

Nothing else grants that tool. The delegate is built in
[`core/agents.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/agents.py), and every
argument in it is a decision worth reading:

```python
    return make_async_subagent_tool(
        model,
        agent_types={name: aimu_spec(worker) for name, worker in workers.items()},
        build_agent=lambda agent_type, client: build_worker(agent_type, workers[agent_type], client, config),
        observer=state.observer,
        events=record_event,
    )
```

`model` is `config.default_model`, not the caller's own client, so a worker declaring no model runs on the
configured default rather than inheriting whatever the delegator was pinned to. AIMU sees only a menu
label, a model, and generation parameters per worker (`aimu_spec`); it makes the client from those and
hands it to `build_worker`, which builds the agent and gives it the human gate bound to that worker's
name, so a worker's `execute_python` is judged by the worker's own approval policy and routed to you, not
silently allowed. `events=record_event` is what makes the
worker's model calls count into the delegating turn's cost record, which is newer than it sounds and is
one of the capabilities Kokua's AIMU floor exists to guarantee.

`build_agent_specs` builds one worker dict per target, and the first line of each is essential:

```python
        specs[name] = {
            "system_message": f"{agent.description or name}\n\n{message}",
            "tools": tools,
            "tool_approval": state.gate_for(name),
        }
```

The `"tool_approval"` line binds that worker's gate to its own name, so its calls are judged by its own
approval policy rather than its delegator's; `build_worker` passes it to the agent it builds. AIMU reads
the `system_message`'s first line as that role's menu label, which is all the calling model has to choose by. Change a `description` in `config.toml` and you change how delegation is
routed. Nesting is Kokua's own rather than AIMU's: a target that itself delegates gets its own spawn
tool injected into its worker dict, and AIMU never recurses itself, which is why
`validate_agents` proving the graph acyclic is a startup error.

**`capabilities` composes a worker instead of naming one.** An agent declaring that toolset holds
`list_capabilities` and `compose_subagent(name, task, tools, instructions)`
([`toolsets/capabilities.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/capabilities.py)),
which resolves a worker's tools from names the model picked out of the registry. It is the route the
shipped assistant has: `capabilities` is deferred on it, so the toolset costs nothing until loaded, and
its `deferred_guidance` puts the rule for when to delegate in the prompt meanwhile. This is the documented
exception to [a capability is declared, never
defaulted](../explanation/design-principles.md#corollary-a-capability-is-declared-never-defaulted), and
it is bounded on four sides. Only an agent whose own table names `capabilities` holds the tool, so the
exception is entered by declaration. The worker is constructed per call and dies with the call, so what
widens is one task's reach and never a persistent agent's. It may not be handed `capabilities` itself,
since a worker holding a fresh copy would read the depth budget from scratch instead of spending down
the caller's, so `[capabilities].max_depth` (default 1, `0` off) is what governs nesting. And its calls
are gated as well, under the label `composed:<label>` and always the default `[assistant.tools]` pair: no table
describes a composed worker, so it takes the default rather than anything its delegator declared.

A name can resolve and still give a worker nothing: `image` builds no tool until `AIMU_IMAGE_MODEL` is
set, and `list_capabilities` lists it either way, because discovery never builds a toolset. So
`compose_subagent` refuses a capability that builds to no tools, naming it with its description, rather
than starting a worker without the one tool its task needs. Before that refusal, a request for an image
on a machine with no image model went seven workers deep: each one found itself without the tool, took
`compose_subagent` for the way to get it, and asked again one level down, until the depth cap ran out.

That is the sense in which a composed sub-agent is not a config-described agent. There is no table to
read, no `wire_agent` call, and no entry in `[agents.*]`: its label is even prefixed `composed:` so it
can never collide with an agent name, and every per-agent setting it asks for answers with the
`[assistant]` defaults, because it names no table to answer from.

### Work that outlives its turn

Everything above is synchronous: the caller waits for the worker, because the answer is the tool result.
`compose_subagent(..., background=True)` breaks that. It starts the worker, returns a handle
(`bg-1`) at once, and the turn carries on and ends without it. The worker keeps running on a task of its
own; `list_background_tasks` shows what is still going and `stop_background_task` cancels one. The trade is
the same one as before, bought differently: the user's turn is not held for a long task, and in return
the result arrives somewhere nobody is waiting for it.

That second half is the lesson. A result with no waiting caller needs a destination, and Kokua has two.
If a turn is running when the worker finishes, the outcome joins it at its next round, through the same
message bus a message typed mid-turn uses. A `/plan` turn is the exception: its planner's draft is rolled
back once the plan is made, which would take a result it read out of the model's context, so the result
waits and runs as its own turn after it. If no turn is running, Kokua **starts a turn nobody typed**, whose input
is the outcome, so the model can tell the user what came back. A result that no turn read when it closed is
*owed*: saved in the conversation, and delivered as its own turn after the next turn that ends well, or
when Kokua next starts or the conversation is selected. A result can be late, but a turn that ends badly or a
reload in the way does not lose it.

In that turn, the outcome is **the worker's words, never the user's**: the
completion turn is recorded as a background result, not as something the user said, so the page shows a
compact marker (`Background task "<label>" finished`) with the body folded away, and an export labels it.
And it is **never the request a reviewer judges**. [Auto-approval](../explanation/auto-approval.md)
decides a gated call by comparing it with what the user asked, and text a model wrote is the one thing
that comparison must not be built from. So gated calls made by the worker, and by the completion turn that reports
its result, are judged against the request of the turn that spawned it, never against the outcome text.

What it refuses, and what it does not do. Only the agent the user talks to can background: a nested
composer and a declared worker holding `capabilities` cannot, and only the entry agent holds
`list_background_tasks` and `stop_background_task`. An unattended scheduled turn cannot (nobody is there
to read the result), nor can a completion turn, so work nobody typed never starts more of it. Nothing
starts while a `/reload` or `/restart` is pending, because the drain would wait on it. A reload or restart
request already pending waits for running workers (and `/stop` during that wait cancels them). A worker is
lost only when a shutdown or a web disconnect cancels it, and that leaves an owed "stopped" outcome.
Deleting a conversation cancels its workers and drops their outcomes.
There are limits. A web disconnect cancels workers
([#62](https://github.com/saxman/kokua/issues/62)); a background worker's model cost is not counted in any
turn's metrics; images it generates are saved but not shown, since no turn publishes them. The
bookkeeping lives in
[`core/background.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/background.py), whose
docstring says which per-turn state a worker must not inherit, and why.

## What it costs

**A vague delegation buys a confident answer, grounded or not.** The worker cannot see what the caller
knows, so anything the caller failed to write into the task string is absent, and a model handed
an under-specified task does not stop and ask. It answers in the register you requested, from whatever
it has. When what it has is enough, the answer is right and the shortfall
costs nothing. When it is not, the reply does not change shape: same length, same fluency, same absence
of hedging, and the delegating model has no basis for doubt, so it relays. The failure mode's defining
property is that its good case and its bad case are indistinguishable at the interface, which is why
the fix is an independent check: Kokua's plan workflow uses a separate reviewer
agent ([`workflows/critics.py`](https://github.com/saxman/kokua/blob/main/src/kokua/workflows/critics.py))
rather than asking the delegator to grade what came back.

**Token spend multiplies, and the caller's transcript hides it.** The worker runs its own loop under
its own cap, resending its own growing conversation plus its own tool schemas on each of its rounds.
One `spawn_subagent` line can cost more than every round of the caller's turn put together. Kokua
records it (`events=record_event` above, feeding [what a turn
cost](../explanation/architecture.md#what-a-turn-cost)), which is worth knowing because the
terminal gives you one line to look at.

**Measured, the multiplier is large, and quality does not always follow it.** On a sequential research,
design, and coding task with one local model, an orchestrator delegating to specialists spent about five
times the tokens and four times the wall time of a single agent doing the same work, with no
answer-quality difference three runs could detect. Anthropic reports multi-agent systems using about
fifteen times the tokens of a chat, buying their gains on broad, parallel research and naming shared
context and dependent steps as poor fits. Delegation pays when the material would flood the caller's
context or the work splits into independent pieces, and costs without paying otherwise. That is why Kokua
ships one agent that delegates only by its own decision, under a rule in its prompt; [Add a
sub-agent](../how-to/add-a-sub-agent.md#what-it-costs) has the numbers, their sources, and their limits.

**Concurrency is opt-in, and serial otherwise.** `[assistant].concurrent_tools = true` in the shipped
config is what lets several independent `spawn_subagent` calls overlap. Without it, three delegations
are three waits end to end.

**The approval gate crosses the boundary, including when nobody is there.** A worker's gated call is
routed to you under that worker's own approval policy, so delegation cannot launder capability past the
gate. The corollary is that an
unattended turn, such as a scheduled one, auto-denies those calls, so a delegation that works when you
are watching can come back empty-handed at 3am with no error.

**And depth compounds it.** A worker that delegates in turn multiplies all of the above
again, one level down, where you are two removes from the transcript. That is what
`[capabilities].max_depth` and the acyclicity check exist to bound.

## Go deeper

- [The turn loop](the-turn-loop.md): the loop the worker runs, and the cap it runs under.
- [Capability is declared](capability-is-declared.md): what `delegates_to` and `tools` each grant, and
  the exception `compose_subagent` is.
- [Architecture: background sub-agents](../explanation/architecture.md#background-sub-agents): the registry,
  delivery, and what a restart owes.
- [Architecture: agents and delegation](../explanation/architecture.md#agents-and-delegation): the
  build path, the recursion, and why a runtime MCP change rebuilds the delegate.
- [Configuration reference](../reference/configuration.md): `[agents.*]`, `delegates_to`, and
  `[capabilities].max_depth`.
- AIMU: [Spawn sub-agents](https://saxman.info/aimu/how-to/spawn-subagents/) for the machinery behind
  `make_async_subagent_tool`, [Agents versus
  workflows](https://saxman.info/aimu/explanation/agents-vs-workflows/) for when neither is the right
  shape, and [Gate tool calls](https://saxman.info/aimu/how-to/gate-tool-calls/) for the approval hook
  a worker's calls travel through.
