# Reload and restart

Almost every key in `config.toml` is read when an assistant is built, so an edit takes effect only when
the assistant is rebuilt. Restarting Kokua from a shell does that, which is fine at a desk and a dead end
on a remote deployment, where the browser is the only way in. So there are two verbs for it, reachable
from the chat:

- **Reload** re-reads `config.toml` and rebuilds the assistant inside the running process.
- **Restart** replaces the process with a fresh run of the same command, for what a reload cannot apply.

Both sound like one line of code, and neither is. A running assistant has turns in flight, approval
prompts on screen, scheduled tasks about to fire, and a socket a browser is reading. This page is about
what has to be true before the old assistant can go away, and what the design does about each of those,
including the parts it does not cover.

## The commands and the tools

| You type | What it does |
| --- | --- |
| `/reload` | check `config.toml`, wait for running turns, then rebuild the assistant from the file |
| `/restart` | check `config.toml`, wait for running turns, then replace the process |
| `/restart force` | the same restart without the check, for the case [below](#a-restart-validates-the-config-not-the-code) |
| `/reload cancel`, `/restart cancel` | withdraw the pending request and let turns start again |

The commands are core, dispatched in `Assistant._serve_channel` beside `/stop` and `/diag`, and always
available whatever any agent declares. A terminal user whose assistant holds no `lifecycle` toolset still
needs a way to pick up a config edit. They are reserved words (`core/agents.py`'s `RESERVED_COMMANDS`), so
no workflow can claim them, and typing one is the authorization: there is no prompt. Their wording lives
in [`core/lifecycle_commands.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/lifecycle_commands.py),
for the reason `core/conversation_commands.py` holds what `/new` prints.

The model gets the same two verbs as tools, `reload()` and `restart()`, from the `lifecycle` toolset
([`toolsets/lifecycle.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/lifecycle.py)).
Both take no arguments and both call `Assistant.request_lifecycle`, the method the typed commands call, so
a request from the model and one from you are checked, scheduled, and carried out identically. The
toolset is `entry_point_only`: a worker spawned for a task would be asking on the strength of that task,
not of anything you said. There is no force variant, because skipping the check is your call to make.
Neither tool acts inside its call: the request runs after the reply that made it is saved, which is why
the tool can promise "after this reply" and not "now".

The shipped config declares `lifecycle` in the entry agent's `available` list, deferred rather than
resident, and gates it twice: bare `lifecycle` is in [`[assistant.tools].confirm`](../reference/configuration.md#confirm)
and in [`[security].never_auto_approve`](../reference/configuration.md#never_auto_approve).

## What happens, in order

Every request, from either route and for either verb, goes through the same five steps. A forced restart
is the one exception, and skips both checks.

1. **Check.** `config.toml` is checked as it is now, without opening anything
   ([`lifecycle.prepare`](#the-check-opens-nothing)). A file that would not load is refused with its error,
   and nothing is scheduled.
2. **Report.** The same check says how the file differs from what is running
   ([the change report](#the-change-report)). You get the report in the reply, or the model gets it in the
   tool result.
3. **Wait.** The request is held until every turn in flight has finished
   ([waiting for turns](#waiting-for-turns)). Nothing new starts meanwhile.
4. **Check again, then act.** The file can change during the wait, so it is checked again before the
   front end rebuilds or restarts (`lifecycle.carry_out`). A check that fails now keeps the running config,
   and says why in the conversation that asked.
5. **Report the outcome.** The next assistant says what happened, in the conversation that asked
   ([outcome reports](#outcome-reports)).

## The check opens nothing

`prepare` in [`core/lifecycle.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/lifecycle.py)
answers one question: would `config.toml` as it is now load? It re-resolves the config through the front
end's own `resolve`, which is `cli.resolve_config` with the command line this process started with, so a
flag still beats the file after a reload exactly as it did at startup. Then it runs every check that touches
nothing: the schema and its keys, the toolset registry and every agent against it (`validated_registry`),
command collisions (`build_command_map`), and the shape of every approval and floor entry, including that
each names `core` or an installed toolset, never a part.

It resolves against the toolsets the process started with. `plugins.discover_toolsets` is cached for the
process, so a plugin installed while Kokua runs is not imported beside modules already loaded; the
report names it instead, as needing a restart.

What it does not do is build anything. There is no throwaway assistant, no second `LiveState`, no second
memory, document, or skills store opened on the live files, and no MCP handshake or OAuth flow. Each of
those would be a side effect on the running process from a check whose whole job is to leave that process
alone when it fails. The price is two things it cannot catch, because catching them takes the built
thing:

- **A gate entry naming a deferred or MCP-backed toolset.** Its tools do not exist until it is built, so
  only the entry's shape and toolset name are checked.
- **A `model` string that does not resolve to a client.**

A reload covers both with a fallback. If the new config passed the check and the assistant built from it
still fails to build or start, the front end releases what the failed build opened and rebuilds on the
previous config, and the outcome report says the reload failed, why, and that the previous config is still
running. A restart has no such fallback; see [below](#a-restart-validates-the-config-not-the-code).

## The change report

The report (`ChangeReport`) is the same record everywhere: in the reply to a typed command, in the tool's
result, and in the note the next assistant delivers. Keys are named as `section.key`, and each line says
one kind of difference:

- **Changed.** Every key whose value differs from the file the running config was read from.
- **Locked.** A changed key that [`[security].locked_config_keys`](../reference/configuration.md#locked_config_keys)
  covers, so `update_config` did not write it. Something else did: your editor, or a tool that writes
  files. A `[scheduling.task.*]` key is never on this line, even though the shipped list locks it: the
  scheduling tools write tasks as a matter of course (a one-shot marks itself `enabled = false` with a
  `fired_at` once it runs), so a task key changing says nothing about who edited the file, and it is
  listed as an ordinary change.
- **Needs a restart.** A changed process-level key (below), which a reload leaves as it runs.
- **Overridden by a flag.** A changed key a command-line flag beats, so the file's value does not apply.
  A process-level key a flag beats (`--port` over `web.port`) is listed here only, not as needing a
  restart nor, afterward, as applied by one, since the flag wins on every start.
- **Toolsets installed or removed since start**, which only a restart picks up.

A typed `/reload` with one ordinary edit and one turn still running elsewhere answers like this (the
conversation is named by its short id):

```text
A reload is scheduled and runs once every turn has finished. /reload cancel calls it off.
Changed: assistant.model.
Waiting for turns or background tasks still running in: 3f9c2a. /stop ends them.
```

and once the reload has run, the conversation that asked shows:

```text
Reloaded: the assistant is now running config.toml as it is on disk.
Changed: assistant.model.
```

The locked line deserves a closer look, because it is the one place the report tells you something about
*who* made a change. **`locked_config_keys` constrains `update_config` and nothing else.** It is not a file
permission. The `fs_write` tools can rewrite `config.toml` whole, and so can `run_command`, and both ask
first in the shipped config precisely because of what they can reach (they are in `review`, so with
auto-approval on, a reviewer may answer for you). So a locked
key in the report is a key that arrived by some route other than the assistant's own config tool: your
editor, or a file write you approved. If you did not make the edit, that line is the one to read before
the next one.

A forced restart skips the check, so its report says `config.toml` "was not compared" rather than claiming
it had not changed.

## What a reload cannot apply

A reload rebuilds the whole assistant: agents, approval policies, MCP connections, toolset stores, and the
scheduler. Two things stay as the process started.

**Five process-level keys.** `web.host`, `web.port`, `frontend.name`, `logging.level`, and
`paths.data_dir` are read once, outside the call tree that builds an assistant: the listening socket, the
front end itself, the log handler, and the state directory. `lifecycle.keep_process_level` holds each at
its running value, and the report names any that changed as needing `/restart`. `data_dir` is in the set
by decision as well as by that rule: moving the session store out from under a live page is a surprise,
not a feature. These are compared against the file the process *started* with, not the last one a reload
read, so a port you changed three reloads ago is still reported until a restart applies it. After a
restart, the same keys come back in its note as "Applied by the restart".

**New code.** A plugin installed since startup is not loaded, for the reason the check pins toolsets: a
running process importing new code beside modules already loaded is a half-upgraded state nobody can
reason about. The report names it.

## Waiting for turns

The request runs once every turn has finished: the turn that asked, which saves its reply first, every
other conversation's turn, the sub-agents inside them, a scheduled firing already running, and every
[background sub-agent](../how-agents-work/delegation.md#work-that-outlives-its-turn) still working. A background sub-agent holds no
turn, so the gate's hold cannot see it: the drain also waits for `BackgroundWorkers.wait_idle`, no new one
starts while the request is pending, and the reply names its conversation beside those with a turn
running, even when the model asked from that same conversation. There is no timeout. A turn waiting on an approval waits as long as the approval does, including one in a
conversation you are not viewing (its alert card takes you there to answer it), and `/stop` is how you
cut the wait short.

### Why the wait runs outside the turn

The wait is `TurnGate.exclusive()`, the same hold a settings change takes, which is granted when no turn is
reading. The lifecycle tool asks from inside a turn, and that turn holds a reader for its whole length, so
a tool taking the hold itself would wait on its own turn forever. The gate prefers writers, so every other
conversation would then freeze behind it as well. That is the deadlock invariant 1 in
[`core/turns.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/turns.py) describes. So
`request_lifecycle` only records the request and starts `LifecycleRunner._carry_out` (`core/lifecycle_runner.py`), a task of its own, outside
every turn, and returns at once. Invariant 11 is the rule for everything that follows.

### What is turned away meanwhile

A turn started during the wait would extend a wait that has no timeout, and a message queued during it
would be lost to a restart. So while a request is pending, every route that would start or join a turn is
refused with a reply rather than queued:

- a typed message, a workflow command such as `/plan`, and a retry;
- every web control that would wait on the turn gate: deleting, truncating, or renaming a conversation,
  regenerating a title, changing a setting, and running a task now (`LifecycleRunner.refuse_while_pending`);
- the model's `run_scheduled_task`, which is told the run would be cancelled before it began;
- a scheduled firing, refused in `Assistant._proactive` before it resolves a conversation.

What still passes is what the wait may depend on. **Approval replies go through**, since a turn being
waited on may be waiting on one. **`/stop` reaches every turn being waited on**, not only the one on
screen, and every background sub-agent, and each saves its partial state as a stopped turn always does, which is what lets the wait end.
`/reload cancel` or `/restart cancel` withdraws the request. A second request while one is pending is
refused, naming the one already pending.

### What happens to a scheduled task

There are two cases, told apart by whether the firing arrives after the request or before it:

- **A firing that reaches entry while a request is pending is refused there.** It never resolves a
  conversation, so it leaves no empty "Scheduled task" conversation behind.
- **A firing already queued on the gate when the request arrived is cancelled at teardown.** The drain's
  hold is kept, on success, until `Assistant.run`'s teardown cancels it, precisely so a queued firing is
  not let through onto an assistant about to close its store.

Either way an alert names the task that did not run, and the scheduler's own bookkeeping then runs as it
does after any firing: a recurring task waits for its next occurrence (nothing re-runs the one it missed),
and a one-shot is consumed and retired in place, as a stopped run's is, although it never ran. The alert is
the only sign of that, which is why it is raised. Re-running a skipped one-shot after the rebuild is not
done yet; if one mattered, schedule it again once the reload or restart is done.

One gap is known and written down in invariant 11: a message typed into a running turn, accepted by the
message bus before the request and never read by any run, is re-submitted by `_resubmit_messages` from
inside the finishing turn's own task. That follow-up queues behind the drain and is cancelled at teardown,
so it is lost.

## Reload, per front end

Only the front end knows what rebuilding means for it, so the core holds the request and the front end
acts on it. The seam is `LifecycleHost` in `core/lifecycle.py`: what the front end `supports`, and the
request it currently `held`, set by `hold` and cleared by `withdraw`. Both of Kokua's front ends use
`RequestHolder`, which only holds the request, and read it once `Assistant.run` returns. They then call
`lifecycle.carry_out`, which runs the second check and returns either a `Rebuild` (the config and note to
build the next assistant with) or `Restarting`. A front end that passes no host gets a plain refusal ("This
front end cannot reload, so nothing was scheduled"), which is the degradation principle 1 asks for: no
`isinstance` on a front end anywhere in `core/`.

**The terminal** ([`frontends/cli.py`](https://github.com/saxman/kokua/blob/main/src/kokua/frontends/cli.py))
loops. When `run` returns with a request held, it builds the next assistant from the new config on the
same `CLIChannel`. That needed one change below it: the channel reads stdin with one daemon thread for its
whole life (`channels/cli.py`'s `_StdinLines`), because a blocked read per line cannot be cancelled, and
the one left behind by the old assistant would swallow the first line typed to the new one. If input ends
(Ctrl-D) during the wait, the session ends there and the request is not carried out: there is no
terminal left to serve a rebuilt assistant on, and a restarted process would read the same end of input
and exit.

**The web front end** ([`frontends/web.py`](https://github.com/saxman/kokua/blob/main/src/kokua/frontends/web.py))
already built an assistant per connection, so a reload is a connection rebuild. `build_app` holds the
config it serves from (`_Served`). Once the drain finishes, the connection ends, the app swaps in the new
config, and the page's own reconnect builds an assistant from it. The request is held by the app, not by
the connection's assistant, and that is the reason for the seam's shape: a page that closes during the
wait ends its connection first, which cancels that connection's running turns, as any disconnect does.
The request survives, and is checked again and carried out once that connection's teardown has finished.
The previous config is kept beside the new one until a connection has built on the new one, so a reloaded
config that fails to build falls back rather than leaving every reconnect refused.

## Restart

After the wait and a normal shutdown, the process replaces itself:
`os.execv(sys.executable, sys.orig_argv)`, in `cli._exec_restart`. An exec rather than a child process,
because it keeps three things a wrapper depends on: the PID (so `uv run`, or a service manager, keeps
waiting on the same process), the environment (so secrets a launch script exported survive), and the
command line (so the flags still win). The exec happens in `kokua.cli`, after the event loop has returned
and every assistant is torn down. The front end only asks for it (`lifecycle.request_restart`), because a
`FrontEnd`'s `run` returns nothing and third-party front ends already implement it that way. The web front
end stops uvicorn to get there; an open page reconnects to the new process on its own. A page that
reconnects while the old server is still exiting (a refresh during the drain always does) is closed with
WebSocket code 1012 and no frame, rather than given an assistant on the old config: that assistant's
startup would consume the note meant for the new process, and a close the page heard nothing on is one it
retries.

Ctrl-C or a termination signal while a restart is pending drops it: the process exits, and leaves no note
about a restart that never happened.

### A restart validates the config, not the code

The check runs in the old process, with the old code. It cannot know whether the new code starts, and that
cuts both ways:

- **A code or AIMU change that breaks startup leaves nothing running.** There is no supervisor and no
  recovery from a failed exec. On a remote deployment, that is the case where you need a shell after all.
- **A config only the new code understands is refused.** After upgrading Kokua or a plugin, a key or
  toolset the new version adds fails the old version's check, so the restart that would load it refuses.
  `/restart force` exists for exactly this: it skips the check, warns that a failed start leaves nothing
  running, and its report says the file was not compared. It is typed-only on purpose. A model that could
  skip the check could restart into a config that does not load.

## Outcome reports

The outcome of each request (reloaded; reload failed and the previous config still running; restarted; or
the second check failed after the request had been scheduled) is recorded in the conversation that asked,
as a display-only record (`ConversationBook.record_lifecycle`, under `metadata["lifecycle"]`). It replays
when that conversation is reloaded or switched to, the Markdown export renders it, and it never enters the
model's context. A live notice alone was not enough: on the web it would arrive before the reconnect's
history replay, which wipes the transcript.

The outcome has to cross the rebuild, and for a restart the process boundary too, so it travels as a note
file, `lifecycle-note.json` under `data/` (`AssistantConfig.lifecycle_note_path`), written atomically and
consumed by the next assistant at the end of its startup. A note is a courtesy, so one that cannot be
written (a full disk, say) is dropped with a warning in the log rather than stopping the restart it
describes or failing the connection that would deliver it. No note survives a path that does not reach a
running assistant on the config it describes: a failed build deletes it, and the web front end holds a
reload's note in memory until the next connection builds, so a process that exits first leaves nothing
behind. A restart that changes `data_dir` writes its note to the new location, where the asking
conversation may not exist; the note is then sent live and recorded nowhere. The live copy goes into the
conversation on screen only when that is the one that asked. The new assistant opens on whichever
conversation it adopts, so when that is another one the outcome arrives as an alert instead, which the web
page links to the conversation that asked.

## Approval is blind

When the model calls `lifecycle.reload`, the prompt reads `lifecycle.reload()` and shows nothing about the
file. You approve a reload without seeing what it will apply, and whatever is on disk when the second check
runs is what loads, which may not be what was there when you approved. Binding an approval to the config
revision you were shown is [#37](https://github.com/saxman/kokua/issues/37). Until then, the change report
afterward is the record, and the cautious route is to read the file yourself and type `/reload`.

This matters more than it first appears, because a reload is the moment pending capability lands. A
persisted server `add_mcp_server` wrote reaches an `available = "all"` agent at the next rebuild, and a
`config.toml` rewritten through `fs_write` or `run_command` can say anything at all, locked keys included.
Each of those was its own approved call, and the reload is a second one. That is why `lifecycle` is in
`never_auto_approve`: a reviewer judges one call's arguments, and `reload()` has none that constrain what it
applies, which is the line [Auto-approval](auto-approval.md#action-versus-capability-and-the-floor-beneath-the-gate)
draws between an action and a capability.

## The protections are config, and yours to loosen

The design has three anti-goals. Only one of them is code.

| Anti-goal | What enforces it |
| --- | --- |
| A restart never kills a turn you did not stop | the drain, in code |
| A scheduled (unattended) turn never reloads or restarts | `lifecycle` in `confirm`: an unattended turn denies every call there outright |
| A reviewer never approves a reload or restart for you | `lifecycle` in `never_auto_approve` |

The second and third are entries in `config.toml`, by principle 6: a control is a value you can read and
change, never a constant in the source. Take `lifecycle` out of `confirm` and the model reloads or restarts
without asking, and so can a scheduled task. Take it out of `never_auto_approve` and name it in `review`,
with auto-approval on, and a reviewer can approve one. Both are hand-edits (`assistant.tools.*` and
`security.*` are locked against `update_config`), and both are yours to make.

### An `available = "all"` entry agent gets it on upgrade

`"all"` expands to every installed toolset, and `entry_point_only` keeps `lifecycle` from workers but not
from the entry agent. So an entry agent declaring `available = "all"` holds `reload` and `restart` from the
first start after upgrading, and both are **ungated** unless that config's own `confirm` names `lifecycle`.
Leaving out the `[assistant.tools]` table does not help: the code default for `confirm` does not name it
either, because that default must fit a config whose agents do not declare `lifecycle`. This was accepted
rather than closed with a mechanism, and the fix is one line in your `confirm`. An entry agent with an
explicit `available` list is unaffected, since it holds `lifecycle` only once the list names it.

## What this does not do

- **No preview before approval**, and no binding of an approval to what the file says. That is
  [#37](https://github.com/saxman/kokua/issues/37).
- **No validation of new code** before a restart, and no recovery from a failed one.
- **No partial reload.** A reload rebuilds the whole assistant, so every MCP server reconnects, even when
  only one key changed.
- **No timeout on the wait.** A turn that never finishes holds the request until you `/stop` it or cancel
  the request.
- **No new plugins on reload**, and no process-level keys.
- **No protection for `config.toml` beyond `update_config`'s locks.** A tool that writes files can rewrite
  it, and the gate on that tool is the control.

## Is this a core change or a plugin?

Mostly core, and each half for a reason. The commands are core because a user whose assistant holds no
`lifecycle` toolset still needs one, and because only the serve loop can refuse a message while a request
is pending. Waiting for turns is core because the turn gate is. The model's half is an ordinary toolset,
one file and one entry-point line, which is why the shipped config can grant it, gate it, or leave it out.
And the front-end half is an optional seam rather than a branch on the front end's type, so a third-party
front end that offers no host still works, and simply answers that it cannot reload.

## See also

- [Configuration reference: which keys apply live](../reference/configuration.md#which-keys-apply-live):
  hot keys, keys a reload applies, and the five only a restart does.
- [Architecture](architecture.md): where the seam sits, and how the web front end builds per connection.
- [Auto-approval](auto-approval.md): the floor `lifecycle` sits on, and why.
- [`core/turns.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/turns.py): invariant 11, the
  rule for the wait, and its known gap.
- [`core/lifecycle.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/lifecycle.py): `prepare`,
  `carry_out`, and the seam, each docstring making the argument for its own shape.
