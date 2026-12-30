# Proactive work

**A scheduled task is a turn that a clock started. The model gets a prompt you are not there to clarify, and it works
without anyone to ask.**

## The idea

A model does nothing between calls. It cannot decide at 7:00 to check your calendar, because at 7:00 nothing is
running it. For an assistant to act on its own, some ordinary code has to wait for a time and then start a
[turn](the-turn-loop.md), with a stored piece of text standing in for the message you would have typed.

So the clock is the easy half. What changes is that nobody is present, and a chat relies on you being there in ways
that are easy to miss:

- **You supply context.** In a chat, the model can see what was said before. A scheduled run starts from its stored
  prompt. Whatever the prompt leaves out, the run does not know, including that it is a scheduled run.
- **You answer questions.** A run that ends with "which folder did you mean?" has done nothing.
- **You approve risky steps.** If a tool asks first and nobody is there, the run can wait forever, go ahead, or be
  refused. Only the last is both safe and certain to finish.
- **You notice failure.** A bad answer in a chat is on your screen. A run at 3:00 can fail every night for a month.

Runs also do not remember each other. "What is new since last time?" needs a record of when last time was, and
that record has to be kept by code and handed to the model when it asks.

## Watch it

We asked for a task whose last step needs approval (`anthropic:claude-opus-5-5`, Kokua commit `3054617`, startup
messages, some reasoning, and parts of the answers left out):

```text
> Schedule a task named notes-digest to run once, one minute from now: read my notes collection and save a three-line digest of it as /digest.md in the kokua collection.
[turn 1]
[tool] core.load_tools(name='scheduling')
[tool] time.get_current_date_and_time()
[tool] scheduling.schedule_task(name='notes-digest', schedule_type='once', at_datetime='2026-12-26T06:49:30', prompt='Read the user\'s "notes" document collection in full (load the documents too...)
[tool] scheduling.get_scheduled_task(name='notes-digest')

I scheduled **notes-digest** to run once at 06:49:30 today [...], about a minute from now. But it probably won't be able to save the file.

**The problem:** A scheduled task runs with nobody there to approve things, so any action that normally needs your OK is blocked. Saving a document is one of those (`documents.save_document`). [...]
[assistant] ended: answered at round 3 of 25
```

A minute later, with nothing typed, this appeared:

```text
The digest wasn't saved. Saving `/digest.md` to the kokua collection needs approval, and nobody was there to give it in this unattended run. As expected, the kokua collection is still empty.

I read all three files in the notes collection (`/flat.md`, `/garden.md` and `/reading.md`). This is the three-line digest that should have gone into `/digest.md`:
[...]
[assistant] ended: answered at round 5 of 25
```

**The model wrote the prompt for its own later run.** You typed one sentence. This is what it stored in
`config.toml`, and it is all the run received:

```toml
[scheduling.task.notes-digest]
prompt = "Read the user's \"notes\" document collection in full (load the documents tool group with load_tools if needed). Then write a digest of exactly three lines summarizing its contents, and save it as the document /digest.md in the \"kokua\" collection, replacing any existing file at that path. Nobody will be there to answer questions, so complete the task without asking anything or ending on an offer. If the notes collection is empty or cannot be read, save a three-line digest saying so instead. Finish by briefly stating what was saved."
```

It says nobody will be there and what to do if the notes cannot be read. When a task behaves oddly, this is the text
to read first, and you can edit it.

**The refusal was explained, so the run could finish.** The save came back to the model as a tool result:

```text
Tool 'save_document' was not approved: this is an unattended turn (a scheduled task), so nobody is here to approve this tool, and it did not run. Do not retry it. Carry on without it, and say in your report what you would have done with it, so the user can do it.
```

It did as told: it put the digest in its report.

**The record says `completed`.** Kokua logged the run in `data/task_runs.json` with that outcome, though no file was
saved. "Completed" means the turn ended normally. Whether the job got done is in the report.

**A run that knows about the last one.** A second task, `notes-changes`, was asked to report "what changed in my notes
collection since the last run". Its stored prompt tells the run to call `get_task_runs` and start from the previous
completed run. Run twice in a row, its reports began:

```text
This is the first run, so there's no earlier run to start from. It covers the 24 hours up to 26 Dec, 06:51 [...].
```

```text
**Changes to your notes since 26 Dec, 06:51 [...] (when the last run started) up to 06:51:41**

Nothing changed in your notes since the last run.
```

## In Kokua

A task is a `[scheduling.task.<name>]` table in `config.toml`: a prompt and a schedule (`once`, `interval`, `daily`, or
`weekly`). You can write one by hand, or ask, and the
[`scheduling` toolset](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/scheduling.py) writes it for you.

The clock is AIMU's `Scheduler`, which waits for a delay and calls a function. It forgets everything when the process
ends, so [`scheduling/tasks.py`](https://github.com/saxman/kokua/blob/main/src/kokua/scheduling/tasks.py) reads the
tasks from the file and arms them at every start. When one fires, this is the center of what runs:

```python
        started_at = datetime.now().astimezone()
        try:
            result = await self.fire(
                record["prompt"], task_name=name, task_id=name, max_conversations=self._retention(record)
            )
            self._record_run(name, started_at, result, manual=not rearm)
            return result
        finally:
            if rearm:
                self._rearm(name, armed_schedule)
```

`self.fire` starts an ordinary turn with the stored prompt, using the same agent and tools you talk to. The `finally`
is what keeps a recurring task alive: a failed run still schedules the next one.

One flag marks the turn as unattended, and the approval gate in
[`core/interaction.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/interaction.py) reads it:

```python
        if self._is_proactive():
            await record("unattended", "denied")
            return Denied(UNATTENDED_DENIAL)
```

This comes before the prompt, and before the optional [model reviewer](../explanation/auto-approval.md), so no setting
lets a reviewer approve a call in your absence. Which tools ask is the same list you set for chat.

In the web UI each run gets its own conversation, named for the task, and a card tells you when it finishes. By default
the last three are kept (`max_task_conversations`). In the terminal, a run prints into the conversation you have open,
as above. The history behind `get_task_runs` is a separate file holding each task's last 20 runs, so deleting old
conversations does not erase when they happened.

### Waiting without holding a turn

Some work takes longer than a turn should. Say you ask Kokua to start a coding agent and tell you when it is done. Kokua
cannot see that agent finish, so it has to look, wait, and look again. A model with only a shell will run `sleep`, and the
turn stays open the whole time: saving settings and `/reload` wait behind it, and in the terminal a scheduled task it is
waiting for cannot start, because both need the same conversation.

An agent waits by ending its turn and being started again. `wake_me` takes a number of minutes, up to 24 hours, and a note
the model writes to itself:

```text
wake_me(minutes=10, note="Check the coding agent on issue 41. Log: /tmp/agent-41.log. Report the PR when it is done.")
```

The turn ends. Ten minutes later Kokua starts a new one in the same conversation with that note, shown as a
`Wake-up` marker. If the agent is still working, the model sets another. You can keep talking in the meantime; a
wake-up that comes due during a turn waits for that turn to end.

When the wait is for a scheduled task's run, there is nothing to guess. Asked to create a task, run it, and say how it went,
the assistant calls `run_scheduled_task` with `wake_when_done`, and the conversation wakes with the run's result when it ends.

- **Start the work detached, with something to look at.** A command that blocks until the coding agent finishes leaves nothing
  to check on. Have it write a log, or keep its session id. If you want the blocking call, give it to a
  [background sub-agent](delegation.md), which reports when it returns.
- **A check may ask you.** `run_command` asks first in the shipped config, so a woken turn that reads a log with it waits
  for your answer. Unlike a scheduled run, it is not refused: you asked for this work, and the call is judged against what you
  asked. A read-only tool that is not gated, or [auto-approval](../explanation/auto-approval.md), avoids the wait.
- **It stops after 20.** Each check is a full turn that sends the whole conversation again, and a model can check forever. After
  20 wake-ups without a message from you, the next is refused and it reports what it knows. Typing anything starts the
  count over.
- **`/stop` cancels them.** It ends the running turn and every wake-up that conversation has pending. Deleting or
  retrying a turn cancels the ones set in that turn and after it.
- **Kokua has to be running, with a page open in the web UI.** Wake-ups are saved, so one that came due while it was closed runs
  when you open it again, and the model is told it is late
  ([#62](https://github.com/saxman/kokua/issues/62)).

A scheduled run and a sub-agent cannot set one. The first has nobody to approve what it would do later, and the second has no
conversation to come back to. The code is
[`core/wakeups.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/wakeups.py).

## What it costs

**Anything gated will not happen.** Before relying on a task, ask what it can reach: `get_scheduled_task` lists the
tools a run holds and the ones it will be denied. If a task needs a gated tool, you can take that tool out of `confirm`,
which also stops it asking in chat, or have the task report what it would have done.

**Everything not gated will.** A run uses every other tool without you watching. A task that reads web pages reads
[text written by strangers](looking-things-up.md) at a time when you are not there to notice an odd call. Keep a
task's job narrow, and gate what you would not want done unseen.

**A long run can end before it saves.** A run gets the agent's usual number of steps (`max_iterations`) and is not told
the number. At the limit its tools are turned off and it can only write a final answer. For a task with many steps, put
the limit in the prompt (`get_scheduled_task` shows it) and have the run save its output before any optional work.

**Kokua has to be running.** A task due while the process is stopped does not run late. A recurring one waits for its
next time, and a one-off whose time has passed is retired.

**A fixed window drifts.** "The last 24 hours" misses items when a run is late and repeats them when one comes early.
Asking for the previous run's start time avoids both.

**It spends whether or not you read it.** A task every ten minutes is 144 turns a day. Start with a schedule you will
read, and run a new task once by hand first: ask the assistant to run it now, and it does what a scheduled run would,
refusals included.

## Go deeper

- [The turn loop](the-turn-loop.md): what a scheduled run is made of.
- [Delegation](delegation.md): a worker's gated calls are refused in an unattended run too.
- [Tool access](../explanation/tool-access.md#approval-a-per-call-layer): which tools ask, and how to change it.
- [Why an unattended turn is never
  auto-approved](../explanation/auto-approval.md#why-an-unattended-turn-is-never-auto-approved).
- [Configuration reference](../reference/configuration.md#schedulingtaskname): every task key.
- [Back up to GitHub](../how-to/back-up-to-github.md#7-run-it-on-a-schedule): a useful task, set up from start to finish.
- [Humans in the loop](humans-in-the-loop.md): the approval prompt when you are there.
- AIMU: [Build a personal assistant](https://saxman.info/aimu/how-to/build-personal-assistant/), which covers the
  `Scheduler`.
