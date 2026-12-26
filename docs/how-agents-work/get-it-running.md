# Get it running

The one page in this catalogue with no mechanism in it: everything else assumes you have reached the
point below, a running assistant answering you in the terminal with its reasoning visible. The
[README's Install section](https://github.com/saxman/kokua#install) has the full story, including a
sibling-checkout alternative for developing Kokua and AIMU together; this page is the one path a first
run needs.

## Requirements

Python 3.14 (not 3.15 yet; see [Install](../index.md)), and a model. The simplest free one is a local model served by
[Ollama](https://ollama.com): it runs on your own machine, with nothing to sign up for. Each capture in these pages names the model it
used, some local and some hosted, and yours will word things differently.

```bash
ollama pull qwen3.5:9b
```

Any tool-capable model works, and a hosted provider's API key is a fine alternative to running one
locally; see [the configuration reference](../reference/configuration.md#model) for pointing Kokua at
one instead.

## Install

```bash
uv tool install 'kokua[web]'
```

These pages link into the source often, so you may prefer a checkout you can read and change as you
run it:

```bash
git clone https://github.com/saxman/kokua && cd kokua
uv sync --all-extras --no-sources
```

## Scaffold the config

```bash
kokua config init
```

writes `~/.kokua/config.toml`: the shipped example, one line per key, every key at its documented
default. `[assistant].model` is commented out there, and that is deliberate: unset, Kokua asks for
whichever model a running local server reports, so pulling `qwen3.5:9b` with Ollama running is enough
by itself, with nothing to edit. Open the file in an editor if you are curious; nothing below requires
changing it.

## Say hello

```bash
kokua
```

starts the assistant in the terminal. The agent that answers you there is the **entry agent**: the one
agent a person talks to directly, as opposed to the short-lived workers it can spawn for a subtask, and
the agent every tool count in this catalogue is counted for. Say hello to it, and this is what came
back, after a welcome message (`qwen3.5:9b` on Ollama, Kokua commit `4b3297a`):

```text
> Say hello and tell me in one sentence what you can do.
[turn 1]

[thinking] The user is asking me to say hello and explain in one sentence what I can do. This is a simple request that doesn't require any tool calls - I should just respond directly with a friendly greeting and a concise summary of my capabilities.

I don't need to use any tools for this - it's just a basic conversation starter.
Hello! I'm Kokua, your personal assistant who can help you with daily tasks, manage conversations, track facts about you in memory, search the web, read web pages, check weather and time, and much more—all to make your day easier.
[assistant] ended: answered at round 1 of 25
```

The `[thinking]` line is the model's own reasoning, printed before it answers. The last line says how the turn ended. This
reply needed no tool, so the loop ran once; later pages show what appears when it needs several.

## Where it lives

Everything this run touched sits under `~/.kokua`: `config.toml`, the file you just scaffolded, and a
`data/` directory holding conversation history, memory, and documents. It is plain files, readable
while Kokua is running. *State you can read*, later in this
catalogue, opens that directory up; for now it is enough to know the assistant you just ran has nothing
to show you that is not sitting in a file on your own disk.

That `[thinking]` block is your first look at the mechanism the next page in this catalogue takes
apart: [the turn loop](the-turn-loop.md). See the [section index](index.md) for what has landed so
far.
