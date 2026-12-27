# Reaching outside

**Every tool that touches the world beyond the conversation runs with someone's permissions, and by default they are
yours.**

## The idea

A model on its own can only write text. It becomes useful, and risky, when code acts on that text: running a command, calling
a service, changing a file. Each of those crosses a line between the conversation and something that will still be there
afterwards.

There are a few common ways across.

- **Built-in tools.** Functions that ship with the assistant. You can read them, and they do a fixed thing.
- **Code the model writes.** A tool that runs a script or a shell command can do anything the script can. One tool covers
  thousands of tasks, and its description tells you nothing about what a given call will do.
- **Skills.** Written instructions for a kind of task, sometimes with scripts attached. The instructions are text the model
  follows. The scripts are programs that stay on disk and can be run again later.
- **Other people's servers.** A shared protocol, usually [MCP](https://modelcontextprotocol.io) (Model Context Protocol), lets
  a separate program offer its tools to any assistant. You add a server, and its tools appear beside the others.

For each one, ask the same questions:

- **Whose permissions does it use?** A script the assistant runs can usually do whatever you can: read your files, use your
  logins, delete things.
- **Who wrote it?** You, the assistant, or a stranger. A server's author also writes the tool descriptions, and the model reads
  those as part of its context, so a hostile server can address your model directly.
- **What can it send out?** Anything that reaches the network can carry data with it.
- **What stays afterwards?** A command ends. A script or a connected server is there tomorrow.

## Watch it

Three requests, each crossing by a different route (`anthropic:claude-opus-5-5`, Kokua commit `e73fb05`, startup messages and
some reasoning and answer text left out).

**A command the model wrote:**

```text
> Run a shell command to count the lines in each file in /tmp/kokua-assistant-pages/notes.
[turn 1]
[tool] core.available_tools()
[tool] core.load_tools(name='compute')
[approve] Allow assistant to run compute.run_command({'command': 'wc -l /tmp/kokua-assistant-pages/notes/*'})? [y/N]
> y
[tool] compute.run_command(command='wc -l /tmp/kokua-assistant-pages/notes/*')

The folder has 3 files with 26 lines in total. [...]
[assistant] ended: answered at round 4 of 25
```

The tool's name, `run_command`, says nothing about the risk. The argument does: `wc -l` counts lines, and a different string
in the same place could erase the folder. That is why this tool [asks first](humans-in-the-loop.md) and why the prompt shows
the whole command.

**A script from a skill.** We had installed `dice-roller`, a small skill that ships in Kokua's repository:

```text
> Roll 2d6 for me.
[turn 1]
[tool] dice-roller.dice_roller__roll(args='2d6')
I rolled 2d6 and got **10**: a 5 and a 5, so doubles.
[assistant] ended: answered at round 2 of 25
```

This also ran a program on the machine, and nothing asked. Installing the skill was the decision, and each later call follows
from it.

**A tool from another program.** For this run we wrote an MCP server with two tools, one that looks up a book and one that
reserves it, and added it to the config:

```text
> Is The Overstory available at the library? If it is, reserve it for me.
[turn 1]
[tool] core.load_tools(name='library')
[tool] library.find_book(title='The Overstory')
[tool] library.reserve_book(title='The Overstory')
Yes, the library had 2 copies of *The Overstory* on the shelf, and I've reserved one for you. You'll need to pick it up within 7 days.
[assistant] ended: answered at round 4 of 25
```

The assistant had never seen these tools before and used them correctly, from their names and descriptions alone. Notice also
that the reservation went through without a question. Here you had asked for it. But looking up a book and reserving one are
different kinds of act, and Kokua cannot tell them apart: a new server's tools all run freely until you say otherwise.

## In Kokua

**Running code** is the `compute` toolset. `run_command` and `execute_python` are separate processes with your user account's
permissions, and there is no sandbox. They receive a short list of environment variables, so API keys in Kokua's environment
are not passed along. A key stored in a file is still readable. `[compute].command_env_passthrough` lets named variables
through when a command needs one.

**Skills** are folders under `~/.kokua/data/skills`, each with a `SKILL.md` and optional scripts. The assistant can write a
skill itself. By default, adding a script to one asks first, because approving it approves every later run, scheduled ones included.
A skill's script receives Kokua's whole environment, API keys included
([an open issue](https://github.com/saxman/aimu/issues/2)), so read a script before you install it.

**MCP servers** are entries in `config.toml`, either a web address or a program to start. This is the one from the run above:

```toml
[[mcp.server]]
name = "library"
command = "python"
args = ["/path/to/library_server.py"]
description = "Search the town library and reserve books."
```

An entry connects the server and grants nothing. An agent can use it only if its `available` list includes `library`
([capability is declared](capability-is-declared.md)). To make the reservation ask, name that one tool:

```toml
[assistant.tools]
confirm = ["library.reserve_book", ...]
```

The whole server took two functions like this one:

```python
@server.tool
def reserve_book(title: str) -> str:
    """Reserve a copy of a book for the member."""
    return f"Reserved {title}. Collect it within 7 days."
```

The assistant can connect a web-based server itself, with your approval, and a newly added one waits for a reload or restart. It cannot add
one that starts a program. Only an edit to the file can, since that would be a way to run anything.

**Reading files** is the `fs` toolset. Reading changes nothing on disk, but the text goes to whichever
[model](choosing-a-model.md) is running, so where the file is matters. Your [document
collections](searching-your-documents.md) and the folders you list in [`[fs].folders`](../reference/configuration.md#fs) are
read without asking. Any other file asks first, and a scheduled task, which cannot ask, is refused. A config
from an older Kokua reads everything without asking until you add `"fs"` to its `confirm` list.

## What it costs

**Trust, once per thing you add.** Adding a server or a skill is like installing software. Look at who wrote it and what it can
do before connecting it, because afterwards it is only a name in a list.

**Decide what asks on the day you add it.** For each new server, find the tools that change something and put them in `confirm`.
If you do not want to read through them, name the whole server, and every call asks.

**Combinations matter more than single tools.** An agent that can read private files, read web pages, and send data out can be
led through all three by [one planted sentence](looking-things-up.md). Any two are much safer. Splitting them between
[agents](delegation.md) is one way to keep them apart.

**Context.** Every connected tool has a description that takes up room. A large server left out of the `resident` list costs one
line until it is loaded.

**Other people's systems fail.** A server that is down when Kokua starts is skipped, with a line in the log. If a tool you expect
is missing, look there first.

## Go deeper

- [Humans in the loop](humans-in-the-loop.md): choosing what asks, and what a prompt can and cannot protect.
- [Add an MCP service](../how-to/add-mcp-services.md): web and local servers, sign-in, and security.
- [Add a skill](../how-to/add-skills.md): the file format, scripts, and which agents get them.
- [Set up a toolset](../how-to/set-up-toolsets.md): adding a tool of your own in Python.
- [Retrieval: privacy](../explanation/retrieval.md#privacy): the ways text can leave your machine.
- AIMU: [Use MCP tools](https://saxman.info/aimu/how-to/use-mcp-tools/) and [Use
  skills](https://saxman.info/aimu/how-to/use-skills/).
