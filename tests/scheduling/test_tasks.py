"""The task lifecycle: config writes paired with scheduler (un)arming, and the firing path.

These exercise ``TaskService`` directly, so they assert on records and raised errors. The sentences a
model reads are covered in ``tests/toolsets/test_scheduling.py``.
"""

import asyncio
import contextvars
import logging
from datetime import datetime, timedelta

import pytest

from kokua.config import store
from kokua.scheduling import (
    DuplicateName,
    FiringResult,
    InvalidRetention,
    RunOutcome,
    ScheduleInvalid,
    SchedulePast,
    TaskNotFound,
    TaskRun,
    TaskService,
    append_run,
    load_runs,
)


def _done(outcome=RunOutcome.COMPLETED, conversation_id=None):
    return FiringResult(outcome, conversation_id, datetime.now().astimezone())


class FakeScheduler:
    """Records at/cancel calls; a test can invoke a captured job to simulate a fire."""

    def __init__(self):
        self.jobs: dict[str, tuple[float, object]] = {}
        self.at_count: dict[str, int] = {}

    def at(self, delay, job, *, name):
        self.jobs[name] = (delay, job)
        self.at_count[name] = self.at_count.get(name, 0) + 1
        return name

    def cancel(self, name):
        return self.jobs.pop(name, None) is not None


async def _noop_fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
    _noop_fire.calls.append((prompt, task_name, max_conversations))
    _noop_fire.task_ids.append(task_id)
    return _done()


_noop_fire.calls = []
_noop_fire.task_ids = []

EVERY_MINUTE = {"type": "interval", "seconds": 60}
DAILY_NINE = {"type": "daily", "at": "09:00"}

_MINIMAL = "[agents.assistant.tools]\navailable = []\n"


def _make(tmp_path, fire=_noop_fire, default_max=0, body: str = _MINIMAL, **kwargs):
    """A service over a real config.toml, which is where tasks now live."""
    scheduler = FakeScheduler()
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    service = TaskService(scheduler, path, fire, default_max_conversations=lambda: default_max, **kwargs)
    return scheduler, path, service


# -- creating ----------------------------------------------------------------------------------------


def test_create_writes_the_task_under_its_name(tmp_path):
    scheduler, path, tasks = _make(tmp_path)

    record, delay = tasks.create("Summarize", EVERY_MINUTE, name="hourly")

    assert record["name"] == "hourly"
    assert "id" not in record
    assert [r["name"] for r in store.load_tasks(path)] == ["hourly"]
    assert "hourly" in scheduler.jobs and delay == 60


def test_create_rejects_a_duplicate_name(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("a", EVERY_MINUTE, name="dup")
    with pytest.raises(DuplicateName):
        tasks.create("b", EVERY_MINUTE, name="dup")


def test_create_rejects_an_empty_or_whitespace_only_name(tmp_path):
    """A blank name is not one a rename could ever produce, and it would still be stamped as the
    task_id on every conversation the task mints."""
    scheduler, path, tasks = _make(tmp_path)

    for bad_name in ("", "   "):
        with pytest.raises(ValueError):
            tasks.create("x", EVERY_MINUTE, name=bad_name)
    assert store.load_tasks(path) == []


def test_a_hand_written_task_is_armed_and_readable(tmp_path):
    body = _MINIMAL + '\n[scheduling.task.by-hand]\nprompt = "p"\nschedule = { type = "interval", seconds = 90 }\n'
    scheduler, path, tasks = _make(tmp_path, body=body)

    tasks.arm_all()

    assert tasks.get("by-hand")["prompt"] == "p"
    assert set(scheduler.jobs) == {"by-hand"}


def test_cancel_deletes_the_table(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("a", EVERY_MINUTE, name="doomed")

    tasks.cancel("doomed")

    assert store.load_tasks(path) == []
    assert scheduler.jobs == {}


def test_create_persists_and_arms(tmp_path):
    scheduler, path, tasks = _make(tmp_path)

    record, delay = tasks.create("do it", DAILY_NINE, name="brief")

    stored = store.load_tasks(path)
    assert len(stored) == 1 and stored[0]["name"] == "brief" and stored[0].get("max_conversations") is None
    assert stored[0]["schedule"] == DAILY_NINE
    assert "brief" in scheduler.jobs and delay > 0


def test_create_records_an_explicit_retention_cap(tmp_path):
    scheduler, path, tasks = _make(tmp_path)

    tasks.create("digest", DAILY_NINE, name="d", max_conversations=1)

    assert store.load_tasks(path)[0]["max_conversations"] == 1


def test_create_rejects_a_negative_retention_cap_and_writes_nothing(tmp_path):
    scheduler, path, tasks = _make(tmp_path)

    with pytest.raises(InvalidRetention):
        tasks.create("digest", DAILY_NINE, name="d", max_conversations=-1)
    assert store.load_tasks(path) == []


def test_create_rejects_a_bad_schedule_and_writes_nothing(tmp_path):
    scheduler, path, tasks = _make(tmp_path)

    with pytest.raises(ScheduleInvalid):
        tasks.create("x", {"type": "daily", "at": "99:99"}, name="d")

    assert store.load_tasks(path) == []


def test_create_rejects_a_past_one_shot(tmp_path):
    scheduler, path, tasks = _make(tmp_path)

    with pytest.raises(SchedulePast):
        tasks.create("x", {"type": "once", "at": "2000-01-01T00:00:00"}, name="o")

    assert store.load_tasks(path) == []


def test_get_resolves_by_name_and_raises_for_an_unknown_one(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("x", EVERY_MINUTE, name="k")

    assert tasks.get("k")["prompt"] == "x"
    with pytest.raises(TaskNotFound):
        tasks.get("nope")


def test_cancel_warns_when_the_table_it_disarmed_was_not_deleted(tmp_path, monkeypatch, caplog):
    """A store that cannot find the table the read found leaves a task the scheduler has forgotten but
    the next startup will re-arm. The service cannot repair that, so it must at least not hide it."""
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("x", EVERY_MINUTE, name="stubborn")
    monkeypatch.setattr(store, "remove_task", lambda *args, **kwargs: False)

    with caplog.at_level(logging.WARNING):
        tasks.cancel("stubborn")

    assert "stubborn" in caplog.text and "next restart" in caplog.text


def test_cancel_removes_the_record_and_the_job(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("x", EVERY_MINUTE, name="k")

    tasks.cancel("k")

    assert "k" not in scheduler.jobs and store.load_tasks(path) == []
    with pytest.raises(TaskNotFound):
        tasks.cancel("k")


def test_list_returns_fields_rather_than_prose(tmp_path):
    """The web sidebar needs fields; the prose listing is the toolset's job."""
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("summarize inbox", DAILY_NINE, name="brief", max_conversations=2)

    (item,) = tasks.list()

    assert item["name"] == "brief"
    assert item["prompt"] == "summarize inbox" and item["schedule"] == DAILY_NINE
    assert item["max_conversations"] == 2 and item["enabled"] is True
    assert item["status"] == "pending"


def test_list_reports_seconds_so_each_front_end_formats_its_own_countdown(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("x", {"type": "interval", "seconds": 3600}, name="live")

    assert 3500 < tasks.list()[0]["next_fire_seconds"] <= 3600

    tasks.set_enabled("live", False)
    item = tasks.list()[0]
    assert item["next_fire_seconds"] is None and item["status"] == "disabled"


def test_next_firing_distinguishes_the_three_reasons_there_is_no_countdown(tmp_path):
    """Each is a status, not a sentence: the sidebar and the model word them differently."""
    scheduler, path, tasks = _make(tmp_path)

    assert tasks.next_firing({"schedule": EVERY_MINUTE, "enabled": False}) == ("disabled", None)
    assert tasks.next_firing({"schedule": {"type": "bogus"}}) == ("invalid", None)
    assert tasks.next_firing({"schedule": {"type": "once", "at": "2000-01-01T00:00:00"}}) == ("past", None)
    status, seconds = tasks.next_firing({"schedule": EVERY_MINUTE})
    assert status == "pending" and seconds is not None


def test_set_enabled_cancels_and_rearms_the_scheduler_job(tmp_path):
    """Disabling has to drop the armed job and enabling re-arm it, or the in-memory scheduler keeps
    firing a task the file calls disabled."""
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("x", EVERY_MINUTE, name="d")

    result = tasks.set_enabled("d", False)
    assert result.changed is True and result.armed is False
    assert "d" not in scheduler.jobs and store.load_tasks(path)[0]["enabled"] is False

    result = tasks.set_enabled("d", True)
    assert result.changed is True and result.armed is True
    assert "d" in scheduler.jobs and store.load_tasks(path)[0].get("enabled", True) is True


def test_set_enabled_reports_a_no_op(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("x", EVERY_MINUTE, name="d")

    assert tasks.set_enabled("d", True).changed is False


def test_enabling_a_past_due_one_shot_flips_the_flag_without_arming(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    store.write_task(
        path,
        "p",
        {
            "prompt": "x",
            "schedule": {"type": "once", "at": "2000-01-01T00:00:00"},
            "created_at": "x",
            "enabled": False,
        },
    )

    result = tasks.set_enabled("p", True)

    assert result.changed is True and result.armed is False
    assert "p" not in scheduler.jobs
    assert store.load_tasks(path)[0].get("enabled", True) is True


def test_set_enabled_and_run_now_reject_an_unknown_handle(tmp_path):
    scheduler, path, tasks = _make(tmp_path)

    for call in (lambda: tasks.set_enabled("nope", False), lambda: tasks.run_now("nope")):
        with pytest.raises(TaskNotFound):
            call()


def test_run_now_leaves_the_armed_job_alone(tmp_path):
    """Running a task by hand must not disturb when it next fires, so the run-now job is a separate
    scheduler entry rather than a re-arm of the record's own."""
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("x", EVERY_MINUTE, name="r")

    tasks.run_now("r")

    assert scheduler.at_count["r"] == 1  # untouched
    assert "run-now:r" in scheduler.jobs


# -- firing ----------------------------------------------------------------------------------------


async def test_a_read_failure_mid_session_skips_one_firing_and_re_arms(tmp_path):
    calls = []

    async def _fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        calls.append(prompt)
        return _done()

    scheduler, path, tasks = _make(tmp_path, fire=_fire)
    tasks.create("a", EVERY_MINUTE, name="live")
    scheduler.jobs.clear()

    path.write_text("[scheduling.task.live\nbroken", encoding="utf-8")
    await tasks._fire("live", EVERY_MINUTE, rearm=True)

    assert calls == []  # the firing was skipped, not run against a guess
    assert "live" in scheduler.jobs  # and the task is still armed for next time


async def test_a_read_failure_after_the_run_still_re_arms_on_the_captured_schedule(tmp_path):
    """The other half of the read-failure story: the initial lookup succeeds (so the firing runs), and
    it is the post-run re-read inside ``_rearm`` that hits a broken file. Without the captured schedule
    in ``_arm``'s callback, this is exactly the moment a recurring task would go silently unarmed."""
    calls = []

    async def _fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        calls.append(prompt)
        path.write_text("[scheduling.task.live\nbroken", encoding="utf-8")
        return _done()

    scheduler, path, tasks = _make(tmp_path, fire=_fire)
    tasks.create("a", EVERY_MINUTE, name="live")

    _delay, job = scheduler.jobs["live"]
    await job()

    assert calls == ["a"]  # the firing itself ran, before the file broke
    assert "live" in scheduler.jobs  # and it re-armed on the schedule it was armed with


async def test_fire_passes_the_name_as_the_task_id_so_its_conversation_can_be_grouped(tmp_path):
    _noop_fire.calls, _noop_fire.task_ids = [], []
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="r")

    _delay, job = scheduler.jobs["r"]
    await job()

    assert _noop_fire.task_ids == ["r"]


async def test_fire_rearms_a_recurring_task(tmp_path):
    _noop_fire.calls = []
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="r")

    _delay, job = scheduler.jobs["r"]
    await job()

    assert _noop_fire.calls == [("ping", "r", 0)]
    assert "r" in scheduler.jobs and store.load_tasks(path)


async def test_fire_retires_a_one_shot(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("later", {"type": "once", "at": "2999-01-01T00:00:00"}, name="o")

    _delay, job = scheduler.jobs["o"]
    await job()

    record = store.load_tasks(path)[0]
    assert record["name"] == "o" and record["enabled"] is False


async def test_fire_passes_the_records_own_retention_cap(tmp_path):
    _noop_fire.calls = []
    scheduler, path, tasks = _make(tmp_path, default_max=3)
    tasks.create("digest", EVERY_MINUTE, name="d", max_conversations=1)

    _delay, job = scheduler.jobs["d"]
    await job()

    assert _noop_fire.calls == [("digest", "d", 1)]


async def test_fire_falls_back_to_the_configured_default_cap(tmp_path):
    """A record with no cap of its own inherits the default, read at fire time so a settings change
    reaches the next firing without a restart."""
    _noop_fire.calls = []
    default = [3]
    scheduler = FakeScheduler()
    path = tmp_path / "config.toml"
    path.write_text(_MINIMAL, encoding="utf-8")
    tasks = TaskService(scheduler, path, _noop_fire, default_max_conversations=lambda: default[0])
    tasks.create("digest", EVERY_MINUTE, name="d")

    _delay, job = scheduler.jobs["d"]
    await job()
    assert _noop_fire.calls[-1] == ("digest", "d", 3)

    default[0] = 5
    await job()
    assert _noop_fire.calls[-1] == ("digest", "d", 5)


async def test_fire_reads_an_explicit_zero_as_unlimited_rather_than_as_unset(tmp_path):
    _noop_fire.calls = []
    scheduler, path, tasks = _make(tmp_path, default_max=3)
    tasks.create("digest", EVERY_MINUTE, name="d", max_conversations=0)

    _delay, job = scheduler.jobs["d"]
    await job()

    assert _noop_fire.calls == [("digest", "d", 0)]


async def test_fire_writes_nothing_back_to_the_file(tmp_path):
    """Nothing reuses a conversation any more, so a firing has no reason to touch the record. A
    write-back is what used to risk resurrecting a task the user cancelled mid-run."""
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("digest", EVERY_MINUTE, name="d")
    before = path.read_text(encoding="utf-8")

    _delay, job = scheduler.jobs["d"]
    await job()

    assert path.read_text(encoding="utf-8") == before


async def test_fire_skips_the_rearm_if_cancelled_during_the_run(tmp_path):
    async def cancelling_fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        store.remove_task(path, "c")
        return _done()

    scheduler, path, tasks = _make(tmp_path, fire=cancelling_fire)
    tasks.create("x", EVERY_MINUTE, name="c")
    _delay, job = scheduler.jobs["c"]
    await job()

    assert store.load_tasks(path) == []  # not re-added


async def test_fire_skips_the_rearm_if_disabled_during_the_run(tmp_path):
    async def disabling_fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        record = store.load_tasks(path)[0]
        record["enabled"] = False
        store.write_task(path, record["name"], record)  # user disabled mid-run
        return _done()

    scheduler, path, tasks = _make(tmp_path, fire=disabling_fire)
    tasks.create("x", EVERY_MINUTE, name="r")
    _delay, job = scheduler.jobs["r"]
    await job()

    assert scheduler.at_count["r"] == 1  # armed at create time, not re-armed after firing
    assert store.load_tasks(path)[0]["enabled"] is False


async def test_run_now_fires_without_disturbing_the_schedule(tmp_path):
    _noop_fire.calls = []
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="r")
    before = store.load_tasks(path)

    tasks.run_now("r")
    _delay, job = scheduler.jobs["run-now:r"]
    await job()

    assert _noop_fire.calls == [("ping", "r", 0)]
    assert scheduler.at_count["r"] == 1  # real job armed once
    assert store.load_tasks(path) == before


async def test_run_now_keeps_a_one_shot(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("later", {"type": "once", "at": "2999-01-01T00:00:00"}, name="o")

    tasks.run_now("o")
    _delay, job = scheduler.jobs["run-now:o"]
    await job()

    assert store.load_tasks(path)  # not dropped by a manual run


async def test_run_now_fires_with_the_same_retention_cap_a_schedule_would(tmp_path):
    """A manual run reproduces exactly what the next scheduled firing would do, pruning included."""
    _noop_fire.calls = []
    scheduler, path, tasks = _make(tmp_path, default_max=3)
    tasks.create("digest", EVERY_MINUTE, name="d", max_conversations=2)

    tasks.run_now("d")
    _delay, job = scheduler.jobs["run-now:d"]
    await job()

    assert _noop_fire.calls[-1] == ("digest", "d", 2)


async def test_run_now_skips_the_firing_if_cancelled_before_it_runs(tmp_path):
    _noop_fire.calls = []
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="c")

    tasks.run_now("c")
    store.remove_task(path, "c")  # cancelled between enqueue and fire
    _delay, job = scheduler.jobs["run-now:c"]
    await job()

    assert _noop_fire.calls == []


# -- boot arming -----------------------------------------------------------------------------------


def _persisted(schedule, *, enabled=True):
    return {"prompt": "p", "schedule": schedule, "created_at": "x", "enabled": enabled}


def test_arm_all_skips_a_disabled_task_but_keeps_it(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    store.write_task(path, "off", _persisted(EVERY_MINUTE, enabled=False))

    tasks.arm_all()

    assert "off" not in scheduler.jobs
    assert {r["name"] for r in store.load_tasks(path)} == {"off"}


def test_arm_all_arms_the_live_and_retires_a_past_due_one_shot(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    store.write_task(path, "keep", _persisted(EVERY_MINUTE))
    store.write_task(path, "stale", _persisted({"type": "once", "at": "2000-01-01T00:00:00"}))

    tasks.arm_all()

    assert "keep" in scheduler.jobs and "stale" not in scheduler.jobs
    by_name = {r["name"]: r for r in store.load_tasks(path)}
    assert set(by_name) == {"keep", "stale"}
    assert by_name["stale"]["enabled"] is False


# -- editing ---------------------------------------------------------------------------------------


def test_update_keeps_identity_and_untouched_fields(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    before, _ = tasks.create("old", DAILY_NINE, name="news", max_conversations=2)

    record, changed = tasks.update("news", prompt="new and longer")

    assert changed == ["prompt"]
    stored = store.load_tasks(path)[0]
    assert stored["prompt"] == "new and longer"
    assert stored["name"] == before["name"] and stored["created_at"] == before["created_at"]
    assert stored["schedule"] == DAILY_NINE and stored["max_conversations"] == 2


def test_update_of_a_prompt_does_not_restart_the_countdown(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("old", EVERY_MINUTE, name="r")

    tasks.update("r", prompt="new")

    assert scheduler.at_count["r"] == 1


def test_update_of_the_schedule_rearms(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", DAILY_NINE, name="d")

    _record, changed = tasks.update("d", schedule={"type": "daily", "at": "10:30"})

    assert changed == ["schedule"]
    assert scheduler.at_count["d"] == 2


def test_update_rejects_an_invalid_schedule_and_applies_nothing_else(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", DAILY_NINE, name="d")
    before = store.load_tasks(path)

    with pytest.raises(ScheduleInvalid):
        tasks.update("d", prompt="edited", schedule={"type": "daily", "at": "99:99"})

    assert store.load_tasks(path) == before


def test_update_rejects_a_past_one_shot(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", {"type": "once", "at": "2999-01-01T00:00:00"}, name="o")
    before = store.load_tasks(path)

    with pytest.raises(SchedulePast):
        tasks.update("o", schedule={"type": "once", "at": "2000-01-01T00:00:00"})

    assert store.load_tasks(path) == before


def test_update_rejects_a_duplicate_name_but_allows_the_current_one(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("a", EVERY_MINUTE, name="one")
    tasks.create("b", EVERY_MINUTE, name="two")

    with pytest.raises(DuplicateName):
        tasks.update("two", new_name="one")
    assert {r["name"] for r in store.load_tasks(path)} == {"one", "two"}

    _record, changed = tasks.update("two", new_name="two", prompt="c")
    assert changed == ["prompt"]


def test_update_renames_the_table_and_re_keys_the_scheduler_job(tmp_path):
    """The scheduler keys a job by the task's name, so a rename that leaves the schedule unchanged
    must still cancel the old job, or the task fires under a name nothing can stop."""
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", EVERY_MINUTE, name="old")

    _record, changed = tasks.update("old", new_name="new")

    assert changed == ["name"]
    assert "old" not in scheduler.jobs and "new" in scheduler.jobs
    assert [r["name"] for r in store.load_tasks(path)] == ["new"]


def test_update_rejects_a_negative_retention_cap(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", EVERY_MINUTE, name="t")

    with pytest.raises(InvalidRetention):
        tasks.update("t", max_conversations=-2)


def test_update_never_arms_a_disabled_task(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", DAILY_NINE, name="d")
    tasks.set_enabled("d", False)

    tasks.update("d", schedule={"type": "daily", "at": "10:00"})

    assert "d" not in scheduler.jobs
    assert store.load_tasks(path)[0]["schedule"] == {"type": "daily", "at": "10:00"}


def test_update_of_the_retention_cap_is_a_reported_change(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", EVERY_MINUTE, name="t", max_conversations=3)

    _record, changed = tasks.update("t", max_conversations=1)

    assert changed == ["max_conversations"]
    assert store.load_tasks(path)[0]["max_conversations"] == 1


def test_update_can_set_an_unlimited_cap(tmp_path):
    """Zero is a real value, not "leave it alone": a task can be moved off a cap it was created with."""
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", EVERY_MINUTE, name="t", max_conversations=1)

    _record, changed = tasks.update("t", max_conversations=0)

    assert changed == ["max_conversations"]
    assert store.load_tasks(path)[0]["max_conversations"] == 0


def test_update_with_nothing_to_change_is_a_no_op(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", EVERY_MINUTE, name="r")
    before = store.load_tasks(path)

    _record, changed = tasks.update("r")

    assert changed == [] and store.load_tasks(path) == before


def test_update_of_an_unknown_task_raises(tmp_path):
    scheduler, path, tasks = _make(tmp_path)

    with pytest.raises(TaskNotFound):
        tasks.update("nope", prompt="x")


# -- stopping a run --------------------------------------------------------------------------------


def test_stop_cancels_the_runs_in_flight_and_leaves_the_task_armed(tmp_path):
    """Stopping a run is not disabling a task. Which is why the cancelling is injected rather than done
    with ``scheduler.cancel``: that would reach the running job, but it unregisters it too, so a stop
    would silently disarm the schedule."""
    asked: list[str] = []

    def stop_run(name):
        asked.append(name)
        return 2, False

    scheduler, path, tasks = _make(tmp_path, stop_run=stop_run)
    tasks.create("do it", EVERY_MINUTE, name="brief")

    result = tasks.stop("brief")

    assert asked == ["brief"]
    assert result.stopped == 2 and result.skipped_self is False
    assert "brief" in scheduler.jobs  # still armed for its next firing
    assert store.load_tasks(path)[0].get("enabled", True) is True


def test_stop_reports_nothing_running_without_touching_the_file(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("do it", EVERY_MINUTE, name="brief")

    result = tasks.stop("brief")

    assert result.stopped == 0 and result.skipped_self is False


def test_stop_raises_for_an_unknown_handle(tmp_path):
    scheduler, path, tasks = _make(tmp_path)

    with pytest.raises(TaskNotFound):
        tasks.stop("nope")


async def test_a_fired_one_shot_is_retired_not_deleted(tmp_path):
    calls = []

    async def _fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        calls.append(prompt)
        return _done()

    scheduler, path, tasks = _make(tmp_path, fire=_fire)
    schedule = {"type": "once", "at": (datetime.now() + timedelta(seconds=30)).isoformat()}
    tasks.create("Remind me", schedule, name="standup")

    await tasks._fire("standup", schedule, rearm=True)

    record = store.load_tasks(path)[0]
    assert record["name"] == "standup"
    assert record["enabled"] is False
    assert record["fired_at"]
    assert calls == ["Remind me"]


def test_a_retired_one_shot_is_not_armed_at_the_next_boot(tmp_path):
    body = (
        _MINIMAL + '\n[scheduling.task.spent]\nprompt = "p"\nenabled = false\n'
        'schedule = { type = "once", at = "2020-01-01T00:00:00" }\n'
    )
    scheduler, path, tasks = _make(tmp_path, body=body)

    tasks.arm_all()

    assert scheduler.jobs == {}
    assert store.load_tasks(path)[0]["name"] == "spent"  # still on disk, still readable


def test_a_past_due_one_shot_is_retired_at_boot_without_a_fired_stamp(tmp_path):
    body = (
        _MINIMAL + '\n[scheduling.task.missed]\nprompt = "p"\n'
        'schedule = { type = "once", at = "2020-01-01T00:00:00" }\n'
    )
    scheduler, path, tasks = _make(tmp_path, body=body)

    tasks.arm_all()

    record = store.load_tasks(path)[0]
    assert record["enabled"] is False
    assert "fired_at" not in record
    assert scheduler.jobs == {}


# -- renaming ----------------------------------------------------------------------------------------


def test_renaming_a_task_moves_its_table_and_its_conversations(tmp_path):
    renames = []
    scheduler, path, tasks = _make(tmp_path, rename_conversations=lambda old, new: renames.append((old, new)) or 2)
    tasks.create("p", EVERY_MINUTE, name="morning-brief")

    record, changed = tasks.update("morning-brief", new_name="daily-brief")

    assert changed == ["name"]
    assert record["name"] == "daily-brief"
    assert [r["name"] for r in store.load_tasks(path)] == ["daily-brief"]
    assert renames == [("morning-brief", "daily-brief")]


def test_renaming_a_task_re_arms_it_under_the_new_job_name(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("p", EVERY_MINUTE, name="old")

    tasks.update("old", new_name="new")

    assert "old" not in scheduler.jobs
    assert "new" in scheduler.jobs


def test_renaming_onto_an_existing_name_is_refused_before_anything_moves(tmp_path):
    scheduler, path, tasks = _make(tmp_path)
    tasks.create("a", EVERY_MINUTE, name="first")
    tasks.create("b", EVERY_MINUTE, name="second")

    with pytest.raises(DuplicateName):
        tasks.update("first", new_name="second")

    assert {r["name"] for r in store.load_tasks(path)} == {"first", "second"}


def test_a_rename_without_a_conversation_book_still_moves_the_task(tmp_path):
    scheduler, path, tasks = _make(tmp_path)  # rename_conversations left unset
    tasks.create("p", EVERY_MINUTE, name="a")

    tasks.update("a", new_name="b")

    assert [r["name"] for r in store.load_tasks(path)] == ["b"]


# -- releasing conversations -------------------------------------------------------------------------


def test_cancelling_a_task_releases_its_conversations_and_counts_them(tmp_path):
    released = []
    _scheduler, _path, tasks = _make(tmp_path, release_conversations=lambda name: released.append(name) or 3)
    tasks.create("p", EVERY_MINUTE, name="r")
    released.clear()

    record, kept = tasks.cancel("r")

    assert (record["name"], kept, released) == ("r", 3, ["r"])


def test_a_task_taking_a_name_releases_conversations_stranded_under_it(tmp_path):
    """A table deleted by hand leaves its runs stamped, and a task that adopted them would prune them."""
    calls = []
    _scheduler, _path, tasks = _make(
        tmp_path,
        release_conversations=lambda name: calls.append(("release", name)) or 0,
        rename_conversations=lambda old, new: calls.append(("rename", old, new)) or 0,
    )

    tasks.create("p", EVERY_MINUTE, name="a")
    tasks.update("a", new_name="b")

    assert calls == [("release", "a"), ("release", "b"), ("rename", "a", "b")]


# -- announcing changes ------------------------------------------------------------------------------


def _counting(tmp_path):
    """A service whose ``on_change`` counts its calls, the hook a front end's task list hangs off."""
    calls: list[None] = []
    scheduler, path, tasks = _make(tmp_path, on_change=lambda: calls.append(None))
    return scheduler, path, tasks, calls


def test_every_write_announces_a_change(tmp_path):
    _scheduler, _path, tasks, calls = _counting(tmp_path)

    tasks.create("p", EVERY_MINUTE, name="a")
    tasks.update("a", prompt="q")
    tasks.update("a", new_name="b")
    tasks.set_enabled("b", False)
    tasks.cancel("b")

    assert len(calls) == 5


def test_a_call_that_writes_nothing_announces_nothing(tmp_path):
    """A no-op edit, a no-op toggle, a stop, a manual run, and a rejected create leave the file as it
    was, so a front end has nothing new to draw."""
    _scheduler, _path, tasks, calls = _counting(tmp_path)
    tasks.create("p", EVERY_MINUTE, name="a")
    calls.clear()

    tasks.update("a", prompt="p")
    tasks.set_enabled("a", True)
    tasks.stop("a")
    tasks.run_now("a")
    with pytest.raises(DuplicateName):
        tasks.create("p", EVERY_MINUTE, name="a")

    assert calls == []


async def test_a_one_shot_retiring_after_its_firing_announces_a_change(tmp_path):
    """The firing flips the task to disabled, which a task list drawn before it would still show armed."""
    scheduler, _path, tasks, calls = _counting(tmp_path)
    tasks.create("later", {"type": "once", "at": "2999-01-01T00:00:00"}, name="o")
    calls.clear()

    _delay, job = scheduler.jobs["o"]
    await job()

    assert len(calls) == 1


# -- run history -------------------------------------------------------------------------------------


def _history(tmp_path, fire=_noop_fire, **kwargs):
    history_path = tmp_path / "runs.json"
    scheduler, path, tasks = _make(tmp_path, fire=fire, history_path=history_path, **kwargs)
    return scheduler, path, tasks, history_path


async def test_fire_records_a_completed_scheduled_run(tmp_path):
    scheduler, _path, tasks, _history_path = _history(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="r")

    await scheduler.jobs["r"][1]()

    (run,) = tasks.runs("r")
    assert run.outcome is RunOutcome.COMPLETED
    assert run.manual is False
    assert run.started_at <= run.finished_at


async def test_run_now_records_a_manual_run(tmp_path):
    scheduler, _path, tasks, _history_path = _history(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="r")
    tasks.run_now("r")

    await scheduler.jobs["run-now:r"][1]()

    assert [run.manual for run in tasks.runs("r")] == [True]


@pytest.mark.parametrize("outcome", [RunOutcome.FAILED, RunOutcome.SKIPPED])
async def test_fire_records_the_outcome_and_conversation_fire_returned(tmp_path, outcome):
    async def _fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        return _done(outcome, "c1")

    scheduler, _path, tasks, _history_path = _history(tmp_path, fire=_fire)
    tasks.create("ping", EVERY_MINUTE, name="r")

    await scheduler.jobs["r"][1]()

    (run,) = tasks.runs("r")
    assert (run.outcome, run.conversation_id) == (outcome, "c1")


async def test_fire_passes_the_stored_prompt_unchanged(tmp_path):
    """What the scheduling agent wrote is all a run sees, so nothing is added in front of it."""
    seen = []

    async def _fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        seen.append(prompt)
        return _done()

    scheduler, _path, tasks, _history_path = _history(tmp_path, fire=_fire)
    tasks.create("ping", EVERY_MINUTE, name="r")

    await scheduler.jobs["r"][1]()

    assert seen == ["ping"]


async def test_a_run_whose_task_was_cancelled_mid_run_is_not_recorded(tmp_path):
    async def _fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        tasks.cancel("r")
        return _done()

    scheduler, _path, tasks, history_path = _history(tmp_path, fire=_fire)
    tasks.create("ping", EVERY_MINUTE, name="r")

    await scheduler.jobs["r"][1]()

    assert load_runs(history_path, "r") == []


async def test_a_run_whose_task_was_renamed_mid_run_is_not_recorded(tmp_path):
    async def _fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        tasks.update("r", new_name="s")
        return _done()

    scheduler, _path, tasks, history_path = _history(tmp_path, fire=_fire)
    tasks.create("ping", EVERY_MINUTE, name="r")

    await scheduler.jobs["r"][1]()

    assert tasks.runs("s") == []
    assert load_runs(history_path, "r") == []


def _a_run():
    now = datetime.now().astimezone()
    return TaskRun(now, now, RunOutcome.COMPLETED, False, None)


def test_rename_moves_history_and_cancel_deletes_it(tmp_path):
    _scheduler, _path, tasks, history_path = _history(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="r")
    append_run(history_path, "r", _a_run())

    tasks.update("r", new_name="s")
    assert (len(tasks.runs("s")), load_runs(history_path, "r")) == (1, [])

    tasks.cancel("s")
    assert load_runs(history_path, "s") == []


def test_arm_all_drops_history_of_tasks_no_longer_in_config(tmp_path):
    _scheduler, _path, tasks, history_path = _history(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="kept")
    append_run(history_path, "kept", _a_run())
    append_run(history_path, "gone", _a_run())

    tasks.arm_all()

    assert load_runs(history_path, "gone") == []
    assert len(load_runs(history_path, "kept")) == 1


async def test_an_unwritable_history_file_does_not_stop_the_task_firing(tmp_path, caplog, monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("read-only")

    scheduler, _path, tasks, _history_path = _history(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="r")
    monkeypatch.setattr("kokua.scheduling.tasks.append_run", refuse)

    with caplog.at_level(logging.WARNING):
        await scheduler.jobs["r"][1]()

    assert "r" in scheduler.jobs
    assert any("history" in message.lower() for message in caplog.messages)


def test_runs_rejects_an_unknown_task(tmp_path):
    _scheduler, _path, tasks, _history_path = _history(tmp_path)

    with pytest.raises(TaskNotFound):
        tasks.runs("nope")


async def test_nothing_is_recorded_when_the_firing_never_starts(tmp_path):
    """Both early returns (an unreadable config, a task cancelled between arming and firing) are firings
    that did not happen, so neither leaves a run behind."""
    scheduler, path, tasks, history_path = _history(tmp_path)
    tasks.create("ping", EVERY_MINUTE, name="unreadable")
    tasks.create("ping", EVERY_MINUTE, name="cancelled")
    _delay, unreadable = scheduler.jobs["unreadable"]
    _delay, cancelled = scheduler.jobs["cancelled"]

    store.remove_task(path, "cancelled")
    await cancelled()
    text = path.read_text(encoding="utf-8")
    path.write_text("[scheduling.task.unreadable\nbroken", encoding="utf-8")
    await unreadable()
    path.write_text(text, encoding="utf-8")

    assert load_runs(history_path, "unreadable") == []
    assert load_runs(history_path, "cancelled") == []
    assert not history_path.exists()


def test_create_clears_history_orphaned_under_the_new_name(tmp_path):
    """The orphan sweep runs only at boot, so a task hand-deleted mid-session leaves its runs behind, and a
    new task reusing the name must not inherit them."""
    _scheduler, _path, tasks, history_path = _history(tmp_path)
    append_run(history_path, "r", _a_run())

    tasks.create("ping", EVERY_MINUTE, name="r")

    assert tasks.runs("r") == []


class _ContextCapturingScheduler(FakeScheduler):
    """Captures the arming caller's context with each job, as AIMU's Scheduler does by creating the job's
    task from inside that caller."""

    def __init__(self):
        super().__init__()
        self.contexts: dict[str, contextvars.Context] = {}

    def at(self, delay, job, *, name):
        self.contexts[name] = contextvars.copy_context()
        return super().at(delay, job, name=name)


async def test_a_job_armed_inside_a_turn_does_not_inherit_its_context(tmp_path):
    """Armed from inside a firing or a chat turn, a job (and every re-arm after it) would otherwise carry
    that turn's task name and unattended flag into later, unrelated runs."""
    from kokua.channels.web import proactive_turn
    from kokua.scheduling import current_task

    seen = []

    async def _fire(prompt, *, task_name=None, task_id=None, max_conversations=0):
        seen.append((task_name, current_task.get(), proactive_turn.get()))
        return _done()

    path = tmp_path / "config.toml"
    path.write_text(_MINIMAL, encoding="utf-8")
    scheduler = _ContextCapturingScheduler()
    tasks = TaskService(scheduler, path, _fire)

    task_token, proactive_token = current_task.set("firing"), proactive_turn.set(True)
    try:
        tasks.create("ping", EVERY_MINUTE, name="armed")
        tasks.create("ping", EVERY_MINUTE, name="manual")
        tasks.run_now("manual")
    finally:
        current_task.reset(task_token)
        proactive_turn.reset(proactive_token)
    for name in ("armed", "run-now:manual"):
        _delay, job = scheduler.jobs[name]
        await asyncio.create_task(job(), context=scheduler.contexts[name])

    assert seen == [("armed", None, False), ("manual", None, False)]


# -- telling a caller how a manual run ended ---------------------------------------------------------


def _with_task(tmp_path, fire=_noop_fire, **kwargs):
    scheduler, path, service = _make(tmp_path, fire, **kwargs)
    service.create("say hi", DAILY_NINE, name="r")
    return scheduler, path, service


async def _run_job(scheduler):
    await scheduler.jobs["run-now:r"][1]()


async def test_a_manual_run_reports_how_it_ended(tmp_path):
    ended = _done(RunOutcome.STOPPED, "c9")

    async def fire(prompt, **kwargs):
        return ended

    scheduler, _, service = _with_task(tmp_path, fire)
    seen = []
    service.run_now("r", on_done=seen.append)
    assert seen == []
    await _run_job(scheduler)
    assert seen == [ended]


async def test_a_run_whose_task_was_cancelled_first_reports_skipped(tmp_path):
    scheduler, _, service = _with_task(tmp_path)
    seen = []
    service.run_now("r", on_done=seen.append)
    service.cancel("r")
    await _run_job(scheduler)
    assert [result.outcome for result in seen] == [RunOutcome.SKIPPED]


async def test_a_run_that_cannot_read_the_config_reports_skipped(tmp_path):
    scheduler, path, service = _with_task(tmp_path)
    seen = []
    service.run_now("r", on_done=seen.append)
    path.write_text("[broken", encoding="utf-8")
    await _run_job(scheduler)
    assert [result.outcome for result in seen] == [RunOutcome.SKIPPED]


async def test_a_run_that_raises_reports_failed_and_still_raises(tmp_path):
    async def fire(prompt, **kwargs):
        raise RuntimeError("boom")

    scheduler, _, service = _with_task(tmp_path, fire)
    seen = []
    service.run_now("r", on_done=seen.append)
    with pytest.raises(RuntimeError):
        await _run_job(scheduler)
    assert [result.outcome for result in seen] == [RunOutcome.FAILED]


async def test_a_run_cancelled_at_shutdown_reports_nothing(tmp_path):
    """The next start reports it, from the wake-up still stored: this process is closing its store."""

    async def fire(prompt, **kwargs):
        raise asyncio.CancelledError

    scheduler, _, service = _with_task(tmp_path, fire)
    seen = []
    service.run_now("r", on_done=seen.append)
    with pytest.raises(asyncio.CancelledError):
        await _run_job(scheduler)
    assert seen == []


async def test_an_on_done_that_raises_does_not_fail_the_run(tmp_path, caplog):
    def broken(result):
        raise RuntimeError("listener")

    history = tmp_path / "runs.json"
    scheduler, _, service = _with_task(tmp_path, history_path=history)
    service.run_now("r", on_done=broken)
    await _run_job(scheduler)
    assert len(load_runs(history, "r")) == 1
    assert "listener" in caplog.text
