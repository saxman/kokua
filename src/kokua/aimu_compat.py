"""Startup preflight: confirm the installed AIMU is new enough to run Kokua.

The ``aimu>=0.47.0`` requirement in ``pyproject.toml`` covers a normal install and nothing else. uv
installs a ``[tool.uv.sources]`` path source *without* checking it against the version specifier -- a
declared ``aimu>=0.99.0`` will happily install and lock a 0.13.1 sibling -- so in a development checkout
the pin is not a constraint on the AIMU actually running. This module is what enforces the floor there.

Left unchecked, an out-of-date sibling surfaces as an ``ImportError`` or a ``TypeError`` on some AIMU
call from deep inside the composition root: accurate, but it names a symbol rather than the fix.

Two checks, because neither alone is honest. The version floor catches an old checkout, including the
capabilities that are not importable symbols (AIMU 0.13.1 added the tool result to its web ``tool``
frame, which no ``getattr`` can detect). The capability probe catches an editable checkout whose
declared version already reads new enough while the code behind it predates the release -- the version
string of an editable install says what the branch claims, not what it contains.

The probe covers one surface at a time: the newest surface Kokua depends on that has a handle worth
gripping, which is usually the newest surface and at 0.31.0 was not. That is why the rule is written
this way rather than as "the newest" -- see AIMU 0.31.0 below, where two handles existed and the later
one had to be taken to close a window the earlier one left open, and 0.32.0 above it, where the newest
was the right one and the paragraph says so to keep the pair legible.

Whichever surface it is, its shape decides the check's shape. A name lookup answers for a symbol, the
shape in force today (``aimu.agents.Inbox``) and five times before: ``resolve_default_text_model``,
``ModelRefusalError``, ``SessionStore.list_summaries``, ``builtin.get_web_content``, and
``aimu.skills.make_skill_update_tool``. A signature check answers for a keyword argument no ``getattr``
would notice, the shape five times: ``SkillManager(include=...)``, then ``SkillAgent(script_env=...)``,
then ``WebChannel(stream_thinking=...)``, then ``make_async_subagent_tool(events=...)``, then
``aio.SkillAgent.run``'s ``steering``. A membership check answers for an entry in a published set whose
mere existence proves nothing, the shape three times: ``SUBAGENT_SPEC_KEYS`` shipped a release before the
``"generate_kwargs"`` entry Kokua came to depend on, so only its contents dated a checkout, then
``StreamingContentType`` answered the same way for ``CONTINUING``, then that same first set again for
``"compaction"``.
Checking one surface is no claim about the others; covering those is the version floor's job.

A capability can also be shaped so that *nothing* can probe it, and AIMU 0.17.0's headline surface is:
the ``"thinking"`` key Kokua writes into an ``agent_types`` spec is a dict key, neither a symbol nor a
parameter, and an AIMU that predates it ignores it in silence rather than raising. What makes that
release probe-able anyway is the other half of it -- closing a spec's keys to a known set, published as
``SUBAGENT_SPEC_KEYS``, which is a symbol *and* is the set the key Kokua depends on belongs to. Where a
release offers no such handle, leave the probe where it is and say so here rather than moving it to
something it could only pretend to check.

AIMU 0.20.0 carries two capabilities Kokua depends on, and only the later one is worth probing. The
first is that a sub-agent spawned with a ``provider:model@base_url`` string reaches that endpoint: a
two-line fix inside a private function, adding no symbol, no parameter, and no set member, whose one
direct tell (which resolver that function reaches for) is exactly the sort of internal a later honest
refactor would change, turning this preflight into a wall in front of a *newer, working* AIMU. The
nearest handle on its path, ``endpoint_kwargs``, is what the probe gripped while that was the newest
surface, and its limit had to be stated out loud: the plumbing landed earlier *within* 0.20.0 than the
spawn fix riding on it, so a sibling parked between those two commits passed and still dropped a
sub-agent's endpoint.

AIMU 0.20.0's second capability closed that gap by arriving later in the same release with a handle of
its own: ``SkillAgent(script_env=...)``, the constructor parameter carrying the ``[email]`` settings and
the downloads folder into the entry agent's skill scripts, without which those scripts run with the
settings missing and no error anywhere. It was the probe until 0.21.0, and it subsumed the endpoint
check rather than trading one narrow window for another, since it landed after both of the commits that
window sat between.

AIMU 0.21.0 was the surface until 0.23.0, and for once the capability and its handle were the same
object. ``resolve_default_text_model`` is what ``AssistantConfig.default_model`` calls to learn the model an
unset ``[assistant].model`` runs on, and it is a plain exported name, so a name lookup asks precisely
the question that matters. The function is old; only its export is new, which is exactly why the floor
and the probe are both needed and neither is redundant here. What Kokua needs is not the behavior but
the *reachability*: AIMU's own docs already told a caller wanting an ``@base_url`` to use "the string
resolver", while it lived in ``aimu.models._internal`` and could not be imported. A sibling predating
the export raises ``AttributeError`` at the first config that declares no model, which is most of them.

Worth recording, since it is the case this module keeps meeting: the capability behind that export has
*no* handle at all. Nothing on a live client retains the string it was constructed from, so a host
cannot ask a built client which endpoint it is talking to. The export is the route around that gap
rather than a fix for it, which is why the probe grips the export and not something on the client.

AIMU 0.23.0 was the surface until 0.25.0, and it is the case this module exists for in its purest form. AIMU
renamed its channel flags ``show_thinking`` / ``show_tools`` to ``stream_thinking`` / ``stream_tools``
and flipped both defaults from ``False`` to ``True``; Kokua deleted its own display settings in the same
change and now constructs both channels bare, relying on that default. Against an older AIMU the bare
construction still *works* -- and silently streams neither reasoning nor tool calls, in a front end
whose whole claim is that the loop is watched rather than inferred. Nothing raises, because after the
rename Kokua no longer reads ``self.show_thinking`` anywhere, so there is not even an ``AttributeError``
left to notice.

The handle is a signature check on ``aio.WebChannel.__init__`` for ``stream_thinking``. Note what it
does and does not establish: the parameter's presence is not itself the capability, which is the
*default value*. It stands in for that because AIMU renamed the arguments and flipped their defaults in
one change, so a checkout carrying the new name carries the new default. The default is directly
inspectable, unusually for this probe, and checking the parameter name is still preferred: it dates the
checkout to the same release without teaching this module a fourth probe shape for one case.

AIMU 0.34.0 is the current surface, and it is the first floor a rename alone has moved: ``Steering``
became ``Inbox``, with no legacy path, and the protocol gained one thing it did not have before, naming
which agent is opening each reader. ``Inbox.reader(agent=...)`` is called once per run, at its start, and
``agent`` is that run's own name, offered so a host can route a message to the one run it was meant for
rather than to every run's drain; AIMU attaches no meaning to the string beyond passing it back. That is
the whole of what lets a message typed mid-turn reach the turn it was meant for instead of queuing behind
it or reaching every run a conversation happens to have in flight.

The shape is a plain name lookup, the sixth time, and the first time a rename rather than an addition has
given it an exact question: a checkout predating 0.34.0 has ``Steering`` where this one has ``Inbox``, so
the two names cannot both resolve the way an old and a new export usually can side by side. A signature
check on the new ``agent`` parameter was the other candidate and loses to the name lookup rather than
sitting beside it: that parameter lives on a protocol method, so checking it still needs the protocol
class to exist first, and the name lookup already asks that question and nothing less.

What this probe cannot see, and what the floor covers alone, is larger than usual here: whether the loop
actually passes the ``agent`` argument on both surfaces this plan depends on (the entry agent's own runs
and every spawned worker's) and both drivers, whether the ``INBOX`` streaming phase is emitted where
``STEERING`` used to be, whether the spawn path honors the ``"inbox"`` spec key in place of the
``"steering"`` key it replaces, and whether 0.33.0's host-boundary guards (the budget reset on a drained
mailbox, a misbehaving host source caught rather than trusted) survived the rename rather than being lost
in it. None of those is a name, so no name lookup reaches them; they are the same one-level-down gap
every probe before this one has left behind it, moved rather than closed. ``aio.SkillAgent.run``'s
``steering`` parameter (a signature check) is the floor's job now, in its turn, and the parameter it
grips today, now that the rename has landed, is spelled ``inbox``.

AIMU 0.33.0 was the surface until 0.34.0, and ``aio.SkillAgent.run``'s ``steering`` parameter was the one
that whole effort depended on: a run already in progress could be handed a user message without waiting
for it to finish, which is what let a message typed mid-turn reach the turn running now instead of
queuing behind it. The shape was a signature check, the fifth time, and a name lookup would not have
done: ``SkillAgent.run`` predated that floor by a long way, so only whether it took the argument dated a
checkout, not whether the method existed at all.

The probe gripped the subclass, not the base class, and that was the whole of its subtlety.
``aio.Agent.run(steering=...)`` landed in the *first* of the release's steering commits, so gripping it
would have dated a checkout to one drain site on one driver and nothing past it. ``aio.SkillAgent.run``
could not delegate to ``super().run()`` (it has to prepare, set skills up, then call the post-prepare
helpers that do the actual work), so it repeated ``Agent.run``'s whole parameter list by hand, and a
parameter added to the base method reached the subclass only when someone remembered to copy it across.
``steering`` was not remembered until a whole-branch review caught it, after ``compaction`` and
``script_env`` had each needed the same hand-copy before it. So the base class's signature was not
evidence about the subclass's, and the subclass was what Kokua ran: Kokua's entry agent is an
``aio.SkillAgent``. Gripping it dated a checkout to every steering commit in that release and every fix
after it, where an ``Agent``-shaped probe would have passed on an AIMU where Kokua's own first steered
turn raised ``TypeError``.

What that probe could not see, and what the floor covered alone, turned out larger than usual: whether
the spawn path honored a ``"steering"`` spec key at all, whether both drivers drained all three branches
a steered turn could take, whether the three stream consumers rendered the phase, whether the budget
reset on a drained mailbox was bounded, and whether a misbehaving host source was caught rather than
trusted. None of those was a signature, so no signature check reached them. The first two were the same
one-level-down gap ``events``' recursive passthrough left for its own capability; the last three were
findings the branch review itself raised, each one an AIMU could have regressed while still answering
that probe yes -- and the rename at 0.34.0 is exactly the kind of change that gap was written to warn
about, since it touched every one of those five surfaces at once. ``Inbox`` is the probe's job now, in
its turn.

AIMU 0.32.0 was the surface until 0.33.0, and it is the counterpart to the paragraph below it: two
capabilities again, and that time the newest handle was the right one. ``make_skill_update_tool`` is the
factory ``toolsets/skills.py`` calls to hand an agent ``update_skill``, the tool that revises a skill's
description or body. Until it existed, a skill's prose was write-once: ``author_skill`` refuses to
clobber and ``add_skill_script`` writes scripts alone, so the assistant could fix a skill's code
forever and never a word of its text, and the only advice available for a skill that turned out wrong
was to author a second one under a different name. The shape was a plain name lookup, the fifth time,
and the easy case again: the capability was the export Kokua called.

The release's other capability landed earlier in it and mattered more to a Kokua user, which is exactly
the arrangement that made 0.20.0 and 0.31.0 awkward and did not here. ``add_skill_script`` no longer
attaches a script by rewriting the skill's whole ``SKILL.md``: that rewrite passed back the description
and body it had just read, so it could not change the prose and existed only to drop the frontmatter
keys it did not re-emit -- the spec's optional ``license``, ``compatibility``, and ``allowed-tools``,
plus anything outside the spec. A skill installed by ``kokua skills install`` shed those the first time
an agent attached a script to it, and again on every later fix to that script, with nothing raised
anywhere. It has a handle of its own, ``aimu.skills.write_skill_script``, and the probe passed over it
because ``make_skill_update_tool`` landed later in the same branch, so gripping the later one dated a
checkout to both.

What that probe could not see, and what the floor covers alone: the *behavior* behind that fix. A
checkout could export both names and rewrite ``SKILL.md`` on a script write regardless, because a name
lookup never asks what a function does, and Kokua has no way to notice from the outside -- it calls
neither function itself, it hands the tool to a model, and the loss happens inside AIMU on a file Kokua
does not read back. Establishing it directly would mean authoring a skill with optional frontmatter in a
temp directory at startup and reading it back, a filesystem side effect a preflight has no business
having. The same shape of gap every name lookup leaves: 0.30.0's ``get_web_content`` left it for that
tool's three caps.

AIMU 0.31.0 was the surface until 0.32.0, and it is the one release where picking the newest handle
would have been the wrong call. Three capabilities in it are Kokua's: ``builtin.select`` and
``builtin.unscoped``, which ``toolsets/fs.py`` and ``toolsets/fs_write.py`` use to partition a group
that gained ``write_file`` and ``edit_file`` (without which every agent declaring ``fs`` silently gains
a write it never declared); ``edit_document`` plus a read-before-replace guard on ``save_document``,
without which a windowed ``read_document`` saved back truncates a user's document to the window it
showed; and ``compaction``, which ``core/agents.py`` writes per worker off a declared
``context_length`` so a long delegation trims its own messages rather than dying in its window.

The probe gripped the last of those, and the reason was the release's commit order rather than anything
about the capability. ``select`` and ``unscoped`` arrived in one commit (aimu c44dc8d) and would have
been the obvious handle: a plain name lookup for a function Kokua calls directly. But the
``save_document`` guard landed two commits *later* (c66b08b) and offers no handle at all, being a set of
digests private to one ``make_document_tools`` call, while the windowing that makes an unguarded save
destructive landed *earlier* (aae4a10). A checkout parked between them therefore windows
``read_document``, does not refuse the save, and would have passed a ``select`` probe while silently
cutting a 3,000-line document down to 51 lines. ``compaction`` is in the release's last functional
commit (9354536), so a checkout carrying it carries all three, and taking a later handle to subsume an
earlier window is the reverse of the trade 0.20.0's ``endpoint_kwargs`` had to accept.

The shape was a membership check, on the same *set* the probe had already gripped once, at 0.18.0, for
a different member. That is the 0.18.0 lesson stated twice: a published set's presence proves nothing
about its contents, and ``SUBAGENT_SPEC_KEYS`` has now twice shipped ahead of an entry Kokua came to
depend on. Worth not confusing with a coincidence one level down: AIMU reads ``"compaction"`` from a
spec by membership too, rather than with ``.get()``, so that a written ``None`` can mean "no compaction
for this specialist" distinctly from an absent key. That is AIMU's reason for its own read, not this
probe's reason for its shape.

What that probe could not see, and what the floor covers alone: the *contents* of ``builtin.unscoped``.
What Kokua's two ``fs`` toolsets depend on is that the group holds ``write_file`` and ``edit_file``, so
that one selects the writers and the other excludes them, and asking that directly would take a
membership check over a list of *callables* matching on ``__name__`` -- the shape declined at 0.24.0 for
``run_command`` and again at 0.30.0 for ``get_web_content``, declined a third time here, and asserted in
``tests/test_aimu_compat.py`` instead. A checkout whose ``unscoped`` was missing ``write_file`` would
hand Kokua's read-only ``fs`` a writer, which is the failure the split exists to prevent; nothing short
of that declined shape would catch it, and the floor is what stands in its place.

AIMU 0.30.0 was the surface until 0.31.0, and it is the first floor a *rename* has moved. ``get_webpage``
became ``get_web_content``, and the name is not the capability: the old tool never asked what it had
downloaded. It handed ``response.text`` to an HTML stripper, and ``requests`` decodes ``.text`` with
``errors="replace"``, so a PDF behind a URL arrived as megabytes of replacement characters that a tag
stripper passes through almost whole. Kokua hands that group out unchanged (``toolsets/web.py`` is
``list(builtin.web)``) and ``workflows/critics.py`` mounts it for the reviewer, so an older sibling
poisons a model's context with nothing raised anywhere.

The shape is a plain name lookup, the fourth time, and what it declines is the interesting half. What
Kokua hands an agent is the *group*, so the strictly honest question is whether ``builtin.web`` contains
the function, which would take a membership check over a list of *callables* matching on ``__name__``:
a new shape for this module, and the same one declined at 0.24.0 for ``run_command``. It is declined
again here with even less to gain. The rename moved ``def get_web_content`` and the ``web = [...]``
entry for it in one upstream commit, so unlike 0.24.0's fifteen-minute window there is no checkout in
which the name resolves and the group still holds the old tool; ``tests/test_aimu_compat.py`` asserts
the membership instead, as a fact about the release rather than as this module's shape. What the probe
cannot see is the behavior behind the name: a checkout could export ``get_web_content`` and classify
nothing, and its caps (20,000 characters returned, 10 MB downloaded, 200,000 extracted from a PDF) are
invisible to a name lookup. Nothing short of fetching a PDF would establish those, which is not a
preflight's job. ``get_web_content`` is the floor's job now, in its turn.

AIMU 0.29.0 was the surface until 0.30.0, and the probe was a plain name lookup, the third time this
shape had answered (``resolve_default_text_model`` at 0.21.0, ``ModelRefusalError`` at 0.27.0). The
capability is ``SessionStore.list_summaries``: a session store's own answer to "every stored
conversation's title, timestamp, and message count, without its messages". Kokua's sidebar, task
ownership, and startup pointer all used to ask that question through ``ConversationBook.sessions()``,
which cost one whole-file JSON parse per stored conversation to answer it: 4,790 ms on a 56.8 MB
developer store, to draw a list of titles. ``ConversationBook.summaries()`` now calls
``list_summaries()`` instead, and every caller whose question was metadata rather than message text
(``list()``, ``sessions_for_task()``, ``most_recent_or_new()``) moved onto it in the same change;
``sessions()`` survives only for the one caller that genuinely needs message text, the agent's
cross-conversation search.

The handle sits one level deeper than a module attribute: ``list_summaries`` is a method on
``SessionStore``, not a name at module scope, so the probe resolves ``aimu.sessions.SessionStore``
first and looks the symbol up there rather than on ``aimu.sessions`` itself. That is the one structural
difference from ``resolve_default_text_model``'s single-hop lookup; the question the probe asks is still
just "does this name exist", so nothing else has to be true of a checkout once the method is there.
What it cannot see, and what the floor covers alone: ``SessionStore.list_summaries`` has a default
implementation on the ABC itself (read every session, keep its metadata, drop its messages), which is
correct on any store and slow on one where a full read is expensive, and ``TinyDBSessionStore`` overrides
it with a query over TinyDB's own table that never builds a ``Session`` at all. A name lookup on the ABC
is satisfied by the default alone; it cannot tell an override from an inheritance, so a
``TinyDBSessionStore`` that stopped overriding the method, or a future store that never bothered, would
still pass this probe while paying the old per-conversation read in silence. That is the same shape of
gap ``events``' recursive passthrough left one level down for its own capability.

AIMU 0.28.0 was the surface until 0.29.0, and it was a membership check on
``StreamingContentType.CONTINUING``, the phase a streamed driver yields before a round the loop itself
injected rather than one the model asked for. What it did and did not cover is the floor's job now:
``channels/web.py`` and ``core/subagents.py`` still branch on that member by name, so an AIMU predating it
still needs catching, which ``MINIMUM_AIMU`` does in its place.

AIMU 0.27.0 was the surface until 0.28.0, and it was a plain name lookup: ``ModelRefusalError``, exported
from ``aimu.aio`` alongside ``ModelConnectionError``. The second time this module had that shape (0.21.0's
``resolve_default_text_model`` was the first) and for the same reason: the capability was the exported
name, so a name lookup asked exactly the question that mattered, and nothing else had to be true of a
checkout once the class was importable. Anthropic returns a refusal as HTTP 200 with
``stop_reason: "refusal"`` and no content block, so an AIMU that does not raise for it hands back an
empty string, which inside an agent loop is indistinguishable from a degenerate turn: the continuation
nudge fires and the run spends its iterations being refused again. ``core/turns.py`` branches on this
class at three sites so a declined request reads as declined rather than as a generic failure, and an
AIMU without the name fails at import instead of degrading in silence.

0.28.0 carries a second capability Kokua depends on, and the contrast is why the probe grips the phase
rather than it: the ``"max_iterations"`` entry in ``SUBAGENT_SPEC_KEYS``, which ``core/agents.py`` writes
for an agent declaring its own tool-loop cap. Because that key set is closed, an AIMU predating 0.28.0
raises ``ValueError`` on the unknown key rather than ignoring it, so unlike ``stream_thinking`` or
``script_env`` there is no silence to convert into noise. Nor is there a later failure to pull forward:
``_validate_subagent_config`` runs at factory-call time, and Kokua calls that factory from ``wire_agent``,
so the raw ``ValueError`` already lands when a conversation's agent is built, which for the entry agent is
startup. A probe there would buy the *wording*, a message carrying the fix instead of a spec-key
``ValueError`` out of agent construction, and nothing else. The phase above has no such escape hatch, so
it is the surface worth the one slot, and the spec key is the floor's job. Only the per-agent tier ever
needed 0.28.0 in the first place: the factory argument behind ``[assistant].max_iterations`` has been on
both spawn factories since 0.12.0, so the global tier works on an older AIMU and needs neither probe nor
floor.

That floor was the first where the capability that *forced* it up and the capability the probe
*gripped* were different, from different releases, and the split is worth understanding because it
is the shape of every future case where a bug fix rather than a feature moves the floor. The floor
moved for **0.26.0**: its tool loop no longer strands an un-dispatched tool call before the forced
wrap-up prompt. Before that fix, exhausting ``max_iterations`` on a turn that had requested tools
left those calls unanswered and then appended the wrap-up's *user* message on top of them, which
Anthropic rejects with ``messages.N: `tool_use` ids were found without `tool_result` blocks
immediately after``. Search-heavy sub-agents hit it routinely, being the shape of run that spends
every round calling tools and so the one still holding a pending call when the cap lands. That fix
offers no handle worth gripping: ``_settle_pending_tools`` is a private method on a private class,
precisely the internal a later honest refactor would rename, which would turn this preflight into a
wall in front of a *newer, working* AIMU, the trap AIMU 0.20.0 documents at length below. So it is
the floor's job, like every capability no name lookup could ever have asked about. 0.27.0's other
half sat in the same position, and is the floor's job to this day: every provider now reports how a
turn ended, so ``TruncatedTurnError`` fires outside Ollama for the first time and
``client.last_stop_reason`` carries the provider's own word for it. That is an attribute on a live
client rather than a module symbol, and Kokua reads it nowhere directly, so the floor covers it too.

AIMU 0.25.0 was the surface until 0.27.0, and the shape was a signature check, the fourth time: a
sub-agent built by ``make_async_subagent_tool`` used to have no way to report its model turns anywhere
but its own return value, so a spawn was invisible to whatever cost accounting the delegator kept. The
release adds an ``events`` parameter that forwards those turns to a sink the caller supplies, and a
critic that builds its own client (see ``workflows.critics.reviewer_agent``) had the identical gap for
the identical reason. Unlike ``SkillManager(include=...)`` and ``SkillAgent(script_env=...)``, where the
parameter carried settings *to* the capability, ``events`` *is* the capability: there is nothing else an
older AIMU is missing once this one argument exists. A name lookup on the module would not catch its
absence, because ``make_async_subagent_tool`` itself predates 0.25.0 and is importable either way; only
its parameters changed. What that probe could not see: whether a spawned worker's *own* spawn tool
forwards ``events`` on to a grandchild it delegates to in turn. The parameter reaching the first hop was
everything that signature check asked, so a recursive delegation could go uncounted one level down
without this module raising anything -- and since the surface has moved on, that gap is the floor's now.

The capability was first published as part of a 0.24.0, but that version number collided: AIMU's own
``main`` branch released a different 0.24.0 first, carrying ``make_command_tool`` (the factory behind
``[compute] command_env_passthrough``) and ``run_command``'s membership in ``builtin.compute``, the
shell tool the ``compute`` toolset now exposes -- none of which is the ``events`` capability. The branch
that added ``events`` rebased past that release and renumbered to 0.25.0, so an installed 0.24.0 (the
real, released one) fails this probe correctly, exactly as an old checkout should, and is not itself a
bug in it.

AIMU 0.24.0 was this probe's surface for the interval it was current on that other branch alone, before
the two merged onto 0.25.0. ``make_command_tool`` was the easy shape for the second time running: the
capability and its handle are the same object, so a name lookup asked precisely the question that
mattered, and the stricter check available there was declined on purpose. A signature check for
``env_passthrough`` would have inspected ``probed.__init__``, right for a class and wrong for a plain
function, so taking it would have taught this probe a fourth shape and dated the checkout no better than
the name did, since the factory and its only parameter shipped in one commit. That release also carried
the reverse of the usual problem: two capabilities Kokua depends on, where the better handle belongs to
the earlier of them. ``make_command_tool`` arrived in the commit that added the tool; ``run_command``'s
membership in ``builtin.compute``, the widening the ``compute`` toolset actually relies on, arrived in
the next one, so a sibling parked between those two commits would have passed that probe and still
handed the ``compute`` toolset no shell tool. Closing that window would have taken a membership check
over a list of *callables*, matching on ``__name__``, a fourth shape a fifteen-minute window did not
earn. AIMU 0.24.0 was the surface until 0.25.0's ``events`` took its place in the merged floor;
``make_command_tool`` and ``run_command`` are now the version floor's job like every other capability
older than the current probe -- as ``events`` itself now is.
"""

from __future__ import annotations

import importlib
import inspect
from importlib.metadata import PackageNotFoundError, version
from typing import Optional

MINIMUM_AIMU = (0, 47, 0)

# The floor is 0.47.0, for `make_async_subagent_tool(build_agent=...)`, which `core/agents.py` builds every
# delegated and composed worker through: AIMU makes the client from the spec's model and generation parameters
# and hands it to Kokua's `build_worker`, which assembles the agent (its gate, inbox, tool groups, cap, and
# compaction), so none of those ride a spec key any more. The probe stays on `SemanticMemoryStore.close`, on
# the 0.28.0 reasoning: an older AIMU raises `TypeError` for the unknown argument while a conversation's agent is
# wired, which is loud. What the floor alone covers is builder mode's closed spec (a key Kokua stopped sending is
# refused rather than applied), pinned by behavior in `tests/test_aimu_compat.py`.
#
# Previously, from 0.46.0: the floor was 0.46.0, for `aimu.tools.approval.current_tool_call_id`, the id of the tool
# call an approval
# policy is being asked about, which AIMU's loops set around each policy call. Kokua records every approval
# decision under that id (`core/approval_log.py`) and replays it on the call's card, and the join is the call
# id or nothing: matching a decision to a call by name and arguments cannot tell two identical calls apart.
# The probe stays on `SemanticMemoryStore.close`, on the 0.28.0 reasoning: `core/interaction.py` imports the
# variable at module scope, so an older AIMU raises `ImportError` the moment the core is imported, which is
# loud. What the floor alone covers is AIMU actually *setting* it; a checkout exporting the variable and never
# setting it would record no decision, with a log warning per decision and nothing in the UI.
# `tests/test_aimu_compat.py` pins that by behavior through the async loop's real non-streaming dispatch, for a
# plain and a coroutine policy; the streaming path and the sync loop are the floor's alone.
#
# Previously, from 0.45.0: the floor was 0.45.0, for collections that grow while agents run.
# `make_collection_tools` accepts its `stores` and `descriptions` as callables read once per tool call, which
# is what lets a collection `add_document_collection` adds reach the tools a whole `documents` grant already
# holds, mid-run included (`toolsets/documents.py`'s `_build`). The probe stayed on
# `SemanticMemoryStore.close`, on the 0.28.0 reasoning: an older AIMU `dict()`s the callable and raises
# `TypeError` the moment a whole grant's tools are built, which is loud, and a probe slot buys the most on a
# capability that fails silently.
#
# Previously, from 0.44.0: the floor was 0.44.0, for model catalogs rather than for anything Kokua's code
# calls. 0.43.0 added Qwen 4 35B-A3B (`ollama:qwen4:35b-a3b`, `omlx:Qwen4-35B-A3B`) and mapped the portable
# `thinking` levels into each model's own effort vocabulary, which Qwen 4 needs because its chat template
# raises on `"medium"`. 0.44.0 retired shut-down cloud models and trimmed superseded local ones, among them
# `ollama:qwen3:32b`, the model Kokua's examples named for a bigger worker, so the examples moved to Qwen 4 in
# the same change.
#
# The probe stays where 0.42.0 put it, on the 0.28.0 reasoning: every one of these fails loudly on an older
# checkout. A catalog entry it lacks is an unknown-model `ValueError` when the client is built, and a level
# it does not map reaches Qwen 4's template on an OpenAI-compatible server, which raises on the turn. A
# membership check on `OllamaModel.__members__` for `QWEN_4_35B` could date a checkout, but a probe slot buys
# the most on a capability that fails silently, and neither does; the mapping itself
# (`effort_for_level`) is private, the 0.20.0 trap if gripped. The version floor covers both.
#
# Previously, from 0.42.1: the floor was 0.42.1, for a bug fix the probe cannot see. Kokua's embedding client builds on first use
# (`registry.context.LazyEmbeddingClient`), so a model that cannot be built fails when the passage index
# first asks the client what model it is. Before 0.42.1 that read sat inside the index's vectors open, so the
# failure was classified as an unopenable vector index: the search note the model reads said deleting the
# vectors would rebuild them (it would only throw away embeddings that can take hours to recompute), an
# `ImportError` from the client was taken for a missing chromadb and failed the search outright, and every
# retry opened a Chroma client to fail again. 0.42.1 reads the identity first and reports the model.
#
# The probe stayed where 0.42.0 put it. The fix lives in a private method and a private signature
# (`PassageIndex._record_embedder_failure`, `_open_collection`'s new argument), the internals a later
# refactor would rename and a probe gripping them would turn into a wall in front of a newer, working AIMU:
# the 0.20.0 trap. Nothing public changed, so a checkout claiming 0.42.1 without the fix passes the
# preflight and hands the model the old, misleading note, which is silent. The version floor is what
# covers it, and `tests/test_aimu_compat.py` pins the behavior, which a test may do and a preflight may not.
#
# Previously, from 0.42.0: the floor was 0.42.0, for `SemanticMemoryStore.close()`, which releases the store's share of its Chroma
# system. Chroma keeps one system per path, about seventeen native threads, and stops it only when the last
# client on it is closed. Before this release a store had no way to give its client back, so every
# `LiveState` that built the `memory` toolset left a reference that nothing released. The web front end
# builds one per connection and per reload, and `LiveState.close()` now closes the memory store alongside
# the document stores.
#
# The surface is `SemanticMemoryStore.close`, a plain name lookup, the eleventh time, resolved on the class
# through `_PROBE_CLASS` as `SessionStore.list_summaries` was. Neither the class nor its `MemoryStore` base
# had a `close` before 0.42.0, so the name alone dates a checkout. Left unprobed it is loud, but in the worst
# place: an older store raises `AttributeError` from `LiveState.close()` during teardown, after a turn or a
# connection has ended, where it would cut short releasing everything after it. Guarding the call with
# `getattr` instead would turn that back into the silent leak this release exists to end, so the probe
# moves the failure to startup, where it names the fix. What it leaves to the floor is the behavior
# behind the name: that close releases the client (so the system stops when it was the last one), that a
# second call does nothing, and that a closed store raises `RuntimeError` rather than reopening.
# `tests/test_aimu_compat.py` pins those. The same release makes in-memory stores private to each
# instance, which Kokua never uses, since its memory store is persistent. `make_collection_tools` is the
# floor's job now.
#
# Previously, from 0.41.0: the floor was 0.41.0, for document collections: `DocumentStore` gained a passage index
# (`index_path`, `embedding_client`, `search_passages`, `index_status`) and reads PDFs, and
# `aimu.tools.builtin.make_collection_tools` binds an agent's tools to several stores at once, which is
# what `toolsets/documents.py` hands out in place of `make_document_tools`.
#
# The surface was `make_collection_tools`, a plain name lookup, the tenth time: the factory is a new export,
# so its presence alone dates a checkout. Left unprobed it is loud, `toolsets/documents.py` importing it at
# module scope while the toolsets load, after this preflight, but naming a symbol rather than the fix. What
# it leaves to the floor is the behavior behind the name: that a store reads a PDF's text rather than
# listing the file unreadable, which raises nothing; that the index ranks passages and reports its
# `problems`; and that the factory takes the `descriptions` Kokua passes. `tests/test_aimu_compat.py` pins
# those. `aimu.tools.Denied`, which the unattended refusal returns, is older than this floor and needs
# nothing. `aimu.context.compaction.chain` is the floor's job now.
#
# Previously, from 0.40.0: the floor was 0.40.0, for the three capabilities that release carries and Kokua
# depends on: the `TOOL_REQUESTED` phase the web page draws a running tool call from, `aimu.tools.ToolResult` so
# `generate_image` can hand the model its image, and `aimu.context.compaction`, which a worker compacts with.
# The probe ran ahead of the release through all three, the floor holding at 0.39.0 so a sibling on AIMU main
# could start and `_PROBE_UNRELEASED` saying no release had them yet; with 0.40.0 published, the floor is that
# release and `_PROBE_UNRELEASED` is back to None, kept for the next probe that runs ahead.
#
# The surface was `aimu.context.compaction.chain`, from the module that bundles AIMU's compaction strategies
# and ready-made compactions. `compaction_for_window` builds a worker's compaction as
# `chain(mask(budget), trim(budget))`: old content masked in place with notes naming each message, whole
# messages dropped only if that is not enough. It replaced `ToolResult` below while both were only on AIMU's
# main branch, and the compaction module landed later in 0.40.0, so a checkout that has it has `ToolResult`
# and `TOOL_REQUESTED` too.
#
# The shape was a plain name lookup, the ninth time, on a module that did not exist before (the strategies
# lived in a single `aimu.context` module), so an older checkout fails the import itself and the preflight
# reports that. Left unprobed it is loud, `core/agents.py` importing it at module scope, but naming a module
# rather than the fix. What it leaves to the floor is the behavior behind the names: that `mask` replaces
# content in place in the documented order, and that every run with a compaction carries AIMU's
# `get_message` for the notes to name. `tests/test_aimu_compat.py` pins both by behavior. `ToolResult` became
# the floor's job then.
#
# Previously, on AIMU main before 0.40.0: the surface was `aimu.tools.ToolResult`, a tool's answer carrying
# images as well as text. `generate_image`
# returns one so the model can look at the image it just made instead of only knowing it was shown; without
# it a vision model reported that it could not see its own result. It ran ahead of the release, like
# `TOOL_REQUESTED` below, which it replaced: both were on AIMU's main branch for 0.40.0, and `ToolResult`
# landed later, so a sibling that had it had the phase too.
#
# The shape is a plain name lookup, the eighth time: the class is a new export, so its presence alone dates
# a checkout. Left unprobed it is loud, `toolsets/image.py` importing it at module scope while the toolsets
# load, after this preflight; but that names a symbol rather than the fix. What it leaves to the floor is the
# behavior behind the name: that both tool loops store the image blocks on every dispatch path, that a model
# without vision is sent the text alone, and that each provider adapter places the images where its format
# allows. `tests/test_aimu_compat.py` pins the loop half. `TOOL_REQUESTED` is the floor's job now.
#
# Previously, on AIMU main before 0.40.0: the surface was `StreamingContentType.TOOL_REQUESTED`, the phase a
# streamed agent loop yields for each tool call before it is approved or run. Kokua's web page draws a call from it while the tool works and
# fills that card in when the call's `TOOL_CALLING` result arrives with the same `id`; without it, a call
# that takes a minute (an image generation) shows nothing for that minute. It ran ahead of the release the
# way `make_page_tools` did below: it was on AIMU's main branch, the floor stayed at 0.39.0 so a sibling on
# main (still reporting 0.39.0) could start, and `_PROBE_UNRELEASED` named 0.40.0 until that shipped.
#
# The shape is a membership check, the fourth time (`SUBAGENT_SPEC_KEYS`'s `generate_kwargs` and
# `compaction`, `StreamingContentType`'s `CONTINUING`): the enum is far older than this floor, so only
# whether it carries the member dates a checkout. Left unprobed it is loud rather than silent,
# `channels/ui.py` reading the member by attribute on a turn's first chunk, but mid-turn and naming a
# symbol rather than the fix. What it leaves to the floor: that both drivers announce every call on every
# dispatch path, and that `TOOL_CALLING` carries the `id` pairing the two (without it a result draws a
# card of its own beside a pending one that never completes). `make_page_tools` is the floor's job now.
#
# Previously, from 0.39.0: the surface was `aimu.tools.builtin.make_page_tools`, which the `web` toolset
# builds beside AIMU's `builtin.web` group. It was the first probe to grip something newer than every published AIMU: until
# 0.39.0 shipped it was only on AIMU's main branch, the floor sat at 0.38.0 so a sibling on main (which
# still reported 0.38.0) could start, and `_PROBE_UNRELEASED` kept the message from recommending the
# PyPI install that had just failed. 0.39.0 is published now, so the floor is that release and
# `_PROBE_UNRELEASED` is back to None. The mechanism stays for the next probe that runs ahead of a release.
#
# The shape is a plain name lookup, the seventh time: the factory is a new export, so its presence
# alone dates a checkout. It also subsumed the probe it replaced: it landed after every 0.38.0 capability
# and after 0.36.0's `RunEvent.run_id`, so a sibling that has it has those too. Without the probe, an older
# AIMU fails at the first `web` build with an `AttributeError`, which is loud but names a symbol rather than
# the fix.
#
# 0.39.0 also carries a capability Kokua depends on silently, and it does not get the probe. `trim_messages`
# keeps the first message after the system messages (`keep_first`, default 1), which in a spawned worker is
# the task it was handed; `compaction_for_window` in `core/agents.py` calls it with no keyword, so before
# 0.39.0 a worker that compacted dropped its task first and kept answering a question it could no longer
# see. `keep_first` is a signature handle and landed after `make_page_tools`, which by the usual rule would
# move the probe. It stays because the window it would close does not exist for anyone the probe serves:
# AIMU's version string changes only in its release commit, so every sibling between the two features
# reports 0.38.0 and the floor refuses it. `tests/test_aimu_compat.py` pins the behavior. So does
# `ModelNotInstalledError`, which `core/turns.py` imports at module scope: an AIMU without it fails at
# import, which is loud, and 0.39.0 is also the release in which Ollama clients stopped downloading a
# missing model on construction, so the error is the only way a missing model reaches the user now.
#
# `RunEvent.run_id` (a signature check) is the floor's job now, in its turn; `tests/test_aimu_compat.py`
# pins it, since its failure is the silent kind.

# 0.38.0 raised the floor for two capabilities, neither with a handle, so the probe stayed where it was.
# `calculate` evaluates an allowlisted syntax tree instead of `eval()` with an empty builtins dict, which
# any expression could climb out of to reach `os`; the shipped `[assistant.tools]` policy leaves
# `compute.calculate` ungated on the premise that it runs no code of the model's, and only 0.38.0 makes
# that true. And the spawn tools put a note in front of a worker's result when its round cap ended it,
# which is how a delegating agent learns the work is partial. Both are silent when missing (an older
# `calculate` still answers sums, an older spawn still returns text), but the first is a function body and
# the second a private helper and a string: no name, parameter, or set member dates either one. By the
# rule for that case, the probe stays on `RunEvent.run_id` and this says what it leaves uncovered: a
# checkout claiming 0.38.0 without either change passes. `tests/test_aimu_compat.py` pins both behaviors.
#
# 0.37.0 raised the floor before that, also without moving the probe. The capability Kokua uses from it is the
# `"tool_approval"` member of `SUBAGENT_SPEC_KEYS`, the spec key `core/agents.py` writes so each worker's
# calls are judged by its own approval policy. That key set is closed, so an AIMU predating it raises
# `ValueError` naming the key when the spawn factory is called, which `wire_agent` reaches while building
# a conversation's agent: loud, and at the one moment it matters. By the reasoning recorded for 0.28.0's
# `"max_iterations"` key, the single probe slot stays on a capability that fails in silence, which is
# `RunEvent.run_id` below. `aimu.tools.ToolGroup` also arrived in 0.37.0, unused when the floor moved and
# now what residency rides (`core/build.py`'s `tool_groups_for`). It does not get the probe either, by the
# same reasoning: `core/build.py` imports it at module scope, so a checkout without it raises
# `ImportError` as soon as the core is imported, which is after this preflight and before any
# conversation exists. Loud, so it is the floor's job.

# The surface is `aimu.events.RunEvent`'s `run_id` field. 0.36.0 gave every run event the identity of
# the run that emitted it (`run_id`) and of the run that started that one (`parent_run_id`), and Kokua's
# record of what each model call was sent (`core/requests.py`) is keyed by it: calls pair with their
# responses by run, a sub-agent's rounds reach its card because its run id is its card's id, and the
# entry agent's rounds are told from a critic's by the run id the turn assigned. Left unprobed it is the
# silent-degradation case: an older AIMU's events carry no `run_id`, the sink raises on every event, AIMU
# logs and swallows each failure, and the turn completes with nothing recorded.
#
# The shape is a signature check, but on a dataclass rather than a function: a dataclass field is a
# constructor parameter, so `inspect.signature(RunEvent)` lists it, and the existing shape asks exactly
# the question with no new one taught to `require_aimu`. A name lookup could not: `RunEvent` predates this
# floor by many releases, so only whether it carries this field dates a checkout. The field landed in
# 0.36.0's last event commit, so passing it implies the rest of what Kokua reads off that release's
# events, which `tests/test_aimu_compat.py` pins directly because no single probe reaches them:
# `RequestPrepared.endpoint` and its JSON-safe payload, `ModelTurnFinished.stop_reason` / `tool_calls` /
# `thinking`, `RunFinished.ended_by` / `max_iterations`, the spawn tools passing `parent_run_id`, and
# `Runner.as_tool()` parenting the runs it starts.
#
# `aimu.agents.Inbox` (a name lookup) is the floor's job now, in its turn.
#
# Previously, from 0.34.0: the surface was `aimu.agents.Inbox`: AIMU renamed its mid-turn-message seam from `Steering` to `Inbox`,
# with no legacy path, and taught it which agent is opening each reader. `Inbox.reader(agent=...)` is
# called once per run, at its start, and `agent` is the run's own name, offered so a host can route a
# message to one run rather than to every run's drain; AIMU attaches no meaning to the string beyond
# passing it back. That is what lets a message typed mid-turn reach the turn it was meant for instead of
# every run a conversation happens to have in flight.
#
# The shape is a plain name lookup, the sixth time (`resolve_default_text_model`, `ModelRefusalError`,
# `SessionStore.list_summaries`, `builtin.get_web_content`, `aimu.skills.make_skill_update_tool`), and the
# first time a *rename* has given it an exact question to ask: a checkout predating 0.34.0 has `Steering`
# and no `Inbox`, where every earlier name lookup asked whether a new export had arrived beside an old
# one that kept working. A signature check on the `agent` parameter alone would not have done: that
# parameter sits on a protocol method, not a constructor, and checking it would still need the class to
# exist first, so the name lookup already asks the stronger question and the parameter check would add
# nothing a name lookup does not already cover.
#
# What this probe cannot see, and what the floor covers alone, is larger than usual here: whether the
# loop actually passes the `agent` argument on both surfaces (the entry agent's own runs and every
# spawned worker) and both drivers, whether the `INBOX` streaming phase is emitted where `STEERING` used
# to be, whether the spawn path honors the `"inbox"` spec key in place of `"steering"`, and whether
# 0.33.0's four host-boundary guards (the budget reset on a drained mailbox, a misbehaving host source
# caught rather than trusted, and the rest) survived the rename. None of those is a name, so no name
# lookup reaches them; they are the same one-level-down gap every demoted probe has left behind it.
#
# `aio.SkillAgent.run`'s `steering` parameter (a signature check) is the floor's job now, in its turn, and
# the parameter this probe grips today is spelled `inbox`.
_PROBE_MODULE = "aimu.memory"
_PROBE_CLASS: Optional[str] = "SemanticMemoryStore"
_PROBE_SYMBOL = "close"
_PROBE_PARAMETER: Optional[str] = None
_PROBE_MEMBER: Optional[str] = None
#: The first AIMU release that will carry the probed surface, when no published release does yet; None
#: once one does. Set, it replaces the "install the floor from PyPI" remedy, which cannot work.
_PROBE_UNRELEASED: Optional[str] = None


class AimuVersionError(RuntimeError):
    """The installed AIMU is too old for this Kokua. Carries the fix, for a front end to print."""


def _release(text: str) -> tuple[int, ...]:
    """The leading numeric release segment of a version string, so ``0.14.0.dev1`` reads as (0, 14, 0)."""
    parts: list[int] = []
    for piece in text.split("."):
        digits = ""
        for char in piece:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def _probe_name() -> str:
    """What the probe asks for, as a reader would look it up: the member when there is one, since a
    member's enum or set is older than the floor and naming that alone would say nothing."""
    return f"{_PROBE_SYMBOL}.{_PROBE_MEMBER}" if _PROBE_MEMBER is not None else _PROBE_SYMBOL


def _message(problem: str) -> str:
    floor = ".".join(str(n) for n in MINIMUM_AIMU)
    if _PROBE_UNRELEASED is not None:
        return (
            f"Kokua needs AIMU's {_probe_name()}, but {problem}. It is on AIMU's main branch and no AIMU "
            f"release contains it yet; {_PROBE_UNRELEASED} will be the first.\n"
            f"  Use the sibling checkout: confirm what it is on with git -C ../aimu log -1, pull AIMU main, "
            f"and run `uv sync --all-extras`. Installing AIMU from PyPI cannot supply it until "
            f"{_PROBE_UNRELEASED} is published."
        )
    return (
        f"Kokua needs AIMU {floor} or newer, but {problem}.\n"
        f"  Using the sibling checkout (the default here): confirm what it is actually on with "
        f"git -C ../aimu log -1, then check out or pull a branch that reaches {floor} (`main` moves "
        f"independently of this floor and is not guaranteed to have caught up), and run `uv sync "
        f"--all-extras`.\n"
        f"  Not developing AIMU? `uv sync --all-extras --no-sources` installs AIMU {floor} from PyPI "
        f"and ignores the sibling entirely."
    )


def require_aimu() -> None:
    """Raise :class:`AimuVersionError` if the installed AIMU predates what Kokua needs."""
    try:
        installed = version("aimu")
    except PackageNotFoundError:
        raise AimuVersionError(_message("AIMU is not installed")) from None

    if _release(installed) < MINIMUM_AIMU:
        raise AimuVersionError(_message(f"version {installed} is installed"))

    try:
        module = importlib.import_module(_PROBE_MODULE)
    except ImportError as e:
        raise AimuVersionError(_message(f"{_PROBE_MODULE} could not be imported ({e})")) from None
    where = getattr(module, "__file__", "an unknown path")
    # Most probes look `_PROBE_SYMBOL` up directly on the module. `list_summaries` sits one level
    # deeper, on `SessionStore`, so `_PROBE_CLASS` names that intermediate holder when the symbol lives
    # on a class rather than the module itself; every earlier probe leaves it unset and this runs exactly
    # as before, straight off the module.
    holder = module
    if _PROBE_CLASS is not None:
        holder = getattr(module, _PROBE_CLASS, None)
    probed = getattr(holder, _PROBE_SYMBOL, None) if holder is not None else None
    if probed is None:
        raise AimuVersionError(
            _message(
                f"the AIMU at {where} reports version {installed} but has no {_PROBE_SYMBOL}"
                + (", so it predates that release" if _PROBE_UNRELEASED is None else "")
            )
        )
    # `in` reads a frozenset directly and an enum class by name through `__members__`. The fallback is
    # the container itself, so the set shape is unchanged; the detour matters because `in` on an enum
    # compares *values*, and the capability here is a member's name.
    if _PROBE_MEMBER is not None and _PROBE_MEMBER not in getattr(probed, "__members__", probed):
        raise AimuVersionError(
            _message(
                f"the AIMU at {where} reports version {installed} but its {_PROBE_SYMBOL} has no "
                f"{_PROBE_MEMBER!r} entry" + (", so it predates that release" if _PROBE_UNRELEASED is None else "")
            )
        )
    if _PROBE_PARAMETER is None:
        return
    if _PROBE_PARAMETER not in inspect.signature(probed).parameters:
        raise AimuVersionError(
            _message(
                f"the AIMU at {where} reports version {installed} but its {_PROBE_SYMBOL} takes no "
                f"{_PROBE_PARAMETER!r} argument"
                + (", so it predates that release" if _PROBE_UNRELEASED is None else "")
            )
        )
