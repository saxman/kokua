# Capability is declared

**An agent holds exactly the capability someone wrote down, and nothing a code path decided to grant
it.**

## The idea

Software's usual default is that installing something makes it available. Import the library and its
functions are callable. Drop the plugin in the directory and it loads. That default is safe because a
human writes every call site: the capability is present, but nothing reaches for it until somebody
types its name.

An agent breaks that arrangement, because the call site is chosen at runtime by a model reading a list
of what it holds. "Available" and "used" collapse into one thing. Everything installed becomes
something the system may decide to do, the set changes whenever you install an unrelated package, and
nobody wrote down what the set is.

There is a second cost, less alarming and more constant. Every tool an agent holds is described to the
model on every round of every turn ([Tool calling](tool-calling.md)), so an unused capability is paid
for on each call out of the same [context window](context-and-memory.md#the-idea) the conversation is
competing for, and it makes the model's choice harder. Reach and cost push the same
way.

The alternative is to declare. An agent's capability is a list a person wrote, and installing something
puts it within reach of that list rather than into the agent's hands. Adding a capability becomes two
steps instead of one: install it, then name it. What you get back is that the question "what can this
thing do?" has an answer you read in one place, instead of one you derive from a dependency tree.

Whether declaring is worth the extra step depends on how it fails. A declared name that resolves to
nothing has to be a loud error and never a silently shorter list, because a typo that quietly removes a
capability is indistinguishable from a model that chose not to use one. And the declaration has to be
*per agent*, since the reason to run more than one agent is that they should reach different things.

The step you pay for is the one people forget, and forgetting it does not announce itself. A tool that
was never declared produces no error, no warning, and no log line; it produces an assistant that says
it cannot do the thing you installed last week. That failure looks like a bad model rather than a
missing line of configuration, which is why a system that declares capability needs a command that
prints what is installed, separately from what is held.

In practice, no system's rule is absolute. The better
course is to name the exceptions out loud rather than to state the rule and quietly break it, and a
defensible exception is one bounded in time, or one entered through the rule itself.

## Watch it

First, what was declared. `kokua agents` reads the config and prints what each agent holds. This is the shipped config,
with the approval lists left out (Kokua commit `4b3297a`):

```text
$ kokua agents
assistant
  available: memory, profile, documents, skills, config, mcp, scheduling, conversations, planning, capabilities, time, benchmark, messaging, lifecycle, web, fs, fs_write, compute
  resident:  memory, profile, config, conversations, planning, time, web
```

`available` is everything the assistant can call. `resident` is the part whose descriptions are in context from the
start; the rest load on demand. The list has no `image`, although Kokua ships an `image` toolset and it is installed on
this machine.

So we asked for one ([`qwen3.5:9b` on Ollama](get-it-running.md)):

```text
> Can you generate an image of a lighthouse for me?
[turn 1]

[thinking] The user is asking me to generate an image of a lighthouse. Looking at my available tools, I don't see any image generation capabilities in my tool list. [...]
I don't have image generation capabilities available to me. However, I can help you in other ways:

- Find information about lighthouses (history, types, famous ones)
- Search for stock photos or images of lighthouses online
- Help you write a prompt for an AI image generator that you could use elsewhere

Would any of these be helpful instead?
[assistant] ended: answered at round 1 of 25
```

**The answer is right about the assistant and says nothing about the machine.** The model looked at the tools it was
sent and found none for images. It did not say that one is installed and undeclared, because it had not looked. If you
had installed the toolset last week, this reply would look like a bad model. It is a missing name in a list. (The
`image` toolset also needs `AIMU_IMAGE_MODEL` set before it builds a tool.)

**The model behaved well, and the rule does not depend on that.** Had it asked for `generate_image(...)` anyway, the
name would have matched no tool this agent holds, and the reply would have been an error message, with nothing run.

**There is a way to see the difference from inside.** The deferred `capabilities` toolset has a `list_capabilities`
tool, which lists what is *installed* whether or not this agent holds it. A model that reads that list as "what I can do"
will overstate itself, so read an assistant's account of its own abilities with `kokua agents` beside it.

## In Kokua

The rule is written down, in exactly these words:
[a capability is declared, never
defaulted](../explanation/design-principles.md#corollary-a-capability-is-declared-never-defaulted). An
agent's capability is what its `[agents.<name>]` table declares: the `available` list, plus the
`spawn_subagent` that a non-empty `delegates_to` earns. No code path adds a capability no key in that
table asked for, and no flag can disagree with a declaration.

The table is one block in
[`config.example.toml`](https://github.com/saxman/kokua/blob/main/src/kokua/config.example.toml), and
`kokua agents` printed what it says:

```toml
[agents.assistant]
description = "The assistant the user talks to."
...
# delegates_to = ["researcher"]   # uncomment with the example specialist below

[agents.assistant.tools]
available = ["memory", "profile", "documents", "skills", "config", "mcp", "scheduling", "conversations", "planning", "capabilities", "time", "benchmark", "messaging", "lifecycle", "web", "fs", "fs_write", "compute"]
resident = ["memory", "profile", "config", "conversations", "planning", "time", "web"]
```

Every name is resolved against a registry built at
startup, and an unknown one stops the process rather than shrinking the list:
[`registry/registry.py`](https://github.com/saxman/kokua/blob/main/src/kokua/registry/registry.py)'s
`select` raises, and
[`core/agents.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/agents.py)'s
`validate_agents` runs it over every agent before anything is built.

What can be named comes from one table in `pyproject.toml`, and every toolset Kokua ships registers
through it the same way a third party's does:

```toml
[project.entry-points."kokua.toolsets"]
aimu_agents = "kokua.toolsets.aimu_agents:TOOLSET"
audio = "kokua.toolsets.audio:TOOLSET"
benchmark = "kokua.toolsets.benchmark:TOOLSET"
capabilities = "kokua.toolsets.capabilities:TOOLSET"
...
web = "kokua.toolsets.web:TOOLSET"
```

`build_registry`'s own docstring draws the same line: this "decides what a name
can resolve to, not what any agent holds."

A hand-maintained index rots, so it is pinned in both directions by
[`tests/toolsets/test_registration.py`](https://github.com/saxman/kokua/blob/main/tests/toolsets/test_registration.py),
which is the guard worth stealing:

```python
def test_every_toolset_module_is_registered():
    """A module nobody registered is dead code: no name resolves to it, so no agent can declare it, and
    nothing anywhere says so."""
    unregistered = sorted(_module_stems() - set(_declared_entry_points()))

    assert not unregistered, f"toolset modules with no kokua.toolsets entry point: {unregistered}"
```

Its sibling asserts the other direction, and a third asserts that the entry-point key, the module name,
and `TOOLSET.name` all agree, since `register` keys on the last of those while the key feeds only a
provenance label. A mismatch would otherwise register a real toolset under a name nobody wrote.

**Three documented exceptions.**

*`delegates_to` grants a tool the `available` list does not name.* A non-empty `delegates_to` earns the
agent `spawn_subagent(agent_type, task)` over exactly the agents it names, built by
`make_delegation_tool` in
[`core/agents.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/agents.py). This is the
mildest of the three, because it is still a declaration and only a different key: uncomment that line
in the block above, with the specialist it names, and the assistant holds `spawn_subagent`. It is listed here anyway, since a reader counting tools from the `available` list alone will come up one short,
and [Delegation](delegation.md) covers both ways to hand work over.

*A composed sub-agent draws from the whole registry.* `compose_subagent`
([`toolsets/capabilities.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/capabilities.py))
builds a worker from names the model picked out of the catalogue, with no table involved. It is an
exception at one level and not at the next: only an agent whose own `available` names `capabilities` holds
that tool, so the exception is entered by declaration. The worker is built per call and discarded with
the call, it may not be handed `capabilities` itself, how far composition nests is
`[capabilities].max_depth` rather than the model's decision, and its calls are still gated, as
`composed:<label>` under the default `[assistant.tools]` pair. What the rule protects is a *persistent* agent's reach, and a worker
composed for one task is not an agent the config describes. [Delegation](delegation.md) is that
mechanism in full.

*The entry agent gets its skills regardless.* The agent you talk to is an AIMU `SkillAgent`, so AIMU
hands it the skill catalogue, `activate_skill`, and a tool per skill script whether or not the table
names `skills`; declaring `skills` only adds `author_skill` and `add_skill_script`. A spawned worker is
a plain `aio.Agent` and gets none of it, which is also why `skills` is `entry_point_only`. `lifecycle` and `profile`
carry the same flag, the first for want of a conversation to wait on and the second as a policy (a worker's
write would never reach the entry agent's system message); that same test file pins all three.

## What it costs

**The forgotten declaration.** You `uv add` a toolset, `kokua --list-toolsets` shows it, you ask
the assistant to use it, and it says it cannot. Nothing errored. This silence is deliberate: Kokua used
to warn at startup about a provisioned toolset no agent named, and the warning was removed (what
remains is a log line for a toolset whose own config section you wrote while no agent declares it),
because
telling a toolset somebody installed on purpose from one that merely ships would take a provenance rule
over the whole namespace, and a line printed on every start is a line people learn to skip. So the
diagnosis is a command rather than a warning. `kokua --list-toolsets` prints every name an
`[agents.<name>.tools].available` list may use, grouped by provider, after reading your config, so it includes
your MCP servers and your skills. What it does not tell you is which agent holds what: `kokua agents` does, printing each
agent's availability, residency, and approval lists as the config declares them.

**Declaration is per agent, and workers are the easy thing to get wrong.** The `researcher` in [Add a
sub-agent](../how-to/add-a-sub-agent.md) declares `["web", "misc", "time", "messaging"]`. It cannot read a file, and delegating a file-reading task to it
returns an apology rather than an error. Widening the entry agent widens nothing for its workers.

**"Everything" is a declaration too.** An agent can write `available = "all"` instead of a list, and
hold every installed toolset. That looks like the default this page argues against, and it is not: a
person wrote it, in that agent's table, and every other agent still holds only its list. What it buys is
an agent that grows when you install something. It must also say what is `resident`, so
holding everything does not mean paying for everything on every round. [Tool
access](../explanation/tool-access.md#available-all-every-installed-toolset-still-declared) covers what
it expands to, in what order, and what reaches it mid-session.

**What is loud, so you know what to expect.** An unknown name in an `available` list fails startup. A cycle
in `delegates_to` fails startup. A `confirm` or `review` entry that would gate nothing fails
startup, with the near misses suggested, because a gate that matches nothing prompts for nothing and
nobody notices a prompt that never comes. Note that the gate list speaks the same vocabulary this page
is about: an entry is `<toolset>` for a whole capability or `<toolset>.<tool>` for one of its tools, so
a gate naming a toolset no agent declares is refused for the same reason a tool nothing provides is.
The quiet failure is confined to exactly one case: installed, and never named.

**The tax you keep paying.** The declared list is not free either. The shipped entry agent's eighteen
toolsets reach fifty-nine tools, and it declares no `delegates_to`, so it earns no `spawn_subagent`. Its
`resident` list keeps seven of those toolsets in context, so the descriptions re-sent on every round of
every turn are twenty-four of them plus the two tools that load the rest; a turn that loads a deferred toolset
pays for its descriptions from then on. Declaring a capability resident that you rarely use costs context on each
call, which is the argument [Context and memory](context-and-memory.md) picks up.

## Go deeper

- [Tool calling](tool-calling.md): why every declared tool is re-sent every round, and what a schema
  is.
- [Delegation](delegation.md): `delegates_to`, `compose_subagent`, and why a composed worker is not an
  agent the config describes.
- [Set up a toolset](../how-to/set-up-toolsets.md) and [Install a third-party
  toolset](../how-to/install-a-third-party-toolset.md): the two-step, end to end.
- [Design principles: a capability is declared, never
  defaulted](../explanation/design-principles.md#corollary-a-capability-is-declared-never-defaulted),
  and [Architecture: agents and delegation](../explanation/architecture.md#agents-and-delegation) for
  how a declaration becomes a built agent.
- [The shipped entry agent's
  inventory](../explanation/architecture.md#the-shipped-entry-agents-inventory): all 61 tools and where
  each comes from.
- [Configuration reference](../reference/configuration.md): every key in the tables above.
