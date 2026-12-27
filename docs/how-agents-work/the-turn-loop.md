# The turn loop

**An agent is a model, some tools, and a loop that keeps calling the model until it stops asking for
things.**

## The idea

A model call is a function over text: messages in, one message out. It looks nothing up and it runs
nothing. Whatever an agent can do that a chatbot cannot comes from the loop wrapped around that call,
not from the model inside it.

The loop is short enough to state in full. Send the conversation so far. Read what comes back. If the
reply is an answer, the turn is over. If the reply instead requests one or more tools, run them, append
each result to the conversation as a new message, and send the whole conversation again. Repeat.

So one turn is not one model call. It is as many calls as the model asks for, and the model decides how
many by continuing to ask. A person sees one question and one answer; underneath, that
answer may have cost four round trips, each one carrying everything that came before it.

What ends a turn, naturally, is the model not asking for anything more. That is the only stopping
condition the loop gets for free, and it depends entirely on the model choosing to stop. Models do not
always choose to stop. One can request the same search five times in a row, alternate between two tools
indefinitely, or return a reply that neither answers nor asks for anything. None of those is detectable
from a single round. They are patterns, and by the time the pattern is clear you have already paid for
it.

That is why the caller imposes a cap of its own, and why the cap is usually a count of model calls
rather than a clock. A loop like this is never hung: it is making progress it cannot use, as fast as
the hardware allows. A timeout would cut off a slow, productive, four-round answer and let a fast,
useless one run longer.

The subtle part is what happens when the cap is hit, because "stop and return nothing" converts a slow
answer into no answer at all, which is the worse of the two failures. The better move is to make one
more call with the tools taken away, so the model has no option but to write an answer out of whatever
it has already gathered. A partial answer that says what it found beats silence, and having that
fallback is also what makes it safe to set the cap low.

Worth carrying to the next page: every round resends the entire conversation, tool results
included, so what a turn costs tracks the number of rounds far more than the length of the answer. And
nothing in this loop is the model executing anything: it emits requests, and other code decides what to
do with them. That is [Tool calling](tool-calling.md).

## Watch it

One question that needs one multiplication, on the local model from [Get it running](get-it-running.md)
(`qwen3.5:9b` on Ollama, Kokua commit `4b3297a`). Startup messages are left out, and long reasoning is cut at
`[...]`:

```text
> What is 4817 times 293? Use a tool.
[turn 1]

[thinking] The user is asking for a simple multiplication: 4817 × 293. They want me to use a tool for this calculation. [...]
[tool] core.available_tools()

[thinking] I see that there's a `compute` tool available which can run Python calculations. Let me use it to calculate 4817 × 293.
[tool] core.activate_skill(name='about-you')

[thinking] I mistakenly activated the about-you skill when I should have used compute to calculate the multiplication. Let me use a compute tool instead.
[tool] core.activate_skill(name='about-you')

[thinking] I loaded the wrong skill. I need to use the compute tool instead for this multiplication. Let me load the compute tools.
[tool] core.load_tools(name='compute')

[thinking] I should use the `calculate` tool to compute 4817 × 293.
[tool] compute.calculate(expression='4817 * 293')

[thinking] **4817 × 293 = 1,411,381.**
[continuing: continuation] Continue working on the task using available tools as needed. If you have the answer and don't need to use any more tools, just provide the final response.

[thinking] The user asked me to calculate 4817 times 293 using a tool. I used the calculate tool and got the result: 1411381. [...]
4817 × 293 = **1,411,381**
[assistant] ended: answered at round 7 of 25
```

Each `[thinking]` block begins a model call, and there are seven. The multiplication took one of them.

1. **Round one** asks what tools there are. The calculator is not in the model's context yet, because the shipped
   config loads `compute` on demand.
2. **Rounds two and three** go wrong. The reasoning says "compute" and the request says `about-you`, twice. The loop
   does not judge a request. It runs it, appends the result, and calls again, and the model corrects itself after
   reading what came back.
3. **Round four** loads the right toolset and **round five** uses it. Neither call repeats what earlier rounds found
   out: the results are in the messages, so the model reads them.
4. **Round six** has the answer in its reasoning and nothing in its reply. A reply that neither answers nor asks for a
   tool would leave you with silence, so the loop adds a message of its own, the `[continuing: continuation]` line, and
   calls once more.
5. **Round seven** asks for nothing and writes an answer. That is the natural stopping condition, and the last line
   says so.

A larger model would likely take fewer rounds. The loop around it would be the same.

The terminal prints each tool *request* and never the *result*, which goes into the conversation. You see it only when
the next round's reasoning mentions it.

In the web UI, each round has an ⓘ button that opens its request and response. A round limit or an error tints the button, so
a loop that did not end normally is visible without opening anything ([Watching the loop](watching-the-loop.md)).

## In Kokua

The loop itself is not in this repository. It belongs to
[AIMU's `Agent`](https://saxman.info/aimu/how-to/build-personal-assistant/), which Kokua constructs in
[`core/build.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/build.py) and drives with a
single `await agent.run(...)`. What Kokua owns is everything around that call: which conversation the
turn belongs to, what happens if two turns overlap, and what survives if one is cancelled halfway.

That code is [`core/turns.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/turns.py), and
it opens with fourteen concurrency invariants, each naming the bug it prevents. Two of them, the first shortened:

```text
1. **One gate hold per task, taken exactly once.** ``TurnGate`` is writer-preferring: a waiting
   exclusive() blocks new readers, so a task that holds a reader and takes a *second* one deadlocks
   against a concurrent exclusive() waiting for a count the outer hold will never release. Every path
   below takes exactly one ``gate.turn(...)`` and calls no path that takes another; ...

2. **Pin for the whole turn.** The agent registry evicts LRU. Without a pin, another conversation's
   turn can evict this one's agent mid-run, and persisting afterwards would rebuild a stale agent
   from the store and silently lose this turn's output. Pin before the gate, unpin in a ``finally``.
```

Both exist because a turn is *long*. Seven model calls is seconds at best and minutes on a local model,
and during that whole window the rest of the process keeps running: another conversation can start a
turn, a scheduled task can fire, the user can hit `/stop`. Every one of those is a chance to corrupt a
turn that is not finished yet, which is why the rules are written at the top of the file rather than
inferred from the code. [Design principle 5](../explanation/design-principles.md#5-a-single-user-one-process-with-concurrency-rules-written-down)
is the commitment to keep them there.

The turn path itself, with the workflow branch and the error handling trimmed away:

```python
    async def reactive(
        self, msg: ChannelMessage, *, conversation_id: str, workflow=None, tid: Optional[int] = None
    ) -> bool:
        """Run a user-initiated turn and send its reply. See the module's concurrency invariants. ..."""
        started = time.monotonic()
        agent = self._book.agent_for(conversation_id)
        ...
        self._book.pin(conversation_id)  # invariant 2
        token = streaming_conversation.set(conversation_id)  # invariant 3
        ...
        try:
            async with self._gate.turn(conversation_id):  # invariant 1
                ...
                            stream = await agent.run(
                                msg.text,
                                stream=True,
                                images=msg.images,
                                thinking=thinking,
                                inbox=ENTRY_SOURCE,
                                run_id=entry_run_id,
                            )
                            await self._ui.send(stream, reply_to=msg)
```

Every round in the transcript above happened inside that one `agent.run(...)` line, and the chunks the
`[thinking]` blocks were printed from arrived through the stream it returns, as the loop produced
them. Nothing waits for the turn to finish before you can watch it.

The turn does not block the front end either. `_serve_channel` in
[`core/assistant.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/assistant.py) starts each
one as a background task and immediately goes back to reading input:

```python
                handle = RunHandle.start(self._handle(msg, conversation_id=conversation_id, workflow=workflow, tid=tid))
```

That single line is what makes `/stop` possible. The channel is still reading while the loop runs, so
`/stop` is read, matched, and turned into `handle.cancel()` on a turn that is mid-round, which is
[AIMU's `RunHandle`](https://saxman.info/aimu/how-to/cancel-a-run/) doing the work. What you already
read is not lost when that lands: the agent snapshots the partial turn in a `finally` of its own, and
`turns.py`'s cancelled branch persists that snapshot before returning, so stopping a turn costs you the
rest of the answer and not the part that had already arrived. A stop that lands during tool dispatch
(a call waiting for approval is the common case) leaves the model's tool calls with no results, which
every provider rejects on the next request, so the save every ending goes through first answers each
pending call with a result saying it may or may not have run. (Invariant 5, which the same branch also
obeys, is about a different thing: recording the turn's sub-agent events *before* the "(stopped)"
notice, since a second cancellation racing that send would propagate straight past a record placed
after it.)

`/stop` is not the only thing a channel can read into a turn that is already running, and the
`inbox=` argument above is the other one. A turn is long enough that the thing you most often want
mid-reply is not to cancel it but to correct it, and before this a correction typed into the composer
queued behind the turn on the gate: it arrived after the rounds it was meant to redirect had already
been spent. `ENTRY_SOURCE` is a reader over the message bus `TurnRunner` opens for the turn, which
AIMU's loop drains once per round, so what you type lands at the turn's next model call and the loop
takes one more round to act on it. Delivery also resets the round cap, for the reason the cap exists:
the degenerate turn below is a model talking to itself, and a person saying something is the evidence
that is not what is happening here. The whole design, including what happens to a message the turn ends
before reading, is
[Architecture](../explanation/architecture.md#a-message-sent-while-a-turn-is-running).

## What it costs

**Rounds, not words.** Every round is a full request carrying the entire conversation so far: the system
message, every previous message, every tool result, and the schema of every tool the agent holds. The
turn above sent seven of those and got back one line. Doubling the length of an answer is close to
free; adding one more round is not. It is why the same question costs more of an agent than of a
chatbot, and it is also why the [next page's](tool-calling.md) point about tool schemas matters: they
are re-sent every round too.

**The degenerate turn.** The named failure is a model that keeps calling tools without converging.
Kokua does not implement the defence itself; AIMU's `Agent` does, in three graded steps. A turn that
comes back with neither content nor a tool call gets a continuation nudge rather than being treated
as an answer, and gets one for each such turn, bounded by the same cap. Exhausting the cap with a
tool call still pending triggers a single forced wrap-up call with tools disabled, which is the
"answer from what you have" move described above, and it is deliberately not counted against the
cap. If even the wrap-up produces nothing, AIMU raises `DegenerateTurnError` instead of returning an
empty string, so the failure reaches you as a failure.

**The cap you are running.** AIMU's default is ten model calls per turn, and Kokua's own default matches
it. `[assistant].max_iterations` sets what every agent runs under, and `[agents.<name>].max_iterations`
overrides it for one agent, which is usually what you want (see
[configuration](../reference/configuration.md#max_iterations)). The shipped `[agents.assistant]` sets its
own `max_iterations = 25`: it does its own research and coding, so one turn's rounds go to searching,
reading, running code, and loading its deferred toolsets (a round each), work that used to be split
between a delegator's ten rounds and a worker's ten. A cap is resolved per agent and never inherited down
the delegation graph, so a delegating agent's cap buys it more rounds of its own work and of
*delegating*, not more rounds inside each worker; a composed sub-agent runs on `[assistant].max_iterations`.
The one cap that is not a config key is the plan workflow's independent
reviewer, fixed at
[`workflows/critics.py`](https://github.com/saxman/kokua/blob/main/src/kokua/workflows/critics.py)'s
`max_iterations=6` to bound what verification can spend.

**What hitting it feels like.** Not an error. A search-heavy sub-agent that spends all ten rounds
gathering hands back the wrap-up call's summary, which is thinner than the answer it was building
toward. That transition is marked now, though where it shows up depends on whose round it was. When the
*entry* agent's own turn hits the cap, its chunks go to the channel directly, and AIMU's own
`CLIChannel` prints the injected round (`[continuing: final_answer] <prompt>`), which Kokua's terminal
channel inherits with no code of its own. A *worker's* rounds never reach that method: they arrive as
`subagent` card entries by way of `ChannelUI.show_subagent`, and the terminal offers no frame for those,
so the call is a documented no-op there. What the terminal does get is the ending itself:
the terminal channel prints one line per ending
(`[researcher] ended: tool-use limit of 10 rounds reached; answered on a forced wrap-up call`) for every
entry-agent and sub-agent loop, and a channel with no ending frame of its own is told only of the
endings that are not routine (the cap, an error, and a reply cut off at the output limit). A worker's boundary is drawn in full in the web UI's sub-agent card,
carrying which injection it was and the exact words the worker was given (see
[Delegation](delegation.md)). Either way the record says why the answer is thinner rather than reading
as one that ran short.
The delegating model is told as well, not just you. AIMU's wrap-up prompt asks the worker to name what it
did not finish, keeping what it checked and found nothing on apart from what it never reached, and the
spawn tool puts a note in front of a capped worker's answer (`[The sub-agent 'researcher' reached its
tool-use limit of 25 rounds before it finished, ...]`), so the assistant reads that the work is partial
before it reads the work. From the AIMU release after 0.49.0, an answer cut off at the output limit gets the same kind of
note.

So when a sub-agent's answer reads thinner than the work it clearly did, the cap is the first thing to
check, and the fix is to raise it on that worker rather than on everyone: every agent's worst-case turn
cost scales with its own cap, and a search-heavy researcher is usually the only one that needs more.

**Knowing what it actually cost.** Kokua accumulates each turn's model calls, seconds, and tokens into a
record stored with the conversation
([`core/metrics.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/metrics.py)), described in
[What a turn cost](../explanation/architecture.md#what-a-turn-cost). Rounds are the thing to watch,
and Kokua counts them for you.

## Go deeper

- [Tool calling](tool-calling.md): what one of those `[tool]` lines is, and who runs it.
- [When it goes wrong](when-it-goes-wrong.md): the endings that are not an answer, and the answers that are wrong.
- [Delegation](delegation.md): why a subtask
  gets a loop and a context of its own rather than more rounds of this one.
- [Architecture: the core](../explanation/architecture.md#the-core), for how `Assistant`, `TurnRunner`,
  and `ConversationBook` divide this work, and
  [What a turn cost](../explanation/architecture.md#what-a-turn-cost) for the metrics record.
- [Design principles: a single user, one process, with concurrency rules written
  down](../explanation/design-principles.md#5-a-single-user-one-process-with-concurrency-rules-written-down),
  on why the invariants are written down at all.
- AIMU: [Build a personal assistant](https://saxman.info/aimu/how-to/build-personal-assistant/) for the
  loop itself, [Cancel a run](https://saxman.info/aimu/how-to/cancel-a-run/) for what `/stop` reaches,
  and [Observe a run](https://saxman.info/aimu/how-to/observe-a-run/) for the events the metrics record
  is built from.
