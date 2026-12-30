"""Sub-agents that keep working after the turn that started them has ended.

Every other piece of work in Kokua lives inside a turn: the turn opens its per-turn state, runs, records
what happened, and closes. A background worker breaks that shape on purpose. It is started from inside a
turn, the turn ends without waiting for it, and when it finishes its outcome is handed to ``deliver``,
which decides whether that outcome joins a running turn or becomes a turn of its own. What this module
teaches is the bookkeeping that work outliving its turn needs, because each piece of per-turn state the
worker inherits by default would otherwise be wrong once that turn is over.

A worker runs in a context of its own, built from a copy of the spawning turn's before the task exists:

- ``subagent_events`` is a fresh list, so the worker's cards are not appended to a turn that may already
  have been recorded, where they would be lost. When it finishes the list is handed back to the spawning
  turn (``TurnSpawns``): appended to that turn's own list if the turn has not recorded yet, so the cards
  land in its record like a foreground spawn's, or merged into the stored conversation under the turn's
  user-message index if it has.
- ``current_review_context`` is a fresh ``ReviewContext`` with a new budget and the *spawning turn's*
  request: a person asked for this work, so a reviewer may answer a gated call for it off screen, judging
  against what that person asked rather than anything a model wrote.
- ``current_approval_log`` is a fresh ``ApprovalLog``, handed back to the spawning turn the way the events
  are (``TurnSpawns.approvals`` until it records, the stored ``approvals`` after), so a replay shows what was
  decided about the worker's gated calls. ``current_metrics``, ``current_requests``, ``current_bus``, and
  ``current_turn_spawns`` are ``None``: a finished turn's sinks must not keep growing after they were
  recorded, and its message bus is closed or about to be.
- ``current_artifacts`` is ``None`` too. A sink is read once, when its turn records, and places each file
  by the conversation's newest assistant message, so a file published into it after that would be shown
  at the wrong place, never replayed, and would look up the conversation's agent with no pin holding it.
  ``core.artifacts.publish`` answers ``False`` with no sink, and ``TurnRunner`` never reads the sink here.
- ``streaming_conversation`` is left as copied: it names the spawning conversation, which is what makes
  the channel mute the worker's frames by the same rule as any turn's, and what makes its gated calls wait
  until that conversation is shown (invariants 3 and 12 in ``core/turns.py``).

A worker takes no conversation lock and no turn-gate reader, so chat and settings saves never wait on it;
only the lifecycle drain does (``wait_idle``), after ``pending`` has started refusing new starts.

Cleanup runs in a done callback rather than in the coroutine's ``finally``, because a task cancelled
before its first step never enters its coroutine at all: a ``finally`` there would be skipped, leaving the
worker registered and the drain waiting on it forever.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import itertools
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Awaitable, Callable, Literal, Optional

from kokua.core.approval_log import ApprovalLog, current_approval_log
from kokua.core.artifacts import current_artifacts
from kokua.core.auto_approval import ReviewContext, current_review_context
from kokua.core.conversations import TurnNotFound
from kokua.core.errors import describe_error
from kokua.core.messaging import current_bus
from kokua.core.metrics import current_metrics
from kokua.core.requests import current_requests
from kokua.core.subagents import subagent_events

if TYPE_CHECKING:
    from kokua.channels.ui import ChannelUI

logger = logging.getLogger(__name__)

# How the awaited thing ended. "skipped" is a task run that never started, "due" a timer reaching its time.
Outcome = Literal["answer", "failed", "stopped", "skipped", "due"]
# What was awaited: a sub-agent, or one of a conversation's wake-ups (``core/wakeups.py``).
Source = Literal["worker", "timer", "task"]

_TASK_RUN_ENDINGS = {"answer": "finished", "failed": "failed", "stopped": "was stopped", "skipped": "did not run"}


@dataclass(frozen=True)
class BackgroundOutcome:
    """How one worker or wake-up ended, and the text the model reads about it.

    ``body`` is the answer, or the failure's description, or ``""`` when a worker was stopped, or a
    timer's note. ``request`` is the spawning turn's request, which the turn that reads this outcome judges gated calls against.
    """

    conversation_id: str
    handle: str
    label: str
    outcome: Outcome
    body: str
    request: str
    source: Source = "worker"

    def text(self) -> str:
        """The outcome framed so it cannot be mistaken for the user's words."""
        if self.source == "timer":
            return f"[Wake-up {self.handle}, which you set yourself]\n{self.body}"
        if self.source == "task":
            return f'[The run of scheduled task "{self.label}" {_TASK_RUN_ENDINGS[self.outcome]}]\n{self.body}'
        if self.outcome == "answer":
            return f'[Background task {self.handle} "{self.label}" finished]\n{self.body}'
        if self.outcome == "failed":
            return f'[Background task {self.handle} "{self.label}" failed]\n{self.body}'
        return f'[Background task {self.handle} "{self.label}" was stopped before finishing]'

    @property
    def token(self) -> str:
        """The id a completion turn's marker goes by on a page, as a typed message's bubble goes by the token the
        page minted for it, so the turn's ``turn_saved`` can stamp its controls on the marker. Unique per page
        load, since handles are unique per assistant and a page's assistant lives as long as its connection."""
        return f"background:{self.conversation_id}:{self.handle}"

    def to_record(self) -> dict:
        """What a message carrying this outcome stores beside its text; the body is the text, so it is left out."""
        return {
            "handle": self.handle,
            "label": self.label,
            "outcome": self.outcome,
            "request": self.request,
            "source": self.source,
        }

    def to_bus_record(self) -> dict:
        """The record a ``BACKGROUND`` bus message carries: ``to_record`` plus the body, so a result no run read
        can be rebuilt and owed (``TurnRunner._owe_results``). The per-turn record stored with the turn omits it."""
        return {**self.to_record(), "body": self.body}

    @classmethod
    def from_record(cls, conversation_id: str, record: dict, body: str) -> "BackgroundOutcome":
        return cls(
            conversation_id=conversation_id,
            handle=record["handle"],
            label=record["label"],
            outcome=record["outcome"],
            body=body,
            request=record["request"],
            source=record.get("source", "worker"),  # absent from a record stored before wake-ups existed
        )


def retry_record(record: Optional[dict], text: str) -> dict:
    """The bus record a retried completion turn carries: the stored ``record`` plus the body its ``text`` was
    framed around, so an outcome owed again re-frames to the same text. A text that does not open with its
    record's framing (a hand edit) is kept whole as the body.

    Raises ``TurnNotFound`` for a record missing, or lacking the ``request`` and ``label`` ``TurnRunner.reactive``
    requires: called before the retry cuts anything, so the old turn is kept rather than replaced by one that
    ``reactive`` refuses silently."""
    if not isinstance(record, dict) or not all(isinstance(record.get(key), str) for key in ("request", "label")):
        raise TurnNotFound("That turn reported a background result whose record is missing, so it cannot be resent.")
    try:
        header = BackgroundOutcome.from_record("", record, "").text()
    except KeyError:
        return {**record, "body": text}
    body = text[len(header) :] if text.startswith(header) else text
    return {**record, "body": body}


@dataclass
class TurnSpawns:
    """Where a worker's sub-agent events and approval decisions go when it finishes: the spawning turn's own list
    and log until that turn records them, and the stored conversation under ``user_index`` after."""

    events: list[dict]
    approvals: ApprovalLog = field(default_factory=ApprovalLog)
    user_index: int = -1
    recorded: bool = False


# The running reactive turn's TurnSpawns, set by TurnRunner; None outside one.
current_turn_spawns: ContextVar[Optional[TurnSpawns]] = ContextVar("current_turn_spawns", default=None)


@dataclass
class BackgroundWorker:
    handle: str
    conversation_id: str
    label: str
    task: str
    started: float  # time.monotonic()
    task_handle: asyncio.Task  # named so it does not shadow `task`
    events: list[dict]  # its sub-agent events so far, in its own context's list
    approvals: ApprovalLog  # its approval decisions so far, in its own context's log
    spawns: Optional[TurnSpawns]  # where both go when it finishes
    discard: bool = False  # set by cancel_conversation: the outcome is dropped, not delivered


@dataclass
class UnstartedCompletion:
    """A completion turn's outcome until its turn hands it to ``TurnRunner.reactive``, which owns it from there.

    ``reactive`` owes the outcome again itself if it ends before committing it, but only once it has run: a
    turn task cancelled before its first step (a ``/stop`` in the step that submitted it) never runs its
    coroutine, and one failing before ``reactive`` never reaches its ``finally``. So ``Assistant._handle`` sets
    ``started`` just before calling ``reactive``, and ``settle``, the turn task's done callback, owes the outcome
    when it was never set.
    """

    outcome: BackgroundOutcome
    owe: Callable[[str, BackgroundOutcome], None]
    ui: "ChannelUI"
    started: bool = False

    async def show(self) -> None:
        """Show the turn's input, which no front end drew because none sent it: a marker appended to a page in view
        (``ChannelUI.background_result``), never a repaint, which would wipe what the page holds that no record
        does. Called by the turn's task before the turn runs, and never raises: a channel failing to show the input
        must not cost the user the result."""
        outcome = self.outcome
        try:
            await self.ui.background_result(
                outcome.conversation_id, outcome.text(), outcome.to_record(), token=outcome.token
            )
        except Exception:
            logger.warning("Could not show background task %s's result.", outcome.handle, exc_info=True)

    def settle(self, task: asyncio.Task) -> None:
        """Owe the outcome back if the turn never ran, and end the catch-up record ``Assistant._deliver_background``
        opened for it, which no turn will end now: left open, a switch-in would replay a marker for a turn that
        never happened."""
        if self.started:
            return
        try:
            self.owe(self.outcome.conversation_id, self.outcome)
        except Exception:
            logger.exception("Background task %s's outcome could not be kept for later.", self.outcome.handle)
        try:
            self.ui.end_catch_up(self.outcome.conversation_id)
        except Exception:
            logger.warning("Could not end background task %s's catch-up record.", self.outcome.handle, exc_info=True)


def deliver_owed(
    outcomes: list[BackgroundOutcome],
    deliver: Callable[[BackgroundOutcome], None],
    owe: Callable[[str, BackgroundOutcome], None],
) -> None:
    """Deliver each owed outcome, owing back any whose delivery raises (a channel failing, say): the list was
    taken from the store whole, so one failure would otherwise drop every outcome after it."""
    for outcome in outcomes:
        try:
            deliver(outcome)
        except Exception:
            logger.warning(
                "Background task %s's owed outcome could not be delivered; still owed.", outcome.handle, exc_info=True
            )
            owe(outcome.conversation_id, outcome)


class BackgroundRefused(Exception):
    """A worker was started while a reload or restart is pending, or during shutdown: a drain must not gain
    new work while it waits."""


class BackgroundWorkers:
    """Every live background worker, by handle. Handles are ``bg-1``, ``bg-2``, ... per instance."""

    def __init__(
        self,
        *,
        deliver: Callable[[BackgroundOutcome], None],
        pending: Callable[[], bool],
        merge_record: Callable[[str, int, list[dict], dict[str, list[dict]]], None],
        owe: Callable[[str, BackgroundOutcome], None],
    ) -> None:
        self._deliver = deliver
        self._pending = pending
        # Saves a finished worker's events and approval decisions under its spawning turn once that turn has
        # recorded (``ConversationBook.merge_worker_record``).
        self._merge_record = merge_record
        # Keeps an outcome whose delivery raised, so a failing channel cannot lose it (invariant 14).
        self._owe = owe
        self._workers: dict[str, BackgroundWorker] = {}
        self._numbers = itertools.count(1)
        self._closing = False

    def start(
        self,
        conversation_id: str,
        label: str,
        task: str,
        request: str,
        run: Callable[[str], Awaitable[str]],
    ) -> str:
        """Start ``run(handle)`` as a worker and return its handle; see the module docstring for its context."""
        if self._closing:
            raise BackgroundRefused("Kokua is shutting down.")
        if self._pending():
            raise BackgroundRefused("A reload or restart is pending.")
        handle = f"bg-{next(self._numbers)}"
        spawns = current_turn_spawns.get()
        worker_events: list[dict] = []
        worker_approvals = ApprovalLog()
        context = contextvars.copy_context()
        context.run(_isolate, worker_events, worker_approvals, request)
        task_handle = asyncio.create_task(_work(handle, run), name=f"background {handle}", context=context)
        self._workers[handle] = BackgroundWorker(
            handle=handle,
            conversation_id=conversation_id,
            label=label,
            task=task,
            started=time.monotonic(),
            task_handle=task_handle,
            events=worker_events,
            approvals=worker_approvals,
            spawns=spawns,
        )
        task_handle.add_done_callback(functools.partial(self._finish, handle, request), context=context)
        return handle

    def running(self, conversation_id: str) -> list[BackgroundWorker]:
        return [worker for worker in self._workers.values() if worker.conversation_id == conversation_id]

    def live_conversations(self) -> list[str]:
        """Every conversation with a worker running, once each, oldest worker first: what a reload or restart
        says it is waiting on, beside the turns in flight."""
        return list(dict.fromkeys(worker.conversation_id for worker in self._workers.values()))

    def stop(self, handle: str, conversation_id: Optional[str] = None) -> bool:
        """Cancel a worker, which delivers a "stopped" outcome, unless its run swallows the cancellation, in
        which case it delivers what the run returns. False when it is unknown, finished, or already stopping, or
        when ``conversation_id`` is given and the worker belongs to another conversation."""
        worker = self._workers.get(handle)
        if worker is None or worker.task_handle.done() or worker.task_handle.cancelling():
            return False
        if conversation_id is not None and worker.conversation_id != conversation_id:
            return False
        return worker.task_handle.cancel()

    def with_running_cards(self, conversation_id: str, metadata: dict) -> dict:
        """``metadata`` with the cards of ``conversation_id``'s running workers added, for a history frame.

        A running worker's events live only in its own list until it finishes, so a repaint (a switch back, a
        reload) would otherwise draw nothing of its card, and with the card its Stop. Each is added under its
        spawning turn's stored index, where it will land when it finishes. A worker whose spawning turn has not
        recorded yet adds nothing: that turn's catch-up record already holds the card's frames. A copy, so the
        stored record is never touched.
        """
        running = [w for w in self.running(conversation_id) if w.spawns is not None and w.spawns.user_index >= 0]
        if not running:
            return metadata
        subagent = {key: list(events) for key, events in (metadata.get("subagent") or {}).items()}
        for worker in running:
            subagent.setdefault(str(worker.spawns.user_index), []).extend(worker.events)
        return {**metadata, "subagent": subagent}

    def stop_all(self) -> int:
        """Stop every worker and return how many were stopped: ``/stop`` while a lifecycle request is
        pending, so a front end with no per-worker control is never left waiting on the drain."""
        return sum(self.stop(handle) for handle in list(self._workers))

    def cancel_conversation(self, conversation_id: str) -> None:
        """Cancel a deleted conversation's workers and deliver nothing, since there is nowhere to deliver to."""
        for worker in self.running(conversation_id):
            worker.discard = True
            worker.task_handle.cancel()

    async def wait_idle(self) -> None:
        """Return once no worker is running. Loops because each ``wait`` sees only the workers of its moment."""
        while self._workers:
            await asyncio.wait([worker.task_handle for worker in self._workers.values()])

    async def shutdown(self) -> None:
        """Refuse new starts, then cancel every worker and wait for each to deliver its "stopped" outcome."""
        self._closing = True
        for worker in self._workers.values():
            worker.task_handle.cancel()
        await self.wait_idle()

    def _finish(self, handle: str, request: str, task_handle: asyncio.Task) -> None:
        """Drop the worker from the registry, hand its events and decisions to its turn, and deliver its outcome.

        Removed before delivery, so ``deliver`` sees a registry that no longer counts this worker. A discarded
        worker hands off nothing either: its conversation is being deleted. ``deliver`` runs in an empty
        context, because this callback runs in the worker's, and a turn it schedules would otherwise inherit
        the worker's review context, events list, and streaming conversation. Neither a run escaping ``_work``
        nor a ``deliver`` that raises costs the user the outcome: the first is delivered as a failure, the
        second owed.
        """
        worker = self._workers.pop(handle)
        if worker.discard:
            return
        spawns = worker.spawns
        if spawns is not None and not spawns.recorded:
            spawns.events.extend(worker.events)
            spawns.approvals.extend(worker.approvals.decisions)
        elif spawns is not None and spawns.user_index >= 0:
            try:
                self._merge_record(worker.conversation_id, spawns.user_index, worker.events, worker.approvals.decisions)
            except Exception:
                logger.exception("Background task %s's sub-agent events could not be saved.", handle)
        try:
            outcome, body = ("stopped", "") if task_handle.cancelled() else task_handle.result()
        except BaseException as exc:  # only what `_work` does not catch reaches here: still an outcome
            logger.error("Background task %s ended abnormally.", handle, exc_info=exc)
            outcome, body = "failed", describe_error(exc)
        delivered = BackgroundOutcome(worker.conversation_id, handle, worker.label, outcome, body, request)
        try:
            contextvars.Context().run(self._deliver, delivered)
        except Exception:
            logger.exception("Background task %s's outcome could not be delivered; it is owed instead.", handle)
            try:
                self._owe(worker.conversation_id, delivered)
            except Exception:
                logger.exception("Background task %s's outcome could not be kept for later.", handle)


def _isolate(worker_events: list[dict], worker_approvals: ApprovalLog, request: str) -> None:
    """Give a worker's context its own per-turn state; the module docstring says why each one."""
    subagent_events.set(worker_events)
    current_review_context.set(ReviewContext(request=request))
    current_approval_log.set(worker_approvals)
    current_metrics.set(None)
    current_requests.set(None)
    current_artifacts.set(None)
    current_bus.set(None)
    current_turn_spawns.set(None)


async def _work(handle: str, run: Callable[[str], Awaitable[str]]) -> tuple[Outcome, str]:
    """Run the worker, turning a failure into an outcome so it never escapes the task. A cancellation
    propagates, leaving the task cancelled, which ``_finish`` reads as "stopped"."""
    try:
        return "answer", await run(handle)
    except Exception as exc:
        logger.warning("Background task %s failed.", handle, exc_info=True)
        return "failed", describe_error(exc)
