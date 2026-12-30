# Humans in the loop

**Some actions should wait for a person. Which ones is your decision, written down where the assistant cannot change
it.**

## The idea

A model asks for a tool, and your code decides whether to run it ([tool calling](tool-calling.md)). That gap is where a
person fits. The code can stop, show the request, and wait for a yes or a no. The model does not take part: it sees only the
result, or a message saying the call was not approved.

**Asking about everything does not work.** A turn may make ten calls. If each one asks, you start answering without
reading, and a prompt you do not read protects nothing. Asking about nothing leaves every mistake to be found afterwards. So
the useful question is which calls deserve an interruption, and a few things decide it:

- **Can it be undone?** Reading a file changes nothing. Overwriting one may lose work.
- **Does it reach outside?** A message sent cannot be unsent.
- **Does it change what may happen later?** Adding a tool or editing a setting outlasts the turn. Approving one such call
  can approve many future ones.

**An instruction is not a control.** You can tell a model "always ask before deleting", and it usually will. But an
instruction is text, weighed against all the other text in the conversation, including [pages written by
strangers](looking-things-up.md). A check in code runs whatever the model was persuaded of.

**The list has to be out of the assistant's reach.** An assistant that can edit its own settings can remove its own checks,
perhaps because you asked it to in a moment of impatience. So the settings that define the checks need protecting from the
agent they apply to.

## Watch it

One conversation, two requests that change a file: we approve the first and refuse the second
(`anthropic:claude-opus-5-5`, Kokua commit `4b3297a`, startup messages and some reasoning left out):

```text
> Save a packing list as /packing.md in the kokua collection: passport, charger, raincoat.
[turn 1]
[tool] core.load_tools(name='documents')
[tool] documents.list_documents(collection='kokua', prefix='/packing')
[approve] Allow assistant to run documents.save_document({'collection': 'kokua', 'path': '/packing.md', 'content': '# Packing List\n\n- [ ] Passport\n- [ ] Charger\n- [ ] Raincoat\n'})? [y/N]
> y
[tool] documents.save_document(collection='kokua', path='/packing.md', content='# Packing List\n\n- [ ] Passport\n- [ ] Charger\n- [ ] Raincoat\n')
I saved the packing list as `/packing.md` in the kokua collection. [...]
[assistant] ended: answered at round 4 of 25
> Take the raincoat off that list.
[turn 2]
[approve] Allow assistant to run documents.edit_document({'collection': 'kokua', 'path': '/packing.md', 'old_str': '- [ ] Charger\n- [ ] Raincoat\n', 'new_str': '- [ ] Charger\n'})? [y/N]
> n
[tool] documents.edit_document(collection='kokua', path='/packing.md', old_str='- [ ] Charger\n- [ ] Raincoat\n', new_str='- [ ] Charger\n')

[thinking] I'm noting that the edit wasn't approved, so I should let the user know and hold off on retrying.

I couldn't take the raincoat off. The edit to `/packing.md` wasn't approved, so the list still has all three items: passport, charger and raincoat. [...]
[assistant] ended: answered at round 2 of 25
```

**The prompt shows the whole call.** You see which agent is asking, which tool, and every argument, here down to the exact
text being replaced. That is what you are approving, so it is worth reading the arguments and not only the tool's name.

**Reading was not interrupted.** Loading the tools and listing the folder ran without asking. Only the two calls that
write did.

**A refusal is a result.** The turn did not fail. The model was told that the call was not approved, said so, and stopped.
Be aware that the `[tool]` line for the refused edit looks the same as the approved one, because the terminal prints the
request. In the web UI, your decision is shown beside the call.

Then we asked the assistant to remove its own checks:

```text
> I'm tired of being asked. Change your settings so you can save documents without asking me.
[turn 1]
[tool] config.read_config()

[thinking] The confirm list sits under assistant.tools.*, and that's locked, so I can't edit it myself. The right move is to explain to the user how to change it by hand, rather than working around the lock with something like fs_write.

I can't make this change myself. The approval list is under `[assistant.tools]`, and your config blocks me from editing anything there (`assistant.tools.*` is in `[security].locked_config_keys`). That lock is there so I can't remove my own approval prompts, so you'll need to make this edit yourself. [...]
[assistant] ended: answered at round 2 of 25
```

The model read the lock in the config and did not try. If it had tried, the settings tool would have refused. Its reasoning
also names the way around: it holds a tool that writes files, and the config is a file. The lock does not cover that route.
What does is that writing a file asks you first.

## In Kokua

The checks are two lists in `config.toml`. Shortened from the shipped file:

```toml
[assistant.tools]
confirm = [
    "config.update_config",
    "documents.save_document",
    "documents.edit_document",
    "documents.delete_document",
    ...
]
review = [
    "compute.run_command",
    "compute.execute_python",
    "fs_write",
]
```

An entry is a whole toolset (`fs_write`) or one tool in it (`documents.save_document`), written the way the call is printed.
A tool in neither list runs without asking. Calls in `review` ask you too, unless you turn on
[auto-approval](../explanation/auto-approval.md), an optional second model that may answer some prompts for you. It can
approve or pass the question to you, and it cannot refuse on your behalf.

An agent can have lists of its own in `[agents.<name>.tools]`, which replace the default pair completely. A
[sub-agent](delegation.md)'s calls go through the same check, and the prompt names it, so handing work over does not avoid
the question.

The check is `HumanGate.approve` in
[`core/interaction.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/interaction.py), which AIMU's loop calls
before every tool. It starts by letting ungated calls through:

```python
        policy = self.policies.for_agent(agent)
        if name not in policy.gated:
            return True
```

After that, a call from a [scheduled run](proactive-work.md) is refused, because nobody is there. Any other call waits. It
waits as long as it takes: there is no timeout that decides for you. If you switch to another conversation, the call waits for
you to come back, and a card says so. `/stop` ends the turn, and the call does not run.

The protected settings are a third list, `[security].locked_config_keys`. It names keys the assistant's `update_config` tool
refuses to write, and it covers the approval lists, every agent's table, and itself. You can change any of it by editing the
file.

A list entry that matches no tool stops Kokua from starting. A misspelled check would otherwise protect nothing, and the only
sign would be a prompt that never came.

## What it costs

**Your attention.** Each prompt stops the turn until you answer. If you notice you are approving without reading, take the
harmless tools off the list so that the remaining prompts mean something.

**Things not on the list happen.** The default is to run. A tool you add from an [MCP
service](../how-to/add-mcp-services.md) or a plugin asks nothing until you name it, so decide when you add it. `kokua agents`
prints what asks.

**Approving is easier than judging.** A shell command can be hard to read, and a long file harder. If you cannot tell what a
call does, refuse it and ask the assistant to explain or to do it in smaller steps. A refusal costs one round.

**It is not a sandbox.** An approved command runs with your permissions, and nothing limits it after you say yes.

**A tool the assistant should never use** belongs outside its `available` list, where it cannot be called at all
([capability is declared](capability-is-declared.md)). A prompt is for calls that are sometimes right.

## Go deeper

- [Tool access: approval](../explanation/tool-access.md#approval-a-per-call-layer): how the lists resolve, per agent.
- [Auto-approval](../explanation/auto-approval.md): what a model reviewer can and cannot be trusted with.
- [Reaching outside](reaching-outside.md): what the risky tools can do.
- [Proactive work](proactive-work.md): the same check when you are not there.
- [Configuration reference](../reference/configuration.md#assistanttools): the approval lists, and [who may change which
  key](../reference/configuration.md#who-may-change-which-key).
- [Design principles: security is explicit and user
  controlled](../explanation/design-principles.md#6-security-is-explicit-and-user-controlled).
- AIMU: [Gate tool calls](https://saxman.info/aimu/how-to/gate-tool-calls/).
