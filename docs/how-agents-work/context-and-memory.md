# Context and memory

**A model remembers nothing between calls, so everything it appears to remember is something your code
sent it again.**

## The idea

A model call is a function over text. Nothing about the previous call survives it: no variables, no
notes, no sense of who it was talking to. Continuity is entirely an illusion produced by resending, and
the resending is done by code you wrote. This is the most useful thing to internalize about agents,
because every question about memory turns into a question about what your code chose to put in the next
request.

What goes into that request is the **context window**: a fixed budget, measured in tokens, shared by
the system message, the description of every tool the agent holds, every message of the conversation so
far, and every tool result appended along the way. It is also shared with the answer, since generated
tokens come out of the same budget. The window is the whole of what the model can see, and it is the
same size on the tenth round as on the first.

That fixed size against a conversation that only grows is the tension the rest of this page is about.
There are two different mechanisms for dealing with it, and conflating them is where most confusion
starts.

**Context is what you resend, verbatim, every round.** Fidelity is perfect and there is no retrieval
step to get wrong: if it is in the messages, the model is looking at it. It costs the full token price
of everything it contains on every single round, and it ends when the conversation ends.

**Storage outside the conversation is written by one tool call and read back by another.** It is
unbounded, it survives the conversation that created it, and it costs almost nothing when unused,
because only what a search returns enters the window. What it costs instead is a retrieval step that
can miss, and a decision about what was worth writing down in the first place.

Their failure modes are different in kind, which is the practical reason to keep them separate in your
head. Context fails by arithmetic: it fills, and then something must be dropped, summarized, or
refused. That failure is predictable and, in principle, calculable in advance. Storage fails by
judgment: nothing wrote the fact down, or the search did not surface it. A fact that was never stored
and a fact the search missed look identical from the outside, and neither raises anything.

Notice who is making the judgment. In most systems, storing is a tool the model calls when it decides
something is worth keeping, prompted by an instruction in its system message. "Remember this" is
therefore a request, not a command. And the retrieval is usually a search, so recall depends on what the
model happens to search for resembling what it happened to store.

## Watch it

One session, two conversations. A fact is stored, `/new` starts a conversation with no history at
all, and the fact comes back. This is what the terminal printed, with the startup messages left out
(`anthropic:claude-opus-5-5`, Kokua commit `97859b5`).

```text
> Remember that my favourite colour is teal.
[turn 1]
[tool] memory.remember(topic='preferences', fact="The user's favourite colour is teal.")
I've saved that your favourite colour is teal.
[assistant] ended: answered at round 2 of 25
> /new
Started a new conversation (a44a95). It is empty: nothing earlier is in view.
> What is my favourite colour?
[turn 1]
[tool] memory.search_topics(query='favourite colour')
Your favourite colour is teal. That's from a note in my memory dated 25 December 2026.
[assistant] ended: answered at round 2 of 25
```

**What `/new` does.** It mints an empty session, points the active conversation at it, and
builds that conversation its own agent: a fresh model client whose message list starts at zero. The
first conversation is untouched and still there (`/conversations` lists it, `/switch <id>` goes back).
Nor does it touch `$KOKUA_HOME/data/topics`, where the fact is. The conversation and the memory are different
files with different lifetimes, and starting a new conversation leaves the other standing.

The second conversation's messages held one user message and nothing about a colour. What the model did have was
its system message, which names the topics there are, `preferences` among them. It called
`search_topics(query='favourite colour')` and read the answer, and its date, out of the result.

Where the fact went, from a shell in the same `$KOKUA_HOME`:

```text
$ ls "$KOKUA_HOME/data/topics"
preferences.md

$ cat "$KOKUA_HOME/data/topics/preferences.md"
# preferences

## 2026-12-25
The user's favourite colour is teal.
```

The whole memory is that file. The model chose the topic name and worded the sentence, which is the judgment this
page describes, and Kokua added the date. Change `teal` to `green` in an editor and the next search returns green.
The search index lives apart from it, in `$KOKUA_HOME/data/index/memory`, and can be deleted and rebuilt.

In the web UI the context itself is one click away. After each model call a small **ⓘ button**
appears on that round's output when you point at it. A round is one request and the one response it got. Clicking the button
opens a panel on the right, whose summary line gives the request's message count, tool count, and size,
and how the call stopped; click it again, press Escape, or use the panel's close button to put it away.
In a long turn, watch the message count and the size grow round by round: that is the context filling,
and it is the number the window limit is measured against. The panel shows both halves: the
**request** exactly as it was sent (the message list, the system prompt, the tool schemas), drawn one
level at a time so a large request costs the page only what you open, and the **response** the model
returned (its reasoning, the tool calls it asked for, and its text). Round two's request is round one's
plus round one's response and the tool results that followed it. Strings over 4,000 characters are cut
behind a **show all** button, and image data is labeled as such rather than printed. Each half carries a
**download** link for the whole file as JSON; a request over two million characters (a conversation with
images in it, resent on every call) is download-only and draws no tree.

## In Kokua

**The conversation.** Each conversation owns its own agent and its own model client, and the client
holds the message list. Persisting a conversation is a snapshot of exactly that list, in
[`core/conversations.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/conversations.py):

```python
        session.messages = compact_message_images(
            [dict(message) for message in agent.model_client.messages], self._config.images_path
        )
```

And rebuilding one, in
[`core/build.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/build.py), is the same move
in reverse:

```python
        agent = wire_agent(config, state, config.entry_agent, client=client_factory(conversation_id))
        session = store.get(conversation_id)
        if session is not None and session.messages:
            agent.restore(expand_message_images(session.messages, images_path))
```

That is the claim at the top of this page as running code. The agent cache evicts least-recently-used,
and a restart discards everything in memory, so an agent you come back to is routinely a *fresh* client
handed a list of messages read off disk. Nothing in it remembers the conversation. It is being told the
conversation again.

The two `compact` / `expand` calls are the same point at a smaller scale. AIMU inlines an attached image
into message content as a base64 data URL, which would bloat `sessions.json`, so
[`core/messages.py`](https://github.com/saxman/kokua/blob/main/src/kokua/core/messages.py) rewrites those
to short `/images/<name>` references on the way to disk and re-inlines the actual bytes before every
restore, because a localhost URL is not something the provider can fetch. What the model sees is
assembled for each request, never recalled.

**The stores.** Memory and documents are two toolsets that define no tools of their own. Each names an
AIMU store and binds it to the one instance this process opened:

```python
TOOLSET = Toolset(
    name="memory",
    description="Facts about the user, kept in topic files they can read and edit.",
    build=lambda ctx: make_topic_memory_tools(ctx.state.memory_store),
    compute_guidance=memory_guidance,
    cross_cutting=True,
)
```

Three things travel with that declaration.
[`toolsets/memory.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/memory.py)'s
`memory_guidance` writes the paragraph added to the system message of any agent that declares it. It tells the
model to call `remember` for a lasting fact, to look before saying it does not know something, and to correct an
entry that has changed, and it ends with the names of the topics there are. The names matter: a model that reads
"travel" in its context knows there is something to look up. `ctx.state.memory_store` is a lazy property, so declaring the toolset is
what opens the store at all, and no agent declaring `memory` means no store on disk, with no flag able
to disagree ([capability is declared](capability-is-declared.md)). And `cross_cutting=True` marks it as
something an agent holds to manage itself rather than to do domain work.

[`toolsets/documents.py`](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/documents.py) is
the same idea over AIMU's document stores, and it is worth knowing why there are two. Memory holds
short facts about you, one entry each, which the assistant keeps up to date. Documents hold whole texts under paths, in folders you can drop
files into yourself (Kokua's own, plus any [collection](../explanation/retrieval.md) you declare, such as a
notes vault), which is why that toolset's guidance tells the model to call `list_documents` before
assuming a document is missing: asked about papers the user had just copied in, an earlier version
reported an empty store while the files sat there. Searching them is passage retrieval, with its own
machinery and its own page, [Retrieval](../explanation/retrieval.md).

**On disk.** Everything lives under `$KOKUA_HOME` (default `~/.kokua`), and every leaf is a derived
property on the config rather than a new path function: `data/sessions.json`, `data/topics/`,
`data/documents/`, `data/images/`, `data/pages/`. [Principle
4](../explanation/design-principles.md#4-all-state-under-one-directory-the-user-owns) is why.

Kokua's README says that state is "plain files under `~/.kokua`, so you can read what it remembers while
it is still running", and the transcript above shows what that means in practice. `sessions.json` is JSON.
`topics/` is a folder of Markdown files, one per topic, and `documents/` one of Markdown, text, and PDF files.
Change either in an editor and the next search sees it. `index/` beside them is the search index built from both,
SQLite and vector files you can delete and Kokua will rebuild. Keeping the text in files and the index apart from
it is what makes memory something you can correct yourself.

## What it costs

**A profile is the other way to remember.** Memory above is retrieved: the model searches it when it
thinks to, and a fact it does not think to look for is a fact it does not have. The `profile` toolset is
the opposite trade, a short file (at most 2,000 characters) embedded in the system message of every turn,
so the model cannot miss it. The price is paid on every round of every turn. A write through
`update_profile` rewrites the profile's part of the writing conversation's system message in place, so its
next turn sees the change; another conversation's agent picks the file up when it is next built. Either
way the prefix changes, which discards any prompt cache the provider kept for the old one. Keep the file to
essentials and leave everything else to memory.

**The arithmetic is not abstract, and the numbers are in this repository.** A locally served model is
commonly given a 32768-token window. Set `[assistant.generation] max_tokens = 4096` and roughly 28k
remains for the system prompt, the tool block, and the entire conversation. The shipped entry agent can
reach 61 tools, and the twenty-six it holds from the first turn (twenty-four from its resident toolsets, plus
the `available_tools` / `load_tools` pair that loads the rest) each contribute a name, a description,
and a described parameter list on *every* round of *every* turn ([Tool calling](tool-calling.md)),
before a single word of conversation: 21,091 bytes of JSON, against 57,016 with every toolset loaded.
That block is a fixed subtraction from the budget
(larger by whatever a turn loads), and a long working session is how you spend what is
left.

**What overflow looks like depends on the backend, which is the nasty part.** `context_length` is
applied per request only on Ollama's native API; everywhere else the window is fixed at model load, at
server launch (`--ctx-size`, `--max-model-len`), or by the vendor, and the key is dropped with a warning
that goes to the rotating log at `data/logs/kokua.log` and nowhere else. So the symptom is not
reliably an exception. A server may silently drop the oldest messages, in which case the assistant
stops knowing how the conversation started, mid-task, with no marker; a provider may reject the
request, in which case the turn fails outright; and a turn may be cut short with the answer half
written. That last one only became visible everywhere recently: AIMU 0.27.0 made every provider report
how a turn ended, so a truncation raises outside Ollama for the first time rather than returning a
plausible-looking short answer.

**The store has its own failure, and it is quieter.** `search_topics` ranks entries by shared words and by
meaning, and returns the best five. "What is my favourite colour" finds an entry about a favourite colour; "what
should I paint the shed" has no such guarantee. A fact the search ranked sixth and a fact that was never stored
look the same from the answer. The topic names in the system message help, since the model can read a whole topic
with `read_topic` when a search comes back thin. And storing is a judgment the model makes: it decided the colour
was worth keeping, and it decides the same way about everything else you say.

**A stored fact goes stale, and nothing notices by itself.** `remember` only adds. When you say something that
changes an earlier fact, its reply shows the model the closest entries already stored, and the model has to see
that one is outdated and call `edit_topic`. If it does not, both stay, and a later search can return either. The
date on each entry is what lets the model, or you, tell which is newer. `edit_topic` can also erase, with no undo,
so the shipped config asks you first, and a scheduled task, with nobody there to ask, cannot do it at all.

## Go deeper

- [The turn loop](the-turn-loop.md): why the whole conversation is resent on every round rather than
  once per turn.
- [Tool calling](tool-calling.md): tool results are messages, so tool output competes for the same
  window.
- [Looking things up](looking-things-up.md) and [Searching your documents](searching-your-documents.md): the other
  text that enters the window, from the web and from your files.
- [Capability is declared](capability-is-declared.md): why declaring `memory` is what opens the store,
  and why the tool block is the size it is.
- [Architecture: state](../explanation/architecture.md#state) and [Design principles: all state under
  one directory you own](../explanation/design-principles.md#4-all-state-under-one-directory-the-user-owns).
- [Configuration reference](../reference/configuration.md): `context_length`, `max_tokens`, and which
  backends honour them.
- AIMU: [Use topic memory](https://saxman.info/aimu/how-to/use-topic-memory/), [Use semantic
  memory](https://saxman.info/aimu/how-to/use-semantic-memory/) (the other design, a vector store of facts), [Use document
  memory](https://saxman.info/aimu/how-to/use-document-memory/), [Manage
  context](https://saxman.info/aimu/how-to/manage-context/), and [Set context
  length](https://saxman.info/aimu/how-to/set-context-length/).
