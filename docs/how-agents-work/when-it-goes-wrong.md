# When it goes wrong

**Some failures stop the turn and say so. The ones to learn are the others, which arrive as a well-written answer.**

## The idea

Ordinary software fails by stopping. An assistant can also fail by carrying on, because the part that writes the answer will
write one from whatever it has. So it helps to sort failures by how you would find out.

**Loud failures.** The model cannot be reached, the provider rejects the request, or a setting is wrong. There is no answer
and there is an error. These are annoying and safe.

**Absorbed failures.** A tool fails, and the error goes to the model as a [result](tool-calling.md) like any other. The model
reads it and tries something else. This is one of the best things about an agent, and it has a side effect: the route changed,
and you know only if the answer mentions it or you look.

**Partial answers.** The turn ran out of something: rounds, or room to write. What comes back is real work that stops early.
Whether it says so depends on which limit was hit.

**Quiet failures.** Nothing went wrong as far as the program can tell. The model looked in the wrong place, misread a page,
or answered from memory when it should have checked. The turn ends normally. No error can report this, because nothing in the
system knows.

Confidence is no help in telling them apart. A model writes a wrong answer in the same tone as a right one. What does help is
evidence outside the answer: which tools ran, what they returned, and whether the claims point at something you can open.

## Watch it

Each run below had one thing deliberately broken or restricted (Kokua commit `4b3297a`, startup messages and some reasoning
left out).

**Loud: no model.** The config names a server that is not running:

```text
> Hello
[turn 1]
Sorry, the request failed: ConnectError: All connection attempts failed (caused by ConnectError: All connection attempts failed)
[assistant] ended: error (ConnectError) at round 1 of 25
```

**Absorbed: search is down.** The web search server is unreachable (`anthropic:claude-opus-5-5`):

```text
> Search the web for the best-reviewed hiking boots this winter and recommend one.
[turn 1]
[tool] web.web_search(query='best winter hiking boots 2026 review', num_results=8)
[...]
Search engine is unreachable; I'll try review sites directly.
[tool] web.fetch_page(url='https://www.switchbacktravel.com/best-winter-hiking-boots', question='best overall winter hiking boot top pick')
[...]
My web search tool wasn't working, so I went straight to two well-known gear-testing sites. [...]
[assistant] ended: answered at round 5 of 25
```

You asked for a search of the web and got two sites the model remembered. That may be a fine answer, and it is a different one.
Here the model said so. The `ended:` line did not, since the turn did end with an answer.

**Partial, and it says so: out of rounds.** The assistant may make only two model calls that use tools
(`max_iterations = 2`):

```text
> Which of my notes mentions a temperature, and what are they all?
[turn 1]
[tool] memory.search_topics(query='temperature degrees', n_results=20)
[tool] memory.read_topic(topic='?')

Memory is empty. Let me check whether you have documents too.
[continuing: final_answer] You have reached the tool-use limit for this task. Do not call any more tools. Give your final answer now from what you have already gathered, and say plainly which parts of the task you did not finish: [...]

I couldn't find any note that mentions a temperature, but I only searched part of where your notes could be. [...]
[assistant] ended: tool-use limit of 2 rounds reached; answered on a forced wrap-up call
```

Two of the notes mention a temperature. The answer is wrong as a finding and correct as a report, because the
[loop](the-turn-loop.md) told the model it was out of rounds and asked what was left undone. The last line records it too.

**Partial, and only the last line says so: out of room.** Replies are capped at 200 tokens (`max_tokens = 200`, `qwen3.5:9b` on
Ollama):

```text
> Write me a 600-word story about a lighthouse.
[turn 1]

# The Keeper's Last Watch
[...] The beam swept across the churning darkness, a golden eye blinking once every ten seconds—a warning to ships that
[assistant] ended: answered at round 1 of 25; the reply was cut off at the output limit
```

The story stops in the middle of a sentence, and the reply itself has nothing to say about it. In a story the cut is obvious.
In a list of seven findings that should have been twelve, the `ended:` line is the only sign.

**Quiet: looked in the wrong place.** From [Searching your documents](searching-your-documents.md), with nothing broken at
all: asked to search your notes, the assistant searched its memory and wrote "I couldn't find anything about this in your
notes". It had not opened them. The turn ended `answered at round 3 of 25`.

## In Kokua

**Where errors go.** A tool's error returns to the model. An error that ends the turn is described to you in one line, with
its underlying cause, by
[`core/errors.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/errors.py). Details go to
`data/logs/kokua.log`. A scheduled run that fails raises an alert, and its record says `failed`.

**How a turn ended.** The `ended:` line is the first thing to read. `answered` means the model wrote a reply and nothing more:
it is a statement about the loop, never about the answer.

**Why a cut-off reply still counts as answered.** AIMU raises an error for a reply that hit the output limit before producing
anything usable. A reply with some text in it counts as an answer, and Kokua adds the cut to the `ended:` line, in the terminal,
in the web UI's round panel (whose ⓘ button is tinted), and in the export. Kokua leaves `max_tokens` unset unless you set it, so this mostly matters to
people who do, and to local models with a small window.

**What to look at.** Each source answers a different question:

| Question | Where |
| --- | --- |
| Did it look where I meant? | the `[tool]` lines, or the tool cards in the web UI |
| What did the tool return? | the tool card, or `kokua export --full` |
| What was the model shown? | the ⓘ button on a round, in the web UI |
| Is it stuck, or slow? | `/diag`, which answers while a turn is running |
| What did last night's task do? | the task's own conversation, and `get_task_runs` |

`/stop` ends a turn and keeps what it had written.

## What it costs

**Checking takes your time, so spend it where it matters.** For an answer you will act on:

- **Read the calls first.** If you asked about your documents and no call starts with `documents.`, the answer is not about
  your documents.
- **Open one source.** Pick the claim you would most regret being wrong and follow its link or file path.
- **Be careful with "nothing found".** Ask what was searched. An absence is the claim a model can least support and most
  easily makes.
- **Ask again in a new conversation** if you doubt it. In the same one, the model reads its own earlier answer and tends to
  agree with it.

**Asking "are you sure?" is weak evidence.** The model may repeat a wrong answer, or abandon a right one because you sounded
doubtful. Asking it to look again, and naming where, gets new evidence into the conversation.

**A second model helps and also fails.** [`/plan`](agents-and-workflows.md) can have an independent reviewer
check a result. It catches some mistakes, costs more tokens, and is a model too.

**Raising a limit has a price.** More rounds and longer replies finish more work, and let a confused turn spend more before it
stops.

## Go deeper

- [The turn loop](the-turn-loop.md): the caps, and the nudge an empty reply gets.
- [Searching your documents](searching-your-documents.md): why a miss looks like an absence.
- [Proactive work](proactive-work.md): `completed` means the turn ended, not that the job was done.
- [Delegation](delegation.md): a worker's answer arrives without its evidence unless you ask for it.
- [Export a conversation](../how-to/export-a-conversation.md): every call and result, in a file.
- [Watching the loop](watching-the-loop.md): every place to look, and the web UI's panels.
- [Choosing a model](choosing-a-model.md): the same question on three models.
- AIMU: [Observe a run](https://saxman.info/aimu/how-to/observe-a-run/) and [Set context
  length](https://saxman.info/aimu/how-to/set-context-length/).
