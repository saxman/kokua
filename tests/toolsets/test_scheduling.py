"""The ``scheduling`` toolset: the flat schedule arguments a model fills, and the sentences it reads.

The lifecycle itself is covered in ``tests/scheduling/test_tasks.py``; these assert on the tool
surface, which is the half that exists for the model.
"""

from datetime import datetime, timedelta, timezone

import pytest

from kokua.config import store
from kokua.scheduling import FiringResult, RunOutcome, TaskRun, TaskService, append_run, current_task
from kokua.toolsets.scheduling import SCHEDULING_GUIDANCE, make_scheduling_tools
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


async def test_cancel_scheduled_task_reports_the_conversations_it_left(tmp_path):
    _scheduler, _path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("x", "interval", interval_seconds=60, name="k")
    object.__setattr__(tasks, "release_conversations", lambda name: 2)  # the service is frozen

    assert "2 conversations" in await tools["cancel_scheduled_task"]("k")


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
    """The output does not come back as this tool's return value, and where it goes depends on the front
    end: the terminal has no sidebar and prints a run into the conversation on screen."""
    scheduler, path, tasks, tools = _make(tmp_path)
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="r")

    out = await tools["run_scheduled_task"]("r")

    assert (
        "now" in out.lower()
        and "r" in out
        and "in the web UI in a new conversation, in the terminal in this one" in out
    )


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
                max_iterations=25,
                skills=skills,
            ),
            AgentReach(name="researcher", resident=("web",), deferred=(), denied=(), delegates=(), max_iterations=10),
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


async def test_get_scheduled_task_reports_each_agents_step_limit(tmp_path):
    tasks, tools = _make_with_reach(tmp_path, _reach())
    await tools["schedule_task"]("ping", "interval", interval_seconds=60, name="t")

    out = await tools["get_scheduled_task"]("t")

    assert "assistant step limit: 25 model calls" in out
    assert "researcher step limit: 10 model calls" in out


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


# -- get_task_runs ---------------------------------------------------------------------------------

_PST = timezone(timedelta(hours=-8))


def _run(hour: int, outcome=RunOutcome.COMPLETED, manual=False, conversation_id=None) -> TaskRun:
    started = datetime(2026, 12, 16, hour, 0, tzinfo=_PST)
    return TaskRun(started, started + timedelta(minutes=5), outcome, manual, conversation_id)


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


def test_schedule_task_tells_the_writer_what_a_run_does_not_know(tmp_path):
    """A run sees only its prompt, so the agent writing it is where the unattended and run-history
    guidance has to live. Read from the tool spec, which is what the model is sent: AIMU drops a
    docstring's ``Args:`` section and everything after it from the description."""
    *_, tools = _make(tmp_path)
    doc = tools["schedule_task"].__tool_spec__["function"]["description"]

    assert "all the run sees" in doc
    assert "question or an offer" in doc
    assert "get_task_runs" in doc and "the last 24 hours" in doc
    assert "steps are limited" in doc and "save its output" in doc
    assert "as ``schedule_task`` describes" in tools["update_scheduled_task"].__doc__


# -- waking this conversation ------------------------------------------------------------------------


class _Wakes:
    """The scheduling tools as the entry agent holds them, inside a turn the user typed."""

    def __init__(self, tmp_path, *, entry_agent=True, answers=None):
        import asyncio

        from aimu.sessions import InMemorySessionStore

        from kokua.core.conversations import ConversationBook
        from kokua.core.turn_gate import TurnGate
        from kokua.core.wakeups import WakeUps
        from tests.channels import _config

        self.scheduler, path, tasks, _ = _make(tmp_path)
        self.ended = None  # the result the next run ends with
        self.refused = False

        async def fire(prompt, **kwargs):
            return self.ended

        self.tasks = TaskService(self.scheduler, path, fire, run_refused=lambda: self.refused)
        self.book = ConversationBook(
            InMemorySessionStore(),
            TurnGate(lambda cid: asyncio.Lock()),
            _config(tmp_path),
            on_active_change=lambda _cid: None,
        )
        self.cid = self.book.new_session().key
        self.delivered = []
        self.wake_ups = WakeUps(
            self.book, self.scheduler, deliver=self.delivered.append, held=lambda conversation_id: False
        )
        built = make_scheduling_tools(
            self.tasks, wake_ups=self.wake_ups, final_answer=(answers or {}).get, entry_agent=entry_agent
        )
        self.tools = {fn.__name__: fn for fn in built}

    async def create_task(self):
        await self.tools["schedule_task"]("ping", "daily", time_of_day="09:00", name="digest")

    async def finish_run(self, outcome, conversation_id=None):
        """End the enqueued run as `fire` would, then run the wake-up it armed. Returns what was delivered."""
        self.ended = FiringResult(outcome, conversation_id, datetime.now().astimezone())
        await self.scheduler.jobs["run-now:digest"][1]()
        [wake] = self.wake_ups.pending(self.cid)
        await self.scheduler.jobs[f"wake-up:{wake.handle}"][1]()
        return self.delivered[-1]


def _in_turn(conversation_id, request: str | None = "run the agent"):
    """Set what a turn sets: the conversation it runs in and, unless unattended, its review context. Each async
    test runs in a context of its own, so nothing is reset."""
    from kokua.channels.web import streaming_conversation
    from kokua.core.auto_approval import ReviewContext, current_review_context

    streaming_conversation.set(conversation_id)
    current_review_context.set(ReviewContext(request=request) if request is not None else None)


async def test_wake_me_says_when_and_how_to_cancel(tmp_path):
    wakes = _Wakes(tmp_path)
    _in_turn(wakes.cid)
    out = await wakes.tools["wake_me"](10, "check the agent")
    [wake] = wakes.wake_ups.pending(wakes.cid)
    assert f"{wake.due:%H:%M}" in out and f'cancel_wake_up("{wake.handle}")' in out
    assert (wake.body, wake.request) == ("check the agent", "run the agent")


async def _wait(wakes, how):
    if how == "timer":
        return await wakes.tools["wake_me"](10, "n")
    return await wakes.tools["run_scheduled_task"]("digest", wake_when_done=True)


@pytest.mark.parametrize("how", ["timer", "task"])
@pytest.mark.parametrize(
    ("entry_agent", "request_text", "why"), [(True, None, "unattended"), (False, "run the agent", "sub-agent")]
)
async def test_waiting_is_refused_where_nobody_would_be_woken(tmp_path, how, entry_agent, request_text, why):
    wakes = _Wakes(tmp_path, entry_agent=entry_agent)
    await wakes.create_task()
    _in_turn(wakes.cid, request_text)
    assert why in await _wait(wakes, how)
    assert wakes.wake_ups.pending(wakes.cid) == []
    assert "run-now:digest" not in wakes.scheduler.jobs


@pytest.mark.parametrize("how", ["timer", "task"])
async def test_waiting_is_refused_in_a_turn_opened_by_the_models_own_message(tmp_path, how):
    """A woken turn is reviewed against the request of the turn that set it, which here the model wrote."""
    from kokua.core.auto_approval import ReviewContext, current_review_context

    wakes = _Wakes(tmp_path)
    await wakes.create_task()
    _in_turn(wakes.cid)
    current_review_context.set(ReviewContext(request="run the agent", model_written=True))
    assert "a message you wrote" in await _wait(wakes, how)
    assert wakes.wake_ups.pending(wakes.cid) == []
    assert "run-now:digest" not in wakes.scheduler.jobs


@pytest.mark.parametrize("how", ["timer", "task"])
async def test_the_limit_sends_the_model_back_to_the_user(tmp_path, how):
    wakes = _Wakes(tmp_path)
    await wakes.create_task()
    _in_turn(wakes.cid)
    for _ in range(20):
        await wakes.tools["wake_me"](1, "n")
    out = await _wait(wakes, how)
    assert "20" in out and "tell the user" in out.lower()
    assert "run-now:digest" not in wakes.scheduler.jobs


async def test_wake_me_reports_a_bad_delay_and_a_blank_note(tmp_path):
    wakes = _Wakes(tmp_path)
    _in_turn(wakes.cid)
    out = await wakes.tools["wake_me"](0.2, "n")
    assert "1 minute" in out and "24 hours" in out and "schedule_task" in out
    assert "note" in await wakes.tools["wake_me"](10, "  ")
    assert wakes.wake_ups.pending(wakes.cid) == []


async def test_cancel_wake_up_lists_what_is_pending_for_an_unknown_id(tmp_path):
    wakes = _Wakes(tmp_path)
    _in_turn(wakes.cid)
    assert "none pending" in await wakes.tools["cancel_wake_up"]("wake-nope")
    await wakes.tools["wake_me"](10, "check the agent")
    [wake] = wakes.wake_ups.pending(wakes.cid)
    task = wakes.wake_ups.expect_task(wakes.cid, "digest", "r")

    out = await wakes.tools["cancel_wake_up"]("wake-nope")
    assert wake.handle in out and f"{wake.due:%H:%M}" in out and "check the agent" in out
    assert task.handle in out and "digest" in out
    assert "Cancelled" in await wakes.tools["cancel_wake_up"](wake.handle)
    assert wakes.wake_ups.pending(wakes.cid) == [task]


async def test_run_scheduled_task_wakes_with_the_runs_final_answer(tmp_path):
    wakes = _Wakes(tmp_path, answers={"c9": "3 papers"})
    await wakes.create_task()
    _in_turn(wakes.cid)
    out = await wakes.tools["run_scheduled_task"]("digest", wake_when_done=True)
    assert "End your turn" in out

    outcome = await wakes.finish_run(RunOutcome.COMPLETED, "c9")
    assert (outcome.source, outcome.outcome, outcome.request) == ("task", "answer", "run the agent")
    assert outcome.body.endswith("3 papers") and "c9" in outcome.body


async def test_a_run_with_no_answer_names_its_conversation(tmp_path):
    wakes = _Wakes(tmp_path, answers={"c9": ""})
    await wakes.create_task()
    _in_turn(wakes.cid)
    await _wait(wakes, "task")
    outcome = await wakes.finish_run(RunOutcome.COMPLETED, "c9")
    assert "no text" in outcome.body and "c9" in outcome.body


async def test_a_run_on_the_terminal_says_the_output_is_already_shown(tmp_path):
    wakes = _Wakes(tmp_path)
    await wakes.create_task()
    _in_turn(wakes.cid)
    await _wait(wakes, "task")
    assert (await wakes.finish_run(RunOutcome.COMPLETED)).body == "Its output was printed on screen."


@pytest.mark.parametrize(
    ("ended", "outcome", "conversation_id", "says"),
    [
        (RunOutcome.FAILED, "failed", "c9", "c9"),
        (RunOutcome.STOPPED, "stopped", None, "get_task_runs"),
        (RunOutcome.SKIPPED, "skipped", None, "never started"),
    ],
)
async def test_a_run_that_did_not_complete_says_where_to_look(tmp_path, ended, outcome, conversation_id, says):
    wakes = _Wakes(tmp_path)
    await wakes.create_task()
    _in_turn(wakes.cid)
    await _wait(wakes, "task")
    delivered = await wakes.finish_run(ended, conversation_id)
    assert delivered.outcome == outcome and says in delivered.body


async def test_an_unknown_task_or_a_pending_reload_leaves_no_wake_up(tmp_path):
    wakes = _Wakes(tmp_path)
    await wakes.create_task()
    _in_turn(wakes.cid)
    assert "No scheduled task" in await wakes.tools["run_scheduled_task"]("nope", wake_when_done=True)
    wakes.refused = True
    assert "Not started" in await _wait(wakes, "task")
    assert wakes.wake_ups.pending(wakes.cid) == []


def test_the_guidance_says_not_to_sleep():
    assert "`wake_me`" in SCHEDULING_GUIDANCE and "sleep" in SCHEDULING_GUIDANCE


async def test_a_wake_up_across_a_clock_change_is_announced_in_the_time_it_will_be(tmp_path, monkeypatch):
    """Set at 22:00 PST for ten hours on, it comes due at 09:00 PDT, not the 08:00 its stored offset reads."""
    import time
    from zoneinfo import ZoneInfo

    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        wakes = _Wakes(tmp_path)
        evening = datetime(2027, 3, 13, 22, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        wakes.wake_ups._now = lambda: evening.astimezone(timezone(evening.utcoffset()))
        _in_turn(wakes.cid)
        assert "2027-03-14 09:00" in await wakes.tools["wake_me"](600, "n")
        assert "2027-03-14 09:00" in await wakes.tools["cancel_wake_up"]("")
    finally:
        monkeypatch.undo()
        time.tzset()
