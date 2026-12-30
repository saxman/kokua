# Getting started, and what it teaches

A first start of Kokua does not open a blank conversation. It opens a welcome, and each step from there is
meant to show you one mechanism of an agentic system by using it. This page walks that first run and says,
for each step, what is happening and where to read it.

## The welcome is pre-written

The welcome is a note on the first conversation, "Welcome to Kokua". It says what Kokua is, what this
install holds (model, toolset counts, document collections, scheduled tasks, memory, whether a profile
exists), what to watch for on screen, and three requests to try.

No model writes it. It is built by `core/welcome.py` from config and the registry, so it appears even when
the model is unreachable or misconfigured, which is when a new user most needs it. If a first start fails
before anything is said, the next start builds it again. Once the conversation holds a message, the note
is a snapshot: it states what was true when it was built, and `/reload` does not rewrite it, so a model or
collection you change later will not show there. It also names three pages to read while you use Kokua:
[the turn loop](../how-agents-work/the-turn-loop.md), [tool calling](../how-agents-work/tool-calling.md),
and [tool access](tool-access.md). It is also display-only: it is kept beside the
conversation and never sent to the model. A strict chat template rejects a conversation that opens with an
assistant message, and the model would read the note as its own words. It does not need to: each request
matches a setup skill's description in the catalogue the model already holds.

The web page draws the requests as chips that send their text as a message you typed. The terminal prints
them as lines to type. A chip is only saved typing; the model handles the request as if you had
written it. An existing install never sees the welcome.

## A request is matched to a skill

"Start a conversation to learn about me" is not a button wired to code. The model reads it and matches it
to the `about-you` skill in the skill catalogue. Because the request asks for a conversation of its own, the
model calls `start_conversation` with `skill="about-you"` rather than beginning here, and the skill is
activated in the conversation that opens, whose first message asks for it. The skill's own text tells the
two cases apart, so the model hands a request off in the first conversation and runs the steps in the
second. The three setup skills,
[`about-you`](https://github.com/saxman/kokua/blob/main/src/kokua/setup_skills/about-you/SKILL.md),
[`daily-tasks`](https://github.com/saxman/kokua/blob/main/src/kokua/setup_skills/daily-tasks/SKILL.md), and
[`kokua-tour`](https://github.com/saxman/kokua/blob/main/src/kokua/setup_skills/kokua-tour/SKILL.md),
ship in `src/kokua/setup_skills/` and are copied into `data/skills` on a
first run only. `kokua skills install` copies them later and does not overwrite an installed copy unless you
pass `--force`. You can watch the
match happen: the `start_conversation` call and then the activation are each a tool card. A skill is instructions the model loads when a request calls
for them, which is how Kokua grows without growing its core.

## `start_conversation` defers its switch

The first two requests open a new, titled conversation, through the `start_conversation` tool. The call
returns at once; the move happens when the calling turn ends, so the reply that asked for it is not cut off.
Kokua moves you there only if you are still on the conversation that asked and no turn is running on that
conversation, since switching would background a reply you are still watching. Otherwise it leaves the conversation ready and raises an alert, and the opening runs when you
first open it, or when Kokua next starts on it: the web page builds a fresh assistant on every reload, and
a reload lands on the newest conversation without anyone selecting it.

The same tool can begin the new conversation with a message, which is how the assistant moves a draft you want to
work on into a conversation of its own: the new conversation starts without the old one's history, so the draft goes
in that message. The assistant answers it there, and a gated tool call in that first reply always asks you, even with
[auto-approval](auto-approval.md#a-message-the-model-wrote-is-not-a-request) on.

The opening message is written by Kokua or the assistant and labeled "Sent by Kokua", because you did not type it. It still
counts as a user turn to the model, so retry and branch work on it. The lesson is that a tool can act on the
application's own state, here the set of conversations, only at a point where doing so is safe.

## The profile is always in context; memory is fetched

The `about-you` conversation sorts what it learns into two places, and the difference is the lesson.

- **The profile** is a short file, `data/profile.md`, capped at 2,000 characters and embedded in every
  turn's system message between `<profile>` markers. The model never has to remember to look. The price is
  that every turn pays for it in tokens; a stable prefix like this is a good fit for the provider's prompt
  caching where it is offered, which makes repeated tokens cheaper but not free. So the profile holds only
  essentials.
- **Memory** holds everything else, in one Markdown file per topic under `data/topics/`. It is retrieved: the
  system message carries only the topic names, and the model searches or reads a topic when it thinks to. A
  fact costs no tokens until it is fetched, and nothing is guaranteed to be fetched.

`update_profile` asks first in the shipped config, because its text lands in every later prompt, and so does
`edit_topic`, because it can erase a memory for good. The built-in default policy names neither, so a config
without the entries gets the startup warning described below. A write updates the live agent's
system message in place, so the next turn sees it; other conversations see it when their agent is next
built.

## A collection is a capability, gated and on the floor

Local folders you mention become document collections through `add_document_collection`. The tool is
read-only. The entry agent also holds `/reload`, so a collection it could add as writable would
let it widen its own write reach within one session. It asks first, and it sits on the never-auto-approve
floor: it grants a capability rather than taking one action, so a reviewer reasoning about one call's
arguments cannot judge it. Once approved, the collection is searchable at once, in the same conversation,
with no `/reload`. See [Retrieval](retrieval.md) and
[Auto-approval](auto-approval.md).

## Existing installs

An existing `config.toml` is never rewritten. If its policy lacks the new gates, an agent holding `profile`
or a whole `documents` grant with no gate on `update_profile` or `add_document_collection` gets a startup
warning naming the entries to add. To opt in to the profile, add `profile` to the entry agent's `available` and
`resident`, and add `"profile.update_profile"` to `[assistant.tools].confirm` so a write asks first. A
config with no `[assistant.tools]` table runs on the built-in default, and a table naming only that one
entry replaces the default whole, ungating `update_config`, `fs_write`, and the rest; write the default's
entries in with it, which the startup warning lists for this case. See [Tool access](tool-access.md)
for why each of those is its own key, and the [`[assistant.tools]` reference](../reference/configuration.md#assistanttools)
for the default's nine entries.
