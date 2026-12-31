"""The side-effect-free config check, the report of what changed, and the assistant scheduling, draining,
and ending itself for a reload or restart."""

import asyncio

import pytest
from aimu.aio.channels.base import ChannelMessage
from aimu.sessions import TinyDBSessionStore

from kokua.channels.web import streaming_conversation
from kokua.config.file import ConfigError
from kokua.config.paths import config_path
from kokua.config.schema import AgentConfig, AssistantConfig
from kokua.core import lifecycle
from kokua.core.assistant import Assistant
from kokua.core.lifecycle import (
    Action,
    AlreadyPending,
    ChangeReport,
    LifecyclePending,
    Refused,
    Request,
    Scheduled,
    Unsupported,
    flatten_toml,
    prepare,
)
from tests.channels import FakeChannel, _config
from tests.fakes import _StreamsToolRequestOnce
from tests.helpers import BlockingModelClient, MockAsyncModelClient, settle_background

STARTUP = "[assistant]\ngenerate_titles = true\n"


def valid_config(**overrides):
    return AssistantConfig(agents={"assistant": AgentConfig(available=["time"])}, **overrides)


def check(
    now_text,
    *,
    config=None,
    resolve=None,
    flag_keys=frozenset(),
    pinned=None,
    running=None,
    startup=STARTUP,
    process_text=None,
):
    config_path().write_text(now_text, encoding="utf-8")
    config = config or valid_config()
    return prepare(
        running or config,
        resolve or (lambda: config),
        startup_text=startup,
        flag_keys=flag_keys,
        pinned_toolsets=lifecycle.installed_toolset_names() if pinned is None else pinned,
        process_text=process_text,
    )


def test_prepare_reports_changed_keys():
    prepared = check("[assistant]\ngenerate_titles = false\n")
    assert prepared.report.changed == ("assistant.generate_titles",)
    assert prepared.errors == ()
    assert prepared.config is not None
    assert prepared.text == "[assistant]\ngenerate_titles = false\n"


def test_prepare_marks_locked_keys():
    running = valid_config(locked_config_keys=["agents.*"])
    prepared = check('[agents.coder.tools]\navailable = ["web"]\n', running=running)
    assert "agents.coder.tools.available" in prepared.report.locked


def test_a_task_key_the_scheduler_wrote_is_a_change_and_not_a_locked_one():
    """`scheduling.task.*` is locked by default, but `TaskService` writes those keys itself: a one-shot that
    fires retires in place. The locked flag reports who edited the file, so it must say nothing about them."""
    from kokua.config.schema import DEFAULT_LOCKED_CONFIG_KEYS
    from kokua.core.lifecycle_commands import describe_report
    from kokua.scheduling import TaskService
    from tests.scheduling.test_tasks import FakeScheduler, _noop_fire

    path = config_path()
    path.write_text(
        '[scheduling.task.brief]\nprompt = "p"\nschedule = { type = "once", at = "2026-12-01T09:00" }\n',
        encoding="utf-8",
    )
    startup = path.read_text(encoding="utf-8")
    tasks = TaskService(FakeScheduler(), path, _noop_fire, default_max_conversations=lambda: 3)
    tasks._retire(tasks._lookup("brief"))  # what a one-shot's own firing writes

    config = valid_config(locked_config_keys=list(DEFAULT_LOCKED_CONFIG_KEYS))
    prepared = prepare(
        config,
        lambda: config,
        startup_text=startup,
        flag_keys=frozenset(),
        pinned_toolsets=lifecycle.installed_toolset_names(),
    )

    assert "scheduling.task.brief.enabled" in prepared.report.changed
    assert prepared.report.locked == ()
    described = describe_report(prepared.report)
    assert "Locked" not in described and "by hand" not in described
    assert "scheduling.task.brief.enabled" in described


def test_prepare_lists_process_level_keys():
    prepared = check("[web]\nport = 9000\n")
    assert "web.port" in prepared.report.process_level
    assert "web.port" in prepared.report.changed


def test_prepare_reads_the_file_the_running_config_was_loaded_from(tmp_path):
    """`--config` and `$KOKUA_CONFIG` name a file other than `$KOKUA_HOME/config.toml`, and that file is the
    one the startup text was read from and the one a reload re-reads."""
    elsewhere = tmp_path / "elsewhere.toml"
    elsewhere.write_text("[assistant]\ngenerate_titles = false\n", encoding="utf-8")
    config = valid_config(config_path=elsewhere)
    prepared = prepare(
        config,
        lambda: config,
        startup_text=STARTUP,
        flag_keys=frozenset(),
        pinned_toolsets=lifecycle.installed_toolset_names(),
    )
    assert prepared.report.changed == ("assistant.generate_titles",)


def test_keep_process_level_leaves_each_process_level_key_as_it_was(tmp_path):
    running = valid_config()
    edited = valid_config(
        host="0.0.0.0", port=9001, frontend="web", log_level="DEBUG", data_dir=tmp_path / "moved", agent_cache_cap=3
    )
    kept = lifecycle.keep_process_level(edited, running)
    assert (kept.host, kept.port, kept.frontend, kept.log_level, kept.data_dir) == (
        running.host,
        running.port,
        running.frontend,
        running.log_level,
        running.data_dir,
    )
    assert kept.agent_cache_cap == 3  # everything else is the new config's


def test_prepare_diffs_process_level_keys_against_the_process_start():
    """After a reload, `startup_text` is what that reload read; `process_text` is what the process started with."""
    reloaded = "[web]\nport = 9000\n"
    prepared = check(reloaded, startup=reloaded, process_text=STARTUP)
    assert prepared.report.changed == ()
    assert prepared.report.process_level == ("web.port",)
    assert not prepared.report.empty


def test_prepare_lists_flag_overridden_keys():
    prepared = check('[assistant]\nmodel = "x:y"\n', flag_keys=frozenset({"assistant.model"}))
    assert "assistant.model" in prepared.report.flag_overridden


@pytest.mark.parametrize("after_a_reload", [False, True])
def test_a_process_level_key_a_flag_overrides_is_reported_only_as_overridden(after_a_reload):
    """`--port` beats `[web].port` on every start, so a restart neither needs to apply the file's value nor
    applies it, and after a reload the key is still overridden though no longer in `changed`."""
    from kokua.core.lifecycle_commands import describe_report

    edited = "[web]\nport = 9000\n"
    prepared = check(
        edited,
        flag_keys=frozenset({"web.port"}),
        startup=edited if after_a_reload else STARTUP,
        process_text=STARTUP,
    )

    assert prepared.report.flag_overridden == ("web.port",)
    for restarted in (False, True):
        described = describe_report(prepared.report, restarted=restarted)
        assert "Needs a restart" not in described
        assert "Applied by the restart" not in described
        assert "flag overrides these" in described and "web.port" in described


def test_prepare_reports_plugin_drift(monkeypatch):
    pinned = lifecycle.installed_toolset_names()
    monkeypatch.setattr(lifecycle, "installed_toolset_names", lambda: pinned | {"newthing"})
    prepared = check(STARTUP, pinned=pinned)
    assert prepared.report.plugins_added == ("newthing",)
    assert prepared.report.plugins_removed == ()
    assert not prepared.report.empty


def test_prepare_refuses_unknown_toolset():
    config = AssistantConfig(agents={"assistant": AgentConfig(available=["nosuchtoolset"])})
    prepared = check(STARTUP, config=config)
    assert prepared.errors
    assert "nosuchtoolset" in prepared.errors[0]
    assert prepared.config is None


def test_prepare_refuses_malformed_gate_entry():
    from kokua.core.agents import gate_entry_grammar_fault

    config = valid_config(default_confirm=["a.b.c"])
    prepared = check(STARTUP, config=config)
    assert gate_entry_grammar_fault("a.b.c") in prepared.errors[0]
    assert prepared.config is None


def test_prepare_refuses_gate_entry_naming_no_toolset():
    prepared = check(STARTUP, config=valid_config(default_confirm=["nosuch.tool"]))
    assert "nosuch" in prepared.errors[0]


@pytest.mark.parametrize("error", [ConfigError("bad toml"), FileNotFoundError("config.toml is gone")])
def test_prepare_turns_parse_and_io_errors_into_errors(error):
    def resolve():
        raise error

    prepared = check(STARTUP, resolve=resolve)
    assert str(error) in prepared.errors[0]
    assert prepared.config is None


def test_prepare_reports_invalid_toml_in_the_file():
    prepared = check("[assistant\n")
    assert prepared.config is None
    assert "TOML" in prepared.errors[0]


def test_prepare_opens_nothing(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("prepare must open nothing")

    monkeypatch.setattr("kokua.registry.context.LiveState", boom)
    monkeypatch.setattr("kokua.registry.context.DocumentStore", boom)
    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", boom)
    assert check(STARTUP).errors == ()


def test_flatten_toml_keeps_array_of_tables_whole():
    text = '[agents.coder.tools]\navailable = ["web"]\n\n[[mcp.server]]\nname = "a"\n\n[[mcp.server]]\nname = "b"\n'
    flat = flatten_toml(text)
    assert flat["agents.coder.tools.available"] == ["web"]
    assert flat["mcp.server"] == [{"name": "a"}, {"name": "b"}]


def test_empty_report():
    assert ChangeReport().empty


def test_note_round_trip_and_consume_deletes(tmp_path):
    path = tmp_path / "data" / "lifecycle-note.json"
    lifecycle.write_note(path, lifecycle.Note(conversation_id="abc", text="Reloaded."))

    assert lifecycle.consume_note(path) == lifecycle.Note(conversation_id="abc", text="Reloaded.")
    assert not path.exists()
    assert lifecycle.consume_note(path) is None


def test_consume_note_drops_malformed_file(tmp_path):
    path = tmp_path / "lifecycle-note.json"
    path.write_text("{not json", encoding="utf-8")

    assert lifecycle.consume_note(path) is None
    assert not path.exists()


def test_consume_note_drops_a_file_with_the_wrong_shape(tmp_path):
    path = tmp_path / "lifecycle-note.json"
    path.write_text('{"conversation_id": 3, "text": "x"}', encoding="utf-8")

    assert lifecycle.consume_note(path) is None
    assert not path.exists()


# --- The assistant schedules, drains, and ends itself -------------------------------------------------


class FakeHost:
    """A front end's lifecycle seam that records what it was handed and does nothing else."""

    def __init__(self, supports=frozenset(Action)):
        self.supports = frozenset(supports)
        self.held = None
        self.holds = []
        self.withdrawals = 0

    def hold(self, request):
        self.held = request
        self.holds.append(request)

    def withdraw(self):
        self.held = None
        self.withdrawals += 1


class QueueChannel(FakeChannel):
    """A channel that stays open until a test closes it, delivering whatever the test puts in ``inbox``.

    Every plain send is also put on ``outbox``, so a test can wait for the serve loop's answer to a
    message instead of guessing how long the loop takes to read it. Putting None closes the channel.
    """

    def __init__(self):
        super().__init__()
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.outbox: asyncio.Queue = asyncio.Queue()

    async def receive(self):
        while (text := await self.inbox.get()) is not None:
            yield ChannelMessage(text=text, sender="fake", channel="fake")

    async def send(self, content, *, reply_to=None) -> None:
        await super().send(content, reply_to=reply_to)
        self.outbox.put_nowait(self.sent[-1])


class _RequestsLifecycleClient(BlockingModelClient):
    """A turn that asks for a reload from inside itself, the way the lifecycle tool will, and then waits for
    ``release`` before replying, so the test can watch what the request did meanwhile."""

    def __init__(self):
        super().__init__("done")
        self.assistant = None
        self.answer = None
        self.requested = asyncio.Event()

    async def _chat_streamed(self, user_message, generate_kwargs=None, use_tools=True, images=None):
        self.answer = await self.assistant.request_lifecycle(
            Action.RELOAD, source="tool", conversation_id=streaming_conversation.get()
        )
        self.requested.set()
        async for chunk in super()._chat_streamed(user_message, generate_kwargs, use_tools, images=images):
            yield chunk


def resolving(config, *, fail_after=None):
    """A ``resolve`` answering ``config``, raising ``ConfigError`` once it has answered ``fail_after`` times."""
    calls = []

    def resolve():
        calls.append(None)
        if fail_after is not None and len(calls) > fail_after:
            raise ConfigError("config.toml has a bad key")
        return config

    resolve.calls = calls
    return resolve


async def lifecycle_assistant(
    tmp_path, channel, *, host=None, client=None, client_factory=None, fail_after=None, **overrides
):
    config = _config(tmp_path, **overrides)
    resolve = resolving(config, fail_after=fail_after)
    assistant = await Assistant.create(
        config,
        channel,
        client=client,
        client_factory=client_factory,
        lifecycle=host,
        resolve=resolve if host is not None else None,
        startup_text=config_path().read_text(encoding="utf-8"),
    )
    return assistant, resolve


async def start_blocked_turn(channel, client):
    """Send a message whose turn holds the gate until ``client.release`` is set."""
    channel.inbox.put_nowait("work")
    await client.started.wait()


def stored_session(config, conversation_id):
    """A conversation as saved, read through a fresh store since ``run`` closes its own."""
    store = TinyDBSessionStore(str(config.sessions_path))
    try:
        return store.get(conversation_id)
    finally:
        store.close()


async def test_request_without_host_is_unsupported(tmp_path):
    assistant, _ = await lifecycle_assistant(tmp_path, FakeChannel(), client=MockAsyncModelClient([]))
    answer = await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=None)
    assert answer == Unsupported(Action.RELOAD)

    host = FakeHost(supports={Action.RELOAD})
    assistant, _ = await lifecycle_assistant(tmp_path, FakeChannel(), host=host, client=MockAsyncModelClient([]))
    answer = await assistant.request_lifecycle(Action.RESTART, source="command", conversation_id=None)
    assert answer == Unsupported(Action.RESTART)
    assert host.holds == []


async def test_a_host_without_a_resolve_is_refused_at_create(tmp_path):
    with pytest.raises(ValueError):
        await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]), lifecycle=FakeHost())


async def test_the_toolsets_reach_request_lifecycle_through_live_state(tmp_path):
    assistant, _ = await lifecycle_assistant(tmp_path, FakeChannel(), client=MockAsyncModelClient([]))
    assert assistant._state.request_lifecycle == assistant.request_lifecycle


async def test_request_refused_when_prepare_has_errors(tmp_path):
    host = FakeHost()
    assistant, _ = await lifecycle_assistant(
        tmp_path, FakeChannel(), host=host, client=MockAsyncModelClient([]), fail_after=0
    )
    answer = await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=None)
    assert answer == Refused(("config.toml has a bad key",))
    assert host.holds == []


async def test_tool_request_waits_for_its_own_turn(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    client = _RequestsLifecycleClient()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    client.assistant = assistant
    conversation_id = assistant.active_id
    run = asyncio.create_task(assistant.run())

    channel.inbox.put_nowait("reload yourself")
    await client.requested.wait()
    assert isinstance(client.answer, Scheduled)
    assert client.answer.waiting == ()
    assert host.holds == [Request(Action.RELOAD, "tool", conversation_id, force=False, report=client.answer.report)]
    assert not run.done()

    client.release.set()
    # Returns normally: the serve loop is cancelled, and run() must not hand that cancellation on.
    await asyncio.wait_for(run, timeout=5)
    # The turn ran to its end before the serve loop did: a turn still running at teardown is cancelled,
    # and it would have saved "(stopped)" and a partial reply instead.
    assert "(stopped)" not in channel.sent
    assert stored_session(assistant._config, conversation_id).messages[-1]["content"] == "done"
    assert host.held is not None


async def test_waits_for_other_conversations_turns(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    blocking = BlockingModelClient()
    clients = {}

    def factory(conversation_id):
        return clients.setdefault(conversation_id, MockAsyncModelClient([]) if not clients else blocking)

    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client_factory=factory)
    run = asyncio.create_task(assistant.run())
    await assistant.start()
    first = assistant.active_id
    busy = await assistant.new_conversation()
    await start_blocked_turn(channel, blocking)
    await assistant.select_conversation(first)

    answer = await assistant.request_lifecycle(Action.RESTART, source="command", conversation_id=first)
    assert answer == Scheduled(answer.report, waiting=(busy,))

    # Still serving while it waits: a message gets the pending reply, not a turn.
    channel.inbox.put_nowait("anything")
    assert "restart" in await channel.outbox.get()
    assert not run.done()

    blocking.release.set()
    await asyncio.wait_for(run, timeout=5)
    assert stored_session(assistant._config, busy).messages[-1]["content"] == "done"


async def test_new_message_refused_while_pending(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=assistant.active_id)

    for text in ("a plain message", "/plan a workflow command"):
        channel.inbox.put_nowait(text)
        reply = await channel.outbox.get()
        assert "reload" in reply and "pending" in reply
    # One turn, the one being waited on: neither message started a turn or joined the running one.
    assert assistant._turn_seq == 1
    bus = assistant._tracker.get(assistant.active_id).bus
    assert bus is not None and bus.peek_undelivered() == []

    with pytest.raises(LifecyclePending):
        await assistant.retry_turn(assistant.active_id, 0)

    client.release.set()
    await asyncio.wait_for(run, timeout=5)


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(lambda assistant, cid: assistant.delete_conversation(cid), id="delete"),
        pytest.param(lambda assistant, cid: assistant.truncate_conversation(cid, 0), id="truncate"),
        pytest.param(lambda assistant, cid: assistant.rename_conversation(cid, "New", replacing=None), id="rename"),
        pytest.param(lambda assistant, cid: assistant.apply_settings({}), id="settings"),
        pytest.param(lambda assistant, cid: assistant.retry_turn(cid, 0), id="retry"),
    ],
)
async def test_gate_taking_operations_refuse_while_pending(tmp_path, operation):
    """Each would queue behind the drain on the gate, and a front end awaits it on the task reading its
    socket; refusing at once is what keeps that task reading. Bounded by a timeout so a regression fails
    here rather than hanging the suite."""
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    other = await assistant.new_conversation()
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=None)

    with pytest.raises(LifecyclePending) as refused:
        await asyncio.wait_for(operation(assistant, other), timeout=5)
    assert refused.value.action == Action.RELOAD
    assert assistant._book.exists(other)

    client.release.set()
    await asyncio.wait_for(run, timeout=5)


async def test_synchronous_gate_taking_operations_refuse_while_pending(tmp_path):
    """The two that start background work: a regenerated title and a task run now would each queue behind
    the drain and be cancelled with the assistant, so they refuse up front too."""
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    await assistant.request_lifecycle(Action.RESTART, source="command", conversation_id=None)

    with pytest.raises(LifecyclePending):
        assistant.regenerate_title(assistant.active_id)
    assert not assistant._titles._tasks
    with pytest.raises(LifecyclePending):
        assistant.task_action("run", "anything")
    # Actions that touch no turn stay available: this one fails on the unknown name, not on the request.
    with pytest.raises(Exception) as other:
        assistant.task_action("disable", "anything")
    assert not isinstance(other.value, LifecyclePending)

    client.release.set()
    await asyncio.wait_for(run, timeout=5)


async def test_an_approval_reply_still_reaches_a_waited_turn(tmp_path):
    """The drain waits on a turn that waits on an approval, so the reply has to get through while the
    request is pending, or neither would ever finish."""
    host = FakeHost()
    channel = QueueChannel()
    client = _StreamsToolRequestOnce("update_config", {"section": "planning", "key": "plan_review", "value": "true"})
    assistant, _ = await lifecycle_assistant(
        tmp_path, channel, host=host, client=client, default_confirm=["config.update_config"]
    )
    asked = asyncio.Event()

    async def prompt_and_wait(name, arguments, *, agent=None, conversation_id=None, prompt_id=None):
        asked.set()

    assistant._ui.ask_approval = prompt_and_wait
    conversation_id = assistant.active_id
    run = asyncio.create_task(assistant.run())

    channel.inbox.put_nowait("turn planning review on")
    await asked.wait()
    assert isinstance(
        await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=conversation_id), Scheduled
    )
    channel.inbox.put_nowait("y")
    await asyncio.wait_for(run, timeout=5)

    stored = stored_session(assistant._config, conversation_id).messages
    answer = next(m for m in stored if m.get("role") == "tool" and m.get("tool_call_id") == "x")
    assert "denied" not in answer["content"].lower() and "stopped" not in answer["content"].lower()
    assert host.held is not None


async def test_stop_while_pending_cancels_every_waited_turn(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    background, viewed = BlockingModelClient(), BlockingModelClient()
    order = [background, viewed]
    clients = {}

    def factory(conversation_id):
        return clients.setdefault(conversation_id, order[len(clients)])

    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client_factory=factory)
    run = asyncio.create_task(assistant.run())
    await assistant.start()
    await start_blocked_turn(channel, background)
    await assistant.new_conversation()
    await start_blocked_turn(channel, viewed)
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=assistant.active_id)

    channel.inbox.put_nowait("/stop")
    # Neither turn is ever released: only a stop reaching both lets the drain finish.
    await asyncio.wait_for(run, timeout=5)
    assert not background.release.is_set() and not viewed.release.is_set()
    assert host.held is not None


async def test_a_firing_queued_during_the_wait_never_runs(tmp_path):
    """The hold is kept until teardown, so a firing queued behind it dies with the scheduler rather than
    running on an assistant whose store is about to close."""
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    client._responses.append("fired")
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    await assistant.request_lifecycle(Action.RESTART, source="command", conversation_id=assistant.active_id)

    queued = asyncio.Event()

    async def fire():
        queued.set()
        await assistant._proactive("scheduled work")

    assistant._scheduler.at(0, fire)
    await queued.wait()
    client.release.set()
    await asyncio.wait_for(run, timeout=5)

    assert client._call_count == 1
    assert "fired" not in channel.sent
    # The scheduler retires a one-shot as spent all the same, so the cancellation has to be said aloud.
    assert any("came due while a restart was pending" in text for text in channel.sent)


async def test_a_channel_closing_during_the_wait_leaves_the_request_with_the_host(tmp_path):
    """A page disconnecting mid-drain ends the assistant as any close does; the front end still holds the
    request and carries it out, so this assistant neither re-checks nor withdraws it on the way down."""
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    assistant, resolve = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=assistant.active_id)

    channel.inbox.put_nowait(None)
    await asyncio.wait_for(run, timeout=5)

    assert host.held is not None and host.withdrawals == 0
    assert len(resolve.calls) == 1
    assert "lifecycle" not in stored_session(assistant._config, assistant.active_id).metadata


async def test_withdraw_reopens_messages_and_calls_host_withdraw(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    client._responses.append("again")
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=assistant.active_id)

    assert assistant.withdraw_lifecycle() is True
    assert host.withdrawals == 1 and host.held is None
    assert assistant.withdraw_lifecycle() is False

    turn = assistant._tracker.get(assistant.active_id).handle
    client.release.set()
    await turn.task
    assert await channel.outbox.get() == "done"
    # The drain that would have ended the serve loop is gone, so the next message runs as a turn.
    channel.inbox.put_nowait("next")
    assert await channel.outbox.get() == "again"
    assert not run.done()

    channel.inbox.put_nowait(None)
    await asyncio.wait_for(run, timeout=5)


async def test_second_request_is_already_pending(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)

    first = await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=None)
    second = await assistant.request_lifecycle(Action.RESTART, source="tool", conversation_id=None)
    assert isinstance(first, Scheduled)
    assert second == AlreadyPending(Action.RELOAD)
    assert [request.action for request in host.holds] == [Action.RELOAD]

    client.release.set()
    await asyncio.wait_for(run, timeout=5)


async def test_carry_out_rechecks_and_keeps_running_on_failure(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    client._responses.append("still here")
    # Passes the check at schedule time, then fails the one made once the turns have drained.
    assistant, resolve = await lifecycle_assistant(tmp_path, channel, host=host, client=client, fail_after=1)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    conversation_id = assistant.active_id

    answer = await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=conversation_id)
    assert isinstance(answer, Scheduled)
    client.release.set()
    await assistant._lifecycle._carry_out_task

    assert len(resolve.calls) == 2
    assert host.withdrawals == 1 and host.held is None
    records = assistant._book.get(conversation_id).metadata["lifecycle"]
    assert "config.toml has a bad key" in records[-1]["text"]
    assert await channel.outbox.get() == "done"
    # The asker was told it was scheduled, so the failure is raised live too (a bare channel prints it).
    assert "config.toml has a bad key" in await channel.outbox.get()
    # Still serving, and taking turns again.
    channel.inbox.put_nowait("next")
    assert await channel.outbox.get() == "still here"
    assert not run.done()

    channel.inbox.put_nowait(None)
    await asyncio.wait_for(run, timeout=5)


async def test_force_skips_prepare(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    assistant, resolve = await lifecycle_assistant(
        tmp_path, channel, host=host, client=MockAsyncModelClient([]), fail_after=0
    )
    run = asyncio.create_task(assistant.run())
    await assistant.start()

    answer = await assistant.request_lifecycle(Action.RESTART, source="command", conversation_id=None, force=True)
    assert answer == Scheduled(ChangeReport(computed=False), waiting=())
    await asyncio.wait_for(run, timeout=5)
    assert resolve.calls == []
    assert host.held.force is True


async def test_start_consumes_note_into_conversation(tmp_path):
    channel = FakeChannel()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, client=MockAsyncModelClient([]))
    path = assistant._config.lifecycle_note_path
    lifecycle.write_note(path, lifecycle.Note(conversation_id=assistant.active_id, text="Restarted."))

    await assistant.start()

    assert not path.exists()
    assert assistant._book.get(assistant.active_id).metadata["lifecycle"][-1]["text"] == "Restarted."
    assert channel.sent == ["Restarted."]


class AlertingChannel(FakeChannel):
    def __init__(self):
        super().__init__()
        self.alerts = []

    async def send_notification(self, text, *, conversation_id=None, url=None, group=None):
        self.alerts.append((text, conversation_id))


async def test_a_note_for_the_conversation_on_screen_is_an_alert_with_no_link(tmp_path):
    channel = AlertingChannel()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, client=MockAsyncModelClient([]))
    note = lifecycle.Note(conversation_id=assistant.active_id, text="Reloaded.")
    lifecycle.write_note(assistant._config.lifecycle_note_path, note)

    await assistant.start()

    assert channel.alerts == [("Reloaded.", None)]
    assert channel.sent == []


async def test_a_startup_notice_is_grouped_so_a_reconnect_replaces_its_card(tmp_path, monkeypatch):
    """The web page keeps its cards across a reconnect, and each connection starts an assistant that raises
    the same notices again."""
    from kokua.core import startup_notices as notices_module

    monkeypatch.setattr(notices_module, "startup_notices", lambda config, state: ["First.", "Second."])
    groups = []

    class GroupingChannel(FakeChannel):
        async def send_notification(self, text, *, conversation_id=None, url=None, group=None):
            groups.append(group)

    for _ in range(2):
        assistant, _ = await lifecycle_assistant(tmp_path, GroupingChannel(), client=MockAsyncModelClient([]))
        await assistant.start()
        await assistant.aclose()

    assert groups[:2] == groups[2:]
    assert None not in groups and groups[0] != groups[1]


async def test_a_note_for_a_conversation_not_on_screen_is_an_alert_linked_to_it(tmp_path):
    """The new assistant opens on the conversation it adopts, which need not be the one that asked."""
    channel = AlertingChannel()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, client=MockAsyncModelClient([]))
    asker = assistant.active_id
    await assistant.new_conversation()
    assert assistant.active_id != asker
    sent_before = list(channel.sent)
    lifecycle.write_note(assistant._config.lifecycle_note_path, lifecycle.Note(conversation_id=asker, text="Reloaded."))

    await assistant.start()

    assert channel.alerts == [("Reloaded.", asker)]
    assert channel.sent == sent_before
    assert assistant._book.get(asker).metadata["lifecycle"][-1]["text"] == "Reloaded."


async def test_start_still_sends_a_note_whose_conversation_is_gone(tmp_path, caplog):
    channel = FakeChannel()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, client=MockAsyncModelClient([]))
    note = lifecycle.Note(conversation_id="gone", text="Reloaded.")
    lifecycle.write_note(assistant._config.lifecycle_note_path, note)

    with caplog.at_level("INFO", logger="kokua.core.lifecycle_runner"):
        await assistant.start()

    assert channel.sent == ["Reloaded."]
    assert not assistant._book.exists("gone")
    assert any("gone" in record.getMessage() for record in caplog.records)


async def test_a_typed_request_names_the_asking_conversation_and_a_tools_does_not(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    viewed = assistant.active_id

    typed = await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=viewed)
    assert typed.waiting == (viewed,)
    assistant.withdraw_lifecycle()
    from_tool = await assistant.request_lifecycle(Action.RELOAD, source="tool", conversation_id=viewed)
    assert from_tool.waiting == ()

    client.release.set()
    await asyncio.wait_for(run, timeout=5)


async def test_a_store_error_recording_the_note_does_not_fail_start(tmp_path, monkeypatch, caplog):
    channel = FakeChannel()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, client=MockAsyncModelClient([]))
    lifecycle.write_note(
        assistant._config.lifecycle_note_path, lifecycle.Note(conversation_id=assistant.active_id, text="Restarted.")
    )

    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(assistant._book, "record_lifecycle", broken)
    with caplog.at_level("WARNING", logger="kokua.core.lifecycle_runner"):
        await assistant.start()

    assert channel.sent == ["Restarted."]
    assert any("Could not record the lifecycle note" in record.getMessage() for record in caplog.records)


async def test_a_firing_arriving_while_pending_mints_no_conversation(tmp_path):
    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=assistant.active_id)
    before = len(assistant._book.summaries())

    await asyncio.wait_for(assistant._proactive("scheduled work", task_name="t", task_id="t"), timeout=5)

    assert len(assistant._book.summaries()) == before
    client.release.set()
    await asyncio.wait_for(run, timeout=5)


async def test_a_firing_refused_while_pending_raises_an_alert_naming_the_task(tmp_path):
    """A one-shot refused here is still retired by the scheduler's own bookkeeping, so without an alert it
    would vanish without a word."""
    from kokua.core import lifecycle_commands

    class AlertingChannel(QueueChannel):
        def __init__(self):
            super().__init__()
            self.alerts = []

        async def send_notification(self, text, *, conversation_id=None, url=None, group=None):
            self.alerts.append((text, group))

    host = FakeHost()
    channel = AlertingChannel()
    client = BlockingModelClient()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=assistant.active_id)

    await asyncio.wait_for(assistant._proactive("scheduled work", task_name="brief", task_id="brief"), timeout=5)

    assert channel.alerts == [(lifecycle_commands.skipped_firing(Action.RELOAD, "brief"), "brief")]
    assert "'brief'" in channel.alerts[0][0]
    client.release.set()
    await asyncio.wait_for(run, timeout=5)


async def test_run_now_is_refused_while_pending_and_the_tool_says_so(tmp_path):
    from kokua.scheduling import RunRefused
    from kokua.toolsets.scheduling import make_scheduling_tools

    host = FakeHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    tasks = assistant._tasks
    tools = {fn.__name__: fn for fn in make_scheduling_tools(tasks)}
    await tools["schedule_task"]("ping", "interval", interval_seconds=3600, name="r")
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=assistant.active_id)

    with pytest.raises(RunRefused):
        tasks.run_now("r")
    out = await tools["run_scheduled_task"]("r")
    assert out.startswith("Not started")

    client.release.set()
    await asyncio.wait_for(run, timeout=5)


async def test_a_front_end_that_cannot_withdraw_still_clears_pending(tmp_path, caplog):
    class BrokenHost(FakeHost):
        def withdraw(self):
            raise RuntimeError("socket gone")

    host = BrokenHost()
    channel = QueueChannel()
    client = BlockingModelClient()
    client._responses.append("still here")
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=client, fail_after=1)
    run = asyncio.create_task(assistant.run())
    await start_blocked_turn(channel, client)
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=assistant.active_id)

    with caplog.at_level("WARNING", logger="kokua.core.lifecycle_runner"):
        client.release.set()
        await assistant._lifecycle._carry_out_task

    assert assistant._lifecycle.pending is None
    assert any("could not withdraw" in record.getMessage() for record in caplog.records)
    channel.inbox.put_nowait(None)
    await asyncio.wait_for(run, timeout=5)


async def test_aclose_releases_an_assistant_that_never_started_and_is_safe_twice(tmp_path):
    """A front end falling back from a failed start releases that assistant without ever running it."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.aclose()
    await assistant.aclose()
    assert assistant._store._db._opened is False


# --- background workers and the drain (invariant 11) -------------------------------------------------


def start_worker(assistant, run) -> str:
    return assistant._background.start(assistant.active_id, "r", "research X", "research X", run)


async def test_a_restart_waits_for_background_workers(tmp_path):
    """A worker holds no gate reader, so the exclusive hold alone would not wait for it; the restart would
    cancel work the user asked for."""
    host = FakeHost()
    channel = QueueChannel()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=MockAsyncModelClient([]))
    run = asyncio.create_task(assistant.run())
    await assistant.start()
    release = asyncio.Event()

    async def research(handle):
        await release.wait()
        return "X is fine."

    start_worker(assistant, research)
    await assistant.request_lifecycle(Action.RESTART, source="command", conversation_id=assistant.active_id)

    # Still serving while it waits: a message gets the pending reply.
    channel.inbox.put_nowait("anything")
    assert "restart" in await asyncio.wait_for(channel.outbox.get(), timeout=2)
    assert not run.done() and not assistant.ending

    release.set()
    await asyncio.wait_for(run, timeout=5)
    assert host.held is not None


async def test_stop_while_pending_reaches_background_workers(tmp_path):
    """The terminal has no per-worker stop control, so without this a drain on a long worker could not be ended."""
    host = FakeHost()
    channel = QueueChannel()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=MockAsyncModelClient([]))
    conversation_id = assistant.active_id
    run = asyncio.create_task(assistant.run())
    await assistant.start()

    async def forever(handle):
        await asyncio.Event().wait()

    start_worker(assistant, forever)
    await assistant.request_lifecycle(Action.RELOAD, source="command", conversation_id=conversation_id)
    channel.inbox.put_nowait("/stop")

    await asyncio.wait_for(run, timeout=5)
    assert host.held is not None
    owed = stored_session(assistant._config, conversation_id).metadata["background_owed"]
    assert [(entry["handle"], entry["outcome"]) for entry in owed] == [("bg-1", "stopped")]


async def test_a_result_arriving_while_pending_is_owed_and_runs_after_start(tmp_path):
    """No turn may start while a request is pending, and a restart would lose a queued one, so the result is
    kept in the conversation and becomes a turn on the next start."""
    host = FakeHost()
    channel = QueueChannel()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=MockAsyncModelClient([]))
    conversation_id = assistant.active_id
    run = asyncio.create_task(assistant.run())
    await assistant.start()
    release = asyncio.Event()

    async def research(handle):
        await release.wait()
        return "X is fine."

    start_worker(assistant, research)
    await assistant.request_lifecycle(Action.RESTART, source="command", conversation_id=conversation_id)
    release.set()
    await asyncio.wait_for(run, timeout=5)

    owed = stored_session(assistant._config, conversation_id).metadata["background_owed"]
    assert [(entry["handle"], entry["outcome"], entry["body"]) for entry in owed] == [("bg-1", "answer", "X is fine.")]

    client = MockAsyncModelClient(["Noted."])
    after = await Assistant.create(assistant._config, FakeChannel(), client=client)
    assert after.active_id == conversation_id
    await after._serve_channel()
    await settle_background(after)

    assert '[Background task bg-1 "r" finished]\nX is fine.' in [m["content"] for m in client.messages]
    assert "background_owed" not in after._book.get(conversation_id).metadata
    await after.aclose()


async def test_a_request_names_conversations_whose_background_workers_it_waits_on(tmp_path):
    """The drain waits on workers too, so a reply naming only turns would leave the user with nothing to /stop and
    no idea why the restart has not happened. From a tool too: the asking turn is waited on by design, its worker
    is not."""
    from kokua.core.lifecycle_commands import describe
    from kokua.toolsets.lifecycle import _tell

    host = FakeHost()
    channel = QueueChannel()
    assistant, _ = await lifecycle_assistant(tmp_path, channel, host=host, client=MockAsyncModelClient([]))
    run = asyncio.create_task(assistant.run())
    await assistant.start()
    conversation_id = assistant.active_id

    async def forever(handle):
        await asyncio.Event().wait()

    start_worker(assistant, forever)
    typed = await assistant.request_lifecycle(Action.RESTART, source="command", conversation_id=conversation_id)
    assistant.withdraw_lifecycle()
    from_tool = await assistant.request_lifecycle(Action.RESTART, source="tool", conversation_id=conversation_id)

    assert typed.waiting == (conversation_id,)
    assert from_tool.waiting == (conversation_id,)
    assert "turns or background tasks" in describe(typed) and "/stop ends them" in describe(typed)
    assert "turns or background tasks" in _tell(Action.RESTART, from_tool)
    channel.inbox.put_nowait("/stop")
    await asyncio.wait_for(run, timeout=5)
