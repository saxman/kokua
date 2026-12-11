# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is for

**Kokua exists so people can learn how agentic systems work.** It is a real assistant rather than a
demo, because a toy cannot teach what real work costs, and it is designed to be understood: the
machinery is meant to be followed, not taken on faith. People learn from it three ways, and all three
are load-bearing. They **read it** (a core small enough to hold in your head, each module saying why it
is shaped as it is), they **run it** (reasoning, tool calls, results, sub-agent cards, and plan phases
on by default, so the loop is watched rather than inferred), and they **extend it** (capability arrives
through the same seam Kokua's own capabilities use, so what you read is what you would write). The full
statement, and the six principles that serve it, are in
[docs/explanation/design-principles.md](docs/explanation/design-principles.md).

Three consequences for work in this repository:

- **Docs are part of the change, not a follow-up.** A behavior change that lands without its
  explanation is unfinished. `README.md`, `CHANGELOG.md`, and the relevant page under `docs/` go in the
  same commit as the code. A new page under `docs/` needs a `nav` entry in `mkdocs.yml`, or the strict
  build fails; a link out of `docs/` naming a repository path or a published-site slug that does not
  exist is caught instead by `tests/test_docs.py`, which the build does not check.
- **Between two working designs, take the one a newcomer follows faster.** An abstraction that saves
  lines and costs a reader a jump is a bad trade here even when it is the tidier code.
- **Growth has to teach something.** A change that enlarges what a newcomer must hold in their head
  without demonstrating something new about agentic systems is a plugin, not a core change.

## Commands

```bash
uv sync --all-extras                     # install; pulls the editable sibling ../aimu (see below)
uv run pytest -q                         # full test suite (mock-only: no model, network, or keys; e2e deselected)
uv run pytest tests/frontends/test_web.py -q             # one module (tests/ mirrors src/kokua/)
uv run pytest -m e2e                      # opt-in browser UI tests (needs `playwright install chromium`)
uv run ruff check . && uv run ruff format --check .      # lint (format with `ruff format .`)
uv run mkdocs serve                       # preview the docs site (http://127.0.0.1:8000; same port as
                                          # `kokua --frontend web` below, so don't run both at once)
uv run mkdocs build --strict              # what CI builds; broken link or off-nav page fails
uv run kokua --frontend web              # run the web UI (or `kokua-web`); `kokua` alone is the CLI
uv run kokua config init                 # scaffold $KOKUA_HOME/config.toml from the documented example
uv run kokua config check                # read-only: is that file valid, and behind the shipped defaults?
uv run kokua skills list                 # skills bundled in ./skills (outside the package, not in the wheel)
uv run kokua skills install [name...]    # copy them into $KOKUA_HOME/data/skills
uv run kokua agents                      # each agent's availability, and what asks first, as the config declares it
uv run kokua export [id-or-prefix]       # write a saved conversation to Markdown; --full, -o, -o -
uv run --with build python -m build      # build sdist + wheel (what CI's `package` job verifies)
```

Line length is 120 (configured in `pyproject.toml`). Run lint + tests before committing; update
`CHANGELOG.md` and `README.md` when you change behavior or the public surface.

## AIMU dependency (important)

Kokua is built on the [AIMU](https://github.com/saxman/aimu) library and requires `aimu>=0.47.0`. That
floor is the requirement that ships in the wheel. Separately, `[tool.uv.sources]` points AIMU at
`{ path = "../aimu", editable = true }`, so `uv sync` here installs the sibling checkout live: the two
projects are developed together and architectural changes move code across the boundary.

Consequences for working in this repo:

- **The version floor does not constrain your sibling checkout.** uv installs a path source without
  checking it against the specifier (a declared `aimu>=0.99.0` installs a 0.13.1 sibling and locks it
  without complaint), so `>=0.47.0` governs an installed Kokua and nothing about your working copy.
  Do not read the pin as a guarantee about the AIMU you are running.
- **So a sibling on an older branch is the failure mode to expect, and the startup preflight is what
  catches it.** `kokua.aimu_compat` checks the version floor plus one capability probe, and prints the
  fix. Both halves earn their place: the probe catches a checkout whose declared version already reads
  new enough while the code behind it does not (an editable install's version says what its branch
  claims), and the floor catches the capabilities that are not importable symbols -- AIMU 0.13.1 added
  the tool result to its web `tool` frame, which no `getattr` can detect and which would otherwise
  degrade silently to tool cards with no output. AIMU 0.16.0 is another: it made
  `client.default_generate_kwargs` an input starting empty on every provider, where Ollama used to
  report the model card's profile there, which is what let Kokua stop writing that tier itself. AIMU
  0.17.0 is a third, and the sharpest illustration: the capability Kokua depends on is a `"thinking"` key
  it writes into an `agent_types` spec, and an AIMU that predates it *ignores an unknown spec key in
  silence* -- per-worker reasoning effort would simply not apply, with nothing raised anywhere. A dict key
  is invisible to both a name lookup and a signature check, so the floor is the only half that could
  have covered it. What rescued the probe is the other half of that same release: closing a spec's keys
  to a known set, published as `aimu.tools.builtin.SUBAGENT_SPEC_KEYS`, which *is* a symbol and *is* the
  set the depended-on key belongs to. That is what the probe moved to, off `aio.ContextOverflowError`.
  AIMU 0.18.0 then moved it again without moving the symbol: the capability is `generate_kwargs`, a member
  of that same `SUBAGENT_SPEC_KEYS`, which shipped one release earlier for the `thinking` key, so the set's
  mere presence proves nothing and only its contents do -- the same gap a name lookup left for a dict key,
  one level down, inside a set instead of at module scope. AIMU 0.20.0 carries two capabilities Kokua depends on, and
  between them they show both outcomes of the search for a handle. The first is that a *sub-agent* spawned
  with a `provider:model@base_url` string reaches that endpoint: before it, the async spawn path resolved
  the string through a resolver reading only `provider:model_id`, so an endpoint
  [docs/reference/configuration.md](docs/reference/configuration.md#model) documents killed every
  delegation while the entry agent ran on it happily. That fix is two lines inside a private function: no
  symbol, no parameter, no set member, and the one thing that would detect it directly (which resolver the
  function reaches for) is the kind of internal a later honest refactor would change, turning the preflight
  into a wall in front of a *newer, working* AIMU. While it was the newest surface the probe gripped
  `aimu.models.model_client.endpoint_kwargs`, the mapping that fix routes through, and stated the limit out
  loud: the plumbing landed earlier *within* 0.20.0 than the spawn fix riding on it, so a sibling parked
  between those two commits passed and still dropped a sub-agent's endpoint. The second capability closes
  that window by arriving later in the same release with a handle of its own, and the probe has moved to
  it: `aio.SkillAgent(script_env=...)`, the parameter carrying the `[email]` settings and the downloads
  folder into a skill script the entry agent runs, without which those scripts run with the settings simply
  missing and report themselves unconfigured. It landed after both of the commits the endpoint window sat
  between, so passing it then implied the spawn fix too, which was luck rather than a rule. AIMU 0.21.0's
  surface was the easiest one this probe has had: `aimu.models.resolve_default_text_model`,
  the export `AssistantConfig.default_model` calls, where the capability *is* the exported name, so a plain
  name lookup asks exactly the question that matters. Note what is and is not new there. The function is old;
  only its reachability is new, which is precisely why both halves still earn their place: an AIMU predating
  the export has the behavior and no way to ask for it. The capability *behind* that export is the fourth
  kind of case, and worth remembering when you next go looking for a handle: nothing on a live client retains
  the string it was built from, so "which endpoint is this client talking to" cannot be asked at all, and the
  export is the route around that gap rather than a fix for it. AIMU 0.23.0 was the current floor until
  0.25.0, and it is the silent-degradation case in its purest form: AIMU renamed its channel flags `show_thinking` /
  `show_tools` to `stream_thinking` / `stream_tools` and flipped both defaults from `False` to `True`, and
  Kokua retired its own `[display]` settings in the same change and now constructs both channels bare. An
  older AIMU accepts that same bare construction and relays neither reasoning nor tool calls, in a front end
  whose whole claim is that the loop is watched rather than inferred -- and since Kokua no longer reads
  `self.show_thinking` anywhere, not even an `AttributeError` is left to notice. The probe is a signature
  check on `aio.WebChannel.__init__` for `stream_thinking`. What Kokua actually depends on there is the
  *default value*, not the parameter; the name stands in for it because the rename and the flip were one
  change, so a checkout carrying the new name carries the new default. The default is directly inspectable,
  unusually, and the parameter check is still preferred: it dates the checkout to the same release without
  teaching the probe a fourth shape for one case. AIMU 0.25.0 moved the probe
  onto `make_async_subagent_tool`'s new `events` parameter, the handle that lets a spawned sub-agent's
  model turns reach the sink the delegating turn opened; a fresh-client critic
  (`workflows.critics.reviewer_agent`) had the identical gap for the identical reason. (This capability
  was first published as 0.24.0, but that number collided with a different 0.24.0 AIMU's own `main`
  released first, carrying an unrelated `run_command` tool and none of this capability; the branch
  that added `events` rebased past it and renumbered to 0.25.0, so the real, released 0.24.0 fails that
  probe correctly rather than being a gap in it.) A name lookup on the module would not catch either
  absence, because `make_async_subagent_tool` itself predates 0.25.0 and imports fine either way; only
  its parameters changed, so a signature check was what the shape demanded, the fourth time this probe
  has taken it. Unlike `script_env` and `include`, which carried settings *to* an existing capability,
  `events` *is* the capability: nothing else has to be true of a checkout once that one argument exists.
  What it left uncovered is one level down from the parameter's own presence: a checkout carrying
  `events` but not the recursive passthrough (a spawned worker forwarding its own `events` on to a
  grandchild it delegates to in turn) still passes, so a worker spawning its own worker could go
  uncounted without the probe raising anything -- the floor's job now that the surface has moved on.
  AIMU 0.27.0 was the floor until 0.28.0, and it was the first one whose reason and whose probe were
  different capabilities from different releases. That split is worth remembering, because it is the
  shape of every future case where a bug fix rather than a feature moves the floor. The floor moved for
  *0.26.0*: AIMU's tool loop
  no longer strands an un-dispatched tool call before its forced wrap-up. Before that fix, exhausting
  `max_iterations` on a turn that had requested tools appended the wrap-up's *user* prompt straight on
  top of the unanswered calls, which Anthropic rejects with ``messages.N: `tool_use` ids were found
  without `tool_result` blocks immediately after``. Kokua felt it as sub-agents failing instead of
  answering, search-heavy ones worst, since a run that spends every round calling tools is the one still
  holding a pending call when the cap lands. That fix offers no handle a probe could honestly grip:
  `_settle_pending_tools` is a private method on a private class, exactly the internal a later refactor
  would rename, and gripping it would turn the preflight into a wall in front of a *newer, working* AIMU
  -- the 0.20.0 trap again. So the probe grips *0.27.0*'s `ModelRefusalError` instead, exported from
  `aimu.aio`, and that is a plain name lookup for only the second time (`resolve_default_text_model` was
  the first): the capability *is* the export. Anthropic returns a refusal as HTTP 200 with
  `stop_reason: "refusal"` and no content, so an AIMU that does not raise for it returns an empty string
  an agent loop cannot distinguish from a degenerate turn, and the continuation nudge then burns the
  run's iterations getting refused again; `core/turns.py` branches on the class at three sites so a
  declined request reads as declined rather than as a generic failure. 0.27.0's other half is the floor's
  job for 0.26.0's reason: every provider now reports how a turn ended, so `TruncatedTurnError` fires
  outside Ollama for the first time and `client.last_stop_reason` carries the provider's own word for it,
  but that is an attribute on a live client rather than a module symbol and Kokua reads it nowhere
  directly. The probe therefore covers exactly one surface at a time, in whatever shape that surface has,
  and it has taken three shapes: a name lookup for a symbol (`resolve_default_text_model` first,
  `ModelRefusalError` second), a *signature* check for a keyword argument no `getattr` would notice
  (`SkillManager(include=...)` first, `script_env` second, `stream_thinking` third, `events` fourth), and
  a membership check for an entry in a published set (`SUBAGENT_SPEC_KEYS`'s `generate_kwargs` first,
  `StreamingContentType`'s `CONTINUING` next, that same set's `compaction` today).
  What the current surface says nothing about, only the floor covers. `tests/test_aimu_compat.py` pins
  `MINIMUM_AIMU` against `pyproject.toml`'s specifier, since the two are halves of one decision and
  neither can detect the other drifting. It also pins every *stated* floor against that same number:
  this file, `README.md`, `docs/index.md`, `CHANGELOG.md`, `docs/explanation/architecture.md`, and
  `.github/workflows/ci.yml` each tell a reader which AIMU to have, and all of them had fallen behind
  the specifier, CI's comments by seven releases. Only the present tense is held to the floor ("AIMU X
  or newer", "Today the floor is X"); the history beside it is correct as written, so a bump recasts
  the old claim into the past rather than editing it. If you add
  a Kokua feature needing a newer AIMU, raise `MINIMUM_AIMU` and the `pyproject.toml` floor in the same
  commit, and move the probe to whatever the new surface is. When a release genuinely offers no handle a
  probe can grip, leave the probe where it is and say so in `aimu_compat`'s docstring rather than moving it
  to something it can only pretend to check -- but look for a handle first, because 0.17.0 appeared to be
  that case and was not, and 0.20.0 shows the other outcome: no handle for the capability itself, so the
  probe takes the nearest one on its path and names what that leaves uncovered.
  **AIMU 0.28.0 was the floor until 0.29.0, and it landed a new outcome in that same taxonomy: its reason and its
  probe are the same capability again, unlike 0.27.0's split, and it is the very next floor move after
  0.27.0's, whose own forcing capability (0.26.0's tool-loop fix) the probe deliberately never covered,
  because a checkout missing it fails loudly on its own, with an outright provider rejection, rather than
  degrading in silence.** The 0.28.0 capability Kokua depends on has no such escape hatch.
  `StreamingContentType.CONTINUING` is the phase a streamed driver yields before a round the loop
  injected on its own (a continuation nudge
  after an empty turn, or the forced wrap-up at the round cap) rather than one the model asked for, and
  Kokua reads it to say which injection a marker was and to show the words it sent, in a turn and inside a
  sub-agent card. Left unprobed it is the silent-degradation case in its purest form: an older AIMU never
  yields the phase, so `channels/web.py` and `core/subagents.py` never see a boundary, nothing is reported,
  and nothing raises. The probe is a membership check on `StreamingContentType.__members__` for
  `"CONTINUING"`, the third shape it has taken and the second time membership has answered
  (0.18.0's `SUBAGENT_SPEC_KEYS` was the first): the class itself predates this floor by a long way, so its
  mere presence proves nothing, and only whether it carries this member dates a checkout. It reads
  `__members__` rather than writing a bare `in`, because `in` on an enum compares *values* (and raised
  `TypeError` for a plain string on Python 3.11, which Kokua supported then), and the capability here is
  a member's *name*, not its value. What it leaves to the floor: whether both streamed drivers emit the
  chunk, and whether both injection kinds (a continuation nudge and a forced wrap-up) do, the same shape of
  gap `events`' recursive passthrough left one level down for its own capability.
  **0.28.0 brought a second capability Kokua depends on, and it is the floor's job rather than the
  probe's.** The `"max_iterations"` entry in `SUBAGENT_SPEC_KEYS` is the spec key `core/agents.py` writes
  for an agent declaring its own tool-loop cap, which is what makes `[agents.<name>].max_iterations`
  expressible at all: AIMU's cap was one value per spawn tool, so per-agent could not be said. It needs no
  probe, and the reason is the counterpoint to every recent floor. Those converted *silence* into a startup
  error; this key set is closed, so an AIMU predating 0.28.0 raises `ValueError` naming the key, and
  `_validate_subagent_config` raises at factory-call time, which `wire_agent` reaches while building a
  conversation's agent. A probe there would buy the message and not the timing, which is a real gain but a
  much smaller one than a predecessor's, and with one slot to spend it goes to the capability that fails
  silently. Worth writing down, because a probe that overclaims is worse than one that covers less. The
  global tier needs nothing either: `[assistant].max_iterations` rides a factory argument that has existed
  since 0.12.0, so only the per-agent tier ever depended on 0.28.0.
  **AIMU 0.29.0 was the floor until 0.30.0, and its probe was a plain name lookup, the third time that
  shape had answered (`resolve_default_text_model` first, `ModelRefusalError` second): the capability is
  `aimu.sessions.SessionStore.list_summaries`, a session store's own answer to "every stored
  conversation's title, timestamp, and message count, without its messages."** Kokua's sidebar, task
  ownership, and startup pointer used to ask that question through `ConversationBook.sessions()`, which
  cost one whole-file JSON parse per stored conversation: 4,790 ms on a 56.8 MB developer store, to draw
  a list of titles. `ConversationBook.summaries()` now calls `list_summaries()` instead, and every
  caller whose question was metadata rather than message text (`list()`, `sessions_for_task()`,
  `most_recent_or_new()`) moved onto it in the same change; `sessions()` survives only for the one
  caller that genuinely needs message text, the agent's cross-conversation search. The one wrinkle on a
  plain name lookup: `list_summaries` is a method on `SessionStore`, not a name at module scope, so the
  probe resolves `aimu.sessions.SessionStore` first and looks the symbol up there rather than on
  `aimu.sessions` itself, which is a structural difference from `resolve_default_text_model`'s
  single-hop lookup and not a different shape, since the question asked is still just "does this name
  exist." What that leaves to the floor: `SessionStore.list_summaries` has a default implementation on
  the ABC itself (read every session, keep its metadata, drop its messages), correct on any store and
  slow on one where a full read is expensive, and `TinyDBSessionStore` overrides it with a query over
  TinyDB's own table that never builds a `Session` at all. A name lookup on the ABC is satisfied by the
  default alone, so it cannot tell an override from an inheritance; a `TinyDBSessionStore` that stopped
  overriding the method, or a future store that never bothered, would still pass this probe while
  paying the old per-conversation read in silence, the same shape of gap `events`' recursive
  passthrough left one level down for its own capability. `StreamingContentType.CONTINUING` is the
  floor's job now, exactly as `ModelRefusalError` and `make_async_subagent_tool(events=...)` became the
  floor's job when the probe moved past each of them in turn.
  **AIMU 0.30.0 was the floor until 0.31.0, and it was the first one a *rename* moved.** `get_webpage` became
  `get_web_content`, and the name is not what matters: the old tool never asked what it had downloaded.
  It handed `response.text` to an HTML stripper, and `requests` decodes `.text` with
  `errors="replace"`, so a PDF behind a URL arrived as megabytes of replacement characters that a tag
  stripper passes through almost whole; four such results, 6.28 MB of them, sit in this developer's own
  stored transcripts, each having entered a model's context whole. Kokua needs the floor because it
  hands that group out unchanged: `toolsets/web.py` is `list(builtin.web)` and `workflows/critics.py`
  mounts the same group for the reviewer, so on an older sibling both poison a context with nothing
  raised anywhere, which is the silent shape the floor exists for. The probe is a plain name lookup on
  `aimu.tools.builtin.get_web_content`, the fourth time that shape has answered, and it is worth
  reading for the check it *declines*. What Kokua hands an agent is the group, not the function, so the
  strictly honest question is whether `builtin.web` contains it, which would take a membership check
  over a list of *callables* matching on `__name__`: a new probe shape, and the same one declined at
  0.24.0 for `run_command`. It is declined again here with even less to gain, because the rename moved
  `def get_web_content` and the `web = [...]` entry for it in a single upstream commit, so unlike
  0.24.0's fifteen-minute window there is no checkout at all in which the name resolves and the group
  still holds the old tool. The membership is asserted in `tests/test_aimu_compat.py` instead, where it
  is a fact about the release rather than a shape the preflight has to learn. What the probe leaves to
  the floor is the *behavior* behind the name: a checkout could export `get_web_content` and classify
  nothing, and its three caps (20,000 characters returned, 10 MB downloaded, 200,000 extracted from a
  PDF) are invisible to a name lookup, which no preflight short of fetching a PDF could establish.
  `SessionStore.list_summaries` is the floor's job now, in its turn.
  **AIMU 0.31.0 was the floor until 0.32.0, and it is the one release where the probe deliberately passed
  over a newer handle.** Three of its capabilities are Kokua's, and each is a different one of this
  module's recurring shapes. First, `builtin.fs` gained `write_file` and `edit_file`, so the group Kokua
  used to hand out as `list(builtin.fs)` became a group that writes: an upgrade alone would have given
  every agent declaring `fs` a capability nothing declared, which is principle 2's corollary broken by
  a dependency bump. `builtin.select` and `builtin.unscoped` are the answer, and they are why there are
  now two toolsets: `toolsets/fs.py` is `select(builtin.fs, exclude=builtin.unscoped)` and
  `toolsets/fs_write.py` is `select(builtin.fs, include=builtin.unscoped)`, so the pair partitions one
  AIMU group by *reach* with no tool named in this repository, and a read tool AIMU adds later lands in
  the read half on its own. Two names rather than one because Kokua's config has exactly one lever for a
  capability, an agent's `available` list, and with a single `fs` there is no way to write down "read a file
  and do not write one", which is what an `introspector` needs (one shipped then), holding `fs` to read a
  transcript it was asked to evaluate. `write_file` and `edit_file` join the shipped
  `[assistant.tools]`'s `review` (it was `[security].confirm_tools` then) for the reason `run_command` is there: an ungated write beside a gated one
  is the same outcome by a shorter route. Second, `make_document_tools` gained `edit_document` and a
  read-before-replace guard on `save_document`; `read_document` windows now, so replacing a whole
  document from a windowed read deleted everything past the window (a 3,000-line document came back 51
  lines long, truncation marker written in as content), and `toolsets/documents.py` names `edit_document`
  in its guidance rather than relying on the refusal, which arrives only after the model has spent a
  turn deciding. Third is `compaction`, on both spawn factories and in `SUBAGENT_SPEC_KEYS`, which
  `core/agents.py` writes per worker from a declared `[assistant.generation].context_length`
  (`compaction_for_window`, three quarters of the window, since `trim_messages` counts messages while
  the window also holds a system message, a tool block, and the reply). Only a *spawned* worker gets
  one: its messages are built per spawn and discarded with it, where the entry agent's are the
  conversation on screen and in the session store, so trimming those would delete history the user can
  still read. The probe is a membership check on `SUBAGENT_SPEC_KEYS` for `"compaction"` -- the second
  time it has gripped that same set, for a different member, which is the 0.18.0 lesson restated: a
  published set's presence proves nothing and only its contents date a checkout. It is **not** the
  newest name in the release, and that is the new thing here. `select` landed earlier (aimu c44dc8d) and
  would have been a plain name lookup on a function Kokua calls directly, but the `save_document` guard
  landed two commits later (c66b08b) with no handle at all, while the windowing that makes an unguarded
  save destructive landed earlier still (aae4a10) -- so a sibling parked in between passes a `select`
  probe and destroys a document anyway. `compaction` is in the release's last functional commit
  (9354536), so gripping it dates a checkout to all three capabilities, which is the reverse of the
  trade 0.20.0's `endpoint_kwargs` had to accept. What it leaves to the floor is the *contents* of
  `builtin.unscoped`: the whole `fs` split rests on that group holding both writers, and asking it needs
  a membership check over a list of *callables* matching on `__name__`, declined at 0.24.0, again at
  0.30.0, and again here, asserted in `tests/test_aimu_compat.py` instead. `get_web_content` became the
  floor's job then, in its turn.
  **AIMU 0.32.0 was the floor until 0.33.0, and it is the counterpart to the release before it: two
  capabilities again, and that time the newest handle was the right one.** Both are about authoring
  skills, and the one Kokua's own code changed for is `make_skill_update_tool`, which `toolsets/skills.py`
  now calls beside `make_skill_authoring_tool` and `make_skill_script_tool` so the entry agent holds
  `update_skill`. It closes a loop that was open from the start: `author_skill` refuses to clobber and
  `add_skill_script` writes scripts alone, so a skill's prose was write-once, and an assistant that had
  learned a procedure wrong could fix its code forever and never a word of its text. The tool needs no
  agent (editing a skill's text changes none of its tools, so nothing reloads), which is why `skills`
  is still `entry_point_only` for `add_skill_script`'s sake alone. It stays out of
  `[assistant.tools]`'s `confirm` (it was `[security].confirm_tools` then) on the line that put `add_skill_script` in it: a gate is for a call that
  reaches past the model, which a script does and prose does not, and gating the tool that *edits*
  instructions while leaving ungated the one that *writes* them would buy a prompt and no boundary.
  The second capability is the one a user feels, and it needed no Kokua change at all: `add_skill_script`
  no longer attaches a script by rewriting the whole `SKILL.md`. That rewrite passed back the description
  and body it had just read, so it could not change the prose and existed only to drop the frontmatter
  keys it did not re-emit -- the spec's optional `license`, `compatibility`, and `allowed-tools`, plus
  anything outside the spec. Three of the four skills `kokua skills install` ships carry two of those
  keys, so each would have shed them the first time an agent attached a script to it, and again on every
  later fix, with nothing raised anywhere. The probe is a plain name lookup on
  `aimu.skills.make_skill_update_tool`, the fifth time that shape has answered, and for once there is no
  trade: the script-write fix has a handle of its own in `write_skill_script`, and it landed *earlier* in
  the same branch, so gripping the later name dates a checkout to both. Read that next to the paragraph
  above it, which is the same arrangement with the commits in the other order. What it leaves to the
  floor is the *behavior* behind that fix: a name lookup never asks what a function does, and Kokua
  calls neither function itself (it hands the tool to a model, and the loss happens inside AIMU on a
  file Kokua does not read back), so establishing it in the preflight would mean authoring a skill in a
  temp directory at startup and reading it back, a filesystem side effect a preflight has no business
  having. `tests/test_aimu_compat.py` does exactly that instead, where a side effect is free.
  `"compaction"` is the floor's job then, in its turn.
  **AIMU 0.33.0 was the floor until 0.34.0, and `aio.SkillAgent.run`'s `steering` parameter was the
  single capability behind the mid-turn-steering plan: a run already in progress could be handed a user
  message without waiting for it to finish, which is what let a message typed mid-turn reach the turn
  running now instead of queuing behind it.** The shape was a signature check, the fifth time
  (`SkillManager(include=...)`, `SkillAgent(script_env=...)`, `WebChannel(stream_thinking=...)`,
  `make_async_subagent_tool(events=...)`), and a name lookup would not have done: `SkillAgent.run`
  predated that floor by a long way, so only whether it took this argument dated a checkout, not whether
  the method existed at all. The probe gripped the subclass rather than the base class, which was the
  whole of that release's subtlety. `aio.Agent.run(steering=...)` landed in the *first* of the release's
  steering commits, so gripping it would have dated a checkout to one drain site on one driver and
  nothing past it. `aio.SkillAgent.run` could not delegate to `super().run()` (it has to prepare, set
  skills up, then call the post-prepare helpers that do the actual work), so it repeated `Agent.run`'s
  whole parameter list by hand, and a parameter added to the base method reached the subclass only when
  someone remembered to copy it across. `steering` was not remembered until a whole-branch review caught
  it, after `compaction` and `script_env` had each needed the same hand-copy before it. So the base
  class's signature was not evidence about the subclass's, and the subclass was what Kokua ran: the
  entry agent is an `aio.SkillAgent`, and gripping it dated a checkout to every steering commit in that
  release and every fix after it, where an `Agent`-shaped probe would have passed on an AIMU where
  Kokua's own first steered turn raised `TypeError`. What it left to the floor turned out larger than
  usual: whether the spawn path honored a `"steering"` spec key, whether both drivers drained all three
  branches a steered turn could take, whether the three stream consumers rendered the phase, whether the
  budget reset on a drained mailbox was bounded, and whether a misbehaving host source was caught rather
  than trusted. None of those was a signature, so no signature check reached them; the first two were
  the same one-level-down gap `events`' recursive passthrough left for its own capability, and the last
  three were findings the branch review itself raised. `Inbox` is the probe's job now, in its turn.
  **AIMU 0.34.0 was the floor until 0.36.0, and it was the first one a rename alone moved: AIMU renamed its
  mid-turn-message seam from `Steering` to `Inbox`, with no legacy path, and taught it which agent is
  opening each reader.** `Inbox.reader(agent=...)` is called once per run, at its start, and `agent` is
  that run's own name, offered so a host can route a message to the one run it was meant for rather than
  to every run's drain; AIMU attaches no meaning to the string beyond passing it back. The shape is a
  plain name lookup, the sixth time (`resolve_default_text_model`, `ModelRefusalError`,
  `SessionStore.list_summaries`, `builtin.get_web_content`, `aimu.skills.make_skill_update_tool`), and
  the first time a rename rather than an addition has given it an exact question: a checkout predating
  0.34.0 has `Steering` where this one has `Inbox`, so the two names cannot both resolve the way an old
  and a new export usually can side by side. This task renamed only the names Kokua uses to talk to
  AIMU (`steering=` to `inbox=` at every `agent.run` call site carrying `ENTRY_STEERING_SOURCE`, the
  `"steering"` spec key to `"inbox"`, `StreamingContentType.STEERING` to `StreamingContentType.INBOX`),
  and widened Kokua's three reader factories in `core/steering.py` to accept the `agent` label AIMU now
  passes positionally, since `_BaseToolLoop.__init__` rehearses that exact call and raises `TypeError`
  when it cannot be made. Kokua's own vocabulary for the seam (`SteeringMailbox`, `current_steering`,
  the persisted key) is a later change. What this probe cannot see, and what the floor covers alone, is
  larger than usual here: whether the loop actually passes the `agent` argument on both surfaces and
  both drivers, whether the `INBOX` streaming phase is emitted where `STEERING` used to be, whether the
  spawn path honors the `"inbox"` spec key, and whether 0.33.0's host-boundary guards survived the
  rename. None of those is a name, so no name lookup reaches them. `aio.SkillAgent.run`'s `steering`
  parameter became the floor's job then, in its turn.
  **AIMU 0.36.0 was the floor until 0.37.0, and it was the first one whose probe grips a dataclass field:
  `RunEvent.run_id`.** 0.36.0 gave every run event the identity of its run and of the run that started
  it, and Kokua's record of what each model call was sent (`core/requests.py`, issue #22) is keyed by
  it: a call pairs with its response by run, a sub-agent's rounds reach its card because its run id is
  its card's id, and the entry agent's rounds are told from a critic's by the run id the turn assigns.
  Left unprobed it is the silent case: an older AIMU's events carry no `run_id`, the sink raises on every
  event, AIMU logs and swallows each, and the turn completes with nothing recorded. The shape is the
  signature check, the sixth time, on a class rather than a function: a dataclass field is a constructor
  parameter, so `inspect.signature(RunEvent)` lists it, and `require_aimu` learned nothing new. `RunEvent`
  predates this floor by many releases, so only the field dates a checkout. What the floor covers alone
  is the rest of what #22 reads off that release, pinned in `tests/test_aimu_compat.py` rather than
  probed: `RequestPrepared.endpoint` and its JSON-safe payload, `ModelTurnFinished.stop_reason` /
  `tool_calls` / `thinking`, `RunFinished.ended_by` / `max_iterations`, the spawn tools passing
  `parent_run_id`, and `Runner.as_tool()` parenting the runs it starts. `aimu.agents.Inbox` is the
  floor's job now, in its turn.
  **AIMU 0.37.0 was the floor until 0.38.0, and it is another release whose capability did not get the probe.**
  The capability Kokua depends on is the `"tool_approval"` entry in `SUBAGENT_SPEC_KEYS`: the spec key
  `build_agent_specs` writes so each worker's calls reach the gate bound to its own name, and so are
  judged by that agent's approval policy instead of its delegator's. The probe stays on `RunEvent.run_id`,
  on the 0.28.0 reasoning: that key set is closed, so an AIMU predating the key raises `ValueError` naming
  it when the factory is called, which is loud and arrives while a conversation's agent is built, where
  `run_id`'s absence is silent. One probe slot goes to the capability that fails silently. `ToolGroup`
  also shipped in 0.37.0, and nothing called it when the floor moved; residency now rides it
  (`core/build.py`'s `tool_groups_for` hands every agent its toolsets as AIMU tool groups, and AIMU adds
  `available_tools` / `load_tools` for the deferred ones). It still does not get the probe, on that same
  0.28.0 reasoning: `core/build.py` imports `ToolGroup` at module scope, so a checkout without it raises
  `ImportError` the moment a front end or `kokua agents` imports the core, after the preflight and before
  any conversation exists. Loud, so the floor covers it. `tests/test_aimu_compat.py` pins both.
  **AIMU 0.38.0 was the floor until 0.39.0, and it is the first release where the probe stayed put because
  neither capability had any handle at all.** Both are silent when missing. `calculate` evaluates an
  allowlisted syntax tree instead of `eval()` with an empty builtins dict, which any expression could
  climb out of to reach `os`; the shipped `[assistant.tools]` policy leaves `compute.calculate` ungated on
  the premise that it runs no code of the model's, which only 0.38.0 makes true, and an older `calculate`
  still answers every sum, so nothing would ever show the difference. And the spawn tools lead a worker's
  result with a note when its round cap ended it, which is how a delegating agent learns the answer is
  partial; an older spawn still returns the worker's text. The first is a function body and the second a
  private helper and a string, so no name, parameter, or set member dates either. 0.37.0's case was
  different: its capability had a handle and was loud. This is the rule's other branch, a release that
  "genuinely offers no handle": the probe stays on `RunEvent.run_id`, `aimu_compat` says what that leaves
  uncovered (a checkout claiming 0.38.0 without either change passes), and `tests/test_aimu_compat.py`
  pins both by behavior, which a test may do and a preflight may not.
  **AIMU 0.39.0 was the floor until 0.40.0, and its probe was the first that ran ahead of every release.** It
  was a name lookup on `aimu.tools.builtin.make_page_tools`, which the `web` toolset builds, and it moved there
  while only AIMU main had it: the floor stayed at 0.38.0 so a sibling on main (still reporting 0.38.0)
  could start, and `_PROBE_UNRELEASED` made the refusal say no release had it rather than recommend
  `--no-sources`, the install that had just failed. With 0.39.0 published, `_PROBE_UNRELEASED` went back to
  None, kept for the next probe that ran ahead. It subsumed the `RunEvent.run_id` probe it replaced
  (it landed later), and that field is pinned in `tests/test_aimu_compat.py` now. The same release's
  silent capability does not get the probe, and the reason is new: `trim_messages` keeps the first message
  after the system prompt (`keep_first`, default 1), a spawned worker's task, which `compaction_for_window`
  relies on by calling it with no keyword. `keep_first` is a signature handle and landed *after*
  `make_page_tools`, so by the usual rule the probe would move. It stays because AIMU's version string
  changes only in its release commit: every sibling between the two features reports 0.38.0 and the floor
  refuses it, so the window the move would close holds no checkout the probe could see. The behavior is
  pinned in `tests/test_aimu_compat.py`. 0.39.0 is also when Ollama clients stopped downloading a missing
  model on construction, so a missing model reaches a turn as `ModelNotInstalledError`, imported at module
  scope by `core/turns.py` (loud when absent, so the floor's job).
  **AIMU 0.40.0 was the floor until 0.41.0, and its probe ran ahead of the release three times before it shipped.**
  First onto `StreamingContentType.TOOL_REQUESTED`, the phase a streamed loop yields for each tool call before
  it runs, which the web page draws a call's card from: a membership check (the enum is far older than the
  floor). Then onto `aimu.tools.ToolResult`, a tool's answer carrying images, which `generate_image` returns so
  a vision model can see the image it made: a plain name lookup, the eighth. Then onto
  `aimu.context.compaction.chain`, from the module that bundles AIMU's compaction strategies, which
  `compaction_for_window` uses to build a worker's `chain(mask(budget), trim(budget))`: a plain name lookup,
  the ninth, on a module that did not exist before, so an older checkout fails the import itself. Each landed
  after the one before, so each probe subsumed the last. Throughout, the floor stayed at 0.39.0 so a sibling
  on AIMU main could start, and `_PROBE_UNRELEASED` named 0.40.0 so the refusal said no release had the
  surface yet; with 0.40.0 published, the floor became that release and `_PROBE_UNRELEASED` None again.
  `make_page_tools`, `TOOL_REQUESTED`, and `ToolResult` are pinned in `tests/test_aimu_compat.py`, and so is
  what that probe's name could not see: that the loops store image blocks only on a vision model, that
  masking happens in place, and that `get_message` comes with every compaction.
  **AIMU 0.41.0 was the floor until 0.42.0, for document collections.** The probe was a plain name lookup on
  `aimu.tools.builtin.make_collection_tools`, the tenth, which `toolsets/documents.py` binds to every
  collection an agent holds; it is a new export, so the name alone dates a checkout. What it leaves to the
  floor, pinned in `tests/test_aimu_compat.py`: that `DocumentStore` reads a PDF's text (an older store
  lists the file unreadable and raises nothing), that its index ranks passages and reports `problems`, and
  that the factory takes `descriptions`. `aimu.tools.Denied`, which the unattended refusal returns, is older
  than this floor. `aimu.context.compaction.chain` became the floor's job then.
  **AIMU 0.42.0 was the floor until 0.42.1, for `SemanticMemoryStore.close()`.** `LiveState.close()` calls it, so
  the memory store gives back its share of a Chroma system (about seventeen native threads, stopped only when
  the last client on a path closes); before it a store had no way to, and the web front end, which builds a
  `LiveState` per connection and per reload, left a client behind each time. The probe is a plain name
  lookup, the eleventh, resolved on the class through `_PROBE_CLASS` as `SessionStore.list_summaries` was:
  neither `SemanticMemoryStore` nor its `MemoryStore` base had a `close` before this release. It is the
  loud-but-misplaced case rather than the silent one: an older store raises `AttributeError` from
  `LiveState.close()` during teardown, cutting short releasing everything after it, and a `getattr` guard
  would turn that back into the silent leak, so the probe moves the failure to startup. What it leaves to
  the floor, pinned in `tests/test_aimu_compat.py`: that close releases the client, that a second call does
  nothing, and that a closed store refuses use rather than reopening (`_close_memory_store` therefore drops
  the cached store, so a later read opens a fresh one). The release also makes in-memory stores private to
  each instance, which Kokua never builds. `tests/conftest.py` still stops each test's Chroma systems by
  chromadb's private cache names, because most tests never close the assistant they build.
  **AIMU 0.42.1 was the floor until 0.44.0, for a bug fix with no handle, and the probe stayed on
  `SemanticMemoryStore.close`.** Kokua's embedding client builds on first use
  (`registry.context.LazyEmbeddingClient`, which keeps a resident `documents` toolset from importing torch
  on the event loop at startup), so a model that cannot be built fails when the passage index first asks
  the client what model it is. Before 0.42.1 that read sat inside the vectors open: the model's search note
  said deleting the vectors would rebuild them (it would only throw embeddings away), and an `ImportError`
  from the client failed the search outright. 0.42.1 reads the identity first and reports the model. The fix
  is a private method and a private signature, the 0.20.0 trap if gripped, so this is the rule's
  no-handle branch again, as 0.38.0 was: a checkout claiming 0.42.1 without the fix passes the preflight,
  and `tests/test_aimu_compat.py` pins the behavior instead.
  **AIMU 0.44.0 was the floor until 0.45.0, for model catalogs, and the probe stayed on
  `SemanticMemoryStore.close`.** 0.43.0 added Qwen 4 35B-A3B (`ollama:qwen4:35b-a3b`) and maps the portable
  `thinking` levels into each model's own effort vocabulary (Qwen 4's template raises on `"medium"`);
  0.44.0 retired shut-down cloud models and removed superseded local ones, `ollama:qwen3:32b` among them,
  which Kokua's examples named, so they name Qwen 4 now. Nothing in Kokua's code calls either change, and
  both are loud on an older checkout (an unknown-model `ValueError`, a template error on the turn), so the
  0.28.0 reasoning keeps the probe slot on a silent capability. The mapping is private in AIMU anyway.
  `make_collection_tools` became the floor's job then.
  **AIMU 0.45.0 was the floor until 0.46.0, for collections that grow while agents run, and the probe
  stayed on `SemanticMemoryStore.close`.** `make_collection_tools` takes its `stores` and `descriptions` as
  callables, each read once per tool call, so a collection `add_document_collection` adds reaches the tools a
  whole `documents` grant already holds, in the same run (`toolsets/documents.py`'s `_build`); a part grant
  still passes a fixed mapping, so it never grows. It is the 0.28.0 case: an older AIMU `dict()`s the
  callable and raises `TypeError` the moment a whole grant's tools are built, which is loud, so the probe
  slot stayed on a silent capability. `tests/test_aimu_compat.py` pins the per-call read.
  **AIMU 0.46.0 was the floor until 0.47.0, for `aimu.tools.approval.current_tool_call_id`, and the probe
  stayed on `SemanticMemoryStore.close`.** AIMU's tool loops set that `ContextVar` to the id of the call the
  approval policy is being asked about, around the policy call and in the call's own task, so concurrent
  dispatch cannot cross ids. Kokua records every approval decision under it (`core/approval_log.py`) and
  replays each beside its call, and the join is the call id or nothing: matching by name and arguments
  cannot tell two identical calls apart. It is the 0.28.0 case again: `core/interaction.py` imports the
  variable at module scope, so an older AIMU raises `ImportError` when the core is imported, which is loud.
  What only the floor covers is AIMU actually *setting* it, since a checkout that exported the variable and
  never set it would record no decision, with nothing in the UI and only a log warning per decision;
  `tests/test_aimu_compat.py` pins that by behavior through `_AsyncToolLoop`'s real non-streaming dispatch,
  for a plain and a coroutine policy (Kokua's gate is the second).
  **AIMU 0.47.0 is the current floor, for `make_async_subagent_tool(build_agent=...)`, and the probe still
  stays on `SemanticMemoryStore.close`.** `core/agents.py` builds every delegated and composed worker
  through it: AIMU makes the client from the spec's `model` and `generate_kwargs` and hands it to Kokua's
  `build_worker`, which assembles the agent, so a worker's gate, inbox, tool groups, round cap, and
  compaction no longer ride spec keys (builder mode closes the spec to a menu label, a model, and generation
  parameters, and a spec naming `inbox`, `compaction`, `tool_approval`, or `tool_groups` raises). Kokua's
  worker dicts keep their keys; `aimu_spec` is the projection AIMU sees. It is the 0.28.0 case: an older AIMU
  raises `TypeError` for the unknown `build_agent` argument while a conversation's agent is wired, which is
  loud, so the probe slot stayed on a silent capability. What only the floor covers is builder mode's
  refusal of the retired keys, which `tests/test_aimu_compat.py` pins by behavior.
- **Without `../aimu`** (CI, a fresh clone, or just running Kokua), `uv sync --no-sources` resolves AIMU
  from PyPI. Nothing in `pyproject.toml` needs editing for that any more.
- **Both console scripts route through `kokua.cli`** so they share that preflight. `kokua-web` is
  `cli:main_web`, not `frontends.web:main`, because importing the web front end pulls in the AIMU surface
  the preflight checks.

## Design principles

Six principles decide what belongs in this repository, and each of them serves the goal above: 1 and 2
keep Kokua readable, 3 and 4 keep it observable, 5 keeps it runnable by anyone who clones it, and 6
keeps its capability yours to bound.
Check a proposed change against them; a change that serves none is probably a plugin, not a core
change. Full rationale, with the code that backs each claim, is in
[docs/explanation/design-principles.md](docs/explanation/design-principles.md).

1. **A small, transport-agnostic core.** The assistant knows a `Channel`, not a terminal or a socket.
   Every optional rich frame degrades once, in `ChannelUI`, to a documented fallback. No
   `isinstance(channel, WebChannel)` in `core/` or `workflows/`.
2. **Grow by plugin, not by core change.** Capability arrives as a `FrontEnd` or a `Toolset`. A third
   party's arrives through the `kokua.frontends` / `kokua.toolsets` entry-point groups, and **every one of
   the 25 toolsets Kokua ships arrives the same way**, listed in `pyproject.toml`'s
   `[project.entry-points."kokua.toolsets"]` table beside where a third party's entry would go. There is no
   second route and no index in code: that table *is* the index, and
   `tests/toolsets/test_registration.py` pins it against `src/kokua/toolsets/` in both directions so a
   module nobody registered, or an entry naming no module, fails the suite instead of producing a toolset
   that silently does not exist. Each entry key must equal its module name and its `TOOLSET.name`
   (`register` keys on the last of those, and the key feeds only the provenance label, so a mismatch is
   otherwise silent). A `Toolset` may also carry a `Workflow`, a named turn strategy: an agent gets the
   workflow's `/`-command exactly the way it gets the toolset's tools, by naming the toolset in
   `[agents.<name>.tools].available`. `planning` is the one toolset that does that and contributes no tools at all.
   A `Toolset` may also declare *parts* (`parts` / `build_parts`), narrower grants its config derives:
   `documents` has `<collection>` (read) and `<collection>_write` per `[[documents.collection]]`. `select`
   resolves a part back into the one toolset, so residency is per toolset and an approval entry names the
   toolset, never a part ([docs/explanation/retrieval.md](docs/explanation/retrieval.md) says why).
   Its corollary: **a capability is declared, never defaulted**, which in the terms of
   [docs/explanation/tool-access.md](docs/explanation/tool-access.md) is *availability is declared, never
   defaulted*: availability is one of three axes (what an agent may call, what is in its context, what
   asks first), each its own key, and only the approval pair may be inherited. An agent holds exactly
   the toolsets its `[agents.<name>.tools].available` names, plus the delegate a non-empty `delegates_to` earns it; no code path
   grants a capability the table did not declare, and no flag can disagree with one. **`available = "all"`
   is one value a declaration can take,** not a default: every installed toolset, expanded by
   `agents.available_for` in `TRUST_ORDER` (Kokua's own, plugins, skills, MCP servers) so a remote tool
   never shadows a shipped one among toolsets built together (a deferred load keeps whichever tool
   arrived first), minus `entry_point_only` toolsets on a worker, never the `core` tools, and
   always with a `resident` list. Skills written mid-session reach an `"all"` worker on its next spawn
   (`build.refresh_skills`); MCP servers added at runtime wait for a reload or restart, because a new server is a new
   trust path and a skill is not. The config holds it as the sentinel `ALL_TOOLSETS`, which raises if
   iterated, so every reader goes through `available_for`. `compose_subagent` is
   the one code path that draws from the whole registry instead of a table, and it is still entered by
   declaration: only an agent whose own table names `capabilities` holds it at all. What the rule protects
   is a *persistent* agent's reach, and a sub-agent composed for one task is not an agent the config
   describes -- built per call, discarded with the call. (Another exception worth knowing: the entry
   agent is an `aio.SkillAgent`, so AIMU gives it the skill catalogue, `activate_skill`, and each
   `{skill}__{stem}` script tool whether or not it declares the `skills` toolset, which only adds
   `author_skill` / `update_skill` / `add_skill_script`. A spawned worker is a plain `aio.Agent` and gets
   none of it.)
3. **`config.toml` is the single source of settings, and the app writes it.** No parallel store. Kokua's
   own runtime-mutable settings are one entry each in `config/table.py`'s `CORE_RUNTIME_SETTINGS`; a
   toolset's are one `Setting` on the toolset itself, in its own `[<name>]` section. `SettingsTable`,
   built at startup from both, is what still drives the schema, the sanitizer, the hot-apply set, the
   live-apply loop, and the persist path from one place. `CORE_RUNTIME_SETTINGS` holds exactly **two**
   entries, `[assistant].generate_titles` and `[assistant].capture_requests`, and an addition has to answer both of
   the questions it did: does the *core* read it (everything a capability reads is that capability's declaration,
   which is where the `[planning]` flags live), and does a change apply without a restart? `generate_titles` passes
   because `Assistant._spawn_title` is its only reader and reads it per conversation, and `capture_requests` passes
   because `TurnRunner` is its only reader and reads it as each turn opens, so a change applies from the next turn;
   `[assistant].model` passes the first and fails the second, which is why it is startup-only. The entries before it
   were `[display]`'s `show_thinking` / `show_tools`, retired along with `RuntimeSetting.mirror_on_channel` and
   `ChannelUI.display_flag` once what reaches a channel stopped being a user setting: a channel now relays
   reasoning and tool calls unconditionally (AIMU's `stream_thinking` / `stream_tools`, both defaulting
   on), and what to *show* is the front end's call to make with the frame in hand. `[agents.*]` is locked by default (matched by
   `config/store.py`'s `locked_by(section, key, patterns)`, which answers with the pattern that refused
   the write), because `update_config` is a tool the assistant holds and a writable agent table would
   let it widen its own reach; granting it that table takes a hand-edit removing the pattern from
   `[security].locked_config_keys`. `[assistant.tools]` is locked as `assistant.tools.*` for the reason
   `security.*` once locked the old `confirm_tools`: its pair is the default gate every agent without its own
   policy inherits. `[reviewers.*]` is locked by prefix for the same reason one step
   over: a reviewer's prompt and model decide how the assistant's own work is judged, including whether
   a gated tool call reaches the user at all, so `update_config` refuses that section too.
   `[scheduling.task.*]` is locked by prefix too, but for routing rather than capability: the assistant
   may change any task, only through the scheduling tools, since a bare `update_config` write would skip
   the scheduler (un)arming a task write has to be paired with.
4. **All state under one directory the user owns.** `$KOKUA_HOME`, default `~/.kokua`. Every leaf
   below `data/` is a derived `AssistantConfig` property, never a new function in `config/paths.py`.
   `index_dir` (`data/index`) is a cache of the user's document collections, which are their folders and
   not Kokua's state, so the index lives here and never inside one.
   Declared scheduled tasks are the one stated exception, living in `config.toml` rather than under
   `data/`, because a task is a declaration a user should be able to write and comment.
5. **A single user, one process, with concurrency rules written down.** The twelve turn invariants live
   at the top of `core/turns.py`, each naming the bug it prevents. Update them in the same commit as
   any change to turn concurrency.
6. **Security is explicit and user controlled.** Capability stays real; a control is added beside it
   and the control is yours. Every security control is a value in `config.toml` (an approval
   policy's `confirm` and `review` lists in `[assistant.tools]` or an agent's own `[agents.<name>.tools]`,
   `[security] locked_config_keys`, an agent's `available` list), never a constant in the source. A control that would do nothing, a gate that would hold nothing back or a lock pattern
   matching no real key, is a hard startup error rather than a silent no-op, because nobody notices a
   prompt that never comes. You may loosen as well as tighten; only the key holding the lock list is
   unconditional. **A `confirm` or `review` entry speaks the same vocabulary an agent's `available` list does,** except parts, which an entry never names (it names their toolset):
   `<toolset>` (or `<toolset>.*`) for a whole capability, `<toolset>.<tool>` for one of its tools, with
   `core` reserved for the tools no toolset provides (`spawn_subagent`, `activate_skill`, AIMU's
   `available_tools` / `load_tools` once any agent defers a toolset, and AIMU's `get_message` once any
   declared window engages compaction, so a bare `core` covers all five)
   and refused as a toolset name at registration so nothing can shadow it (as `all` is, which
   `available = "all"` has spent). An entry naming a toolset an
   agent defers, and that is not built yet, cannot resolve at startup, since its tools do not exist
   yet. "Built" is `agents.built_toolsets`, the one answer the default tier, declared pairs, and the
   floor share: every toolset a build recorded, plus every skill the entry agent's `SkillAgent` holds
   (every skill when it declares `skills`, otherwise the skills it names), since AIMU builds that skills server outside `build_tools`. Startup checks a waiting
   entry's shape, and the build hook (`LiveState.toolset_built`, called by `build_tools` before it returns any tool)
   resolves it on whichever build comes first, refusing every build of that toolset while the entry
   matches nothing, so a misnamed gate fails closed. `core/approval.py`'s
   `resolve_approval_policies` turns those entries into one policy per agent, and the gate is bound
   to each agent's own name (a delegated worker's through `build_worker`, which hands it to the agent it builds, a
   composed worker as `composed:<label>` on the default tier), so `HumanGate.approve` matches the calling
   agent's own tool names, which is why a prefix cannot discriminate at call time and is not meant to. A
   pair is declared or inherited whole, never merged per key. Prefer the bare toolset where the
   toolset is exactly the risky set: the shipped default names `fs_write` bare, so a writer a later AIMU
   adds to that group is gated on arrival, and names `compute.execute_python` explicitly, because
   `compute` also carries `calculate`. **`[security.auto_approval]` (off by default) is the one layer
   above that gate,** and it is a convenience layer rather than a boundary: a declared
   `[reviewers.<name>]` may answer the prompt for a call in a policy's `review` list in the user's place, and its whole security
   claim is that it can only turn a prompt into an approval. There is no deny verdict, so nothing it
   does changes what the user could have approved; `core/auto_approval.py`'s `decide` computes the
   outcome from three booleans, nine paths fail closed onto the same prompt, and an unattended turn is
   excluded both by ordering in `HumanGate.approve` and by opening no review context (invariant 8 in
   `core/turns.py`). **What a review can be about is an action, never a capability:** a review reasons
   about one call's arguments, which holds for `run_command` and `write_file` and breaks for a tool
   whose landing makes those arguments stop constraining anything, so `[security].never_auto_approve`
   floors `config.update_config`, `skills.add_skill_script`, `mcp.add_mcp_server`, and
   `documents.add_document_collection`, and naming one of
   them in a `review` list is a startup error once auto-approval is enabled. The whole argument, including what this design does not do (no
   sandbox, no shell parsing, an uncounted reviewer cost) and how other assistants build the same idea,
   is [docs/explanation/auto-approval.md](docs/explanation/auto-approval.md).

Kokua inherits AIMU's six library-level principles on top of these.

## Architecture

Kokua wraps AIMU primitives into a single-user, always-on personal assistant: a small core, with
capability pushed into plugins.

The full narrative -- module-by-module layout, control flow, config layering, images, MCP, planning,
the web front end -- lives in
[docs/explanation/architecture.md](docs/explanation/architecture.md). Keep it current there; this
section is a map, not a second copy. Every `config.toml` key is documented in
[docs/reference/configuration.md](docs/reference/configuration.md); `config.example.toml` carries only a
line per key, because `read_config` hands the assistant the scaffolded file and its comments sit in the
model's context on every configuration question. A new or changed key goes in both.

```
src/kokua/
  cli.py  plugins.py  images.py  payloads.py  logging_setup.py  transcript_export.py  startup_notice.py
  config.example.toml  web_static/
  core/         assistant (composition root + serve loop), conversations, turns, interaction,
                approval (one resolved policy per agent), auto_approval (the optional model reviewer over the approval
                gate, and `decide`), artifacts (files a tool publishes for the user, per turn),
                settings_runtime, diagnostics, build, agents (build_registry, validate_agents, prompt
                assembly, delegation), agent_registry, turn_gate, turn_registry, messages, titles,
                errors, transcripts, metrics (what a turn cost, accumulated from AIMU's run events),
                lifecycle (/reload and /restart: the check, the change report, the front-end seam),
                lifecycle_commands (what those two commands accept and print),
                messaging (the per-turn message bus a message typed mid-turn reaches, its two sources,
                and the addresses an agent can send to)
  config/       schema, paths, file, store (writes + write policy), table, settings_sources (joins a
                toolset's declared settings into the table; the one module under config/ that imports
                upward, so the rest of the layer stays at the bottom)
  workflows/    protocol (Workflow, WorkflowContext, WorkflowResult, the two tiers), critics
                (the shared independent reviewer), planning/ (the /plan workflow)
  mcp/          servers (connect, attach, add, remove), auth
  scheduling/   recurrence (pure math), tasks (TaskService, over config.toml's [scheduling.task.*])
  channels/     ui (ChannelUI), protocol (RichChannel), cli, web
  frontends/    cli, web           -- registered as plugins, exactly like a third party's
  registry/     registry (Toolset, Setting, select, with_parts, build_tools, register), context (LiveState,
                ToolsetContext) -- the machinery, and no toolsets
  toolsets/     audio, compute, documents, fs, fs_write, memory, misc, skills, speech, time,
                transcription, web
                -- wrappers over AIMU's groups and stores,
                capabilities, config, conversations, lifecycle, mcp, messaging, scheduling -- one Kokua
                subsystem each,
                planning -- a Workflow and no tools, aimu_agents, benchmark, github_backup, image, profile --
                Kokua's own, needing only the config. One file per toolset, named for the toolset, each
                listed in pyproject.toml's kokua.toolsets table, and nothing else in the directory
```

`tests/` mirrors this layout. Public import surface: `kokua.plugins`, `kokua.config`, `kokua.core`,
`kokua.channels.web`, `kokua.images`. Everything else is internal.

Points worth knowing before changing the core:

- **`Assistant` delegates.** It is the composition root and the serve loop; conversations go to
  `ConversationBook`, turns to `TurnRunner`, human decisions to `HumanGate`, settings to
  `SettingsApplier`, the channel to `ChannelUI`.
- **A reactive turn runs as a background `aio.RunHandle`,** so the channel keeps reading during it.
  That is what lets `/stop` cancel an in-flight reply and a web approval reply reach the waiting tool
  call.
- **Switching conversations does *not* cancel the running turn.** Each conversation owns its agent and
  client; a backgrounded turn persists to its own conversation, streams muted, and notifies on
  completion. Only `delete_conversation` cancels, and only its own turn.
- **Turn concurrency has written invariants** at the top of `core/turns.py`. Read them first.

## Testing notes

Tests are mock-only: no model, no network, no keys. `tests/helpers.py` provides
`MockAsyncModelClient`; `tests/channels.py` and `tests/fakes.py` hold the shared channel and
MCP/client doubles; `tests/conftest.py` redirects `KOKUA_HOME` to a temp dir. The mock **fakes
tool-call rounds** rather than running AIMU's real dispatch, so features that hook dispatch are tested one
of two ways. The approval gate is asked directly: `assistant._gate_for("assistant")(tool_name, arguments)`
(see `tests/core/test_approval.py`). A tool that must run under AIMU's own dispatch, in a worker thread
inside a real turn, is called through `aimu.aio._tool_loop._AsyncToolLoop(client, [tool],
agent_name=...)._call_plain_tool(call, call_id)` from inside a client's `_chat` override (see
`test_start_conversation_through_real_dispatch_opens_the_conversation` in
`tests/toolsets/test_conversations.py`). Both reach into private AIMU names, so a failure there after an
AIMU bump is the first place to look.

`tests/` mirrors `src/kokua/`; a test goes where its module does. Client-side page JS is covered by
an **opt-in** end-to-end suite (`tests/frontends/test_web_e2e.py`, marked `e2e`, deselected by
default) driving the real `index.html` in headless Chromium. Run it with `uv run pytest -m e2e`
(needs the `web` extra + `uv run playwright install chromium`); it skips rather than errors when
those are absent, and it does not gate the default suite. Behaviors it doesn't cover still warrant a
manual browser check.

## Conventions

**No em dashes.** Not in prose, docstrings, comments, commit messages, or user-facing strings. Recast
the sentence with a comma, a colon, a semicolon, or parentheses; do not substitute a `--` for the dash
you wanted. (Existing `--` in the docs predates this rule and is fine to leave in place; convert it
when you are editing that text anyway.) Use inclusive terminology as well (allowlist/blocklist,
primary/replica, main branch). Keep the core small; prefer a plugin over a core change.

**Agent tools live under `toolsets/`, and only there, one file per toolset named for the toolset.** A
module that defines an `@aimu.tool` is a toolset module; nothing else contains one, so
`grep -rl '@tool' src/kokua/` should only ever find files in that one directory. Each toolset module
exports a module-level `TOOLSET`, so a capability is declared next to the tools it wraps, and each has one
line in `pyproject.toml`'s `kokua.toolsets` table, which is the only index: adding a toolset means a new
file and that one line, and `tests/toolsets/test_registration.py` fails until both exist and agree.
Nothing else lives in that directory -- the registry machinery is `registry/`, and namespace assembly is
`core/agents.py`. `toolsets/planning.py` is the one toolset carrying a `Workflow` instead of tools.
`workflows/` itself defines no tools either -- not even `workflows/critics.py`, which *mounts* AIMU's tool
callables (`REVIEWER_TOOLS`) for its reviewer agent to call, without itself declaring an `@aimu.tool`.

**A subsystem holds logic, not presentation.** `core/`, `config/`, `mcp/`, and `scheduling/` contain
only what agents *and* front ends need. They return records and raise typed errors
(`TaskNotFound`, `ConnectFailed`, `SettingLocked`); they never format a sentence, never shape a
signature to fit a tool schema, and never import `aimu.tools`. The toolset module wrapping one owns its
tool schemas, its model-facing docstrings, and every string a reader sees. Where the two readers want
different words, each renders its own: a task with no countdown is a `status` from `TaskService`,
"disabled" to the model, and "disabled" in the sidebar because app.js says so, not because the service
did. The flat scalar arguments of `schedule_task` are the clearest case of a signature that belongs to
the tool surface rather than the domain, which is why `_build_schedule` lives in `toolsets/scheduling.py`.

Two dependency rules fall out of this and are worth stating: `config/` is the bottom layer and imports
nothing above it (which is why `name_from_url` lives in `config/store.py`, not `mcp/servers.py`), and a
`toolsets/` module annotating a `core/` type imports it under `TYPE_CHECKING`, since `core/build.py`
reaches `toolsets/` and a real import would close the cycle. `config/settings_sources.py` is the one
exception to the first rule: it reaches `toolsets.core` to collect what the installed toolsets declared,
and does so inside the function that needs it rather than at module scope, because `toolsets/config.py`
imports `settings_sources` at module level to build its cold-key schema -- hoisting the upward import
would close that loop and break `import kokua.toolsets.core` on a partially-initialized module.

Note the convention is only part of the answer: twenty-eight of the 57 tools the shipped entry agent can
reach come from AIMU and are not in this repo at all, and so do the `available_tools` / `load_tools` pair
it holds because its `resident` list defers eleven of its toolsets. That is why
[docs/explanation/architecture.md](docs/explanation/architecture.md#how-an-agents-tools-resolve) carries
the full inventory, marked resident or deferred, and `tests/core/test_build.py` pins it as exact sets:
the resident half plus the loaders at wiring, and the whole once every deferred toolset is loaded. That inventory is what
`config.example.toml`'s `[agents.assistant]` declares, not a fixed list in code; add a tool to any
toolset that table names and the test fails until the table in the doc is updated in the same commit.

Docstrings explain *why*, and must stand on their own: no bare task or phase numbers ("Task 6",
"Phase B"), which reference a design history that isn't in the repository. Name the behavior or link
a doc under `docs/`.
