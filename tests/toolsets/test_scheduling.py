"""The ``scheduling`` toolset: the flat schedule arguments a model fills, and the sentences it reads.

The lifecycle itself is covered in ``tests/scheduling/test_tasks.py``; these assert on the tool
surface, which is the half that exists for the model.
"""

from datetime import datetime, timedelta, timezone

import pytest

from kokua.config import store
from kokua.scheduling import FiringContext, RunOutcome, TaskRun, TaskService, append_run, current_task
from kokua.toolsets.scheduling import HistoryReach, history_reach, make_scheduling_tools, render_frame
from tests.scheduling.test_tasks import _MINIMAL, FakeScheduler, _noop_fire


def _make(tmp_path, body: str = _MINIMAL):
    scheduler = FakeScheduler()
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    tasks = TaskService(
        scheduler, path, _noop_fire, default_max_conversations=lambda: 3, history_path=tmp_path / "runs.json"
    )
    return scheduler, path, tasks, {fn.__name__: fn for fn in make_scheduling_tools(tasks)}


# -- schedule_task ---------------------------------------------------------------------------------


async def test_schedule_task_takes_a_flat_daily_call(tmp_path):
    # The exact shape the model failed to produce before: a flat "daily" + time, no nested dict.
    scheduler, path, tasks, tools = _make(tmp_path)

    out = await tools["schedule_task"]("summarize the day", "daily", time_of_day="20:00")

    assert store.load_tasks(path)[0]["schedule"] == {"type": "daily", "at": "20:00"}
    assert "Scheduled task" in out and "first run in ~" in out


async def test_schedule_task_normalizes_a_weekday(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    await tools["schedule_task"]("x", "weekly", weekday="Monday", time_of_day="09:00", name="w")

    assert store.load_tasks(path)[0]["schedule"] == {"type": "weekly", "day": "mon", "at": "09:00"}


async def test_schedule_task_names_the_valid_types_when_given_another(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    out = await tools["schedule_task"]("x", "cron", time_of_day="20:00")

    assert "Invalid schedule" in out and "once, interval, daily, weekly" in out
    assert store.load_tasks(path) == []


async def test_schedule_task_reports_a_bad_time_a_past_time_and_a_taken_name(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    assert "Invalid schedule" in await tools["schedule_task"]("x", "daily", time_of_day="99:99")
    assert "past" in (await tools["schedule_task"]("x", "once", at_datetime="2000-01-01T00:00:00")).lower()
    await tools["schedule_task"]("x", "interval", interval_seconds=60, name="dupe")
    assert "already exists" in await tools["schedule_task"]("y", "interval", interval_seconds=60, name="dupe")
    assert len(store.load_tasks(path)) == 1


# -- reading ---------------------------------------------------------------------------------------


async def test_list_scheduled_tasks(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    assert "No scheduled tasks" in await tools["list_scheduled_tasks"]()

    await tools["schedule_task"]("summarize inbox", "daily", time_of_day="09:00", name="brief", max_conversations=1)

    listing = await tools["list_scheduled_tasks"]()
    assert "brief" in listing and "summarize inbox" in listing and "keep=1" in listing


async def test_list_shows_a_disabled_task_as_disabled(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("summarize inbox", "daily", time_of_day="09:00", name="brief")
    await tools["disable_scheduled_task"]("brief")

    assert "disabled" in (await tools["list_scheduled_tasks"]()).lower()


LONG_PROMPT = "Search the web for at least five verified AI news articles, then summarize each in two sentences."


async def test_list_marks_a_truncated_prompt(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"](LONG_PROMPT, "daily", time_of_day="09:00", name="news")

    listing = await tools["list_scheduled_tasks"]()

    assert LONG_PROMPT not in listing  # still a preview
    assert "..." in listing and "get_scheduled_task" in listing


async def test_get_scheduled_task_returns_the_whole_prompt(tmp_path):
    # Editing a task requires reading its current prompt; the listing's preview is not enough.
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"](LONG_PROMPT, "daily", time_of_day="09:00", name="news", max_conversations=2)

    out = await tools["get_scheduled_task"]("news")

    assert LONG_PROMPT in out
    assert "news" in out and "daily" in out and "keep: 2" in out


# -- editing ---------------------------------------------------------------------------------------


async def test_update_merges_omitted_schedule_fields_from_the_record(tmp_path):
    """The flat arguments are the tool's, so the merge is too: a weekly task keeps its day."""
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("p", "weekly", weekday="mon", time_of_day="09:00", name="w")

    out = await tools["update_scheduled_task"]("w", time_of_day="10:30")

    assert store.load_tasks(path)[0]["schedule"] == {"type": "weekly", "day": "mon", "at": "10:30"}
    assert "Updated" in out and "schedule" in out


async def test_update_can_change_the_schedule_type_and_keeps_the_rest(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("p", "daily", time_of_day="09:00", name="d")

    await tools["update_scheduled_task"]("d", schedule_type="weekly", weekday="Friday")

    assert store.load_tasks(path)[0]["schedule"] == {"type": "weekly", "day": "fri", "at": "09:00"}


async def test_update_reports_a_disabled_task_stays_disabled(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("p", "daily", time_of_day="09:00", name="d")
    await tools["disable_scheduled_task"]("d")

    out = await tools["update_scheduled_task"]("d", time_of_day="10:00")

    assert "disabled" in out.lower()


async def test_update_renders_each_rejection(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("p", "daily", time_of_day="09:00", name="d")
    await tools["schedule_task"]("q", "interval", interval_seconds=60, name="other")
    before = store.load_tasks(path)

    assert "Invalid schedule" in await tools["update_scheduled_task"]("d", prompt="edited", time_of_day="99:99")
    assert "already exists" in await tools["update_scheduled_task"]("other", new_name="d")
    assert "No scheduled task" in await tools["update_scheduled_task"]("nope", prompt="x")
    assert store.load_tasks(path) == before  # nothing applied by any of them


async def test_update_with_no_fields_says_so(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("p", "interval", interval_seconds=60, name="r")

    assert "Nothing to update" in await tools["update_scheduled_task"]("r")


# -- lifecycle -------------------------------------------------------------------------------------


async def test_cancel_scheduled_task(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("x", "interval", interval_seconds=60, name="k")

    assert "Cancelled" in await tools["cancel_scheduled_task"]("k")
    assert "No scheduled task" in await tools["cancel_scheduled_task"]("k")


async def test_disable_and_enable_report_the_transition_and_the_no_op(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("x", "interval", interval_seconds=60, name="d")

    assert "Disabled" in await tools["disable_scheduled_task"]("d")
    assert "already disabled" in (await tools["disable_scheduled_task"]("d")).lower()
    assert "Enabled" in await tools["enable_scheduled_task"]("d")
    assert "already enabled" in (await tools["enable_scheduled_task"]("d")).lower()


async def test_enable_warns_that_a_past_due_one_shot_will_not_fire(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    # Persisted directly: schedule_task rejects a past time.
    store.write_task(
        path,
        "p",
        {
            "name": "p",
            "prompt": "x",
            "schedule": {"type": "once", "at": "2000-01-01T00:00:00"},
            "created_at": "x",
            "enabled": False,
        },
    )

    out = await tools["enable_scheduled_task"]("p")

    assert "past" in out.lower() and "will not fire" in out


async def test_enable_and_disable_report_an_unknown_handle(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    assert "No scheduled task" in await tools["enable_scheduled_task"]("nope")
    assert "No scheduled task" in await tools["disable_scheduled_task"]("nope")


async def test_run_scheduled_task_says_where_the_output_will_appear(tmp_path):
    """Every firing runs in its own conversation, so the model has to be told the output is not
    coming back as this tool's return value."""
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="r")

    out = await tools["run_scheduled_task"]("r")

    assert "now" in out.lower() and "r" in out and "new conversation" in out.lower()


async def test_schedule_task_reports_a_negative_retention_cap(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    out = await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t", max_conversations=-1)

    assert "-1" in out and "0" in out and store.load_tasks(path) == []


async def test_get_scheduled_task_marks_an_inherited_cap_as_the_default(tmp_path):
    """A task that never chose a cap follows the configured default, and the model has to be able to
    tell that apart from one pinned to the same number."""
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t")

    out = await tools["get_scheduled_task"]("t")

    assert "keep: 3 (default)" in out


async def test_run_scheduled_task_notes_a_disabled_task_and_still_runs_it(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="d")
    await tools["disable_scheduled_task"]("d")

    out = await tools["run_scheduled_task"]("d")

    assert "disabled" in out.lower()
    assert "run-now:d" in scheduler.jobs


async def test_run_scheduled_task_reports_an_unknown_handle_and_enqueues_nothing(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    assert "No scheduled task" in await tools["run_scheduled_task"]("nope")
    assert scheduler.jobs == {}


# -- stop_scheduled_task ---------------------------------------------------------------------------


def _make_with_stop(tmp_path, stop_run):
    scheduler = FakeScheduler()
    path = tmp_path / "config.toml"
    path.write_text(_MINIMAL, encoding="utf-8")
    tasks = TaskService(scheduler, path, _noop_fire, default_max_conversations=lambda: 3, stop_run=stop_run)
    return scheduler, path, tasks, {fn.__name__: fn for fn in make_scheduling_tools(tasks)}


async def test_stop_scheduled_task_says_what_it_stopped_and_that_the_schedule_stands(tmp_path):
    """The model has to be able to tell the user the task will be back, or it reads as a cancel."""
    scheduler, path, tasks, tools = _make_with_stop(tmp_path, lambda task_id: (1, False))
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="s")

    out = await tools["stop_scheduled_task"]("s")

    assert "Stopped" in out and "s" in out
    assert "schedule" in out.lower()
    assert store.load_tasks(path)[0].get("enabled", True) is True


async def test_stop_scheduled_task_names_the_count_when_several_runs_were_in_flight(tmp_path):
    """A manual run-now alongside an armed firing means a task can have more than one run going."""
    scheduler, path, tasks, tools = _make_with_stop(tmp_path, lambda task_id: (2, False))
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="s")

    assert "2 runs" in await tools["stop_scheduled_task"]("s")


async def test_stop_scheduled_task_reports_a_task_that_was_not_running(tmp_path):
    """Distinct from a stop that worked: the model should not tell the user it stopped something."""
    scheduler, path, tasks, tools = _make_with_stop(tmp_path, lambda task_id: (0, False))
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="s")

    out = await tools["stop_scheduled_task"]("s")

    assert "not running" in out.lower() and "Stopped" not in out


async def test_stop_scheduled_task_says_when_the_only_run_is_the_one_asking(tmp_path):
    """A task's own firing asking to stop itself is left alone, so the sentence has to explain the
    difference from 'nothing was running' rather than claim the task is idle."""
    scheduler, path, tasks, tools = _make_with_stop(tmp_path, lambda task_id: (0, True))
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="s")

    out = await tools["stop_scheduled_task"]("s")

    assert "this run" in out.lower() and "not running" not in out.lower()


async def test_stop_scheduled_task_reports_an_unknown_handle(tmp_path):
    scheduler, path, tasks, tools = _make_with_stop(tmp_path, lambda task_id: (1, False))

    assert "No scheduled task" in await tools["stop_scheduled_task"]("nope")


# -- naming ------------------------------------------------------------------------------------------


def test_slug_takes_the_first_words_of_the_prompt():
    from kokua.toolsets.scheduling import _slug

    assert _slug("Summarize my calendar and unread mail, please") == "summarize-my-calendar-and-unread"
    assert _slug("!!!") == "task"


async def test_schedule_task_derives_a_name_and_disambiguates_it(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    await tools["schedule_task"]("Summarize my calendar", "interval", interval_seconds=60)
    await tools["schedule_task"]("Summarize my calendar", "interval", interval_seconds=60)

    assert {r["name"] for r in store.load_tasks(path)} == {
        "summarize-my-calendar",
        "summarize-my-calendar-2",
    }


async def test_schedule_task_keeps_an_explicit_name(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    out = await tools["schedule_task"]("p", "interval", interval_seconds=60, name="hourly")

    assert "hourly" in out
    assert [r["name"] for r in store.load_tasks(path)] == ["hourly"]


async def test_schedule_task_treats_a_blank_name_as_omitted(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    out = await tools["schedule_task"]("Summarize my calendar", "interval", interval_seconds=60, name="   ")

    assert "Scheduled task" in out
    assert [r["name"] for r in store.load_tasks(path)] == ["summarize-my-calendar"]


async def test_list_scheduled_tasks_shows_the_name_not_an_id(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("p", "interval", interval_seconds=60, name="hourly")

    listing = await tools["list_scheduled_tasks"]()

    assert listing.startswith("- hourly ")


async def test_get_scheduled_task_reports_a_fired_stamp_when_there_is_one(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("p", "interval", interval_seconds=60, name="hourly")
    tasks._retire(tasks.get("hourly"))

    text = await tools["get_scheduled_task"]("hourly")

    assert "name: hourly" in text
    assert "fired_at:" in text
    assert "id:" not in text


async def test_update_scheduled_task_renames_with_new_name(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("p", "interval", interval_seconds=60, name="old")

    out = await tools["update_scheduled_task"]("old", new_name="new")

    assert "new" in out
    assert [r["name"] for r in store.load_tasks(path)] == ["new"]


# -- what a task can reach unattended -----------------------------------------------------------------


def _reach(composable=None, composed_denied=None, skills=()):
    from kokua.core.approval import AgentReach, UnattendedReach

    return UnattendedReach(
        agents=(
            AgentReach(
                name="assistant",
                resident=("memory", "config"),
                deferred=("documents",),
                denied=("config.update_config", "lifecycle"),
                delegates=("researcher",),
                skills=skills,
            ),
            AgentReach(name="researcher", resident=("web",), deferred=(), denied=(), delegates=()),
        ),
        composable=composable,
        composed_denied=composed_denied,
    )


def _make_with_reach(tmp_path, reach):
    scheduler, path, tasks, _ = _make(tmp_path)
    return tasks, {fn.__name__: fn for fn in make_scheduling_tools(tasks, lambda: reach)}


async def test_get_scheduled_task_reports_what_an_unattended_run_reaches(tmp_path):
    tasks, tools = _make_with_reach(tmp_path, _reach())
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t")

    out = await tools["get_scheduled_task"]("t")

    assert "runs as: assistant, unattended" in out
    assert "assistant holds: memory, config" in out
    assert "assistant loads on demand: documents" in out
    assert "assistant denied: config.update_config, lifecycle" in out
    assert "assistant delegates to: researcher" in out
    assert "researcher holds: web" in out
    assert "researcher loads on demand" not in out
    assert "researcher delegates to" not in out


async def test_get_scheduled_task_says_nothing_is_denied_rather_than_leaving_it_blank(tmp_path):
    tasks, tools = _make_with_reach(tmp_path, _reach())
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t")

    assert "researcher denied: nothing" in await tools["get_scheduled_task"]("t")


async def test_get_scheduled_task_reports_composed_sub_agents_when_possible(tmp_path):
    tasks, tools = _make_with_reach(
        tmp_path, _reach(composable=("web", "github_backup"), composed_denied=("lifecycle",))
    )
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t")
    out = await tools["get_scheduled_task"]("t")
    assert "composed sub-agents may hold: web, github_backup" in out
    assert "composed sub-agents denied: lifecycle" in out

    (tmp_path / "none").mkdir()
    tasks, tools = _make_with_reach(tmp_path / "none", _reach())
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t")
    assert "composed sub-agents" not in await tools["get_scheduled_task"]("t")


async def test_get_scheduled_task_without_a_reach_omits_the_section(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t")

    assert "runs as:" not in await tools["get_scheduled_task"]("t")


async def test_get_scheduled_task_reports_the_entry_agents_skills(tmp_path):
    tasks, tools = _make_with_reach(tmp_path, _reach(skills=("weekly-digest",)))
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t")
    out = await tools["get_scheduled_task"]("t")

    assert "assistant skills: weekly-digest" in out
    assert "researcher skills" not in out


def test_schedule_task_docstring_says_a_task_runs_as_the_entry_agent(tmp_path):
    """Not "as you": the holder may be a worker, and a firing always runs as the entry agent. And no
    named toolset such as profile, which an entry agent need not declare."""
    scheduler, path, tasks, tools = _make(tmp_path)
    doc = tools["schedule_task"].__doc__

    assert "entry agent" in doc and "get_scheduled_task" in doc
    assert "profile" not in doc


def test_the_guidance_offers_a_run_rather_than_starting_one():
    """A run makes every ungated call for real (an email, a push), so learning what a task does is not
    a reason to fire it unasked."""
    from kokua.toolsets.scheduling import SCHEDULING_GUIDANCE

    assert "offer" in SCHEDULING_GUIDANCE
    assert "did not observe" in SCHEDULING_GUIDANCE


# -- the frame and get_task_runs -------------------------------------------------------------------

_PST = timezone(timedelta(hours=-8))


def _context(manual: bool = False, name: str = "r") -> FiringContext:
    return FiringContext(name, datetime(2026, 12, 16, 7, 0, tzinfo=_PST), manual)


def _run(hour: int, outcome=RunOutcome.COMPLETED, manual=False, conversation_id=None) -> TaskRun:
    started = datetime(2026, 12, 16, hour, 0, tzinfo=_PST)
    return TaskRun(started, started + timedelta(minutes=5), outcome, manual, conversation_id)


def test_render_frame_names_the_task_kind_and_start():
    frame = render_frame(_context(name='brief "café"'), HistoryReach.ABSENT)

    assert frame.startswith('[Scheduled task "brief "café"": a scheduled run started 2026-12-16T07:00-08:00.')
    assert frame.endswith("]\n\n")
    assert "No one is watching this run" in frame
    assert "a manual run" in render_frame(_context(manual=True), HistoryReach.ABSENT)


def test_render_frame_says_to_finish_without_ending_on_a_question():
    """A run that ends on a question or an offer produces nothing, since nobody is there to answer."""
    assert "do not end on a question or an offer" in render_frame(_context(), HistoryReach.ABSENT)


def test_render_frame_names_the_tool_only_where_the_run_can_call_it():
    absent = render_frame(_context(), HistoryReach.ABSENT)
    resident = render_frame(_context(), HistoryReach.RESIDENT)
    deferred = render_frame(_context(), HistoryReach.DEFERRED)

    assert "get_task_runs" not in absent
    assert "call get_task_runs." in resident and "load_tools" not in resident
    assert "get_task_runs" in deferred and 'loading the "scheduling" group with load_tools' in deferred


def _entry_reach(resident=(), deferred=(), denied=()):
    from kokua.core.approval import AgentReach, UnattendedReach

    entry = AgentReach("assistant", tuple(resident), tuple(deferred), tuple(denied), ())
    return UnattendedReach(agents=(entry,), composable=None, composed_denied=None)


def test_history_reach_follows_where_the_entry_agent_holds_scheduling():
    assert history_reach(None) is HistoryReach.ABSENT
    assert history_reach(_entry_reach(resident=["scheduling"])) is HistoryReach.RESIDENT
    assert history_reach(_entry_reach(deferred=["scheduling"])) is HistoryReach.DEFERRED
    assert history_reach(_entry_reach(resident=["time"], deferred=["web"])) is HistoryReach.ABSENT


@pytest.mark.parametrize("entry", ["scheduling", "scheduling.*", "scheduling.get_task_runs"])
def test_history_reach_is_absent_when_the_tool_is_gated(entry):
    """An unattended run denies every gated call, so a gated get_task_runs is a tool the run cannot call."""
    assert history_reach(_entry_reach(resident=["scheduling"], denied=[entry])) is HistoryReach.ABSENT
    assert history_reach(_entry_reach(deferred=["scheduling"], denied=[entry])) is HistoryReach.ABSENT


def test_history_reach_ignores_a_gate_on_another_scheduling_tool():
    denied = ["scheduling.cancel_scheduled_task", "fs_write"]
    assert history_reach(_entry_reach(resident=["scheduling"], denied=denied)) is HistoryReach.RESIDENT


async def test_get_task_runs_lists_newest_first_with_outcomes(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    tasks.create("x", {"type": "interval", "seconds": 60}, name="r")
    append_run(tmp_path / "runs.json", "r", _run(7, conversation_id="c1"))
    append_run(tmp_path / "runs.json", "r", _run(8, RunOutcome.FAILED, manual=True))

    lines = (await tools["get_task_runs"]("r")).splitlines()

    assert "failed (manual)" in lines[0]
    assert "completed (scheduled), conversation c1" in lines[1]


async def test_get_task_runs_resolves_the_firing_task_without_a_name(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    tasks.create("x", {"type": "interval", "seconds": 60}, name="r")
    append_run(tmp_path / "runs.json", "r", _run(7))

    token = current_task.set("r")
    try:
        out = await tools["get_task_runs"]()
    finally:
        current_task.reset(token)

    assert "completed (scheduled)" in out


async def test_get_task_runs_asks_for_a_name_outside_a_firing(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)

    assert await tools["get_task_runs"]() == "No task is running this turn, so pass the task's name."


async def test_get_task_runs_reports_an_unknown_task_and_a_task_with_no_runs(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    tasks.create("x", {"type": "interval", "seconds": 60}, name="r")

    assert await tools["get_task_runs"]("nope") == "No scheduled task matches 'nope'."
    assert await tools["get_task_runs"]("r") == "Scheduled task r has no recorded runs."


async def test_get_task_runs_clamps_limit(tmp_path):
    scheduler, path, tasks, tools = _make(tmp_path)
    tasks.create("x", {"type": "interval", "seconds": 60}, name="r")
    for hour in (7, 8, 9):
        append_run(tmp_path / "runs.json", "r", _run(hour))

    for limit, count in ((0, 1), (-5, 1), (999, 3)):
        assert len((await tools["get_task_runs"]("r", limit)).splitlines()) == count
