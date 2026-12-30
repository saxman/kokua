"""BackgroundWorkers: sub-agents that outlive the turn that started them."""

from __future__ import annotations

import asyncio

import pytest

from kokua.channels.web import streaming_conversation
from kokua.core.approval_log import ApprovalLog, current_approval_log
from kokua.core.artifacts import ArtifactSink, current_artifacts
from kokua.core.auto_approval import ReviewContext, current_review_context
from kokua.core.background import (
    BackgroundOutcome,
    BackgroundRefused,
    BackgroundWorkers,
    TurnSpawns,
    current_turn_spawns,
    retry_record,
)
from kokua.core.conversations import TurnNotFound
from kokua.core.messaging import MessageBus, current_bus
from kokua.core.metrics import TurnMetrics, current_metrics
from kokua.core.requests import TurnRequests, current_requests
from kokua.core.subagents import subagent_events


class _Harness:
    """A registry whose delivery and event merge are lists a test can read."""

    def __init__(self, *, pending: bool = False):
        self.delivered: list[BackgroundOutcome] = []
        self.merged: list[tuple[str, int, list[dict]]] = []
        self.merged_approvals: list[tuple[str, int, dict]] = []
        self.owed: list[BackgroundOutcome] = []
        self.workers = BackgroundWorkers(
            deliver=self.delivered.append,
            pending=lambda: pending,
            merge_record=self._merge,
            owe=lambda cid, outcome: self.owed.append(outcome),
        )

    def _merge(self, cid: str, index: int, events: list[dict], approvals: dict) -> None:
        if events:
            self.merged.append((cid, index, list(events)))
        if approvals:
            self.merged_approvals.append((cid, index, dict(approvals)))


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
    """Nor hands off any events: the conversation they would be recorded in is being deleted."""
    harness = _Harness()

    async def run(handle: str) -> str:
        subagent_events.get().append({"id": handle, "type": "create"})
        await asyncio.Event().wait()
        return "unreachable"

    turn_list: list[dict] = []
    current_turn_spawns.set(TurnSpawns(events=turn_list))
    harness.workers.start("c1", "one", "task", "request", run)
    current_turn_spawns.set(TurnSpawns(events=[], user_index=4, recorded=True))
    harness.workers.start("c1", "two", "task", "request", run)
    harness.workers.start("c2", "three", "task", "request", _forever())
    await asyncio.sleep(0)
    doomed = [worker.task_handle for worker in harness.workers.running("c1")]

    harness.workers.cancel_conversation("c1")
    await asyncio.wait(doomed)

    assert [outcome for outcome in harness.delivered if outcome.conversation_id == "c1"] == []
    assert turn_list == []
    assert harness.merged == []
    assert harness.workers.running("c1") == []
    assert len(harness.workers.running("c2")) == 1
    harness.workers.stop_all()
    await harness.workers.wait_idle()


async def test_cancel_conversation_after_the_run_returned_but_before_cleanup_delivers_nothing():
    harness = _Harness()
    harness.workers.start("c1", "research", "find papers", "find papers on X", _answering("done"))
    await asyncio.sleep(0)
    (worker,) = harness.workers.running("c1")
    assert worker.task_handle.done()  # the run returned; its done callback has not run yet

    harness.workers.cancel_conversation("c1")
    await harness.workers.wait_idle()

    assert harness.delivered == []
    assert harness.workers.running("c1") == []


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


async def test_the_worker_does_not_write_into_the_spawning_turns_contextvars(tmp_path):
    harness = _Harness()
    turn_log = ApprovalLog()
    current_metrics.set(TurnMetrics())
    current_approval_log.set(turn_log)
    seen: dict = {}

    async def run(handle: str) -> str:
        seen["metrics"] = current_metrics.get()
        seen["log"] = current_approval_log.get()
        seen["spawns"] = current_turn_spawns.get()
        seen["requests"] = current_requests.get()
        seen["bus"] = current_bus.get()
        seen["artifacts"] = current_artifacts.get()
        return "done"

    current_turn_spawns.set(TurnSpawns(events=[]))
    current_requests.set(TurnRequests(payloads_path=tmp_path, capture=False))
    current_bus.set(MessageBus())
    current_artifacts.set(ArtifactSink(ui=None, position=lambda: None))
    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    await harness.workers.wait_idle()

    assert seen["metrics"] is None
    assert isinstance(seen["log"], ApprovalLog) and seen["log"] is not turn_log
    assert seen["spawns"] is None
    assert seen["requests"] is None
    assert seen["bus"] is None
    assert seen["artifacts"] is None


async def test_delivery_runs_outside_the_workers_context():
    """So a turn ``deliver`` schedules inherits none of the worker's review context, events, or conversation."""
    seen: dict = {}

    def deliver(outcome: BackgroundOutcome) -> None:
        seen["review"] = current_review_context.get()
        seen["events"] = subagent_events.get()
        seen["streaming"] = streaming_conversation.get()

    workers = BackgroundWorkers(
        deliver=deliver, pending=lambda: False, merge_record=lambda *args: None, owe=lambda *args: None
    )
    streaming_conversation.set("c1")
    workers.start("c1", "research", "find papers", "find papers on X", _answering("done"))
    await workers.wait_idle()

    assert seen == {"review": None, "events": None, "streaming": None}


async def test_shutdown_refuses_new_starts_during_and_after():
    harness = _Harness()
    refused: list[bool] = []

    async def run(handle: str) -> str:
        try:
            await asyncio.Event().wait()
        finally:
            try:
                harness.workers.start("c1", "late", "task", "request", _answering("never"))
            except BackgroundRefused:
                refused.append(True)
        return "unreachable"

    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    await asyncio.sleep(0)

    await harness.workers.shutdown()

    assert refused == [True]
    with pytest.raises(BackgroundRefused):
        harness.workers.start("c1", "after", "task", "request", _answering("never"))
    assert harness.workers.running("c1") == []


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


async def test_a_delivery_that_raises_is_owed_and_the_registry_still_empties(caplog):
    """A channel failing mid-delivery must not cost the user the result: it is kept for the next start or select."""
    owed: list[tuple[str, BackgroundOutcome]] = []

    def deliver(outcome: BackgroundOutcome) -> None:
        raise RuntimeError("channel gone")

    workers = BackgroundWorkers(
        deliver=deliver,
        pending=lambda: False,
        merge_record=lambda *args: None,
        owe=lambda cid, outcome: owed.append((cid, outcome)),
    )
    workers.start("c1", "research", "find papers", "find papers on X", _answering("done"))
    await workers.wait_idle()

    assert workers.running("c1") == []
    assert "channel gone" in caplog.text
    assert [(cid, outcome.handle, outcome.body) for cid, outcome in owed] == [("c1", "bg-1", "done")]


async def test_a_run_escaping_as_a_base_exception_is_still_delivered_as_a_failure():
    """``_work`` turns an ``Exception`` into an outcome; anything else would raise out of the done callback after the
    worker left the registry, delivering nothing."""
    harness = _Harness()

    class Escaped(BaseException):
        pass

    async def run(handle: str) -> str:
        raise Escaped("torn down")

    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    (worker,) = harness.workers.running("c1")
    await asyncio.wait([worker.task_handle])
    await asyncio.sleep(0)

    assert [(outcome.handle, outcome.outcome) for outcome in harness.delivered] == [("bg-1", "failed")]
    assert "torn down" in harness.delivered[0].body
    assert harness.workers.running("c1") == []


async def test_a_workers_approval_decisions_join_the_log_of_a_turn_that_has_not_recorded():
    harness = _Harness()
    spawns = TurnSpawns(events=[])
    spawns.approvals.record("turn-call", by="user", outcome="allowed", agent="assistant", tool="fs_write.write_file")
    current_turn_spawns.set(spawns)

    async def run(handle: str) -> str:
        current_approval_log.get().record(
            "worker-call", by="reviewer", outcome="allowed", agent="composed:r", tool="compute.execute_python"
        )
        return "done"

    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    await harness.workers.wait_idle()

    assert set(spawns.approvals.decisions) == {"turn-call", "worker-call"}
    assert spawns.approvals.decisions["worker-call"][0]["by"] == "reviewer"
    assert harness.merged_approvals == []


async def test_a_workers_approval_decisions_merge_at_the_index_of_a_turn_that_recorded():
    harness = _Harness()
    spawns = TurnSpawns(events=[])
    current_turn_spawns.set(spawns)
    release = asyncio.Event()

    async def run(handle: str) -> str:
        current_approval_log.get().record("worker-call", by="user", outcome="denied", agent="composed:r", tool="t.x")
        await release.wait()
        return "done"

    harness.workers.start("c1", "research", "find papers", "find papers on X", run)
    await asyncio.sleep(0)
    spawns.recorded, spawns.user_index = True, 4
    release.set()
    await harness.workers.wait_idle()

    assert spawns.approvals.decisions == {}
    [(cid, index, approvals)] = harness.merged_approvals
    assert (cid, index, list(approvals)) == ("c1", 4, ["worker-call"])
    assert approvals["worker-call"][0]["outcome"] == "denied"


async def test_live_conversations_names_each_conversation_with_a_running_worker_once():
    harness = _Harness()
    harness.workers.start("c1", "one", "task", "request", _forever())
    harness.workers.start("c2", "two", "task", "request", _forever())
    harness.workers.start("c1", "three", "task", "request", _forever())

    assert harness.workers.live_conversations() == ["c1", "c2"]
    await harness.workers.shutdown()


async def test_a_completion_turn_that_never_ran_is_owed_and_its_catch_up_record_ended():
    """``Assistant._deliver_background`` opened a catch-up record for the turn; nothing else will end it now, and a
    switch-in would replay a marker for a turn that never happened."""
    from kokua.core.background import UnstartedCompletion

    outcome = BackgroundOutcome("c1", "bg-1", "r", "answer", "X is fine.", "research X")
    owed, ended = [], []

    class UI:
        def end_catch_up(self, conversation_id):
            ended.append(conversation_id)

    claim = UnstartedCompletion(outcome, owe=lambda cid, kept: owed.append(kept), ui=UI())
    task = asyncio.create_task(asyncio.sleep(0))
    task.cancel()
    await asyncio.wait([task])

    claim.settle(task)

    assert owed == [outcome]
    assert ended == ["c1"]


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

    assert record == {
        "handle": "bg-3",
        "label": "research",
        "outcome": "answer",
        "request": "find papers on X",
        "source": "worker",
    }
    assert BackgroundOutcome.from_record("c1", record, outcome.body) == outcome


def test_the_bus_record_carries_the_body_so_an_owed_result_can_be_rebuilt():
    outcome = BackgroundOutcome("c1", "bg-3", "research", "answer", "found 3 papers", "find papers on X")

    record = outcome.to_bus_record()

    assert record == {**outcome.to_record(), "body": "found 3 papers"}
    assert BackgroundOutcome.from_record("c1", record, record["body"]) == outcome


@pytest.mark.parametrize(
    ("outcome", "body"), [("answer", "X is fine.\nSecond line."), ("failed", "TimeoutError: slow"), ("stopped", "")]
)
def test_a_retried_result_recovers_the_body_its_text_was_framed_around(outcome, body):
    """So a retried completion turn owed again re-frames to the very text it was retried with."""
    original = BackgroundOutcome("c1", "bg-1", 'a "quoted"\nlabel', outcome, body, "research X")

    record = retry_record(original.to_record(), original.text())

    assert record == original.to_bus_record()


def test_a_retried_result_whose_text_does_not_match_its_record_keeps_the_text_whole():
    record = {"handle": "bg-1", "label": "r", "outcome": "answer", "request": "research X"}

    assert retry_record(record, "hand-edited")["body"] == "hand-edited"
    # One `reactive` would accept but that cannot be framed is carried with the text as its body.
    assert retry_record({"label": "r", "request": "x"}, "text") == {"label": "r", "request": "x", "body": "text"}


@pytest.mark.parametrize("record", [None, {}, {"label": "r"}, {"label": "r", "request": 3}])
def test_a_retried_result_with_no_usable_record_is_refused(record):
    with pytest.raises(TurnNotFound):
        retry_record(record, "text")


async def test_running_cards_join_a_copy_of_the_metadata_at_their_spawning_turn():
    """A history frame's metadata gains each running worker's card at the index it will be stored under; a worker
    whose spawning turn has not recorded adds nothing, since that turn's catch-up record holds its frames."""
    harness = _Harness()
    release = asyncio.Event()

    async def run(handle):
        subagent_events.get().append({"id": handle, "status": "running"})
        await release.wait()
        return "done"

    for spawns in (TurnSpawns(events=[], user_index=2, recorded=True), TurnSpawns(events=[])):
        token = current_turn_spawns.set(spawns)
        try:
            harness.workers.start("c1", "r", "task", "request", run)
        finally:
            current_turn_spawns.reset(token)
    harness.workers.start("c2", "r", "task", "request", run)  # another conversation's
    await asyncio.sleep(0)
    stored = {"title": "T", "subagent": {"2": [{"id": "s0", "status": "done"}]}}

    view = harness.workers.with_running_cards("c1", stored)
    release.set()
    await harness.workers.wait_idle()

    assert view["subagent"] == {"2": [{"id": "s0", "status": "done"}, {"id": "bg-1", "status": "running"}]}
    assert view["title"] == "T"
    assert stored["subagent"] == {"2": [{"id": "s0", "status": "done"}]}
    assert harness.workers.with_running_cards("c1", stored) is stored  # nothing running: nothing copied


async def test_a_stop_naming_another_conversation_reaches_no_worker():
    harness = _Harness()

    async def run(handle):
        await asyncio.Event().wait()

    handle = harness.workers.start("c1", "r", "task", "request", run)

    assert harness.workers.stop(handle, "c2") is False
    assert harness.workers.stop(handle, "c1") is True
    await harness.workers.wait_idle()
    assert [outcome.outcome for outcome in harness.delivered] == ["stopped"]


async def test_a_completion_turns_input_shows_through_the_channel_and_a_failure_costs_nothing(caplog):
    from kokua.core.background import UnstartedCompletion

    outcome = BackgroundOutcome("c1", "bg-1", "r", "answer", "X is fine.", "research X")
    shown = []

    class UI:
        async def background_result(self, conversation_id, text, record, *, token):
            shown.append((conversation_id, text, record, token))
            raise RuntimeError("the socket went away")

    await UnstartedCompletion(outcome, owe=lambda *_: None, ui=UI()).show()

    assert shown == [("c1", outcome.text(), outcome.to_record(), "background:c1:bg-1")]
    assert "Could not show background task bg-1" in caplog.text


def _wake(source, outcome, body="Look at /tmp/a.log", label="check the agent"):
    return BackgroundOutcome("c1", "wake-1", label, outcome, body, "run the agent", source=source)


def test_a_due_timer_reads_as_the_models_own_note():
    assert _wake("timer", "due").text() == "[Wake-up wake-1, which you set yourself]\nLook at /tmp/a.log"


@pytest.mark.parametrize(
    ("outcome", "verb"),
    [("answer", "finished"), ("failed", "failed"), ("stopped", "was stopped"), ("skipped", "did not run")],
)
def test_a_task_runs_outcome_names_the_task(outcome, verb):
    text = _wake("task", outcome, body="3 papers", label="digest").text()
    assert text == f'[The run of scheduled task "digest" {verb}]\n3 papers'


@pytest.mark.parametrize("source,outcome", [("timer", "due"), ("task", "answer"), ("task", "stopped")])
def test_a_retried_wake_up_recovers_its_body(source, outcome):
    wake = _wake(source, outcome)
    assert retry_record(wake.to_record(), wake.text())["body"] == wake.body


def test_a_record_stored_before_wake_ups_reads_as_a_worker():
    record = {"handle": "bg-1", "label": "r", "outcome": "answer", "request": "q"}
    assert BackgroundOutcome.from_record("c1", record, "x").source == "worker"
