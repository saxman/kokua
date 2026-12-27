# Searching your documents

**A model cannot read all your files on every question, so something else has to choose the few paragraphs it
sees. The answer can only be as good as that choice.**

## The idea

Your notes are not in the model's training, and there are usually too many of them to send. So the work splits in
two: a search picks a handful of passages, and the model answers from those. This is **retrieval**, often called
retrieval-augmented generation, or RAG.

As with [a web page](looking-things-up.md), the model learns nothing. The passages sit in the
[context](context-and-memory.md) of one conversation, and the files stay where they were.

**Files are cut into passages.** A whole document is a poor thing to search for, since one relevant paragraph is
lost among forty pages, and a poor thing to return, since the other pages cost tokens. So each file is split into
short passages, ideally where its author already divided it, at headings or pages.

**There are two ways to match a passage to a question.**

- **By keyword.** A passage scores when it contains the question's words, and rare words count for more. This is
  the right tool for a name, a code, or a term of art. It cannot connect "cold bedroom" to "the thermostat
  drops the radiators".
- **By meaning.** An *embedding model* turns each passage into a list of numbers, arranged so that texts about
  similar things land close together. The question is turned into numbers the same way, and the nearest passages
  win. This finds different wordings of one idea, and it is weaker on exact names and codes.

They fail on different questions, so many systems run both and merge the two lists.

**A miss looks like an absence.** When the search does not surface the right passage, the model sees passages that
do not answer the question, or none. From inside the conversation, "your notes do not say" and "the search did not
find it" are the same observation. Unless something tells the model that its view was partial, it will report the
first.

## Watch it

Three short Markdown files in a folder declared as a collection called `notes`. One of them says that the
thermostat drops the radiators to 14 degrees at 23:00. One session, two questions
(`anthropic:claude-opus-5-5`, Kokua commit `3054617`, startup messages left out, and the end of the first
answer cut):

```text
> Search my notes: why is my bedroom so cold when I wake up in the night?
[turn 1]
[tool] memory.search_topics(query='bedroom cold at night')
[tool] memory.search_topics(query='heating thermostat schedule')
[tool] memory.read_topic(topic='?')
[tool] conversations.search_conversations(query='bedroom')

I couldn't find anything about this in your notes. Your memory is empty so far, and none of your saved conversations mention your bedroom.

Here are the usual causes:
...
[assistant] ended: answered at round 3 of 25
> When does the warranty on my boiler run out?
[turn 2]
[tool] conversations.search_conversations(query='boiler')
[tool] conversations.search_conversations(query='warranty')
[tool] core.available_tools(filter='document')
[tool] core.load_tools(name='documents')

[thinking] I missed searching documents in my first pass, so I'm searching both my notes and the documents now.

[tool] documents.search_documents(query='boiler warranty expiry')
[tool] documents.search_documents(query='bedroom cold at night heating')
[tool] documents.list_documents()

[thinking] I'm working through the index that hasn't finished building, so I'll read flat.md in full.

[tool] documents.read_document(path='/flat.md', collection='notes')
[tool] documents.read_document(path='/garden.md', collection='notes')
[tool] documents.read_document(path='/reading.md', collection='notes')

Your notes don't say when the boiler warranty runs out. I read all three files in your notes folder (`/flat.md`, `/garden.md`, `/reading.md`), and the only boiler entry is in `/flat.md`: the boiler was serviced on 4 March by Ansel Heating, the engineer replaced the pressure valve, and the next service is due in a year. [...]

**I also need to correct my last answer.** I said I couldn't find anything in your notes, but I had only checked my memory and your past chats, not your notes folder. Your notes do explain why the bedroom is cold. According to `/flat.md`, **the thermostat turns the radiators down to 14°C at 23:00 and back up to 19°C at 06:30.** [...]
[assistant] ended: answered at round 7 of 25
```

(Some reasoning is left out, and `[...]` marks cuts in the answer.)

**The first answer was wrong, and it sounded fine.** "I couldn't find anything about this in your notes" was
written without opening the notes. The word sent the model to its [memory](context-and-memory.md), which was empty.
The document tools were not in its context yet: the shipped config loads them on demand to keep each request small
([capability is declared](capability-is-declared.md)). The `[tool]` lines are how you can tell. No line starts with
`documents.`, so nothing searched the documents.

Kokua has since added a line to the model's instructions that names your collections and says to load the document
tools before answering from them. We asked the first question again on this model, four times without the line and
four times with it. Without it, no run opened the notes. With it, every run did, and found the thermostat.

**The first search then came back empty.** The result of `boiler warranty expiry` was:

```text
No matching passages found.

Note: indexing in progress (0 of 3 files embedded); results may be incomplete.
```

The second line changed what the model did next. Told that its view was partial, it stopped searching and read the
files. With three short files, that settles the question, and "your notes don't say" is now a claim it has checked.
With three thousand, it could not have done that.

**The two kinds of matching, side by side.** We ran searches on the same folder after indexing had finished, once by
keyword alone and once by keyword and meaning together, and noted what came first:

| Question | Keyword only | Keyword and meaning |
| --- | --- | --- |
| why is my bedroom so cold when I wake up in the night | Sleep (the only result) | Sleep, then **Heating** |
| thermostat | **Heating** (the only result) | **Heating**, then Sleep |
| how do I train a puppy | nothing | Heating, then Boiler, then five more |

In the first row, the passage that explains the cold bedroom shares no useful word with the question, so only the
search by meaning finds it. The last row is the price. Search by meaning returns whatever is *nearest*, even when
nothing is near, so it is left to the model to notice that a heating schedule says nothing about puppies.

## In Kokua

A collection is a folder you declare in `config.toml`. The files stay where they are:

```toml
[[documents.collection]]
name = "notes"
path = "~/notes"
writable = false
description = "Household and reading notes."
```

The [`documents` toolset](https://github.com/saxman/kokua/blob/main/src/kokua/toolsets/documents.py) gives an agent
AIMU's tools over every collection:

```python
    tools = make_collection_tools(
        lambda: dict(state.document_stores()),
        writable=writable,
        rerank=_rerank(ctx),
        descriptions=lambda: _descriptions(state.config),
    )
    return [*tools, _add_collection_tool(ctx)]
```

The tools follow the split above. `search_documents` returns passages, each labeled with its collection, file, and
heading or page. `read_document` returns the file itself, a window at a time. `list_documents` shows what there is.
The toolset's guidance tells the model to search first, then read before summarizing, because a search result is
an excerpt, and to cite where each claim came from.

Search runs both kinds of matching and merges them by rank. The embedding model runs on your machine by default, and
downloads (about 440 MB) on the first search. The index lives in `data/index/`, apart from your files, and can be
deleted and rebuilt. Each search first checks the folder for changed files, so an edit you made in another program is
picked up.

To hand over a single file for one conversation, attach it instead (the paperclip in the web UI, `/attach` in the
terminal). Its whole text goes into your message, with no search and nothing to miss, at the full price in tokens.

## What it costs

**The model may look in the wrong place, or not look.** The transcript shows it. If you know the answer is in your
files, say "documents" or name the collection, and check that a `documents.` call appears. If you ask about your files
often, add `documents` to the agent's `resident` list so its tools are always in context. Every request then carries
them.

**Passages lose their surroundings.** A passage is matched on its own text. Its heading is shown beside it but is not
part of what is ranked, so in these notes a keyword search for "boiler" does not find the section titled "Boiler",
whose text never repeats the word.

**The first search of a large folder is partial.** Indexing continues in the background, and the result says so. Ask
again when it has finished.

**Some documents cannot be read.** A scanned PDF has no text to extract, and `list_documents` says so. Two-column pages
and equations often come out scrambled.

**Searching is also sending.** Every passage a search returns goes to whichever model the agent runs on. With a cloud
model, those excerpts leave your machine. And a document can hold instructions as easily as a web page can, if someone
else wrote it ([Looking things up](looking-things-up.md)).

## Go deeper

- [Retrieval](../explanation/retrieval.md): Kokua's design in full. How passages are cut, how the two rankings are
  merged, how the index keeps up with edits, and how to grant an agent one folder and not another.
- [When it goes wrong](when-it-goes-wrong.md): other answers that sound right and are not.
- [Context and memory](context-and-memory.md): facts about you are kept separately, and why.
- [Capability is declared](capability-is-declared.md): what an agent holds, and what it loads on demand.
- [Configuration reference](../reference/configuration.md#documentscollection): every collection key.
- AIMU: [Search document folders](https://saxman.info/aimu/how-to/search-document-folders/), [Retrieval-augmented
  generation](https://saxman.info/aimu/how-to/use-rag/), and [Embed
  text](https://saxman.info/aimu/how-to/use-embeddings/).
