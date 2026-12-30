"""WakeUps: a conversation's pending waits, kept in its metadata and fired on the scheduler."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest
from aimu.sessions import InMemorySessionStore

from kokua.core.auto_approval import ReviewContext, current_review_context
from kokua.core.background import BackgroundOutcome
from kokua.core.conversations import ConversationBook
from kokua.core.turn_gate import TurnGate
from kokua.core.wakeups import WakeUpDelayInvalid, WakeUpLimitReached, WakeUps
from tests.channels import _config
from tests.scheduling.test_tasks import FakeScheduler


class _Scheduler(FakeScheduler):
    """Also records the review context each job was armed in, which is the one its task would inherit."""

    def __init__(self):
        super().__init__()
        self.contexts = []

    def at(self, delay, job, *, name):
        self.contexts.append(current_review_context.get())
        return super().at(delay, job, name=name)


class _Harness:
    def __init__(self, tmp_path):
        store = InMemorySessionStore()
        self.book = ConversationBook(
            store, TurnGate(lambda cid: asyncio.Lock()), _config(tmp_path), on_active_change=lambda _cid: None
        )
        self.cid = self.book.new_session().key
        self.clock = datetime(2026, 12, 30, 14, 2, tzinfo=timezone.utc)
        self.held = False
        self.delivered: list[BackgroundOutcome] = []
        self.rebuild()

    def rebuild(self):
        """A second service over the same store, as the next start of Kokua builds."""
        self.scheduler = _Scheduler()
        self.service = WakeUps(
            self.book,
            self.scheduler,
            deliver=lambda outcome: self.deliver(outcome),
            held=lambda conversation_id: self.held,
            now=lambda: self.clock,
        )

    def deliver(self, outcome):
        self.delivered.append(outcome)

    def advance(self, **delta):
        self.clock += timedelta(**delta)

    def delay(self, handle):
        return self.scheduler.jobs[f"wake-up:{handle}"][0]

    async def fire(self, handle):
        await self.scheduler.jobs[f"wake-up:{handle}"][1]()


@pytest.fixture
def wakes(tmp_path):
    return _Harness(tmp_path)


async def test_a_timer_delivers_its_note_once_due(wakes):
    wake = wakes.service.set_timer(wakes.cid, 10, "check the agent", "run the agent")
    wakes.advance(minutes=10)
    await wakes.fire(wake.handle)

    (outcome,) = wakes.delivered
    assert (outcome.source, outcome.outcome, outcome.body) == ("timer", "due", "check the agent")
    assert (outcome.handle, outcome.request) == (wake.handle, "run the agent")
    assert wakes.service.pending(wakes.cid) == []


async def test_a_long_wait_sleeps_in_short_steps_until_the_clock_says_due(wakes):
    """A sleep pauses with a suspended computer, so one ten-minute sleep could end hours late."""
    wake = wakes.service.set_timer(wakes.cid, 10, "n", "r")
    assert wakes.delay(wake.handle) == 60
    wakes.advance(minutes=1)
    await wakes.fire(wake.handle)
    assert wakes.delivered == []

    wakes.advance(hours=3)
    await wakes.fire(wake.handle)
    assert wakes.delivered[0].body == "n\n\n(This was due at 14:12 and is running late, at 17:03.)"


async def test_a_timer_late_by_a_day_says_which_day(wakes):
    wake = wakes.service.set_timer(wakes.cid, 10, "n", "r")
    wakes.advance(days=1)
    await wakes.fire(wake.handle)
    assert "due at 2026-12-30 14:12 and is running late, at 2026-12-31 14:02" in wakes.delivered[0].body


async def test_a_wake_up_due_while_held_stays_pending_and_tries_again(wakes):
    wake = wakes.service.set_timer(wakes.cid, 1, "n", "r")
    wakes.advance(minutes=1)
    wakes.held = True
    await wakes.fire(wake.handle)
    assert wakes.delivered == [] and len(wakes.service.pending(wakes.cid)) == 1
    assert wakes.delay(wake.handle) == 5

    wakes.held = False
    await wakes.fire(wake.handle)
    assert len(wakes.delivered) == 1


@pytest.mark.parametrize("minutes", [0, 0.5, 1441, float("nan"), float("inf")])
def test_a_delay_out_of_range_is_refused(wakes, minutes):
    with pytest.raises(WakeUpDelayInvalid):
        wakes.service.set_timer(wakes.cid, minutes, "n", "r")
    assert wakes.service.pending(wakes.cid) == []


def test_the_limit_counts_every_wake_up_since_the_user_typed(wakes):
    for _ in range(20):
        wakes.service.set_timer(wakes.cid, 1, "n", "r")
    with pytest.raises(WakeUpLimitReached):
        wakes.service.expect_task(wakes.cid, "digest", "r")
    assert wakes.service.cancel_all(wakes.cid) == 20
    with pytest.raises(WakeUpLimitReached):  # cancelling refunds nothing
        wakes.service.set_timer(wakes.cid, 1, "n", "r")
    wakes.service.user_typed(wakes.cid)
    wakes.service.set_timer(wakes.cid, 1, "n", "r")


def test_typing_leaves_pending_wake_ups_counted(wakes):
    for _ in range(20):
        wakes.service.set_timer(wakes.cid, 1, "n", "r")
    wakes.service.user_typed(wakes.cid)
    with pytest.raises(WakeUpLimitReached):
        wakes.service.set_timer(wakes.cid, 1, "n", "r")


async def test_a_finished_task_run_delivers_at_once(wakes):
    wake = wakes.service.expect_task(wakes.cid, "digest", "r")
    assert wakes.scheduler.jobs == {}
    wakes.service.task_finished(wake, "answer", "3 papers")
    assert wakes.delay(wake.handle) == 0
    await wakes.fire(wake.handle)

    (outcome,) = wakes.delivered
    assert (outcome.source, outcome.label, outcome.outcome, outcome.body) == ("task", "digest", "answer", "3 papers")


async def test_a_task_run_finishing_while_held_survives_a_rebuild(wakes):
    wakes.held = True
    wake = wakes.service.expect_task(wakes.cid, "digest", "r")
    wakes.service.task_finished(wake, "answer", "3 papers")
    await wakes.fire(wake.handle)
    assert wakes.delivered == []

    wakes.held = False
    wakes.rebuild()
    wakes.service.restore()
    await wakes.fire(wake.handle)
    assert (wakes.delivered[0].outcome, wakes.delivered[0].body) == ("answer", "3 papers")


async def test_restore_reports_an_interrupted_task_run_as_stopped(wakes):
    wake = wakes.service.expect_task(wakes.cid, "digest", "r")
    wakes.rebuild()
    wakes.service.restore()
    await wakes.fire(wake.handle)
    assert (wakes.delivered[0].source, wakes.delivered[0].outcome) == ("task", "stopped")
    assert "Kokua stopped" in wakes.delivered[0].body


def test_restore_arms_a_future_timer_and_fires_an_overdue_one(wakes):
    overdue = wakes.service.set_timer(wakes.cid, 1, "a", "r")
    future = wakes.service.set_timer(wakes.cid, 60, "b", "r")
    wakes.advance(minutes=5)
    wakes.rebuild()
    wakes.service.restore()
    assert (wakes.delay(overdue.handle), wakes.delay(future.handle)) == (0, 60)


@pytest.mark.parametrize(
    "bad",
    [
        "nonsense",
        {"handle": "wake-x"},
        # A task's run that ended has a time to be delivered at, and only a timer can be "due".
        {
            "handle": "wake-x",
            "source": "task",
            "label": "l",
            "request": "r",
            "due": None,
            "outcome": "answer",
            "body": "b",
            "position": 0,
        },
        {
            "handle": "wake-x",
            "source": "task",
            "label": "l",
            "request": "r",
            "due": "2026-12-30T14:00:00+00:00",
            "outcome": "due",
            "body": "b",
            "position": 0,
        },
        {
            "handle": "wake-x",
            "source": "timer",
            "label": "l",
            "request": "r",
            "due": "2026-12-30T14:00:00",  # no offset, so not comparable with an aware clock
            "outcome": "due",
            "body": "b",
            "position": 0,
        },
    ],
)
def test_restore_drops_a_malformed_record_and_keeps_the_rest(wakes, bad, caplog):
    good = wakes.service.set_timer(wakes.cid, 1, "a", "r")
    state = wakes.book.wake_ups(wakes.cid)
    state["pending"].insert(0, bad)
    wakes.book.save_wake_ups(wakes.cid, state)

    wakes.rebuild()
    with caplog.at_level(logging.WARNING):
        wakes.service.restore()

    assert "wake-up" in caplog.text
    assert [wake.handle for wake in wakes.service.pending(wakes.cid)] == [good.handle]
    assert len(wakes.book.wake_ups(wakes.cid)["pending"]) == 1
    assert list(wakes.scheduler.jobs) == [f"wake-up:{good.handle}"]


@pytest.mark.parametrize("value", ["nonsense", {"pending": "x"}, {"used": "many", "pending": []}])
def test_metadata_that_is_not_a_wake_up_state_reads_as_none_and_is_logged(wakes, value, caplog):
    session = wakes.book.get(wakes.cid)
    session.metadata["wake_ups"] = value
    wakes.book._store.save(session)
    wakes.service.restore()
    assert wakes.book.wake_ups(wakes.cid) == {"used": 0, "pending": []}
    assert "wake-ups" in caplog.text


async def test_a_cancelled_wake_up_never_fires(wakes):
    first = wakes.service.set_timer(wakes.cid, 1, "a", "r")
    second = wakes.service.set_timer(wakes.cid, 1, "b", "r")
    task = wakes.service.expect_task(wakes.cid, "digest", "r")
    job = wakes.scheduler.jobs[f"wake-up:{first.handle}"][1]

    assert wakes.service.cancel(wakes.cid, first.handle) is True
    assert wakes.service.cancel(wakes.cid, first.handle) is False
    assert wakes.service.cancel(wakes.cid, "wake-nope") is False
    assert wakes.service.cancel_all(wakes.cid) == 2
    assert wakes.scheduler.jobs == {}

    wakes.advance(minutes=1)
    await job()  # one already past its sleep when it was cancelled
    wakes.service.task_finished(task, "answer", "late")
    assert second.handle not in str(wakes.scheduler.jobs) and wakes.scheduler.jobs == {}
    assert wakes.delivered == []


async def test_a_deleted_conversations_wake_up_fires_nothing(wakes):
    wake = wakes.service.set_timer(wakes.cid, 1, "a", "r")
    wakes.book._store.delete(wakes.cid)
    wakes.advance(minutes=1)
    await wakes.fire(wake.handle)
    assert wakes.delivered == []
    assert not wakes.book.exists(wakes.cid)


async def test_a_delivery_that_raises_is_owed(wakes, caplog):
    def fail(outcome):
        raise RuntimeError("channel gone")

    wakes.deliver = fail
    wake = wakes.service.set_timer(wakes.cid, 1, "a", "r")
    wakes.advance(minutes=1)
    await wakes.fire(wake.handle)

    (owed,) = wakes.book.take_owed_background(wakes.cid)
    assert (owed.source, owed.body) == ("timer", "a")


def test_a_timer_does_not_inherit_the_setting_turns_context(wakes):
    token = current_review_context.set(ReviewContext(request="r"))
    try:
        wakes.service.set_timer(wakes.cid, 1, "a", "r")
    finally:
        current_review_context.reset(token)
    assert wakes.scheduler.contexts == [None]


def test_a_long_note_is_labeled_by_its_first_line_cut_short(wakes):
    wake = wakes.service.set_timer(wakes.cid, 1, "x" * 100 + "\nsecond", "r")
    assert len(wake.label) == 80
    assert wake.body.endswith("second")


async def test_a_look_that_cannot_deliver_yet_does_not_read_the_store(wakes, monkeypatch):
    """A read parses every conversation's file, on the event loop, once a minute for as long as the wait lasts."""
    wake = wakes.service.set_timer(wakes.cid, 10, "n", "r")
    reads = []
    original = wakes.book.wake_ups
    monkeypatch.setattr(wakes.book, "wake_ups", lambda cid: (reads.append(cid), original(cid))[1])

    await wakes.fire(wake.handle)  # not due
    wakes.advance(minutes=10)
    wakes.held = True
    await wakes.fire(wake.handle)  # due, and held
    assert reads == []

    wakes.held = False
    await wakes.fire(wake.handle)
    assert reads and len(wakes.delivered) == 1
