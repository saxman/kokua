"""BackgroundWorkers: sub-agents that outlive the turn that started them."""

from __future__ import annotations

import asyncio

import pytest

from kokua.channels.web import streaming_conversation
from kokua.core.approval_log import ApprovalLog, current_approval_log
from kokua.core.auto_approval import ReviewContext, current_review_context
from kokua.core.background import (
    BackgroundOutcome,
    BackgroundRefused,
    BackgroundWorkers,
    TurnSpawns,
    current_turn_spawns,
)
from kokua.core.metrics import TurnMetrics, current_metrics
from kokua.core.subagents import subagent_events


class _Harness:
    """A registry whose delivery and event merge are lists a test can read."""

    def __init__(self, *, pending: bool = False):
        self.delivered: list[BackgroundOutcome] = []
        self.merged: list[tuple[str, int, list[dict]]] = []
        self.workers = BackgroundWorkers(
            deliver=self.delivered.append,
            pending=lambda: pending,
            merge_events=lambda cid, index, events: self.merged.append((cid, index, list(events))),
        )


def _answering(text: str):
    async def run(handle: str) -> str:
        return text

    return run


def _forever():
    async def run(handle: str) -> str:
        await asyncio.Event().wait()
        return "unreachable"

    return run


async def test_a_finished_worker_delivers_its_answer_framed():
    harness = _Harness()
    handle = harness.workers.start("c1", "research", "find papers", "find papers on X", _answering("found 3 papers"))
    (worker,) = harness.workers.running("c1")
    await worker.task_handle

    assert handle == "bg-1"
    (outcome,) = harness.delivered
    assert outcome.outcome == "answer"
    assert outcome.text() == '[Background task bg-1 "research" finished]\nfound 3 papers'
    assert harness.workers.running("c1") == []


async def test_a_worker_that_raises_delivers_a_failure_and_does_not_raise():
    harness = _Harness()

    async def run(handle: str) -> str:
        raise TimeoutError("stalled")

    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    (worker,) = harness.workers.running("c1")
    await worker.task_handle  # raises if the failure escaped the task

    (outcome,) = harness.delivered
    assert outcome.outcome == "failed"
    assert "stalled" in outcome.body
    assert outcome.text().startswith('[Background task bg-1 "research" failed]\n')


async def test_stop_delivers_a_stopped_outcome():
    harness = _Harness()
    harness.workers.start("c1", "research", "find papers", "find papers on X", _forever())
    await asyncio.sleep(0)

    assert harness.workers.stop("bg-1") is True
    assert harness.workers.stop("bg-1") is False
    assert harness.workers.stop("bg-99") is False
    await harness.workers.wait_idle()

    (outcome,) = harness.delivered
    assert outcome.outcome == "stopped"
    assert outcome.body == ""
    assert outcome.text() == '[Background task bg-1 "research" was stopped before finishing]'
    assert harness.workers.stop("bg-1") is False


async def test_a_worker_stopped_before_its_first_step_still_delivers_and_leaves_the_registry():
    """A task cancelled before it first runs never enters its coroutine, so cleanup placed in the
    coroutine's own ``finally`` would never run: the worker would stay registered and the drain would
    wait on it forever."""
    harness = _Harness()
    harness.workers.start("c1", "research", "find papers", "find papers on X", _forever())

    assert harness.workers.stop("bg-1") is True
    await harness.workers.wait_idle()

    assert [outcome.outcome for outcome in harness.delivered] == ["stopped"]
    assert harness.workers.running("c1") == []


async def test_cancel_conversation_delivers_nothing():
    harness = _Harness()
    harness.workers.start("c1", "one", "task", "request", _forever())
    harness.workers.start("c1", "two", "task", "request", _forever())
    harness.workers.start("c2", "three", "task", "request", _forever())
    await asyncio.sleep(0)
    doomed = [worker.task_handle for worker in harness.workers.running("c1")]

    harness.workers.cancel_conversation("c1")
    await asyncio.wait(doomed)

    assert [outcome for outcome in harness.delivered if outcome.conversation_id == "c1"] == []
    assert harness.workers.running("c1") == []
    assert len(harness.workers.running("c2")) == 1
    harness.workers.stop_all()
    await harness.workers.wait_idle()


async def test_stop_all_stops_every_worker_and_counts_them():
    harness = _Harness()
    harness.workers.start("c1", "one", "task", "request", _forever())
    harness.workers.start("c2", "two", "task", "request", _forever())
    await asyncio.sleep(0)

    assert harness.workers.stop_all() == 2
    await harness.workers.wait_idle()

    assert sorted(outcome.handle for outcome in harness.delivered) == ["bg-1", "bg-2"]
    assert {outcome.outcome for outcome in harness.delivered} == {"stopped"}


async def test_start_is_refused_while_a_lifecycle_request_is_pending():
    harness = _Harness(pending=True)

    with pytest.raises(BackgroundRefused):
        harness.workers.start("c1", "research", "find papers", "find papers on X", _answering("never"))

    assert harness.workers.running("c1") == []


async def test_the_worker_judges_against_the_spawning_request_with_its_own_budget():
    harness = _Harness()
    current_review_context.set(ReviewContext(request="find papers on X", used=3))
    seen: list[ReviewContext] = []

    async def run(handle: str) -> str:
        seen.append(current_review_context.get())
        return "done"

    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    await harness.workers.wait_idle()

    (context,) = seen
    assert context.request == "find papers on X"
    assert context.used == 0
    assert current_review_context.get().used == 3


async def test_the_worker_does_not_write_into_the_spawning_turns_contextvars():
    harness = _Harness()
    turn_log = ApprovalLog()
    current_metrics.set(TurnMetrics())
    current_approval_log.set(turn_log)
    seen: dict = {}

    async def run(handle: str) -> str:
        seen["metrics"] = current_metrics.get()
        seen["log"] = current_approval_log.get()
        seen["spawns"] = current_turn_spawns.get()
        return "done"

    current_turn_spawns.set(TurnSpawns(events=[]))
    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    await harness.workers.wait_idle()

    assert seen["metrics"] is None
    assert isinstance(seen["log"], ApprovalLog) and seen["log"] is not turn_log
    assert seen["spawns"] is None


async def test_events_of_a_worker_finishing_before_its_turn_records_join_that_turns_list():
    harness = _Harness()
    turn_list: list[dict] = [{"id": "spawn-0", "type": "create"}]
    current_turn_spawns.set(TurnSpawns(events=turn_list))

    async def run(handle: str) -> str:
        subagent_events.get().append({"id": "spawn-1", "type": "create"})
        return "done"

    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    await harness.workers.wait_idle()

    assert turn_list == [{"id": "spawn-0", "type": "create"}, {"id": "spawn-1", "type": "create"}]
    assert harness.merged == []


async def test_events_of_a_worker_finishing_after_its_turn_recorded_are_merged_at_its_index():
    harness = _Harness()
    turn_list: list[dict] = []
    spawns = TurnSpawns(events=turn_list)
    current_turn_spawns.set(spawns)
    release = asyncio.Event()

    async def run(handle: str) -> str:
        subagent_events.get().append({"id": "spawn-1", "type": "create"})
        await release.wait()
        return "done"

    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    await asyncio.sleep(0)
    spawns.recorded = True
    spawns.user_index = 4
    release.set()
    await harness.workers.wait_idle()

    assert turn_list == []
    assert harness.merged == [("c1", 4, [{"id": "spawn-1", "type": "create"}])]


async def test_shutdown_cancels_awaits_and_delivers_stopped():
    harness = _Harness()
    harness.workers.start("c1", "research", "find papers", "find papers on X", _forever())
    await asyncio.sleep(0)

    await harness.workers.shutdown()

    assert [outcome.outcome for outcome in harness.delivered] == ["stopped"]
    assert harness.workers.running("c1") == []


async def test_wait_idle_returns_once_every_worker_has_finished():
    harness = _Harness()
    release = asyncio.Event()

    async def run(handle: str) -> str:
        await release.wait()
        return handle

    harness.workers.start("c1", "one", "task", "request", run)
    harness.workers.start("c2", "two", "task", "request", run)
    idle = asyncio.create_task(harness.workers.wait_idle())
    await asyncio.sleep(0)
    assert not idle.done()

    release.set()
    await asyncio.wait_for(idle, timeout=1)

    assert sorted(outcome.body for outcome in harness.delivered) == ["bg-1", "bg-2"]


async def test_a_delivery_that_raises_is_logged_and_the_registry_still_empties(caplog):
    def deliver(outcome: BackgroundOutcome) -> None:
        raise RuntimeError("channel gone")

    workers = BackgroundWorkers(deliver=deliver, pending=lambda: False, merge_events=lambda *args: None)
    workers.start("c1", "research", "find papers", "find papers on X", _answering("done"))
    await workers.wait_idle()

    assert workers.running("c1") == []
    assert "channel gone" in caplog.text


async def test_the_worker_keeps_the_spawning_conversation_as_its_streaming_conversation():
    harness = _Harness()
    streaming_conversation.set("c1")
    seen: list = []

    async def run(handle: str) -> str:
        seen.append(streaming_conversation.get())
        return "done"

    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    await harness.workers.wait_idle()

    assert seen == ["c1"]


def test_outcome_record_round_trips():
    outcome = BackgroundOutcome(
        conversation_id="c1",
        handle="bg-3",
        label="research",
        outcome="answer",
        body="found 3 papers",
        request="find papers on X",
    )

    record = outcome.to_record()

    assert record == {"handle": "bg-3", "label": "research", "outcome": "answer", "request": "find papers on X"}
    assert BackgroundOutcome.from_record("c1", record, outcome.body) == outcome
