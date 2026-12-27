# Choosing a model

**The same assistant, with the same tools, behaves differently on a different model. Try yours on your own tasks before you rely on it.**

## The idea

Everything around the model (the loop, the tools, the checks) is code, and it stays put when you change models. What changes is every
decision the model makes: whether to use a tool, which one, whether the result answers the question, and when to stop.

**Writing well and using tools well are separate skills.** A small model can write a pleasant paragraph and still call the wrong tool, or
type out a tool call as text that nothing runs. For an assistant, the second skill matters more, and chatting with a model will not show you
whether it has it.

**Mistakes add up.** A turn that needs six good decisions fails if any of them goes wrong and is not noticed. A small difference per step
becomes a large one per task.

What you are choosing between:

- **Local or hosted.** A local model runs on your own machine. It is free per use, and your text goes no further. It is limited by your
  hardware. A hosted model is usually stronger, charges per token, and receives everything the assistant reads: your messages, your documents,
  your memory.
- **Size.** Larger models generally decide better, and run slower and cost more.
- **Room.** The [context window](context-and-memory.md) has to hold the instructions, the tool descriptions, and the work. Local setups often
  use a small one.
- **Reasoning effort.** Many models can think before answering, which can help on hard tasks and takes longer on easy ones.

## Watch it

One question, about three short notes. Two of them give a temperature. We asked it three times on each model, in a new conversation each time
(Kokua commit `e73fb05`, shipped config plus the notes folder):

```text
Look in my notes documents. Which notes mention a temperature, and what are the temperatures?
```

| Model | Correct | Calls per run | Time per run |
| --- | --- | --- | --- |
| `llama3.2:3b`, local | 0 of 3 | 1 to 2 | 0.3 to 10 s |
| `qwen3.5:9b`, local | 0 of 3 | 4 to 26 | 14 to 80 s |
| `claude-opus-5-5`, hosted | 3 of 3 | 4 | 7 s |

**The hosted model** did the same thing each time: loaded the document tools, listed the files, read all three, and answered.

**The smallest model** failed in two ways. Twice it ended by writing a tool call as ordinary text, which nothing ran:

```text
[turn 1]
{"name": "read_document", "parameters": {"doc": "documents", "filter": "temperature"}}
[assistant] ended: answered at round 1 of 25
```

And once it searched a memory that was empty, and made up some results:

```text
[tool] memory.search_topics(n_results='10', query='temperature')
[...]
Matching notes found:

* "Temperature in London" - 22 degrees Celsius
* "Weather forecast for New York" - 75 degrees Fahrenheit
* "Ideal temperature for coffee" - 195 to 205 degrees Fahrenheit
```

None of those notes exist.

**The middle model** used tools properly and never found the right ones. It searched its memory instead, and twice gave up
there. The third time it kept going. It loaded the tools for reading files, went through other folders on the computer, opened files that had
nothing to do with the question, and was still going when we stopped it, 80 seconds and 26 calls in. Nothing asked first. (It would
now: Kokua has since started [asking before it reads](reaching-outside.md) outside the folders you have declared.) A confused model with broad access is a different problem from a confused model without it.

**Then we changed the config.** The shipped setup loads the document tools only when the model asks for them, and finding them was
the step that kept failing. We put them in context from the start, and took away the tools for files, commands,
past conversations, and a few others:

| Model | Correct | Calls per run | Time per run |
| --- | --- | --- | --- |
| `qwen3.5:9b`, documents in context | 3 of 3 | 3 to 7 | 8 to 27 s |

It was the same model and the same question. We made both changes together, so this does not show how much each one helped. It does show that
the model could do the work, given a smaller choice of tools with the right one in view.

Kokua's instructions now also name your document collections. In a later test with a similar question, that got this model to
the notes in two of three runs, up from none, and only one of the two answers was right. On a model this size, keep
`documents` in context.

This is one easy task on three models, and three runs each is a small number. It shows what to look for. It is not a ranking.

## In Kokua

One key sets the model for everything:

```toml
[assistant]
model = "ollama:qwen3.5:9b"        # or "anthropic:claude-opus-5-5", and others
```

If it is unset, Kokua uses the model named in `$AIMU_LANGUAGE_MODEL`, or else a local server that is already running. It never picks a hosted model for you. An API key for a hosted one comes from an
environment variable, and does not go in this file.

Any agent can have its own, so a [sub-agent](delegation.md) that reads a lot can run on something cheaper, and a
[reviewer](agents-and-workflows.md) can run on something different from the writer:

```toml
[agents.researcher]
model = "ollama:qwen3.5:9b"
thinking = "low"
```

`thinking` sets the reasoning effort. In a conversation, `/think` or the picker in the web UI sets it for the messages that follow. A changed model
applies after `/reload`, and `/diag` says which one is running.

Half of the change that helped the 9B model is the `resident` list, which names the tools that are always in context. The other half was a shorter
`available` list.

```toml
[agents.assistant.tools]
resident = ["memory", "profile", "config", "planning", "time", "web", "documents"]
```

## What it costs

**On a small local model, make the job smaller.** Give the agent fewer toolsets, and keep the ones you use in `resident`. Write requests that name
the source: "search the `notes` documents". Ask for one thing at a time.

**Match access to judgment.** The weaker the model, the less it should be able to reach. Leave out `fs`, `fs_write`, and `compute` until you have seen
how it behaves.

**Hosted means shared.** Whatever the assistant reads goes to the provider, including files it opened by mistake. For private folders, use a local
model, or do not give a hosted one access to them.

**Tool descriptions take room.** On a small context window, a long list of tools leaves little space for the work. This is another reason to trim it.

**A new model needs a new check.** Keep three or four requests from your own use, with answers you know. Run each a few times after any change of
model, and [look at the calls](watching-the-loop.md) as well as the answers. Check your [scheduled tasks](proactive-work.md) too, since nobody is
watching those.

## Go deeper

- [Tool calling](tool-calling.md): what the model has to get right on each call.
- [Capability is declared](capability-is-declared.md): `available` and `resident`.
- [When it goes wrong](when-it-goes-wrong.md): invented results, and how to catch them.
- [Configuration reference](../reference/configuration.md#model): model names, custom servers, and per-agent settings.
- AIMU: [Switch providers](https://saxman.info/aimu/how-to/switch-providers/), [Compare
  models](https://saxman.info/aimu/how-to/compare-models/), [Benchmark models](https://saxman.info/aimu/how-to/benchmark-models/), and the [model
  matrix](https://saxman.info/aimu/reference/model-matrix/).
