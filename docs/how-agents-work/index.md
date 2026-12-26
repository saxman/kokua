# How AI assistants work

A catalogue of the mechanisms an AI assistant is made of: the loop that keeps a turn going, how a
model's tool request becomes code that runs, what persists across turns, what happens when work is
handed to another agent, how it finds what it was never trained on, how it works when nobody is there,
and the rest. Each page explains one mechanism in general terms first, with no Kokua in it, then shows
that same mechanism happening in a real captured run against Kokua, then shows the code that did it.

The pages are readable in any order. Each assumes only [Get it running](get-it-running.md): a working
assistant and one transcript you have already seen. This section teaches what any AI assistant has to
solve. [Explanation](../explanation/index.md) is where to go for why *this* codebase made the choices it
did, and [AIMU's documentation](https://saxman.info/aimu/) covers agents in general, as something you
build with a library.

## Pages

- [Get it running](get-it-running.md): from nothing to a running assistant you can watch. Read this
  first, whatever order you take the rest in.
- [The turn loop](the-turn-loop.md): one turn is not one model call. What keeps it going, and what
  stops it.
- [Tool calling](tool-calling.md): the model emits a request; your code decides whether and how to run
  it.
- [Capability is declared](capability-is-declared.md): an agent holds what someone wrote down, and
  nothing a code path decided to grant it.
- [Context and memory](context-and-memory.md): the model remembers nothing, so everything it appears to
  remember was sent again.
- [Looking things up](looking-things-up.md): training stops at a date, so anything newer is fetched, and a
  fetched page is text a stranger wrote.
- [Searching your documents](searching-your-documents.md): something other than the model picks the paragraphs it
  sees, and a miss looks like an absence.
- [Delegation](delegation.md): spending context on a subtask without spending the caller's.
- [Agent messaging](agent-messaging.md): one agent addressing another mid-turn, and why the execution
  model decides which directions can carry anything.
- [Humans in the loop](humans-in-the-loop.md): which actions wait for you, and why the assistant cannot change that
  list itself.
- [Proactive work](proactive-work.md): a turn a clock started, with nobody there to clarify, approve, or notice.
- [When it goes wrong](when-it-goes-wrong.md): some failures announce themselves. The ones to learn are the ones that
  look like an answer.

The mechanism pages land one at a time, so this list says which of the
sixteen planned pages exist today. Twelve of them, all listed above. *Agent messaging* is the one the
original plan did not name, added alongside the mechanism itself: what it teaches is that the execution
model, not the message bus, decides which agents can reach which, and that is a fact about multi-agent
systems rather than about Kokua. *Looking things up* and *Searching your documents* were added later, for the two
ways an assistant finds what the model was never trained on. The remaining four, in the order a newcomer would want
them, under the titles they will land with:

1. Agents and workflows
2. Watching the loop
3. Reaching outside
4. State you can read

Those titles are settled, because the written pages already name some of them in
prose, and a page that arrives under a different name leaves those mentions pointing at nothing.

## Writing a page for this catalogue

Three conventions hold sixteen pages together, and two of them are checked by `tests/test_docs.py`.

- **A page that exists is a link; a page that does not is italics.** Write
  `[Delegation](delegation.md)` for one you can open and *Watching the loop* for one that is still on
  the list above, so a reader can tell the two apart without clicking. When your page lands, grep the
  catalogue for its italicised title and turn every one into a link, including the ones in a "Go
  deeper" list.
- **List your page above.** Every file in this directory has to appear in this index, and the test
  suite fails by name until it does. It needs an entry in `mkdocs.yml`'s `nav` too, or the strict build
  fails.
- **Keep the five sections, in order.** The idea, Watch it, In Kokua, What it costs, Go deeper, under a
  title and a one-sentence claim in bold. That shape is what makes the catalogue skimmable, and it is
  also enforced.
