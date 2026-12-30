"""Scheduled tasks wired into a live assistant."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from kokua.config import store
from kokua.core.assistant import Assistant
from tests.channels import FakeChannel, _config
from tests.helpers import MockAsyncModelClient


async def test_create_registers_scheduling_tools(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    await assistant._agent.load_tool_group("scheduling")  # the shipped entry agent defers it
    names = {getattr(fn, "__name__", None) for fn in assistant._agent._effective_tools(None)}
    assert {
        "schedule_task",
        "list_scheduled_tasks",
        "get_scheduled_task",
        "update_scheduled_task",
        "cancel_scheduled_task",
        "get_task_runs",
    } <= names


async def test_list_tasks_reports_the_persisted_config(tmp_path):
    cfg = _config(tmp_path)
    store.write_task(
        cfg.config_path,
        "brief",
        {
            "prompt": "summarize inbox",
            "schedule": {"type": "interval", "seconds": 3600},
            "max_conversations": 1,
            "created_at": "2026-08-01T00:00:00",
            "enabled": True,
        },
    )
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))

    items = assistant.list_tasks()

    assert len(items) == 1 and items[0]["name"] == "brief"


async def test_task_action_disables_a_task_through_the_shared_service(tmp_path):
    """The panel's actions go through the one TaskService, so the file and the live scheduler agree."""
    cfg = _config(tmp_path)
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    store.write_task(
        cfg.config_path,
        "brief",
        {
            "prompt": "p",
            "schedule": {"type": "interval", "seconds": 3600},
            "created_at": "x",
            "enabled": True,
        },
    )

    assistant.task_action("disable", "brief")

    assert store.load_tasks(cfg.config_path)[0]["enabled"] is False
    assert assistant.list_tasks()[0]["status"] == "disabled"


def _write_brief(cfg):
    store.write_task(
        cfg.config_path,
        "brief",
        {"prompt": "p", "schedule": {"type": "interval", "seconds": 3600}, "created_at": "x", "enabled": True},
    )


async def test_deleting_a_task_keeps_its_conversations_and_releases_them(tmp_path):
    cfg = _config(tmp_path)
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    _write_brief(cfg)
    run = assistant._book.new_session(title="brief", task_id="brief")

    assistant.task_action("delete", "brief")

    assert store.load_tasks(cfg.config_path) == []
    assert assistant._book.exists(run.key)
    assert assistant._book.sessions_for_task("brief") == []


async def test_deleting_a_task_with_its_conversations_leaves_every_other_one(tmp_path):
    """The viewed run is among the deleted, so the view has to land on a conversation that survives."""
    cfg = _config(tmp_path)
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    _write_brief(cfg)
    mine = assistant._book.new_session(title="mine")
    runs = [assistant._book.new_session(title="brief", task_id="brief") for _ in range(3)]
    await assistant.select_conversation(runs[1].key)

    await assistant.delete_task_with_conversations("brief")

    assert store.load_tasks(cfg.config_path) == []
    assert not any(assistant._book.exists(run.key) for run in runs)
    assert assistant._book.exists(mine.key)
    assert assistant._book.exists(assistant.active_id)


async def test_deleting_an_unknown_task_with_its_conversations_deletes_nothing(tmp_path):
    import pytest
    from kokua.scheduling import TaskNotFound

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    stranded = assistant._book.new_session(title="brief", task_id="brief")

    with pytest.raises(TaskNotFound):
        await assistant.delete_task_with_conversations("brief")

    assert assistant._book.exists(stranded.key)


async def test_task_action_rejects_an_unknown_action(tmp_path):
    """The action arrives from the browser, so it is checked against an allowlist rather than
    dispatched on whatever string was sent."""
    import pytest

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    with pytest.raises(ValueError):
        assistant.task_action("drop_table", "brief")


async def test_create_arms_persisted_tasks_and_retires_past_once(tmp_path):
    cfg = _config(tmp_path)
    store.write_task(
        cfg.config_path,
        "o",
        {
            "prompt": "p",
            "schedule": {"type": "once", "at": "2000-01-01T00:00:00"},
            "created_at": "x",
            "enabled": True,
        },
    )
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()
    # Past-due one-shot was retired in place during boot arming, not deleted.
    record = store.load_tasks(cfg.config_path)[0]
    assert record["name"] == "o" and record["enabled"] is False


async def test_the_configured_default_cap_reaches_the_task_service(tmp_path):
    """The default is read at fire time, not captured at construction, so a settings change reaches
    the next firing without a restart."""
    from tests.channels import planning_settings

    cfg = _config(tmp_path, toolset_settings={**planning_settings(), "scheduling": {"max_task_conversations": 2}})
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))

    assert assistant._state.tasks.default_max_conversations() == 2

    cfg.toolset_settings["scheduling"]["max_task_conversations"] = 5
    assert assistant._state.tasks.default_max_conversations() == 5


async def test_a_config_without_a_scheduling_section_falls_back_to_the_declared_default(tmp_path):
    """Only ``resolve_config`` seeds a section for every declared toolset, so a config built any other
    way must still produce the cap the toolset declares rather than an unlimited one."""
    from kokua.toolsets.scheduling import DEFAULT_MAX_TASK_CONVERSATIONS

    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assert assistant._state.tasks.default_max_conversations() == DEFAULT_MAX_TASK_CONVERSATIONS


async def test_task_action_stops_a_running_firing_through_the_shared_service(tmp_path):
    """The panel's Stop button reaches the tracker the same way its other buttons reach the file:
    through the one TaskService, so the tool and the panel cannot disagree about what stopping means."""
    cfg = _config(tmp_path)
    assistant = await Assistant.create(cfg, FakeChannel(), client=MockAsyncModelClient([]))
    store.write_task(
        cfg.config_path,
        "brief",
        {
            "prompt": "p",
            "schedule": {"type": "interval", "seconds": 3600},
            "created_at": "x",
            "enabled": True,
        },
    )
    asked: list[str] = []
    assistant._tasks = replace(assistant._tasks, stop_run=lambda name: (asked.append(name), (1, False))[1])

    assistant.task_action("stop", "brief")

    assert asked == ["brief"]
    assert store.load_tasks(cfg.config_path)[0].get("enabled", True) is True  # a stop is not a disable


async def test_the_task_service_stops_runs_through_the_assistants_tracker(tmp_path):
    """The service's canceller is wired to the live tracker, which is the half a unit test of either
    side cannot see."""
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))

    assert assistant._tasks.stop_run.__self__ is assistant


class _TaskCapturingChannel(FakeChannel):
    def __init__(self):
        super().__init__()
        self.task_pushes: list[list] = []

    async def send_tasks(self, items):
        self.task_pushes.append(items)


async def _settle() -> None:
    """Let a push scheduled onto the loop run: one pass to create its task, more for the task to finish."""
    for _ in range(3):
        await asyncio.sleep(0)


async def test_a_task_written_outside_the_page_reaches_its_task_list(tmp_path):
    """A task the model schedules mid-chat never passes through the page's own task controls, so the
    service's write has to push the list itself. Without it a first task stays invisible: the Tasks
    section, and the refresh button inside it, are hidden while the list is empty."""
    channel = _TaskCapturingChannel()
    assistant = await Assistant.create(_config(tmp_path), channel, client=MockAsyncModelClient([]))
    await assistant.start()
    channel.task_pushes.clear()

    assistant._tasks.create("summarize inbox", {"type": "interval", "seconds": 3600}, name="brief")
    await _settle()

    assert [[item["name"] for item in push] for push in channel.task_pushes] == [["brief"]]
    assistant._state.close()


async def test_a_channel_without_a_task_list_is_not_told(tmp_path):
    assistant = await Assistant.create(_config(tmp_path), FakeChannel(), client=MockAsyncModelClient([]))
    await assistant.start()

    assistant._tasks.create("p", {"type": "interval", "seconds": 3600}, name="brief")  # must not raise
    await _settle()

    assistant._state.close()


async def test_a_live_firing_sends_the_stored_prompt_and_is_recorded(tmp_path):
    from kokua.scheduling import RunOutcome, load_runs

    cfg = _config(tmp_path)
    store.write_task(
        cfg.config_path,
        "brief",
        {
            "prompt": "summarize inbox",
            "schedule": {"type": "interval", "seconds": 3600},
            "created_at": "x",
            "enabled": True,
        },
    )
    client = MockAsyncModelClient(["done"])
    assistant = await Assistant.create(cfg, FakeChannel(), client=client)
    await assistant.start()

    # What a run-now job calls, awaited directly so the test does not wait on the real scheduler.
    await assistant._tasks._fire("brief", {"type": "interval", "seconds": 3600}, rearm=False)

    runs = load_runs(cfg.task_runs_path, "brief")
    assert [run.outcome for run in runs] == [RunOutcome.COMPLETED]
    sent = [m for m in client.messages if m.get("role") == "user"]
    assert sent[-1]["content"] == "summarize inbox"
    assistant._state.close()
