# Watching the loop

**An assistant's answer is the last line of a longer record. The record is how you tell what it did.**

## The idea

Two runs can end with the same sentence, one after reading three files and the other from memory. The answer does not show which. So a
system worth trusting keeps, and shows, what happened on the way:

- **What the model was sent**: the whole request, on each round.
- **What it asked for**, and what each tool returned.
- **How the turn ended**: an answer, a limit, or an error.
- **What it cost**: calls, tokens, and time.

The model's own reasoning is worth reading, with care. It is more text the model wrote. It often shows where a run went astray, but it
is not a log, and a tool call can differ from the reasoning just above it. When the two disagree, believe the call.

There are two times to look. **Live**, you can stop a run that is going the wrong way. **Afterwards**, you can find out why an answer was
wrong, which needs the record to have been saved.

## Watch it

This is a short turn as the terminal showed it (`anthropic:claude-opus-5-5`, Kokua commit `e73fb05`):

```text
[tool] core.load_tools(name='library')
[tool] library.find_book(title='The Overstory')
[tool] library.reserve_book(title='The Overstory')
Yes, the library had 2 copies of *The Overstory* on the shelf, and I've reserved one for you. You'll need to pick it up within 7 days.
[assistant] ended: answered at round 4 of 25
```

The terminal prints what was asked for and not what came back. The saved conversation has both. Part of the same turn, from
`kokua export --full`:

````text
_4 model calls, 36,233 in (25,612 read from cache, 10,611 written to cache) / 222 out tokens, 4.6s model time (4.6s wall)_

**Tool call: `library.find_book`**

```json
{'title': 'The Overstory'}
```

```
The Overstory: 2 on the shelf
```
````

**You can now check the answer.** "2 copies" came from the tool and not from the model.

**The cost is mostly input.** The model wrote 222 tokens and was sent 36,233. Every round resends the instructions, the tool descriptions,
and the conversation. Most of that was read from the provider's cache, which is cheaper than sending it new.

**In the web UI**, tool calls are cards that open to show their results, and sub-agents get cards of their own. Point at a round's output
and an **ⓘ** button appears. It opens a panel with that round's exact request and response, which you can also download. Open the first
and last rounds of a long turn and compare the request sizes: that is the [context](context-and-memory.md) filling up.

**When a turn seems stuck**, `/diag` answers even while it runs. This is from an idle terminal:

```text
> /diag
Diagnostics:
- model: anthropic:claude-opus-5-5
- turn in flight: no
- active turns: 0
- pending approvals: 0 | pending decision: no
```

A turn that is waiting for your approval shows up here as a pending approval, which is a common reason for one that seems to hang. With
MCP servers configured, a line lists each one and whether it is connected, still connecting, waiting for a sign-in, or failed.

## In Kokua

A turn reaches the screen as a stream of labeled pieces: reasoning, a tool call, a result, text, an ending. The core sends all of them, and
each front end decides how to draw them. That is why the terminal and the web UI show one turn differently, and why no setting hides tool
calls from the record.

| You want | Look at |
| --- | --- |
| the calls, as they happen | the `[tool]` lines, or the cards |
| the results | the cards, or `kokua export --full` |
| the exact request and response | the ⓘ panel |
| how a turn ended | the `ended:` line, or the last round's panel |
| tokens and time | `kokua export` |
| whether something is running or waiting | `/diag` |
| errors and warnings | `~/.kokua/data/logs/kokua.log` |

Requests and responses are saved because `[assistant].capture_requests` is on by default. The counts come from events that AIMU emits on each
model call, gathered by
[`core/metrics.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/metrics.py).

## What it costs

**Disk space, and a record of everything.** Saved requests hold your conversations, the documents that were read, and the web pages that were
fetched. They stay in your `~/.kokua` folder. Turn `capture_requests` off to stop saving new ones, and look through an export before you share
it: a transcript can quote private files, folder names, or your location.

**Reading time.** You will not check every turn. Look when the answer matters, when it surprised you, or when it says it found nothing.

**Some things are still hard to see.** The terminal leaves out a sub-agent's steps, and prints a refused call the same way as an approved one.
Use the web UI or an export when that matters.

## Go deeper

- [When it goes wrong](when-it-goes-wrong.md): what to look for.
- [The turn loop](the-turn-loop.md): what a round is.
- [Export a conversation](../how-to/export-a-conversation.md): one turn or all of it, and asking the assistant to analyze a transcript.
- [Architecture: what a turn cost](../explanation/architecture.md#what-a-turn-cost).
- AIMU: [Observe a run](https://saxman.info/aimu/how-to/observe-a-run/).
