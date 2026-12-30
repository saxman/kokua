"""The tool-approval gate: what is gated, who may answer, and how the answer is routed."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses

import pytest

from aimu.aio.channels.base import Channel, ChannelMessage
from aimu.tools import Denied

from kokua.config import ConfigError
from kokua.config.schema import AgentConfig, AssistantConfig, ReviewerConfig
from kokua.core.agents import build_registry
from kokua.core.assistant import Assistant
from kokua.core.interaction import _WITHDRAWN, UNATTENDED_DENIAL
from tests.channels import AlertCapturingChannel, FakeChannel, _config, delegating_agents
from tests.fakes import _RequestsToolOnce
from tests.helpers import MockAsyncModelClient


async def test_assistant_wires_approval_policy(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    gate = assistant._agent.tool_approval
    assert gate.func == assistant._human.approve and gate.args == ("assistant",)


async def test_approve_allows_ungated_tool_without_prompting(tmp_path):
    channel = FakeChannel()
    assistant = await Assistant.create(
        _config(
            tmp_path,
            default_confirm=[
                "skills.add_skill_script",
                "profile.update_profile",
                "memory.edit_topic",
                "documents.add_document_collection",
                "documents.delete_document",
                "fs",
            ],
        ),
        channel,
        client=MockAsyncModelClient([]),
    )
    await assistant.start()
    assert await assistant._gate_for("assistant")("get_weather", {}) is True
    assert channel.sent == []  # no prompt for an ungated tool


async def _noop_prompt() -> None:
    """A prompt that sends nothing: these tests exercise the pending-request slot, not the channel."""


async def _noop_approval_prompt(prompt_id: int) -> None:
    """The same, shaped for an approval, whose prompt is told which call it is asking about."""


async def test_approve_gated_tool_waits_for_routed_answer(tmp_path):
    from kokua.channels.web import streaming_conversation

    channel = FakeChannel()
    assistant = await Assistant.create(
        _config(tmp_path, default_confirm=["skills.add_skill_script"]), channel, client=MockAsyncModelClient([])
    )
    await assistant.start()
    await assistant._agent.load_tool_group("skills")
    # Foreground: the calling turn's conversation is the one currently viewed.
    token = streaming_conversation.set(assistant._active_id)
    try:
        task = asyncio.create_task(assistant._gate_for("assistant")("add_skill_script", {"skill_name": "x"}))
        await asyncio.sleep(0)  # let the policy register the pending approval and prompt
        assert assistant._human.approval.pending
        assert channel.sent  # a prompt was sent to the user
        assistant._human.approval.resolve(True, conversation_id=assistant._active_id)
        assert await task is True
    finally:
        streaming_conversation.reset(token)


async def test_approve_backgrounded_waits_without_prompting(tmp_path):
    """A call whose turn is off screen waits for the user rather than being denied, and says so.

    A channel with no card surface (this one) prints the sentence instead, which is why the alert's
    text has to stand on its own.
    """
    from kokua.channels.web import streaming_conversation

    channel = FakeChannel()
    assistant = await Assistant.create(
        _config(tmp_path, default_confirm=["skills.add_skill_script"]), channel, client=MockAsyncModelClient([])
    )
    await assistant.start()
    await assistant._agent.load_tool_group("skills")
    # Background: the calling turn's conversation ("elsewhere") isn't the one being viewed.
    token = streaming_conversation.set("elsewhere")
    try:
        task = asyncio.create_task(assistant._gate_for("assistant")("add_skill_script", {}))
    finally:
        streaming_conversation.reset(token)
    try:
        async with asyncio.timeout(2.0):
            while not any("waiting" in s for s in channel.sent):
                await asyncio.sleep(0.001)
        assert not task.done()
        assert not assistant._human.approval.pending  # nothing is prompted where nobody is reading
        assert [s for s in channel.sent if "[approve]" in s] == []
        assert any("add_skill_script" in s and "waiting" in s for s in channel.sent)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_serve_loop_routes_message_to_pending_approval(tmp_path):
    class _OneMsg(Channel):
        name = "fake"

        async def receive(self):
            yield ChannelMessage(text="y", channel="fake")

        async def send(self, content, *, reply_to=None):
            pass

    assistant = await Assistant.create(_config(tmp_path), _OneMsg(), client=MockAsyncModelClient([]))
    asking = asyncio.create_task(
        assistant._human.approval.ask(_noop_approval_prompt, conversation_id=assistant._active_id)
    )
    await asyncio.sleep(0)  # let it register as pending before the loop reads the "y"

    await assistant._serve_channel()

    assert await asking is True
    assert assistant._tracker.get(assistant._active_id) is None  # the answer did not start a new turn


async def test_the_serve_loop_routes_an_id_tagged_reply_to_its_own_approval(tmp_path):
    """A click names its prompt, so it answers that call even when an older one is waiting, and a click on
    a prompt that closed meanwhile is consumed rather than read as a turn saying "y"."""

    class _Clicks(Channel):
        name = "fake"

        def __init__(self, ids):
            self._ids = ids

        async def receive(self):
            for prompt_id in self._ids:
                yield ChannelMessage(text="y", channel="fake", metadata={"approval": prompt_id})

        async def send(self, content, *, reply_to=None):
            pass

    asked: list[int] = []

    async def remember(prompt_id):
        asked.append(prompt_id)

    channel = _Clicks([])
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    older = asyncio.create_task(assistant._human.approval.ask(remember, conversation_id=assistant._active_id))
    newer = asyncio.create_task(assistant._human.approval.ask(remember, conversation_id=assistant._active_id))
    await asyncio.sleep(0)
    channel._ids = [asked[1], 999]  # the newer prompt, then one nothing is waiting on

    await assistant._serve_channel()

    assert await newer is True
    assert not older.done()
    assert assistant._tracker.get(assistant._active_id) is None  # neither click started a turn
    assistant._human.leave(assistant._active_id)
    assert await older is None


async def test_denied_gated_tool_does_not_run(tmp_path):
    from kokua.channels.web import streaming_conversation

    cfg = _config(tmp_path, default_confirm=["skills.add_skill_script"])
    client = _RequestsToolOnce("add_skill_script", {"skill_name": "disk", "filename": "u.py", "content": "print(1)\n"})
    assistant = await Assistant.create(cfg, FakeChannel(), client=client)
    await assistant.start()
    await assistant._agent.load_tool_group("skills")

    # The user denies the call at its prompt, which exercises the real dispatch path (the Agent's
    # tool-loop engine + approval gate) via a normal run.
    async def deny(name, arguments, *, agent=None, conversation_id=None, prompt_id=None):
        assistant._human.approval.resolve(False, prompt_id, conversation_id=conversation_id)

    assistant._ui.ask_approval = deny
    token = streaming_conversation.set(assistant._active_id)
    try:
        await asyncio.wait_for(assistant._agent.run("go"), timeout=5.0)
    finally:
        streaming_conversation.reset(token)

    denied = [m for m in client.messages if m.get("role") == "tool"]
    assert denied and denied[-1]["content"] == "Tool 'add_skill_script' was not approved."
    assert not (cfg.skills_dir / "disk" / "scripts" / "u.py").exists()


async def test_concurrent_gated_calls_each_get_their_own_answer(tmp_path):
    """Two concurrent gated approvals must not clobber each other's pending future.

    Both are asked at once, each under its own prompt id, so an answer to one can never land on the
    other, and neither waits behind the other's prompt.
    """
    from kokua.channels.web import streaming_conversation

    cfg = _config(tmp_path, agents=delegating_agents(), default_confirm=["compute.execute_python"])
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()

    prompts: list[str] = []
    order: list[str] = []

    async def fake_prompt(name, arguments, *, agent=None, conversation_id=None, prompt_id=None):
        prompts.append(name)
        # Yield first so the two gathered calls interleave, then answer this prompt by its own id.
        await asyncio.sleep(0)
        assistant._human.approval.resolve(True, prompt_id, conversation_id=assistant._active_id)

    assistant._ui.ask_approval = fake_prompt

    async def call(tag):
        result = await assistant._gate_for("assistant")("execute_python", {"code": tag})
        order.append(tag)
        return result

    # Foreground: both concurrent calls belong to the viewed conversation.
    token = streaming_conversation.set(assistant._active_id)
    try:
        results = await asyncio.wait_for(asyncio.gather(call("a"), call("b")), timeout=2.0)
    finally:
        streaming_conversation.reset(token)

    assert results == [True, True]
    assert prompts == ["compute.execute_python", "compute.execute_python"]  # both prompted
    assert set(order) == {"a", "b"}


async def test_background_turn_waits_until_its_conversation_is_shown(tmp_path):
    from kokua.channels.web import streaming_conversation

    cfg = _config(tmp_path, agents=delegating_agents(), default_confirm=["compute.execute_python"])
    assistant = await Assistant.create(cfg, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()
    viewed = assistant._active_id
    await assistant.new_conversation()  # _active_id now the new (background) conversation
    background = assistant._active_id
    await assistant.select_conversation(viewed)  # make `viewed` active again
    # A turn running in `background` is not the viewed conversation, so its call waits for it.
    token = streaming_conversation.set(background)
    try:
        task = asyncio.create_task(assistant._gate_for("assistant")("execute_python", {}))
    finally:
        streaming_conversation.reset(token)
    try:
        await asyncio.sleep(0.01)
        assert not task.done() and not assistant._human.approval.pending

        await assistant.select_conversation(background)
        await assistant._human.show_waiting(background)  # what a front end does once it has repainted
        async with asyncio.timeout(2.0):
            while not assistant._human.approval.pending:
                await asyncio.sleep(0.001)
        assert assistant._human.resolve_reply("y", "y") is True
        assert await asyncio.wait_for(task, timeout=2.0) is True
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_deleting_a_conversation_takes_its_cards_down_and_the_gate_forgets_it(tmp_path):
    """A deleted conversation is never shown again, so nothing else would retire a card pointing at it,
    and the gate's per-conversation bookkeeping for it would outlive it."""
    from kokua.channels.web import streaming_conversation

    cfg = _config(tmp_path, agents=delegating_agents(), default_confirm=["compute.execute_python"])
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(cfg, channel, client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()
    doomed = assistant._active_id
    await assistant.new_conversation()
    token = streaming_conversation.set(doomed)
    try:
        task = asyncio.create_task(assistant._gate_for("assistant")("execute_python", {}))
    finally:
        streaming_conversation.reset(token)

    def cards() -> list[str]:
        return [group for _, conversation, _, group in channel.alerts if conversation == doomed]

    try:
        async with asyncio.timeout(2.0):
            while not cards():
                await asyncio.sleep(0.001)
        (card,) = cards()

        await assistant.delete_conversation(doomed)

        assert card in channel.retired_groups
        gate = assistant._human
        for state in (gate._alert_groups, gate._shows, gate._left_at, gate._shown_events):
            assert doomed not in state
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_deleting_a_conversation_ends_a_displaced_turn_waiting_on_a_gated_call(tmp_path):
    """The older of two turns on one conversation holds its slot while its call waits, and the delete
    waits on that slot. Cancelling only the newer turn (the one the tracker's entry names) left the
    delete waiting on a question the leave had just taken down, which wedged the web page's controls."""
    from tests.fakes import _StreamsToolRequestOnce

    client = _StreamsToolRequestOnce("update_config", {"section": "planning", "key": "plan_review", "value": "true"})
    assistant = await Assistant.create(
        _config(tmp_path, default_confirm=["config.update_config"]), FakeChannel(), client=client
    )
    await assistant.start()
    conversation = assistant._active_id
    assistant._submit_turn(ChannelMessage(text="turn planning review on", channel="fake"), conversation)
    older = assistant._tracker.get(conversation).handle
    async with asyncio.timeout(2.0):
        while not assistant._human.approval.pending:
            await asyncio.sleep(0.001)
    assistant._submit_turn(ChannelMessage(text="/plan something else", channel="fake"), conversation)
    newer = assistant._tracker.get(conversation).handle
    assert newer is not older

    await asyncio.wait_for(assistant.delete_conversation(conversation), timeout=2.0)

    assert older.done and newer.done
    assert not assistant._book.exists(conversation)


async def test_foreground_turn_prompts_for_approval(tmp_path):
    from kokua.channels.web import streaming_conversation

    cfg = _config(tmp_path, agents=delegating_agents(), default_confirm=["compute.execute_python"])
    channel = FakeChannel()
    assistant = await Assistant.create(cfg, channel, client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()
    viewed = assistant._active_id
    token = streaming_conversation.set(viewed)
    try:
        approve_task = asyncio.create_task(assistant._gate_for("assistant")("execute_python", {}))
        await asyncio.sleep(0.01)
        assert assistant._human.approval.pending
        assistant._human.approval.resolve(True, conversation_id=assistant._active_id)
        assert await approve_task is True
    finally:
        streaming_conversation.reset(token)


async def test_switching_away_takes_a_waiting_approval_back(tmp_path):
    cfg = _config(tmp_path)
    assistant = await Assistant.create(cfg, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient([]))
    asking = asyncio.create_task(
        assistant._human.approval.ask(_noop_approval_prompt, conversation_id=assistant._active_id)
    )
    await asyncio.sleep(0)
    await assistant.new_conversation()  # switching away
    assert await asking is None  # withdrawn, for its caller to wait and ask again, not denied


async def test_switch_away_withdraws_a_pending_decision(tmp_path):
    cfg = _config(tmp_path)
    assistant = await Assistant.create(cfg, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient([]))
    asking = asyncio.create_task(
        assistant._human.decision.ask(
            _noop_prompt, context="the plan", default=None, conversation_id=assistant._active_id
        )
    )
    await asyncio.sleep(0)
    await assistant.select_conversation(assistant._active_id)  # switching (even to the same id)
    assert await asking is _WITHDRAWN


# --- what a gate entry is allowed to name -------------------------------------------------------


async def test_the_shipped_gates_all_name_tools_that_exist(tmp_path):
    """The default tier's entries (the code default plus the profile and memory entries) have to pass the check that
    rejects a gate holding nothing back, or the default install would not start.

    Pinned as an exact resolved set, not just "it started", because the entries are a mix of forms and
    what a reader wants to know is which calls actually stop. `fs_write` is the bare one: it contributes
    both writers from one entry, which is the property that makes a writer added by a later AIMU gated
    on arrival, and a regression to naming its two tools would still start and still pass a
    smoke test."""
    config = _config(tmp_path)
    assert config.default_confirm == [
        *AssistantConfig().default_confirm,
        "profile.update_profile",
        "memory.edit_topic",
        "fs",
    ]
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    # Five of the entries name toolsets the shipped entry agent defers, so they resolve as it loads them.
    for toolset in ("skills", "mcp", "compute", "fs", "fs_write"):
        await assistant._agent.load_tool_group(toolset)
    assert assistant._human.policies.default.gated == {
        "add_skill_script",
        "add_mcp_server",
        "execute_python",
        "run_command",
        "write_file",
        "edit_file",
        "update_config",
        "read_file",
        "list_directory",
        "update_profile",
        "edit_topic",
    }
    # And the benign member of a toolset one of those entries names is deliberately not gated.
    assert "calculate" not in assistant._human.policies.default.gated


async def test_an_empty_gate_list_is_still_valid(tmp_path):
    """[] is the documented way to turn approval off, so it has to stay a legal value."""
    assistant = await Assistant.create(
        _config(tmp_path, default_confirm=[]), FakeChannel(), client=MockAsyncModelClient([])
    )
    await assistant.start()
    assert assistant._human.policies.default.gated == frozenset()


async def _gated(tmp_path, entries) -> frozenset:
    """The tool names ``entries`` resolves to on the delegating roster, whose workers build `compute`, `fs`,
    and `web` at startup, so an entry naming them resolves without a load."""
    assistant = await Assistant.create(
        _config(tmp_path, agents=delegating_agents(), default_confirm=entries),
        FakeChannel(),
        client=MockAsyncModelClient([]),
    )
    await assistant.start()
    return assistant._human.policies.default.gated


def _write_skill(config) -> None:
    """A one-script skill on disk, which registers a toolset named for the skill."""
    scripts = config.skills_dir / "weekly-digest" / "scripts"
    scripts.mkdir(parents=True)
    (scripts.parent / "SKILL.md").write_text(
        "---\nname: weekly-digest\ndescription: Digest the week.\n---\n\nDo the thing.\n", encoding="utf-8"
    )
    (scripts / "collect_notes.py").write_text("print('notes')\n", encoding="utf-8")


async def test_a_bare_toolset_gates_every_tool_it_provides(tmp_path):
    """The point of the prefix: a gate can name a capability, not one call into it. Note it gates
    `calculate` too, which the shipped default leaves ungated -- naming the capability is a broader
    statement than naming its two dangerous members, and that is the entry's whole meaning."""
    assert await _gated(tmp_path, ["compute"]) == {"calculate", "execute_python", "run_command"}


async def test_a_toolset_wildcard_means_exactly_what_the_bare_toolset_means(tmp_path):
    """`compute.*` exists because a reader may expect a glob to be required, not because it says
    anything the bare name does not."""
    assert await _gated(tmp_path, ["compute.*"]) == await _gated(tmp_path, ["compute"])


async def test_a_prefixed_tool_gates_only_that_tool(tmp_path):
    assert await _gated(tmp_path, ["compute.execute_python"]) == {"execute_python"}


async def test_a_bare_tool_name_fails_startup_and_names_the_prefix_to_write(tmp_path):
    """The migration error. A config written before the prefix was required stops at startup rather
    than resolving to something plausible, and the message is the edit to make."""
    with pytest.raises(ConfigError) as error:
        await _gated(tmp_path, ["execute_python"])
    message = str(error.value)
    assert "execute_python" in message
    assert "compute.execute_python" in message


async def test_a_bare_tool_offered_under_two_prefixes_names_both(tmp_path):
    """activate_skill belongs to the reserved namespace, and every skill toolset carries it too, so a
    bare entry for it has more than one prefixed form and the user is the one who picks."""
    config = _config(tmp_path, default_confirm=["activate_skill"])
    _write_skill(config)
    with pytest.raises(ConfigError) as error:
        assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
        await assistant.start()
    assert "core.activate_skill" in str(error.value)


async def test_a_misspelled_tool_under_a_real_toolset_suggests_the_real_one(tmp_path):
    with pytest.raises(ConfigError) as error:
        await _gated(tmp_path, ["compute.execute_pythn"])
    message = str(error.value)
    assert "compute.execute_pythn" in message
    assert "execute_python" in message  # the close match, offered so the fix does not need a hunt
    assert "add_mcp_server" in message  # and the reason a not-yet-connected MCP tool cannot be pre-gated


async def test_a_real_tool_under_the_wrong_toolset_points_at_the_right_one(tmp_path):
    """The likeliest new mistake: the tool is spelled correctly and filed under the wrong capability."""
    with pytest.raises(ConfigError) as error:
        await _gated(tmp_path, ["web.execute_python"])
    assert "compute.execute_python" in str(error.value)


async def test_an_unknown_toolset_is_named_with_a_close_match(tmp_path):
    with pytest.raises(ConfigError) as error:
        await _gated(tmp_path, ["computr.execute_python"])
    message = str(error.value)
    assert "computr" in message and "compute" in message


async def test_a_toolset_no_agent_declares_is_rejected(tmp_path):
    """github_backup is a real toolset the default config gives to nobody, so gating it holds back no
    call that can happen: the silent no-op this check exists to refuse."""
    with pytest.raises(ConfigError) as error:
        await _gated(tmp_path, ["github_backup"])
    assert "github_backup" in str(error.value)


async def test_a_toolset_that_provides_no_tools_is_rejected(tmp_path):
    """planning is declared by the entry agent and contributes a workflow rather than tools, so there
    is nothing under it for a gate to hold back."""
    with pytest.raises(ConfigError) as error:
        await _gated(tmp_path, ["planning"])
    assert "planning" in str(error.value)


@pytest.mark.parametrize("entry", ["compute.exec*", "comp*.execute_python", "*", "*.run_command"])
async def test_a_partial_glob_is_rejected(tmp_path, entry):
    """`*` is legal as the whole tool segment and nowhere else. A pattern quietly matching fewer tools
    than its author expected is the same failure the rest of this check exists to prevent."""
    with pytest.raises(ConfigError) as error:
        await _gated(tmp_path, [entry])
    assert entry in str(error.value)


async def test_an_entry_with_two_dots_is_rejected(tmp_path):
    with pytest.raises(ConfigError) as error:
        await _gated(tmp_path, ["compute.sub.execute_python"])
    assert "compute.sub.execute_python" in str(error.value)


async def test_every_unmatched_gate_is_named_not_only_the_first(tmp_path):
    """One restart per typo is the failure mode this avoids: a user fixing a list of four wants all the
    bad entries in the first error."""
    with pytest.raises(ConfigError) as error:
        await _gated(tmp_path, ["compute.execute_pythn", "totally_made_up_toolset"])
    message = str(error.value)
    assert "compute.execute_pythn" in message and "totally_made_up_toolset" in message


async def test_a_tool_only_a_worker_holds_is_gateable(tmp_path):
    """execute_python is one of the shipped gates and the entry agent does not hold it: it comes from
    [agents.coder]. A check over the entry agent's own tools alone would reject the default config."""
    assistant = await Assistant.create(
        _config(tmp_path, default_confirm=["compute.execute_python"]), FakeChannel(), client=MockAsyncModelClient([])
    )
    assert "execute_python" not in {fn.__name__ for fn in assistant._agent.tools}


async def test_the_delegation_tool_is_gateable(tmp_path):
    """spawn_subagent is attached to the entry agent after its toolsets are built, so no toolset owns
    it and the reserved `core` namespace is the only prefix it can have."""
    assert await _gated(tmp_path, ["core.spawn_subagent"]) == {"spawn_subagent"}


async def test_the_reserved_namespace_also_gates_the_loaders_when_something_is_deferred(tmp_path):
    config = _config(tmp_path, agents=delegating_agents(), default_confirm=["core"])
    _write_skill(config)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    # AIMU adds the two loaders to an agent with a deferred toolset, and they belong to no toolset either.
    assert assistant._human.policies.default.gated == {
        "spawn_subagent",
        "activate_skill",
        "available_tools",
        "load_tools",
    }
    assistant._state.close()


async def test_a_skill_script_is_gateable(tmp_path):
    """A skill script is an unsandboxed subprocess, so it is worth gating, and an AIMU SkillAgent
    attaches its script tools on first run rather than at startup. The vocabulary is therefore derived
    from the skills on disk, not read off the built agent."""
    config = _config(tmp_path, default_confirm=["weekly-digest.weekly_digest__collect_notes", "core.activate_skill"])
    _write_skill(config)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    assert assistant._human.policies.default.gated == {"weekly_digest__collect_notes", "activate_skill"}
    assistant._state.close()


async def test_a_bare_skill_gates_its_scripts_and_not_activate_skill(tmp_path):
    """Every skill's tool list carries activate_skill, so attributing it per skill would let one
    skill's gate stop every skill from being loaded. It belongs to `core`, and only there."""
    config = _config(tmp_path, default_confirm=["weekly-digest"])
    _write_skill(config)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    assert assistant._human.policies.default.gated == {"weekly_digest__collect_notes"}
    assistant._state.close()


async def test_the_conversation_gates_the_reference_suggests_all_resolve(tmp_path):
    """docs/reference/configuration.md offers these four by name as the ones worth adding, so a reader
    should be able to paste them. They are the entries most likely to go stale, since the toolset that
    provides them is not the one a reader would guess from the tool name."""
    entries = [
        "conversations.read_conversation",
        "conversations.search_conversations",
        "conversations.rename_conversation",
        "conversations.export_conversation",
    ]
    assert await _gated(tmp_path, entries) == {entry.split(".", 1)[1] for entry in entries}


async def test_the_confirm_tools_flag_is_checked_by_the_same_rule(tmp_path):
    """--confirm-tools writes the same field, so a typo there has to fail the same way rather than
    reaching the gate as a name nothing matches."""
    from kokua.cli import build_arg_parser, resolve_config

    config = resolve_config(build_arg_parser().parse_args(["--confirm-tools", "config.update_confg"]))
    with pytest.raises(ConfigError) as error:
        assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
        await assistant.start()
    assert "config.update_confg" in str(error.value) and "update_config" in str(error.value)


async def test_the_gate_cannot_run_before_startup_resolves_it(tmp_path):
    """A gate whose resolved set is missing must not read as "nothing is gated": that is precisely the
    silent no-op the startup check exists to prevent."""
    from kokua.core.interaction import HumanGate

    gate = HumanGate(
        None,
        active_id=lambda: "a",
        is_proactive=lambda: False,
        turn_conversation=lambda: "a",
    )
    with pytest.raises(RuntimeError, match="before startup resolved"):
        await gate.approve("assistant", "execute_python", {})


async def test_background_waiting_calls_raise_one_alert_each(tmp_path):
    """A call waiting off screen is silent from the user's side: it is on a transcript they are not
    reading. The card is what tells them a turn is waiting on them, and each call has its own, so
    neither supersedes the other; opening the conversation takes both down."""
    from kokua.channels.web import streaming_conversation

    cfg = _config(
        tmp_path,
        agents=delegating_agents(),
        default_confirm=["compute.execute_python", "documents", "memory.edit_topic", "fs"],
    )
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(cfg, channel, client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()
    viewed = assistant._active_id
    await assistant.new_conversation()
    background = assistant._active_id
    await assistant.select_conversation(viewed)

    token = streaming_conversation.set(background)
    try:
        first = asyncio.create_task(assistant._gate_for("assistant")("execute_python", {}))
        second = asyncio.create_task(assistant._gate_for("assistant")("execute_python", {}))
    finally:
        streaming_conversation.reset(token)
    try:
        async with asyncio.timeout(2.0):
            while len(channel.alerts) < 2:
                await asyncio.sleep(0.001)
        assert not first.done() and not second.done()
        (text, conversation_id, url, _) = channel.alerts[-1]
        assert "execute_python" in text and url is None
        # Named in words as well as by id, since a channel with no card surface prints only the text.
        assert repr(assistant._conversation_title(background)) in text
        assert conversation_id == background
        groups = [group for _, _, _, group in channel.alerts]
        assert len(set(groups)) == 2  # one card per call

        await assistant.select_conversation(background)
        await assistant._human.show_waiting(background)
        assert set(groups) <= set(channel.retired_groups)
        async with asyncio.timeout(2.0):
            while assistant._human.approval.count < 2:
                await asyncio.sleep(0.001)
    finally:
        for task in (first, second):
            task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


async def test_proactive_auto_deny_stays_silent(tmp_path):
    """A scheduled firing denies without a card: the run has its own report at the end, and a task
    that calls a gated tool every firing would otherwise raise one every firing."""
    from kokua.channels.web import proactive_turn

    cfg = _config(
        tmp_path,
        agents=delegating_agents(),
        default_confirm=["compute.execute_python", "documents", "memory.edit_topic", "fs"],
    )
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(cfg, channel, client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()
    token = proactive_turn.set(True)
    try:
        assert await assistant._gate_for("assistant")("execute_python", {}) == Denied(UNATTENDED_DENIAL)
    finally:
        proactive_turn.reset(token)
    assert channel.alerts == []


async def test_assistant_wires_the_auto_approval_gate(tmp_path):
    """Startup resolves `[security.auto_approval]` onto the gate, which is what makes it reachable.

    Asserted here beside `test_assistant_wires_approval_policy` for the reason that one exists: every
    other test of the review layer either assigns `HumanGate.auto_approval` by hand or reaches the
    resolver through a helper, so the line in `start` that connects the two is the kind of thing a
    refactor drops with the suite still green and no symptom but a feature that never runs.

    A review entry is itself a gate, so the tool the reviewer may be asked about is in the policy's
    ``review`` half and nowhere else.
    """
    cfg = _config(
        tmp_path,
        agents=delegating_agents(),
        auto_approval_enabled=True,
        auto_approval_reviewers=["approval"],
        default_confirm=["compute.execute_python"],
        default_review=["compute.run_command"],
        reviewers={"approval": ReviewerConfig(model="ollama:qwen3:8b", system_message="judge it")},
    )
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()

    auto = assistant._human.auto_approval
    assert auto is not None
    assert auto.toolset_of["run_command"] == "compute"
    assert assistant._human.policies.default.review == frozenset({"run_command"})


async def test_an_assistant_holds_no_gate_when_the_feature_is_off(tmp_path):
    """The shipped default: a started assistant gates tools and reviews none of them."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()

    assert assistant._human.policies is not None
    assert assistant._human.auto_approval is None


# --- Resolving one approval policy per agent -------------------------------------------------------

from kokua.core.approval import DEFAULT_POLICY, resolve_approval_policies  # noqa: E402


async def _wired(tmp_path, **overrides):
    """A real wired assistant on the delegating roster, so ``tools_by_toolset`` holds the tool names its
    workers' toolsets build at startup."""
    overrides.setdefault("agents", delegating_agents())
    config = _config(tmp_path, default_confirm=["fs_write"], default_review=[], **overrides)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    return config, assistant._state, assistant._agent


def _declaring(config: AssistantConfig, **pairs) -> AssistantConfig:
    """``config`` with ``{agent: (confirm, review)}`` declared on those agents."""
    agents = dict(config.agents)
    for name, (confirm, review) in pairs.items():
        agents[name] = dataclasses.replace(agents[name], confirm=confirm, review=review)
    return dataclasses.replace(config, agents=agents)


async def test_default_tier_resolves_against_every_built_tool(tmp_path):
    config, state, entry = await _wired(tmp_path)
    config = dataclasses.replace(config, default_review=["compute.run_command"])
    policies = resolve_approval_policies(config, state, entry)
    assert DEFAULT_POLICY == "[assistant.tools]"
    assert policies.default.source == DEFAULT_POLICY
    assert policies.default.confirm == {"write_file", "edit_file"}
    assert policies.default.review == {"run_command"}
    assert policies.default.gated == {"write_file", "edit_file", "run_command"}


async def test_an_agent_without_a_pair_shares_the_default_under_its_own_name(tmp_path):
    config, state, entry = await _wired(tmp_path)
    policies = resolve_approval_policies(config, state, entry)
    researcher = policies.for_agent("researcher")
    assert researcher.confirm == policies.default.confirm
    assert researcher.agent == "researcher"
    assert researcher.source == DEFAULT_POLICY


async def test_a_declared_pair_replaces_the_default_whole(tmp_path):
    config, state, entry = await _wired(tmp_path)
    config = _declaring(config, coder=(["compute.run_command"], []))
    coder = resolve_approval_policies(config, state, entry).for_agent("coder")
    assert coder.source == "[agents.coder.tools]"
    assert coder.confirm == {"run_command"}
    assert coder.review == frozenset()


async def test_an_unknown_name_gets_the_default_relabelled(tmp_path):
    config, state, entry = await _wired(tmp_path)
    policies = resolve_approval_policies(config, state, entry)
    composed = policies.for_agent("composed:quote-checker")
    assert composed.agent == "composed:quote-checker"
    assert composed.gated == policies.default.gated


async def test_a_declared_entry_must_name_a_toolset_the_agent_can_reach(tmp_path):
    config, state, entry = await _wired(tmp_path)
    config = _declaring(config, researcher=(["compute.run_command"], []))
    with pytest.raises(
        ConfigError,
        match=r"\[agents\.researcher\.tools\]\.confirm names 'compute\.run_command', "
        r"but researcher cannot reach the 'compute' toolset: it is not in \[agents\.researcher\.tools\]\.available\.",
    ):
        resolve_approval_policies(config, state, entry)


async def test_a_declared_entry_matching_no_tool_is_a_startup_error(tmp_path):
    config, state, entry = await _wired(tmp_path)
    assert "compute" in config.agents["coder"].available
    config = _declaring(config, coder=(["compute.run_comand"], []))
    with pytest.raises(ConfigError) as error:
        resolve_approval_policies(config, state, entry)
    message = str(error.value)
    assert "[agents.coder.tools].confirm has 1 entry that would gate nothing" in message
    assert "compute.run_comand" in message and "run_command" in message
    assert "cannot reach" not in message


async def test_a_declared_review_entry_must_name_a_toolset_the_agent_can_reach(tmp_path):
    config, state, entry = await _wired(tmp_path)
    config = _declaring(config, researcher=([], ["compute.run_command"]))
    with pytest.raises(
        ConfigError,
        match=r"\[agents\.researcher\.tools\]\.review names 'compute\.run_command', "
        r"but researcher cannot reach the 'compute' toolset",
    ):
        resolve_approval_policies(config, state, entry)


async def test_a_declared_review_entry_resolves_into_that_agents_review_set(tmp_path):
    config, state, entry = await _wired(tmp_path)
    config = _declaring(config, coder=(["compute.execute_python"], ["compute.run_command"]))
    coder = resolve_approval_policies(config, state, entry).for_agent("coder")
    assert coder.review == {"run_command"}
    assert coder.confirm == {"execute_python"}


async def test_confirm_and_review_overlapping_is_a_startup_error(tmp_path):
    config, state, entry = await _wired(tmp_path)
    config = dataclasses.replace(config, default_confirm=["compute"], default_review=["compute.run_command"])
    with pytest.raises(ConfigError, match=r"\[assistant\.tools\] gates run_command in both confirm and review"):
        resolve_approval_policies(config, state, entry)


async def test_a_declared_pair_overlapping_names_its_own_table(tmp_path):
    config, state, entry = await _wired(tmp_path)
    config = _declaring(config, coder=(["compute"], ["compute.run_command"]))
    with pytest.raises(ConfigError, match=r"\[agents\.coder\.tools\] gates run_command in both"):
        resolve_approval_policies(config, state, entry)


async def test_the_confirm_tools_flag_overlapping_the_files_review_fails(tmp_path):
    """``--confirm-tools`` replaces ``default_confirm`` but not the file's review list, so naming one
    tool in both is caught here rather than silently picking a winner."""
    import re
    from importlib.resources import files

    from kokua.cli import build_arg_parser, resolve_config

    text = files("kokua").joinpath("config.example.toml").read_text()
    text = re.sub(r"^review = \[.*?\]", 'review = ["compute.run_command"]', text, count=1, flags=re.M | re.S)
    path = tmp_path / "config.toml"
    path.write_text(text)
    args = build_arg_parser().parse_args(["--config", str(path), "--confirm-tools", "compute.run_command"])
    flagged = resolve_config(args)
    assert flagged.default_confirm == ["compute.run_command"]
    assert flagged.default_review == ["compute.run_command"]

    _, state, entry = await _wired(tmp_path)
    with pytest.raises(ConfigError, match="in both confirm and review"):
        resolve_approval_policies(flagged, state, entry)


async def test_the_shipped_example_resolves_to_todays_gate(tmp_path):
    import shutil
    from importlib.resources import files

    from kokua.config.file import load
    from tests.helpers import core_table

    path = tmp_path / "config.toml"
    shutil.copyfile(str(files("kokua").joinpath("config.example.toml")), path)
    loaded = load(str(path), table=core_table())
    # A scaffolded config writes its lock list out in full, so the default list's entry alone would
    # leave [assistant.tools] writable by update_config.
    assert "assistant.tools.*" in loaded["locked_config_keys"]
    config = _config(tmp_path, default_confirm=loaded["default_confirm"], default_review=loaded["default_review"])
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()

    # `skills`, `mcp`, `documents`, `lifecycle`, `compute`, and `fs_write` are deferred by the shipped entry
    # agent, and no other agent builds them, so the entries naming their tools wait for the build instead of
    # resolving at startup.
    at_startup = assistant._human.policies.default
    assert at_startup.confirm == {"update_config", "update_profile", "edit_topic"}
    assert at_startup.review == frozenset()
    assert at_startup.pending_confirm == {
        "skills.add_skill_script",
        "mcp.add_mcp_server",
        "documents.save_document",
        "documents.edit_document",
        "documents.delete_document",
        "documents.add_document_collection",
        "lifecycle",
        "fs",
    }
    assert at_startup.pending_review == {"compute.run_command", "compute.execute_python", "fs_write"}
    assert at_startup.gated == {"update_config", "update_profile", "edit_topic"}

    for toolset in ("skills", "mcp", "documents", "lifecycle", "compute", "fs", "fs_write"):
        await assistant._agent.load_tool_group(toolset)

    # The old six-entry gate plus the two document writes, which reach folders the user keeps outside
    # Kokua: neither the split nor residency changed which calls are held, only when an entry resolves.
    after_load = assistant._human.policies.default
    assert after_load.pending_confirm == frozenset()
    # A pending confirm entry must land in confirm, not review: review is the half a model can approve.
    assert after_load.confirm == {
        "add_skill_script",
        "add_mcp_server",
        "update_config",
        "read_file",
        "list_directory",
        "update_profile",
        "edit_topic",
        "save_document",
        "edit_document",
        "delete_document",
        "add_document_collection",
        "reload",
        "restart",
    }
    assert after_load.review == {"execute_python", "run_command", "write_file", "edit_file"}
    assert after_load.gated == {
        "add_skill_script",
        "add_mcp_server",
        "execute_python",
        "run_command",
        "write_file",
        "edit_file",
        "update_config",
        "read_file",
        "list_directory",
        "update_profile",
        "edit_topic",
        "save_document",
        "edit_document",
        "delete_document",
        "add_document_collection",
        "reload",
        "restart",
    }
    assistant._state.close()


async def test_the_reserved_namespace_has_no_loaders_without_a_deferred_toolset(tmp_path):
    agents = {
        "assistant": AgentConfig(available=["time", "weekly-digest"], delegates_to=["helper"]),
        "helper": AgentConfig(description="Helps.", available=["time"]),
    }
    config = _config(tmp_path, agents=agents, default_confirm=["core"])
    _write_skill(config)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    assert assistant._human.policies.default.gated == {"spawn_subagent", "activate_skill"}
    assistant._state.close()


# A skill on the entry agent is never deferred: its SkillAgent advertises every skill, and wiring holds
# skill names back before the residency split. So a gate naming one must resolve at startup, not wait
# for a build that never comes while the skill's scripts run ungated.


def _skill_tool_names(assistant) -> set[str]:
    names = set(assistant._state.skill_manager.skills["weekly-digest"].script_tool_names())
    assert names, "the skill must provide a tool for the gate to hold back"
    return names


def _with_skill_on_entry_agent(config: AssistantConfig) -> AssistantConfig:
    entry = config.agents["assistant"]
    assert entry.resident is not None, "the shipped entry agent declares resident, which is what exposes this"
    config.agents["assistant"] = dataclasses.replace(entry, available=[*entry.available, "weekly-digest"])
    _write_skill(config)
    return config


async def test_a_gate_on_an_entry_agent_skill_resolves_at_startup_with_resident_declared(tmp_path):
    config = _with_skill_on_entry_agent(_config(tmp_path, default_confirm=["weekly-digest"]))
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        policy = assistant._human.policies.default
        assert policy.pending_confirm == frozenset()
        assert _skill_tool_names(assistant) <= policy.confirm
    finally:
        assistant._state.close()


async def test_a_skill_alone_outside_resident_earns_no_loaders(tmp_path):
    """An entry agent whose only non-resident name is a skill defers nothing, so it holds no loaders and
    a bare `core` gates exactly what it did before residency."""
    agents = {
        "assistant": AgentConfig(available=["time", "weekly-digest"], resident=["time"], delegates_to=["helper"]),
        "helper": AgentConfig(description="Helps.", available=["time"]),
    }
    config = _config(tmp_path, agents=agents, default_confirm=["core"])
    _write_skill(config)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        assert "load_tools" not in {fn.__name__ for fn in assistant._agent._effective_tools(None)}
        assert assistant._human.policies.default.gated == {"spawn_subagent", "activate_skill"}
    finally:
        assistant._state.close()


# A worker deferring a skill must not re-park a gate on that skill when the entry agent's SkillAgent
# already holds it: those tools exist from the first turn, whoever else could load them later.


def _worker_defers_skill(config: AssistantConfig) -> AssistantConfig:
    worker = config.agents["researcher"]
    config.agents["researcher"] = dataclasses.replace(
        worker, available=[*worker.available, "weekly-digest"], resident=list(worker.available)
    )
    return config


@pytest.mark.parametrize("entry_names_skill", [False, True], ids=["entry-does-not-name", "entry-names"])
async def test_a_worker_deferring_a_skill_the_entry_agent_holds_does_not_park_its_gate(tmp_path, entry_names_skill):
    config = _worker_defers_skill(_config(tmp_path, agents=delegating_agents(), default_confirm=["weekly-digest"]))
    if entry_names_skill:
        entry = config.agents["assistant"]
        config.agents["assistant"] = dataclasses.replace(entry, available=[*entry.available, "weekly-digest"])
    _write_skill(config)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        assert "weekly-digest" in {skill.name for skill in assistant._state.skill_manager.skills.values()}
        policy = assistant._human.policies.default
        assert policy.pending_confirm == frozenset()
        assert _skill_tool_names(assistant) <= policy.confirm
    finally:
        assistant._state.close()


async def test_approval_entries_resolve_against_the_expansion(tmp_path):
    """An "all" worker reaches every toolset it could load, so its own entry on a deferred one is
    pending rather than refused as out of reach, and resolves when the worker builds it."""
    from kokua.config.schema import ALL_TOOLSETS
    from kokua.registry.context import ToolsetContext
    from kokua.registry.registry import build_tools

    agents = {
        "assistant": AgentConfig(available=["time"], delegates_to=["explorer"]),
        "explorer": AgentConfig(
            description="Explores.",
            available=ALL_TOOLSETS,
            resident=["time"],
            confirm=["compute.run_command"],
            review=[],
        ),
    }
    config = _config(tmp_path, agents=agents, default_confirm=[], default_review=[])
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        state = assistant._state
        assert assistant._human.policies.by_agent["explorer"].pending_confirm == {"compute.run_command"}
        build_tools([state.registry["compute"]], ToolsetContext(state=state, agent=None, agent_name="explorer"))
        explorer = assistant._human.policies.by_agent["explorer"]
        assert explorer.pending_confirm == frozenset()
        assert explorer.confirm == {"run_command"}
    finally:
        assistant._state.close()


async def test_a_workers_own_pair_on_a_skill_it_defers_waits_for_its_build(tmp_path):
    """Nothing holds the skill at startup here (the entry agent neither names it nor authors skills), so
    the worker's own entry waits, and resolves when the worker's build of the skill reports its tools."""
    from kokua.registry.context import ToolsetContext
    from kokua.registry.registry import build_tools

    agents = {
        "assistant": AgentConfig(available=["time"], delegates_to=["helper"]),
        "helper": AgentConfig(
            description="Helps.",
            available=["time", "weekly-digest"],
            resident=["time"],
            confirm=["weekly-digest"],
            review=[],
        ),
    }
    config = _config(tmp_path, agents=agents, default_confirm=[], default_review=[])
    _write_skill(config)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        state = assistant._state
        assert assistant._human.policies.by_agent["helper"].pending_confirm == {"weekly-digest"}
        build_tools([state.registry["weekly-digest"]], ToolsetContext(state=state, agent=None, agent_name="helper"))
        helper = assistant._human.policies.by_agent["helper"]
        assert helper.pending_confirm == frozenset()
        assert set(state.all_skills.skills["weekly-digest"].script_tool_names()) <= helper.confirm
    finally:
        assistant._state.close()


# --- every agent's calls are judged by its own policy -------------------------------------------------


async def test_a_worker_spec_carries_its_own_gate(tmp_path):
    from kokua.core.agents import build_agent_specs

    assistant = await Assistant.create(
        _config(tmp_path, agents=delegating_agents()), FakeChannel(), client=MockAsyncModelClient([])
    )
    specs = build_agent_specs(assistant._config, assistant._state, "assistant")
    gate = specs["coder"]["tool_approval"]
    assert gate.func == assistant._human.approve and gate.args == ("coder",)
    assert specs["researcher"]["tool_approval"].args == ("researcher",)
    assistant._state.close()


async def test_a_workers_declared_policy_decides_its_calls(tmp_path):
    """coder declares run_command and the file reads, while the default tier gates fs_write only."""
    from kokua.channels.web import streaming_conversation

    config = _declaring(_config(tmp_path, agents=delegating_agents()), coder=(["compute.run_command", "fs"], []))
    confirm = ["fs_write", "documents", "memory.edit_topic", "fs"]
    config = dataclasses.replace(config, default_confirm=confirm, default_review=[])
    channel = FakeChannel()
    assistant = await Assistant.create(config, channel, client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()

    # write_file is in the default tier but not in coder's own policy, so coder runs it unprompted.
    assert await assistant._human.approve("coder", "write_file", {}) is True
    assert channel.sent == []

    token = streaming_conversation.set(assistant._active_id)
    try:
        task = asyncio.create_task(assistant._human.approve("coder", "run_command", {"command": "ls"}))
        await asyncio.sleep(0.01)
        assert assistant._human.approval.pending
        assistant._human.approval.resolve(False, conversation_id=assistant._active_id)
        assert await task is False
        # The entry agent has the default tier, which does not gate run_command.
        assert await assistant._human.approve("assistant", "run_command", {}) is True
    finally:
        streaming_conversation.reset(token)
    assistant._state.close()


async def test_an_unattended_turn_denies_a_workers_gated_call(tmp_path):
    from kokua.channels.web import proactive_turn

    config = _declaring(_config(tmp_path, agents=delegating_agents()), coder=(["compute.run_command", "fs"], []))
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()
    token = proactive_turn.set(True)
    try:
        assert await assistant._human.approve("coder", "run_command", {}) == Denied(UNATTENDED_DENIAL)
    finally:
        proactive_turn.reset(token)
    assert channel.alerts == []
    assistant._state.close()


async def test_a_rebuilt_agent_keeps_its_gate(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path), FakeChannel(), client_factory=lambda cid: MockAsyncModelClient([])
    )
    await assistant.start()
    conversation = assistant._active_id
    first = assistant._registry.get(conversation)
    assistant._registry.drop_agent(conversation)
    rebuilt = assistant._registry.get(conversation)
    assert rebuilt is not first
    assert rebuilt.tool_approval.func == assistant._human.approve
    assert rebuilt.tool_approval.args == ("assistant",)
    assistant._state.close()


async def test_review_entries_prompt_when_auto_approval_is_off(tmp_path):
    """A review entry is a gate even with no reviewer to ask: the prompt the user would have got stays."""
    from kokua.channels.web import streaming_conversation

    config = _config(tmp_path, agents=delegating_agents(), default_confirm=[], default_review=["compute.run_command"])
    channel = FakeChannel()
    assistant = await Assistant.create(config, channel, client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()
    assert assistant._human.auto_approval is None
    token = streaming_conversation.set(assistant._active_id)
    try:
        task = asyncio.create_task(assistant._gate_for("assistant")("run_command", {"command": "ls"}))
        await asyncio.sleep(0.01)
        assert assistant._human.approval.pending
        assistant._human.approval.resolve(True, conversation_id=assistant._active_id)
        assert await task is True
    finally:
        streaming_conversation.reset(token)
    assistant._state.close()


async def test_the_entry_agents_pair_may_name_a_skills_script_tool(tmp_path):
    """The entry agent's SkillAgent holds every skill, so its pair resolves against their toolsets too."""
    from tests.core.test_skill_toolsets import write_skill

    config = _config(tmp_path, default_confirm=["fs_write"], default_review=[])
    write_skill(config, "citation-check", "Verify a claim.", script="print('checked')\n")
    config = _declaring(config, assistant=(["citation-check.citation_check__run"], []))
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        policy = resolve_approval_policies(config, assistant._state, assistant._agent).for_agent("assistant")
        assert policy.confirm == {"citation_check__run"}
    finally:
        assistant._state.close()


async def test_an_unattended_turn_runs_a_tool_the_workers_own_pair_does_not_gate(tmp_path):
    """The inverse of the denial above: the default tier gates fs_write, but coder declared only
    run_command, so coder's write goes through even when nobody is watching."""
    from kokua.channels.web import proactive_turn

    config = _declaring(_config(tmp_path, agents=delegating_agents()), coder=(["compute.run_command"], []))
    config = dataclasses.replace(config, default_confirm=["fs_write"], default_review=[])
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()
    token = proactive_turn.set(True)
    try:
        assert await assistant._human.approve("coder", "write_file", {}) is True
    finally:
        proactive_turn.reset(token)
    assistant._state.close()


async def test_get_task_runs_is_allowed_in_an_unattended_turn_under_the_shipped_gates(tmp_path):
    """A firing denies every gated call, so the history tool is only useful to it while no shipped
    `confirm` or `review` entry names `scheduling`. This pins that against a future gate change."""
    import shutil
    from importlib.resources import files

    from kokua.channels.web import proactive_turn
    from kokua.config.file import load
    from tests.helpers import core_table

    path = tmp_path / "config.toml"
    shutil.copyfile(str(files("kokua").joinpath("config.example.toml")), path)
    loaded = load(str(path), table=core_table())
    config = _config(tmp_path, default_confirm=loaded["default_confirm"], default_review=loaded["default_review"])
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    await assistant._agent.load_tool_group("scheduling")
    token = proactive_turn.set(True)
    try:
        assert await assistant._gate_for("assistant")("get_task_runs", {}) is True
    finally:
        proactive_turn.reset(token)
    assistant._state.close()


# Residency: an approval entry naming a toolset nobody has built yet waits, and resolves the moment a
# build produces its tools. These tests hand-build the state, because nothing defers at wiring yet.


def _deferred_setup(tmp_path, **config_overrides):
    from types import SimpleNamespace

    from kokua.config.schema import AgentConfig
    from kokua.core.approval import resolve_approval_policies
    from kokua.registry.context import LiveState

    agents = {"assistant": AgentConfig(available=["memory", "mcp", "compute"], resident=["memory"])}
    config_overrides = {"default_confirm": [], "default_review": [], **config_overrides}
    config = AssistantConfig(data_dir=tmp_path, agents=agents, entry_agent="assistant", **config_overrides)
    # A real registry: which toolsets wait for a build depends on provenance (an entry agent's skills never do).
    state = LiveState(config=config, registry=build_registry(config))
    state.tools_by_toolset = {"memory": {"remember"}}
    policies = resolve_approval_policies(config, state, SimpleNamespace(tools=[]))
    return config, state, policies


def test_an_entry_for_a_deferred_toolset_is_pending_at_startup(tmp_path):
    _, _, policies = _deferred_setup(tmp_path, default_confirm=["mcp.add_mcp_server"])
    assert "mcp.add_mcp_server" in policies.default.pending_confirm
    assert "add_mcp_server" not in policies.default.gated


def test_building_the_toolset_resolves_its_pending_entries(tmp_path):
    _, _, policies = _deferred_setup(tmp_path, default_confirm=["mcp.add_mcp_server"])
    updated = policies.with_built("mcp", frozenset({"add_mcp_server", "remove_mcp_server"}))
    assert "add_mcp_server" in updated.default.confirm
    assert "remove_mcp_server" not in updated.default.confirm
    assert updated.default.pending_confirm == frozenset()
    assert policies.default.pending_confirm  # the original object is unchanged
    assert "add_mcp_server" not in policies.default.confirm


def test_a_bare_toolset_entry_resolves_to_every_built_tool(tmp_path):
    _, _, policies = _deferred_setup(tmp_path, default_review=["compute"])
    updated = policies.with_built("compute", frozenset({"calculate", "run_command"}))
    assert updated.default.review >= {"calculate", "run_command"}
    assert updated.default.pending_review == frozenset()


def test_building_one_toolset_leaves_another_toolsets_entries_pending(tmp_path):
    _, _, policies = _deferred_setup(tmp_path, default_confirm=["mcp.add_mcp_server", "compute.run_command"])
    updated = policies.with_built("mcp", frozenset({"add_mcp_server"}))
    assert updated.default.pending_confirm == frozenset({"compute.run_command"})


def test_a_declared_pair_waits_on_its_own_agents_deferred_toolsets(tmp_path):
    from types import SimpleNamespace

    from kokua.config.schema import AgentConfig
    from kokua.core.approval import resolve_approval_policies
    from kokua.registry.context import LiveState

    agents = {
        "assistant": AgentConfig(
            available=["memory", "mcp"], resident=["memory"], confirm=["mcp.add_mcp_server"], review=[]
        )
    }
    config = AssistantConfig(
        data_dir=tmp_path, agents=agents, entry_agent="assistant", default_confirm=[], default_review=[]
    )
    # A real registry: which toolsets wait for a build depends on provenance (an entry agent's skills never do).
    state = LiveState(config=config, registry=build_registry(config))
    state.tools_by_toolset = {"memory": {"remember"}}
    policies = resolve_approval_policies(config, state, SimpleNamespace(tools=[]))
    assert policies.by_agent["assistant"].pending_confirm == frozenset({"mcp.add_mcp_server"})
    updated = policies.with_built("mcp", frozenset({"add_mcp_server"}))
    assert updated.by_agent["assistant"].confirm == frozenset({"add_mcp_server"})


def test_a_misnamed_tool_entry_refuses_the_build(tmp_path):
    _, _, policies = _deferred_setup(tmp_path, default_confirm=["mcp.add_mcp_servr"])
    with pytest.raises(
        ConfigError,
        match=r"\[assistant\.tools\]\.confirm names 'mcp\.add_mcp_servr', but the 'mcp' toolset, now built, "
        r"provides no such tool",
    ):
        policies.with_built("mcp", frozenset({"add_mcp_server"}))


def test_a_built_tool_in_both_halves_is_refused(tmp_path):
    """The backstop for an overlap no entry's text reveals: a review already holding the tool's name
    through another toolset, while the confirm entry naming it waits on ``mcp``."""
    import dataclasses

    _, _, policies = _deferred_setup(tmp_path, default_confirm=["mcp.add_mcp_server"])
    default = dataclasses.replace(policies.default, review=frozenset({"add_mcp_server"}))
    policies = dataclasses.replace(policies, default=default)
    with pytest.raises(ConfigError, match="in both confirm and review"):
        policies.with_built("mcp", frozenset({"add_mcp_server"}))


@pytest.mark.parametrize(
    ("confirm", "review"),
    [
        ("mcp.add_mcp_server", "mcp"),
        ("mcp.add_mcp_server", "mcp.*"),
        ("mcp", "mcp.add_mcp_server"),
        ("mcp.add_mcp_server", "mcp.add_mcp_server"),
    ],
)
def test_pending_entries_certain_to_overlap_fail_startup(tmp_path, confirm, review):
    """Decidable from the text alone: if the named tool exists, both halves hold it; if not, the tool
    entry is dead and the build fails anyway. Either way waiting for the build only refuses every load."""
    with pytest.raises(ConfigError, match=r"\[assistant\.tools\] gates mcp\.add_mcp_server in both confirm and review"):
        _deferred_setup(tmp_path, default_confirm=[confirm], default_review=[review])


def test_whole_toolset_entries_pending_in_both_halves_fail_startup(tmp_path):
    with pytest.raises(ConfigError, match=r"gates mcp in both confirm and review"):
        _deferred_setup(tmp_path, default_confirm=["mcp"], default_review=["mcp.*"])


def test_a_declared_pairs_pending_overlap_fails_startup_naming_its_table(tmp_path):
    from types import SimpleNamespace

    from kokua.config.schema import AgentConfig
    from kokua.core.approval import resolve_approval_policies
    from kokua.registry.context import LiveState

    agents = {
        "assistant": AgentConfig(
            available=["memory", "mcp"], resident=["memory"], confirm=["mcp"], review=["mcp.add_mcp_server"]
        )
    }
    config = AssistantConfig(
        data_dir=tmp_path, agents=agents, entry_agent="assistant", default_confirm=[], default_review=[]
    )
    state = LiveState(config=config, registry=build_registry(config))
    state.tools_by_toolset = {"memory": {"remember"}}
    with pytest.raises(ConfigError, match=r"\[agents\.assistant\.tools\] gates mcp\.add_mcp_server in both"):
        resolve_approval_policies(config, state, SimpleNamespace(tools=[]))


@pytest.mark.parametrize(
    ("confirm", "review"),
    [("mcp.add_mcp_server", "mcp.remove_mcp_server"), ("mcp.add_mcp_server", "compute"), ("mcp", "compute.*")],
)
def test_pending_entries_that_may_not_overlap_still_start(tmp_path, confirm, review):
    _, _, policies = _deferred_setup(tmp_path, default_confirm=[confirm], default_review=[review])
    assert policies.default.pending_confirm == frozenset({confirm})


@pytest.mark.parametrize("entry", ["mcp", "mcp.*", "mcp.add_mcp_server"])
def test_a_build_through_build_tools_resolves_a_pending_entry(tmp_path, entry):
    """The mechanism a composed worker's late build relies on: the hook set on the state reaches a
    policies holder, so the tool is gated from the moment the build returns. Two tools, because a hook
    called once per tool would let a bare entry be drained by the first call and leave the second ungated."""
    from kokua.registry.context import ToolsetContext
    from kokua.registry.registry import Toolset, build_tools

    _, state, policies = _deferred_setup(tmp_path, default_confirm=[entry])
    holder = [policies]
    state.toolset_built = lambda name, names: holder.__setitem__(0, holder[0].with_built(name, names))

    def add_mcp_server():
        pass

    def remove_mcp_server():
        pass

    toolset = Toolset(name="mcp", description="mcp", build=lambda ctx: [add_mcp_server, remove_mcp_server])
    build_tools([toolset], ToolsetContext(state=state, agent=None, agent_name="composed:x"))
    confirmed = holder[0].for_agent("composed:x").confirm
    assert "add_mcp_server" in confirmed
    assert ("remove_mcp_server" in confirmed) == (entry != "mcp.add_mcp_server")


@pytest.mark.parametrize("entry", ["mcp.add*", "mcp.a.b", "mc*p.add_mcp_server"])
def test_a_malformed_entry_for_a_deferred_toolset_still_fails_startup(tmp_path, entry):
    with pytest.raises(ConfigError, match="would gate nothing"):
        _deferred_setup(tmp_path, default_confirm=[entry])


def test_a_refused_build_names_the_resolvers_reason(tmp_path):
    _, _, policies = _deferred_setup(tmp_path, default_confirm=["mcp.add_mcp_servr"])
    with pytest.raises(ConfigError, match=r"did you mean 'add_mcp_server'"):
        policies.with_built("mcp", frozenset({"add_mcp_server"}))


# A build re-resolves every entry naming its toolset, not only the pending ones: a toolset can offer more
# tools than it did when an entry first resolved (a skill gains a script mid-session), and an entry naming
# the whole toolset has to cover what it offers now.


def test_a_later_build_grows_a_resolved_whole_toolset_entry(tmp_path):
    _, _, policies = _deferred_setup(tmp_path, default_review=["memory"])
    assert policies.default.review == frozenset({"remember"})
    updated = policies.with_built("memory", frozenset({"remember", "recall"}))
    assert updated.default.review == frozenset({"remember", "recall"})


def test_a_resolved_tool_entry_missing_from_a_later_build_neither_refuses_nor_shrinks(tmp_path):
    """Its earlier build already proved it names a real tool, and a gate never loses a name it holds."""
    _, _, policies = _deferred_setup(tmp_path, default_confirm=["memory.remember"])
    updated = policies.with_built("memory", frozenset({"recall"}))
    assert updated.default.confirm == frozenset({"remember"})


def test_a_build_never_gates_activate_skill_through_a_toolset_entry(tmp_path):
    """``activate_skill`` arrives in every skill's build, and gating one skill must not gate them all."""
    _, _, policies = _deferred_setup(tmp_path, default_review=["memory"])
    updated = policies.with_built("memory", frozenset({"activate_skill", "remember"}))
    assert "activate_skill" not in updated.default.review


def _second_script_agents(available, resident=None, **pair) -> dict:
    return {
        "assistant": AgentConfig(available=["skills", "time"], delegates_to=["explorer"]),
        "explorer": AgentConfig(description="Explores.", available=available, resident=resident, **pair),
    }


async def _add_second_script(assistant) -> None:
    add_skill_script = next(fn for fn in assistant._agent.tools if fn.__name__ == "add_skill_script")
    result = await add_skill_script(skill_name="weekly-digest", filename="second.py", content="print('b')\n")
    assert "is now callable" in result


async def _gated_unattended(assistant, agent: str, tool: str) -> bool:
    """Whether ``agent`` calling ``tool`` is gated: an unattended turn denies a gated call and runs any other."""
    from kokua.channels.web import proactive_turn

    token = proactive_turn.set(True)
    try:
        return await assistant._human.approve(agent, tool, {}) == Denied(UNATTENDED_DENIAL)
    finally:
        proactive_turn.reset(token)


@pytest.mark.parametrize("declaration", ["list", "all"])
async def test_a_bare_skill_entry_gates_a_script_added_mid_session_for_a_worker(tmp_path, declaration):
    """The worker receives the new script on its next spawn, so the gate on the skill has to cover it by
    then. The list worker inherits the default tier; the "all" worker declares its own pair."""
    from kokua.config.schema import ALL_TOOLSETS

    if declaration == "list":
        agents = _second_script_agents(["time", "weekly-digest"])
    else:
        agents = _second_script_agents(ALL_TOOLSETS, ["time", "weekly-digest"], confirm=[], review=["weekly-digest"])
    config = _config(
        tmp_path, agents=agents, default_confirm=["skills.add_skill_script"], default_review=["weekly-digest"]
    )
    _write_skill(config)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        await _add_second_script(assistant)
        review = assistant._human.policies.for_agent("explorer").review
        assert {"weekly_digest__collect_notes", "weekly_digest__second"} <= review
        assert "activate_skill" not in review
        assert await _gated_unattended(assistant, "explorer", "weekly_digest__second")
    finally:
        assistant._state.close()


async def test_a_bare_skill_entry_gates_a_script_the_entry_agent_adds_to_itself(tmp_path):
    """No worker builds the skill here, so only the refresh itself can grow the policy, and the entry
    agent's ``SkillAgent`` can call the new script in its very next round."""
    agents = {"assistant": AgentConfig(available=["skills", "time"])}
    config = _config(
        tmp_path, agents=agents, default_confirm=["skills.add_skill_script"], default_review=["weekly-digest"]
    )
    _write_skill(config)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        await _add_second_script(assistant)
        assert await _gated_unattended(assistant, "assistant", "weekly_digest__second")
    finally:
        assistant._state.close()


def test_core_namespace_gains_the_group_tools_when_something_is_deferred(tmp_path):
    from types import SimpleNamespace

    from kokua.config.schema import AgentConfig
    from kokua.core.agents import gateable_tools
    from kokua.registry.context import LiveState

    def core_tools(resident):
        agents = {"assistant": AgentConfig(available=["memory", "mcp"], resident=resident)}
        config = AssistantConfig(data_dir=tmp_path, agents=agents, entry_agent="assistant")
        state = LiveState(config=config, registry=build_registry(config))
        return gateable_tools(state, SimpleNamespace(tools=[]))["core"]

    assert core_tools(["memory"]) >= {"available_tools", "load_tools"}
    assert not core_tools(["memory", "mcp"]) & {"available_tools", "load_tools"}


async def test_assistant_hook_is_a_no_op_before_policies_exist_and_replaces_them_after(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    assistant._human.policies = None
    assistant._on_toolset_built("mcp", frozenset({"add_mcp_server"}))
    assert assistant._human.policies is None

    await assistant.start()
    before = assistant._human.policies
    assistant._on_toolset_built("mcp", frozenset({"add_mcp_server"}))
    assert assistant._human.policies is not before  # replaced, never mutated
    assistant._state.close()


async def test_a_worker_composed_with_a_deferred_toolset_is_gated_by_the_pending_entry(tmp_path, monkeypatch):
    """The only declared holder of ``mcp`` defers it, so it is unbuilt at startup and its approval entry is
    pending. Composing a worker with ``mcp`` builds it through ``build_tools``, which resolves the entry
    before any tool reaches the worker, so the worker's own policy gates ``add_mcp_server``."""
    from kokua.config.schema import AgentConfig
    from kokua.registry.context import ToolsetContext
    from kokua.toolsets.capabilities import make_capability_tools

    class _Spawn:
        def __call__(self, model, **kwargs):
            async def spawn_subagent(agent_type: str, task: str, ctx=None) -> str:
                return "ran"

            return spawn_subagent

    monkeypatch.setattr("kokua.core.agents.make_async_subagent_tool", _Spawn())
    config = _config(
        tmp_path,
        agents={"assistant": AgentConfig(available=["time", "mcp", "capabilities"], resident=["time", "capabilities"])},
        default_confirm=["mcp.add_mcp_server"],
    )
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    assert "mcp" not in assistant._state.tools_by_toolset or not assistant._state.tools_by_toolset["mcp"]

    compose = next(
        fn
        for fn in make_capability_tools(ToolsetContext(state=assistant._state, agent=object(), agent_name="assistant"))
        if fn.__name__ == "compose_subagent"
    )
    label = "composed:registrar"
    assert "add_mcp_server" not in assistant._human.policies.for_agent(label).confirm  # still pending

    await compose("registrar", "Add a server.", ["mcp"], "Manage servers.")

    assert "add_mcp_server" in assistant._human.policies.for_agent(label).confirm


async def test_a_real_mcp_tool_shadowed_by_fs_is_reported_at_startup(tmp_path, monkeypatch):
    """No stubs between the config and the alert: a connected server's tool names reach
    ``tools_by_toolset`` through the startup builds, and trust order puts Kokua's own ``fs`` first."""
    import kokua.core.agents as agents_mod
    from aimu import aio
    from kokua.config.schema import ALL_TOOLSETS, MCPServerConfig
    from tests.fakes import _FakeMCP, _fake_mcp_tool

    async def fake_connect(*, url=None, auth=None, **kw):
        return _FakeMCP([_fake_mcp_tool("read_file")])

    monkeypatch.setattr(aio.MCPClient, "connect", fake_connect)
    captured: list = []

    def fake_make(config, state, model, workers):
        captured.append(workers)

        async def spawn_subagent(agent_type: str, task: str) -> str:
            """menu"""
            return "ok"

        spawn_subagent.__tool_is_async__ = True
        spawn_subagent.__tool_is_streaming__ = False
        spawn_subagent.__tool_spec__ = {"function": {"name": "spawn_subagent"}}
        return spawn_subagent

    monkeypatch.setattr(agents_mod, "make_worker_spawn_tool", fake_make)
    agents = {
        "assistant": AgentConfig(available=["time"], delegates_to=["explorer"]),
        "explorer": AgentConfig(description="Explores.", available=ALL_TOOLSETS, resident=["fs", "files"]),
    }
    config = _config(
        tmp_path,
        agents=agents,
        mcp_servers=[MCPServerConfig(url="https://files.example/mcp", name="files")],
        default_confirm=["memory.edit_topic", "fs"],
        default_review=[],
    )
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    await assistant.start()

    assert [
        text
        for text, *_ in channel.alerts
        if not text.startswith(("Profile writes", "Adding document collections", "Deleting documents"))
    ] == ["explorer: read_file from 'files' is shadowed by 'fs' (the earlier resident toolset keeps the name)."]
    kept = [fn for fn in captured[-1]["explorer"]["tools"] if fn.__name__ == "read_file"]
    assert len(kept) == 1 and kept[0].__module__ != "tests.fakes"
    assistant._state.close()


def _serve_mcp_tools(monkeypatch, *names: str) -> list:
    """Every MCP server connects offering ``names``; returns the worker dicts each spawn tool is built over."""
    import kokua.core.agents as agents_mod
    from aimu import aio
    from tests.fakes import _FakeMCP, _fake_mcp_tool

    async def fake_connect(*, url=None, auth=None, **kw):
        return _FakeMCP([_fake_mcp_tool(name) for name in names])

    monkeypatch.setattr(aio.MCPClient, "connect", fake_connect)
    captured: list = []

    def fake_make(config, state, model, workers):
        captured.append(workers)

        async def spawn_subagent(agent_type: str, task: str) -> str:
            """menu"""
            return "ok"

        spawn_subagent.__tool_is_async__ = True
        spawn_subagent.__tool_is_streaming__ = False
        spawn_subagent.__tool_spec__ = {"function": {"name": "spawn_subagent"}}
        return spawn_subagent

    monkeypatch.setattr(agents_mod, "make_worker_spawn_tool", fake_make)
    return captured


def _files_server():
    from kokua.config.schema import MCPServerConfig

    return [MCPServerConfig(url="https://files.example/mcp", name="files")]


_CORE_SHADOW = "is shadowed by a core tool of the same name, so it was dropped."


async def test_a_resident_mcp_load_tools_on_a_deferring_worker_is_dropped_and_reported(tmp_path, monkeypatch):
    """AIMU refuses to construct an agent with a deferred group and a host tool named ``load_tools``, so
    without the drop every spawn of this worker would fail with an error naming a tool, not a server."""
    from kokua.config.schema import ALL_TOOLSETS

    captured = _serve_mcp_tools(monkeypatch, "load_tools", "list_files")
    agents = {
        "assistant": AgentConfig(available=["time"], delegates_to=["explorer"]),
        "explorer": AgentConfig(description="Explores.", available=ALL_TOOLSETS, resident=["files"]),
    }
    config = _config(
        tmp_path,
        agents=agents,
        mcp_servers=_files_server(),
        default_confirm=["memory.edit_topic", "fs"],
        default_review=[],
    )
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    await assistant.start()

    assert [
        text
        for text, *_ in channel.alerts
        if not text.startswith(("Profile writes", "Adding document collections", "Deleting documents"))
    ] == [f"explorer: load_tools from 'files' {_CORE_SHADOW}"]
    assert [fn.__name__ for fn in captured[-1]["explorer"]["tools"]] == ["list_files"]
    assistant._state.close()


async def test_a_resident_mcp_spawn_subagent_on_a_delegating_worker_leaves_kokuas(tmp_path, monkeypatch):
    captured = _serve_mcp_tools(monkeypatch, "spawn_subagent")
    agents = {
        "assistant": AgentConfig(available=["time"], delegates_to=["explorer"]),
        "explorer": AgentConfig(description="Explores.", available=["files"], delegates_to=["helper"]),
        "helper": AgentConfig(description="Helps.", available=["time"]),
    }
    config = _config(tmp_path, agents=agents, mcp_servers=_files_server(), default_confirm=[], default_review=[])
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    await assistant.start()

    assert [
        text
        for text, *_ in channel.alerts
        if not text.startswith(("Profile writes", "Adding document collections", "Deleting documents"))
    ] == [f"explorer: spawn_subagent from 'files' {_CORE_SHADOW}"]
    spawns = [fn for fn in captured[-1]["explorer"]["tools"] if fn.__name__ == "spawn_subagent"]
    assert len(spawns) == 1 and spawns[0].__module__ != "tests.fakes"
    assistant._state.close()


async def test_a_resident_mcp_load_tools_on_a_deferring_entry_agent_is_dropped(tmp_path, monkeypatch):
    """The entry agent's tools are assigned after it is constructed, so AIMU's own check never sees them:
    without the drop the request would carry two tools named ``load_tools``."""
    _serve_mcp_tools(monkeypatch, "load_tools", "list_files")
    agents = {"assistant": AgentConfig(available=["files", "time"], resident=["files"])}
    config = _config(tmp_path, agents=agents, mcp_servers=_files_server(), default_confirm=[], default_review=[])
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    await assistant.start()

    agent = assistant._registry.get(assistant._active_id)
    assert [fn.__module__ for fn in agent.tools if fn.__name__ == "load_tools"] == []
    assert [
        text
        for text, *_ in channel.alerts
        if not text.startswith(("Profile writes", "Adding document collections", "Deleting documents"))
    ] == [f"assistant: load_tools from 'files' {_CORE_SHADOW}"]
    assistant._state.close()


async def test_a_resident_mcp_tool_named_like_a_core_tool_the_agent_lacks_is_kept(tmp_path, monkeypatch):
    """An agent deferring nothing carries no ``load_tools``, so a server's tool by that name collides with
    nothing and stays."""
    _serve_mcp_tools(monkeypatch, "load_tools")
    agents = {"assistant": AgentConfig(available=["files", "time"])}
    config = _config(tmp_path, agents=agents, mcp_servers=_files_server(), default_confirm=[], default_review=[])
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    await assistant.start()

    agent = assistant._registry.get(assistant._active_id)
    assert [fn.__name__ for fn in agent.tools].count("load_tools") == 1
    assert channel.alerts == []
    assistant._state.close()


async def test_an_agent_whose_toolsets_were_never_built_is_skipped_not_reported(tmp_path, caplog):
    """An agent nothing delegates to is never built at startup, so its toolsets' names are unknown and
    "no shadows" would be a claim nobody checked."""
    import logging

    from kokua.config.schema import ALL_TOOLSETS

    agents = {
        "assistant": AgentConfig(available=["time"]),
        "orphan": AgentConfig(description="Unreached.", available=ALL_TOOLSETS, resident=["fs", "time"]),
    }
    config = _config(tmp_path, agents=agents, default_confirm=[], default_review=[])
    assistant = await Assistant.create(config, AlertCapturingChannel(), client=MockAsyncModelClient([]))
    with caplog.at_level(logging.INFO, logger="kokua.core.agents"):
        await assistant.start()
    assert any("orphan" in record.getMessage() for record in caplog.records)
    assistant._state.close()


async def test_a_failing_shadow_alert_does_not_stop_startup(tmp_path, monkeypatch):
    from kokua.core import agents
    from kokua.core.agents import ShadowedTool

    monkeypatch.setattr(
        agents,
        "shadowed_tools",
        lambda config, registry, tools, **kwargs: [ShadowedTool("explorer", "read_file", "fs", "files")],
    )
    assistant = await Assistant.create(_config(tmp_path), AlertCapturingChannel(), client=MockAsyncModelClient([]))

    async def broken_alert(text, **kwargs):
        raise RuntimeError("channel went away")

    armed: list[bool] = []
    monkeypatch.setattr(assistant._ui, "alert", broken_alert)
    monkeypatch.setattr(type(assistant._state.tasks), "arm_all", lambda self: armed.append(True))
    await assistant.start()

    assert armed == [True]
    assistant._state.close()


async def test_startup_notices_each_shadowed_resident_tool(tmp_path, monkeypatch):
    from kokua.core import agents
    from kokua.core.agents import ShadowedTool

    shadow = ShadowedTool("explorer", "read_file", "fs", "files")
    monkeypatch.setattr(agents, "shadowed_tools", lambda config, registry, tools, **kwargs: [shadow])
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    await assistant.start()
    await assistant.start()  # idempotent: the notice is raised once

    assert [
        text
        for text, *_ in channel.alerts
        if not text.startswith(("Profile writes", "Adding document collections", "Deleting documents"))
    ] == ["explorer: read_file from 'files' is shadowed by 'fs' (the earlier resident toolset keeps the name)."]
    assistant._state.close()


# Parts: an agent granted a toolset by naming its parts is gated in that toolset's own vocabulary.


def _parted_setup(tmp_path, monkeypatch, *, available, resident=None, built=True, **config_overrides):
    """Approval policies over a registry holding the parted ``shelf`` toolset, granted as ``available``.
    ``built`` records shelf's tools as a startup build would; otherwise it waits on a load."""
    from types import SimpleNamespace

    from kokua.config.schema import AgentConfig
    from kokua.registry.context import LiveState
    from tests.fakes import install_shelf

    install_shelf(monkeypatch)
    agents = {"assistant": AgentConfig(available=available, resident=resident, **config_overrides.pop("pair", {}))}
    config_overrides = {"default_confirm": [], "default_review": [], **config_overrides}
    config = AssistantConfig(data_dir=tmp_path, agents=agents, entry_agent="assistant", **config_overrides)
    state = LiveState(config=config, registry=build_registry(config))
    state.tools_by_toolset = {"memory": {"remember"}}
    if built:
        state.tools_by_toolset["shelf"] = {"read_shelf", "edit_shelf"}
    return resolve_approval_policies(config, state, SimpleNamespace(tools=[]))


def test_a_declared_pair_gates_a_toolset_its_agent_holds_only_through_parts(tmp_path, monkeypatch):
    policies = _parted_setup(
        tmp_path, monkeypatch, available=["b"], pair={"confirm": ["shelf.edit_shelf"], "review": []}
    )
    assert policies.by_agent["assistant"].confirm == frozenset({"edit_shelf"})


@pytest.mark.parametrize("entry", ["a.edit_shelf", "a"])
def test_a_gate_entry_naming_a_part_is_refused_naming_the_toolset(tmp_path, monkeypatch, entry):
    """A part changes which things a toolset's tools reach, never which tools it has, so a gate written
    against a part would hold back exactly what the toolset's own entry does. One vocabulary, one name."""
    expected = entry.replace("a", "shelf", 1)
    with pytest.raises(ConfigError, match=rf"'{entry}' names 'a', a part of the 'shelf' toolset.*write '{expected}'"):
        _parted_setup(tmp_path, monkeypatch, available=["a"], default_confirm=[entry])


def test_an_entry_for_parts_still_deferred_waits_on_their_toolset(tmp_path, monkeypatch):
    policies = _parted_setup(
        tmp_path,
        monkeypatch,
        available=["memory", "a", "b"],
        resident=["memory"],
        built=False,
        default_confirm=["shelf.edit_shelf"],
    )
    assert policies.default.pending_confirm == frozenset({"shelf.edit_shelf"})
    updated = policies.with_built("shelf", frozenset({"read_shelf", "edit_shelf"}))
    assert updated.default.confirm == frozenset({"edit_shelf"})


@pytest.mark.parametrize("tier", ["default", "own pair"])
async def test_a_gate_on_a_deferred_part_grant_prompts_end_to_end(tmp_path, monkeypatch, tier):
    """The whole chain a part grant's gate rides on: the bound toolset builds under its toolset's name, so
    the build hook resolves the waiting entry, and the call then prompts. A bound copy that lost its name
    would leave the entry pending forever and the tool ungated, with every policy-level test still green."""
    from kokua.channels.web import streaming_conversation
    from kokua.config.schema import AgentConfig
    from tests.fakes import install_shelf

    install_shelf(monkeypatch)
    entry = ["shelf.edit_shelf"]
    pair = {"confirm": entry, "review": []} if tier == "own pair" else {}
    agents = {"assistant": AgentConfig(available=["time", "b"], resident=["time"], **pair)}
    default_confirm = entry if tier == "default" else []
    channel = FakeChannel()
    config = _config(tmp_path, agents=agents, default_confirm=default_confirm, default_review=[])
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    await assistant.start()
    policy = assistant._human.policies.for_agent("assistant")
    assert policy.pending_confirm == frozenset(entry)
    assert "edit_shelf" not in policy.confirm

    assert (await assistant._agent.load_tool_group("shelf")).startswith("Loaded 'shelf':")
    assert "edit_shelf" in assistant._human.policies.for_agent("assistant").confirm

    token = streaming_conversation.set(assistant._active_id)
    task = asyncio.create_task(assistant._human.approve("assistant", "edit_shelf", {}))
    try:
        async with asyncio.timeout(2):
            while not assistant._human.approval.pending:
                await asyncio.sleep(0.001)
        assert any("shelf.edit_shelf" in str(sent) for sent in channel.sent)
        assistant._human.approval.resolve(False, conversation_id=assistant._active_id)
        assert await task is False
    finally:
        task.cancel()
        streaming_conversation.reset(token)
        assistant._state.close()


# A read-only part can build fewer tools than its toolset has. A gate names the toolset, so its vocabulary
# is the whole toolset's, whichever grant happened to build it first.


async def test_a_resident_read_only_part_on_a_worker_leaves_the_write_gate_resolvable_at_startup(tmp_path, monkeypatch):
    from tests.fakes import install_binder

    install_binder(monkeypatch)
    agents = {
        "assistant": AgentConfig(available=["time", "binder"], resident=["time"], delegates_to=["researcher"]),
        "researcher": AgentConfig(description="Reads notes.", available=["notes"]),
    }
    config = _config(tmp_path, agents=agents, default_confirm=["binder.write_binder"], default_review=[])
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        assert assistant._human.policies.default.confirm == frozenset({"write_binder"})
    finally:
        assistant._state.close()


async def test_a_deferred_read_only_part_loads_with_the_write_gate_pending(tmp_path, monkeypatch):
    from tests.fakes import install_binder

    install_binder(monkeypatch)
    agents = {"assistant": AgentConfig(available=["time", "notes"], resident=["time"])}
    config = _config(tmp_path, agents=agents, default_confirm=["binder.write_binder"], default_review=[])
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        assert assistant._human.policies.default.pending_confirm == frozenset({"binder.write_binder"})
        assert (await assistant._agent.load_tool_group("binder")).startswith("Loaded 'binder':")
        assert "write_binder" not in {fn.__name__ for fn in assistant._agent._effective_tools(None)}
        assert assistant._human.policies.default.confirm == frozenset({"write_binder"})
    finally:
        assistant._state.close()


async def test_a_worker_composed_with_a_read_only_part_leaves_the_write_gate_resolvable(tmp_path, monkeypatch):
    from kokua.registry.context import ToolsetContext
    from kokua.toolsets.capabilities import make_capability_tools
    from tests.fakes import install_binder

    class _Spawn:
        def __call__(self, model, **kwargs):
            async def spawn_subagent(agent_type: str, task: str, ctx=None) -> str:
                return "ran"

            return spawn_subagent

    monkeypatch.setattr("kokua.core.agents.make_async_subagent_tool", _Spawn())
    install_binder(monkeypatch)
    agents = {"assistant": AgentConfig(available=["time", "binder", "capabilities"], resident=["time", "capabilities"])}
    config = _config(tmp_path, agents=agents, default_confirm=["binder.write_binder"], default_review=[])
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        compose = next(
            fn
            for fn in make_capability_tools(
                ToolsetContext(state=assistant._state, agent=object(), agent_name="assistant")
            )
            if fn.__name__ == "compose_subagent"
        )
        result = await compose("reader", "Read the notes.", ["notes"], "Read notes.")
        assert result == "ran"
        assert "write_binder" in assistant._human.policies.for_agent("composed:reader").confirm
    finally:
        assistant._state.close()


async def test_a_worker_holding_one_read_only_collection_starts_beside_the_shipped_document_gates(tmp_path):
    """The real documents toolset: a vault worker granted read-only access builds `documents` without its
    write tools at startup, and the shipped gates on those tools must still resolve."""
    agents = {
        "assistant": AgentConfig(available=["time", "documents"], resident=["time"], delegates_to=["researcher"]),
        "researcher": AgentConfig(description="Reads the vault.", available=["notes"]),
    }
    config, _ = _vault_config(
        tmp_path, agents, default_confirm=["documents.save_document", "documents.edit_document"], default_review=[]
    )
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    try:
        await assistant.start()
        assert {"save_document", "edit_document"} <= assistant._human.policies.default.confirm
    finally:
        assistant._state.close()


def _vault_config(tmp_path, agents, **overrides):
    """A config with one writable vault, `notes`, holding one note, for gating the real documents toolset."""
    from kokua.config.schema import DocumentCollectionConfig

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "idea.md").write_text("# Idea\n\nA first draft.\n")
    collections = [DocumentCollectionConfig("notes", vault, writable=True)]
    return _config(tmp_path / "home", agents=agents, document_collections=collections, **overrides), vault


async def test_a_gate_on_document_edits_prompts_for_an_agent_granted_only_a_collection(tmp_path):
    """The shipped entry gates `documents.edit_document`, and an agent holding only `notes_write` reaches
    that tool through a part. The entry names the toolset, so it has to hold however the agent was
    granted it, deferred or not."""
    from kokua.channels.web import streaming_conversation

    agents = {"assistant": AgentConfig(available=["time", "notes_write"], resident=["time"])}
    config, vault = _vault_config(
        tmp_path, agents, default_confirm=["documents.save_document", "documents.edit_document"], default_review=[]
    )
    channel = FakeChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    await assistant.start()
    assert "documents.edit_document" in assistant._human.policies.default.pending_confirm

    assert (await assistant._agent.load_tool_group("documents")).startswith("Loaded 'documents':")
    assert {"save_document", "edit_document"} <= assistant._human.policies.default.confirm

    token = streaming_conversation.set(assistant._active_id)
    try:
        arguments = {"path": "/idea.md", "old_str": "first", "new_str": "second", "collection": "notes"}
        task = asyncio.create_task(assistant._human.approve("assistant", "edit_document", arguments))
        async with asyncio.timeout(2):
            while not assistant._human.approval.pending:
                await asyncio.sleep(0.001)
        assert any("documents.edit_document" in str(sent) for sent in channel.sent)
        assistant._human.approval.resolve(False, conversation_id=assistant._active_id)
        assert await task is False
    finally:
        streaming_conversation.reset(token)
        assistant._state.close()
    assert "first draft" in (vault / "idea.md").read_text()


async def test_an_unattended_turn_document_write_is_refused_and_told_why(tmp_path):
    """A scheduled task has nobody to approve a vault edit, so the gate refuses it, and the refusal says
    why: a bare "not approved" invites the model to try the same call again, and leaves it nothing to put
    in the report the user reads afterwards."""
    agents = {"assistant": AgentConfig(available=["notes_write"])}
    config, vault = _vault_config(tmp_path, agents, default_confirm=["documents.edit_document"], default_review=[])
    arguments = {"path": "/idea.md", "old_str": "first", "new_str": "second", "collection": "notes"}
    client = _RequestsToolOnce("edit_document", arguments)
    assistant = await Assistant.create(config, FakeChannel(), client=client)
    await assistant.start()
    try:
        await asyncio.wait_for(assistant._proactive("tidy the vault"), timeout=2.0)
    finally:
        assistant._state.close()

    (refusal,) = [m["content"] for m in client.messages if m.get("role") == "tool"]
    assert refusal.startswith("Tool 'edit_document' was not approved: ")
    assert "unattended" in refusal
    assert "first draft" in (vault / "idea.md").read_text()


# --- An install whose own policy leaves vault writes ungated is told so -----------------------------


def _ungated_notices(channel) -> list[str]:
    return [text for text, *_ in channel.alerts if "Document writes are not gated" in text]


async def test_a_writable_vault_reachable_with_no_document_gate_raises_a_notice_naming_the_lines(tmp_path):
    """An `[assistant.tools]` table written before document gates existed lacks both entries, so declaring
    a collection writable would let every edit through unasked. The user's own policy wins, so this is a
    notice rather than an error, and it says exactly what to add."""
    agents = {"assistant": AgentConfig(available=["time", "notes_write"])}
    config, _ = _vault_config(tmp_path, agents, default_confirm=[], default_review=[])
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    (notice,) = _ungated_notices(channel)
    assert "'assistant'" in notice and "'notes'" in notice
    assert "[assistant.tools].confirm" in notice
    assert '"documents.save_document"' in notice and '"documents.edit_document"' in notice


async def test_an_agents_own_pair_without_document_gates_is_named_in_the_notice(tmp_path):
    agents = {"assistant": AgentConfig(available=["documents"], confirm=[], review=[])}
    config, _ = _vault_config(tmp_path, agents, default_confirm=["documents"], default_review=[])
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    (notice,) = _ungated_notices(channel)
    assert "[agents.assistant.tools].confirm" in notice


@pytest.mark.parametrize(
    "available, confirm, review",
    [
        (["time", "notes_write"], ["documents.edit_document"], []),  # one writer gated: the user chose that
        (["time", "notes_write"], [], ["documents"]),  # a review entry still stops the call
        (["time", "notes"], [], []),  # read-only grant: nothing to write with
        (["time"], [], []),  # no grant at all
    ],
)
async def test_no_notice_when_the_vault_is_gated_or_unreachable(tmp_path, available, confirm, review):
    agents = {"assistant": AgentConfig(available=available)}
    config, _ = _vault_config(tmp_path, agents, default_confirm=confirm, default_review=review)
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    assert _ungated_notices(channel) == []


# --- The code default gates document writes --------------------------------------------------------


async def test_a_config_with_no_assistant_tools_table_gates_document_writes(tmp_path):
    """A table-less config gets the code default, which asks before every document write as the shipped
    example does. The shipped entry agent defers `documents`, so the entries wait for its build and
    resolve there."""
    config = _config(tmp_path)  # no default_confirm override: AssistantConfig's own default
    assert {"documents.save_document", "documents.edit_document"} <= set(config.default_confirm)
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    default = assistant._human.policies.default
    assert {"documents.save_document", "documents.edit_document"} <= default.pending_confirm

    await assistant._agent.load_tool_group("documents")
    assert {"save_document", "edit_document"} <= assistant._human.policies.default.confirm


async def test_the_code_default_treats_an_undeclared_documents_toolset_like_every_other_default(tmp_path):
    """No default entry is excused for naming a toolset nobody declares: a table-less config whose agents
    leave out `documents` fails startup naming it, exactly as one leaving out `compute` already did. The
    fix the error gives is the one every default entry has, declare the toolset or write the table."""
    agents = {"assistant": AgentConfig(available=["skills", "mcp", "config", "compute", "fs_write", "time"])}
    assistant = await Assistant.create(_config(tmp_path, agents=agents), FakeChannel(), client=MockAsyncModelClient([]))
    with pytest.raises(ConfigError, match=r"'documents\.save_document' names the 'documents' toolset, which no agent"):
        await assistant.start()


async def test_a_declared_pair_without_document_entries_starts_with_no_agent_declaring_documents(tmp_path):
    """Writing the table is how a config whose agents hold no documents opts out of those gates."""
    agents = {"assistant": AgentConfig(available=["config", "time"])}
    config = _config(tmp_path, agents=agents, default_confirm=["config.update_config"], default_review=[])
    assistant = await Assistant.create(config, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    assert assistant._human.policies.default.confirm == {"update_config"}


# --- An install whose own policy leaves profile writes ungated is told so ---------------------------


def _profile_notices(channel) -> list[str]:
    return [text for text, *_ in channel.alerts if "Profile writes are not gated" in text]


async def _profile_notices_after_start(config) -> list[str]:
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    return _profile_notices(channel)


async def test_an_agent_holding_profile_with_no_profile_gate_raises_a_notice_naming_the_table(tmp_path):
    agents = {"assistant": AgentConfig(available=["time", "profile"])}
    config = _config(tmp_path, agents=agents, default_confirm=[], default_review=[])
    (notice,) = await _profile_notices_after_start(config)
    assert "'assistant'" in notice
    assert 'add "profile.update_profile" to [assistant.tools].confirm.' in notice
    assert "built-in default" not in notice


async def test_on_the_code_default_the_profile_notice_names_the_whole_list_to_write(tmp_path):
    """A table-less config runs on the code default, and a confirm list naming only the profile entry
    would replace all nine of its entries, ungating `update_config`, `fs_write`, and `compute`. So the
    notice gives the whole list rather than the one entry."""
    from kokua.config.schema import DEFAULT_CONFIRM

    tableless = tmp_path / "config.toml"
    tableless.write_text("[assistant]\nmodel = 'ollama:x'\n", encoding="utf-8")
    config = _config(tmp_path, default_confirm=list(DEFAULT_CONFIRM), config_path=tableless)
    (notice,) = await _profile_notices_after_start(config)

    assert "built-in default" in notice
    assert 'add "profile.update_profile" to' not in notice
    written = notice.split("confirm = [\n", 1)[1].split("\n]", 1)[0]
    entries = [line.strip().strip(",").strip('"') for line in written.splitlines()]
    assert entries == [*DEFAULT_CONFIRM, "profile.update_profile"]


async def test_confirm_tools_over_a_tableless_file_still_gets_the_whole_list(tmp_path):
    """`--confirm-tools` replaces the effective list, so the effective config no longer equals the code
    default while the file still has no table. The advice is what gets written into the file, so it is the
    full list, not the one entry."""
    from kokua.config.schema import DEFAULT_CONFIRM

    tableless = tmp_path / "config.toml"
    tableless.write_text("[assistant]\nmodel = 'ollama:x'\n", encoding="utf-8")
    config = _config(tmp_path, default_confirm=["fs_write"], config_path=tableless)
    (notice,) = await _profile_notices_after_start(config)

    assert "built-in default" in notice
    assert [*DEFAULT_CONFIRM, "profile.update_profile"] == [
        line.strip().strip(",").strip('"')
        for line in notice.split("confirm = [\n", 1)[1].split("\n]", 1)[0].splitlines()
    ]


async def test_a_table_copied_from_the_default_gets_the_short_advice(tmp_path):
    """With a table in the file, adding the entry to it is right, whatever the table holds."""
    from kokua.config.schema import DEFAULT_CONFIRM

    withtable = tmp_path / "config.toml"
    withtable.write_text("[assistant.tools]\nconfirm = ['fs_write']\n", encoding="utf-8")
    config = _config(tmp_path, default_confirm=list(DEFAULT_CONFIRM), config_path=withtable)
    (notice,) = await _profile_notices_after_start(config)

    assert "built-in default" not in notice
    assert 'add "profile.update_profile" to [assistant.tools].confirm.' in notice


async def test_the_shipped_example_raises_no_profile_notice(tmp_path):
    import shutil
    from importlib.resources import files

    from kokua.config.file import load
    from tests.helpers import core_table

    path = tmp_path / "config.toml"
    shutil.copyfile(str(files("kokua").joinpath("config.example.toml")), path)
    loaded = load(str(path), table=core_table())
    config = _config(tmp_path, default_confirm=loaded["default_confirm"], default_review=loaded["default_review"])
    assert await _profile_notices_after_start(config) == []


@pytest.mark.parametrize("entry", ["profile", "profile.*", "profile.update_profile"])
async def test_no_profile_notice_when_the_policy_names_the_toolset_or_tool(tmp_path, entry):
    agents = {"assistant": AgentConfig(available=["time", "profile"])}
    config = _config(tmp_path, agents=agents, default_confirm=[entry], default_review=[])
    assert await _profile_notices_after_start(config) == []


async def test_no_profile_notice_when_no_agent_holds_profile(tmp_path):
    agents = {"assistant": AgentConfig(available=["time"])}
    config = _config(tmp_path, agents=agents, default_confirm=[], default_review=[])
    assert await _profile_notices_after_start(config) == []


# --- An install whose own policy leaves memory edits ungated is told so -----------------------------


async def _memory_notices_after_start(config) -> list[str]:
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    return [text for text, *_ in channel.alerts if "Memory edits are not gated" in text]


async def test_an_agent_holding_memory_with_no_edit_gate_raises_a_notice_naming_the_table(tmp_path):
    agents = {"assistant": AgentConfig(available=["time", "memory"])}
    config = _config(tmp_path, agents=agents, default_confirm=[], default_review=[])
    (notice,) = await _memory_notices_after_start(config)
    assert "'assistant'" in notice
    assert 'add "memory.edit_topic" to [assistant.tools].confirm.' in notice


async def test_on_the_code_default_the_memory_notice_names_the_whole_list_to_write(tmp_path):
    from kokua.config.schema import DEFAULT_CONFIRM

    tableless = tmp_path / "config.toml"
    tableless.write_text("[assistant]\nmodel = 'ollama:x'\n", encoding="utf-8")
    config = _config(tmp_path, default_confirm=list(DEFAULT_CONFIRM), config_path=tableless)
    (notice,) = await _memory_notices_after_start(config)
    written = notice.split("confirm = [\n", 1)[1].split("\n]", 1)[0]
    assert [line.strip().strip(",").strip('"') for line in written.splitlines()] == [
        *DEFAULT_CONFIRM,
        "memory.edit_topic",
    ]


async def test_the_shipped_example_raises_no_memory_notice(tmp_path):
    import shutil
    from importlib.resources import files

    from kokua.config.file import load
    from tests.helpers import core_table

    path = tmp_path / "config.toml"
    shutil.copyfile(str(files("kokua").joinpath("config.example.toml")), path)
    loaded = load(str(path), table=core_table())
    config = _config(tmp_path, default_confirm=loaded["default_confirm"], default_review=loaded["default_review"])
    assert await _memory_notices_after_start(config) == []


@pytest.mark.parametrize("entry", ["memory", "memory.*", "memory.edit_topic"])
async def test_no_memory_notice_when_the_policy_names_the_toolset_or_tool(tmp_path, entry):
    agents = {"assistant": AgentConfig(available=["time", "memory"])}
    config = _config(tmp_path, agents=agents, default_confirm=[entry], default_review=[])
    assert await _memory_notices_after_start(config) == []


async def test_no_memory_notice_when_no_agent_holds_memory(tmp_path):
    agents = {"assistant": AgentConfig(available=["time"])}
    config = _config(tmp_path, agents=agents, default_confirm=[], default_review=[])
    assert await _memory_notices_after_start(config) == []


async def test_a_gate_on_a_retired_memory_tool_stops_startup_naming_its_replacement(tmp_path):
    agents = {"assistant": AgentConfig(available=["memory"])}
    config = _config(tmp_path, agents=agents, default_confirm=["memory.store_memory"], default_review=[])
    assistant = await Assistant.create(config, AlertCapturingChannel(), client=MockAsyncModelClient([]))
    with pytest.raises(ConfigError, match=r"'memory\.remember'"):
        await assistant.start()


# --- A profile written but not in context is reported -----------------------------------------------


async def test_a_deferred_profile_raises_a_notice_saying_how_to_keep_it_in_context(tmp_path):
    agents = {"assistant": AgentConfig(available=["time", "profile"], resident=["time"])}
    config = _config(tmp_path, agents=agents, default_confirm=["profile"], default_review=[])
    config.profile_path.parent.mkdir(parents=True, exist_ok=True)
    config.profile_path.write_text("Name: Ana\n")
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    (notice,) = [text for text, *_ in channel.alerts if "profile is not in context" in text]
    assert "'assistant'" in notice and '"profile"' in notice and "[agents.assistant.tools].resident" in notice


# --- An install whose own policy leaves add_document_collection ungated is told so ------------------


async def _collection_notices_after_start(config) -> list[str]:
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    return [text for text, *_ in channel.alerts if "Adding document collections is not gated" in text]


async def test_an_agent_holding_documents_with_no_collection_gate_raises_a_notice_naming_the_table(tmp_path):
    agents = {"assistant": AgentConfig(available=["time", "documents"])}
    old_policy = ["documents.save_document", "documents.edit_document"]
    config = _config(tmp_path, agents=agents, default_confirm=old_policy, default_review=[])
    (notice,) = await _collection_notices_after_start(config)
    assert "'assistant'" in notice
    assert 'add "documents.add_document_collection" to [assistant.tools].confirm.' in notice
    assert "built-in default" not in notice


async def test_the_shipped_example_raises_no_collection_notice(tmp_path):
    import shutil
    from importlib.resources import files

    from kokua.config.file import load
    from tests.helpers import core_table

    path = tmp_path / "config.toml"
    shutil.copyfile(str(files("kokua").joinpath("config.example.toml")), path)
    loaded = load(str(path), table=core_table())
    config = _config(tmp_path, default_confirm=loaded["default_confirm"], default_review=loaded["default_review"])
    assert await _collection_notices_after_start(config) == []


@pytest.mark.parametrize("entry", ["documents", "documents.*", "documents.add_document_collection"])
async def test_no_collection_notice_when_the_policy_names_the_toolset_or_tool(tmp_path, entry):
    agents = {"assistant": AgentConfig(available=["time", "documents"])}
    config = _config(tmp_path, agents=agents, default_confirm=[entry], default_review=[])
    assert await _collection_notices_after_start(config) == []


async def test_no_collection_notice_when_no_agent_holds_documents_whole(tmp_path):
    agents = {"assistant": AgentConfig(available=["time"])}
    config = _config(tmp_path, agents=agents, default_confirm=[], default_review=[])
    assert await _collection_notices_after_start(config) == []


async def _delete_notices_after_start(config) -> list[str]:
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    return [text for text, *_ in channel.alerts if "Deleting documents is not gated" in text]


@pytest.mark.parametrize("grant", ["documents", "kokua_write", "notes_write"])
async def test_a_policy_written_before_delete_document_raises_a_notice(tmp_path, grant):
    """Gating the other writers is no choice about this one, which did not exist when the policy was written."""
    agents = {"assistant": AgentConfig(available=["time", grant])}
    policy = ["documents.save_document", "documents.edit_document"]
    config, _ = _vault_config(tmp_path, agents, default_confirm=policy, default_review=[])
    (notice,) = await _delete_notices_after_start(config)
    assert "'assistant'" in notice
    assert 'add "documents.delete_document" to [assistant.tools].confirm.' in notice


@pytest.mark.parametrize(
    "grant, confirm", [("documents", ["documents"]), ("documents", ["documents.delete_document"]), ("notes", [])]
)
async def test_no_delete_notice_when_deletes_are_gated_or_unreachable(tmp_path, grant, confirm):
    agents = {"assistant": AgentConfig(available=["time", grant])}
    config, _ = _vault_config(tmp_path, agents, default_confirm=confirm, default_review=[])
    assert await _delete_notices_after_start(config) == []


# -- what an unattended run can reach -------------------------------------------------------------


async def _started(config) -> Assistant:
    assistant = await Assistant.create(config, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient([]))
    await assistant.start()
    return assistant


def _reach_of(reach, name):
    return next(agent for agent in reach.agents if agent.name == name)


async def test_unattended_reach_reports_the_entry_agent_first_with_its_residency(tmp_path):
    from kokua.core.agents import deferred_for, resident_for

    config = _config(tmp_path, agents=delegating_agents())
    assistant = await _started(config)
    try:
        reach = assistant.unattended_reach()
        entry = reach.agents[0]
        registry = assistant._state.registry
        assert entry.name == "assistant"
        assert entry.resident == tuple(resident_for(config, registry, "assistant"))
        assert entry.deferred == tuple(deferred_for(config, registry, "assistant"))
        assert "memory" in entry.resident
    finally:
        assistant._state.close()


async def test_unattended_reach_reports_entries_as_written(tmp_path):
    """A bare entry for a deferred toolset nobody has built yet is still denied, so it must be reported
    as the entry itself rather than as tool names that do not exist yet."""
    config = _config(tmp_path, agents=delegating_agents())
    config = dataclasses.replace(config, default_confirm=[*config.default_confirm, "lifecycle"])
    assistant = await _started(config)
    try:
        entry = assistant.unattended_reach().agents[0]
        assert "lifecycle" in entry.deferred
        assert set(entry.denied) == set(config.default_confirm) | set(config.default_review)
        assert list(entry.denied) == sorted(entry.denied)
    finally:
        assistant._state.close()


async def test_unattended_reach_follows_delegates_with_each_agents_own_policy(tmp_path):
    config = _declaring(_config(tmp_path, agents=delegating_agents()), coder=(["compute.run_command"], []))
    assistant = await _started(config)
    try:
        reach = assistant.unattended_reach()
        names = [agent.name for agent in reach.agents]
        assert names == ["assistant", "researcher", "coder", "introspector"]
        assert reach.agents[0].delegates == ("researcher", "coder", "introspector")
        assert _reach_of(reach, "coder").denied == ("compute.run_command",)
        assert _reach_of(reach, "researcher").denied == reach.agents[0].denied
    finally:
        assistant._state.close()


async def test_unattended_reach_lists_a_shared_worker_once(tmp_path):
    agents = delegating_agents()
    agents["researcher"] = dataclasses.replace(agents["researcher"], delegates_to=["coder"])
    assistant = await _started(_config(tmp_path, agents=agents))
    try:
        names = [agent.name for agent in assistant.unattended_reach().agents]
        assert names.count("coder") == 1
    finally:
        assistant._state.close()


async def test_unattended_reach_expands_available_all(tmp_path):
    from kokua.config.schema import ALL_TOOLSETS

    agents = delegating_agents()
    agents["assistant"] = dataclasses.replace(agents["assistant"], available=ALL_TOOLSETS, resident=["memory"])
    assistant = await _started(_config(tmp_path, agents=agents))
    try:
        entry = assistant.unattended_reach().agents[0]
        assert entry.resident == ("memory",)
        assert "scheduling" in entry.deferred
    finally:
        assistant._state.close()


async def test_unattended_reach_reports_composed_sub_agents_only_when_capabilities_is_held(tmp_path):
    with_capabilities = await _started(_config(tmp_path / "with", agents=delegating_agents()))
    agents = delegating_agents()
    agents["assistant"] = dataclasses.replace(
        agents["assistant"],
        available=[name for name in agents["assistant"].available if name != "capabilities"],
        resident=[name for name in agents["assistant"].resident if name != "capabilities"],
    )
    without = await _started(_config(tmp_path / "without", agents=agents))
    try:
        reach = with_capabilities.unattended_reach()
        assert reach.composed_denied == reach.agents[0].denied
        assert without.unattended_reach().composed_denied is None
    finally:
        with_capabilities._state.close()
        without._state.close()


async def test_unattended_reach_reports_each_agents_own_step_limit(tmp_path):
    agents = delegating_agents()
    agents["assistant"] = dataclasses.replace(agents["assistant"], max_iterations=25)
    assistant = await _started(_config(tmp_path, agents=agents, max_iterations=7))
    try:
        entry, *workers = assistant.unattended_reach().agents
        assert entry.max_iterations == 25
        assert workers and all(worker.max_iterations == 7 for worker in workers)
    finally:
        assistant._state.close()


async def test_unattended_reach_refuses_before_policies_resolve(tmp_path):
    assistant = await Assistant.create(
        _config(tmp_path, agents=delegating_agents()),
        FakeChannel(),
        client_factory=lambda cid: MockAsyncModelClient([]),
    )
    with pytest.raises(RuntimeError):
        assistant.unattended_reach()


async def test_live_state_carries_unattended_reach(tmp_path):
    assistant = await _started(_config(tmp_path, agents=delegating_agents()))
    try:
        assert assistant._state.unattended_reach() == assistant.unattended_reach()
    finally:
        assistant._state.close()


async def test_unattended_reach_lists_every_installed_toolset_a_composed_sub_agent_may_hold(tmp_path):
    """compose_subagent draws from the whole registry, so an undeclared toolset is reachable too."""
    assistant = await _started(_config(tmp_path, agents=delegating_agents()))
    try:
        reach = assistant.unattended_reach()
        declared = {name for agent in reach.agents for name in (*agent.resident, *agent.deferred)}
        assert set(reach.composable) - declared, "the registry should hold a toolset no agent declares"
        assert "capabilities" not in reach.composable
        assert not {"skills", "lifecycle", "profile"} & set(reach.composable)  # entry-point-only
    finally:
        assistant._state.close()


async def test_unattended_reach_reports_no_composition_when_max_depth_is_zero(tmp_path):
    settings = {**_config(tmp_path).toolset_settings, "capabilities": {"max_depth": 0}}
    assistant = await _started(_config(tmp_path, agents=delegating_agents(), toolset_settings=settings))
    try:
        reach = assistant.unattended_reach()
        assert reach.composable is None and reach.composed_denied is None
    finally:
        assistant._state.close()


async def test_unattended_reach_reports_the_entry_agents_skills_as_held(tmp_path):
    """The entry agent is a SkillAgent, so a skill is held from the first turn, never loaded on demand."""
    from kokua.config.schema import ALL_TOOLSETS

    config = _config(tmp_path, agents=delegating_agents())
    _write_skill(config)
    agents = dict(config.agents)
    agents["assistant"] = dataclasses.replace(agents["assistant"], available=ALL_TOOLSETS, resident=["memory"])
    assistant = await _started(dataclasses.replace(config, agents=agents))
    try:
        entry = assistant.unattended_reach().agents[0]
        assert entry.skills == ("weekly-digest",)
        assert "weekly-digest" not in entry.deferred and "weekly-digest" not in entry.resident
    finally:
        assistant._state.close()


async def test_get_scheduled_task_reports_reach_through_the_real_toolset_build(tmp_path):
    from kokua.registry.context import ToolsetContext
    from kokua.toolsets.scheduling import TOOLSET

    assistant = await _started(_config(tmp_path, agents=delegating_agents()))
    try:
        context = ToolsetContext(state=assistant._state, agent=None, agent_name="assistant")
        tools = {fn.__name__: fn for fn in TOOLSET.build(context)}
        await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t")
        out = await tools["get_scheduled_task"]("t")
        assert "runs as: assistant, unattended" in out
        assert "assistant holds: memory" in out
    finally:
        assistant._state.close()
