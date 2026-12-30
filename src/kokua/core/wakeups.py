"""Wake-ups: how a conversation waits for something and then carries on by itself.

An agent waits by ending its turn and being started again, not by holding a turn open. A ``sleep`` tool would
be simpler to write and worse to live with: a sleeping turn keeps its gate hold, so a settings save or a
reload waits behind it, and on the terminal a scheduled task runs in the same conversation, so it could not
start until the turn waiting for it had ended. A pending wake-up holds nothing. It is a record in the
conversation's metadata, and a short job on the scheduler that looks at the clock.

A wake-up waits for one of two things. A *timer* carries a note the model wrote to itself, and is how it checks
on work Kokua cannot see end (a coding agent, a deploy): the woken turn looks, and sets another if it is not
done. A *task* wake-up waits for a scheduled task's run, whose end Kokua does see, so nothing is guessed.

Either becomes a ``BackgroundOutcome`` when it is ready and is delivered as a background sub-agent's result is
(invariant 14 in ``core/turns.py``), but always as a turn of its own.

- **The record is the truth and the job is a hint.** Every job re-reads its record before delivering, so a cancelled wake-up or a
  deleted conversation needs no job found and stopped, and ``restore`` can arm everything again after a restart.
- **The clock decides, not the sleep.** ``asyncio.sleep`` can pause while the computer is suspended, so a job
  sleeps at most ``MAX_SLEEP_SECONDS`` before checking the time again.
- **One that is ready while no turn may start stays pending.** While a reload is pending, a worker's result is owed
  instead, but an owed result waits for its conversation to be opened, and a wake-up is meant to run without anyone
  looking. It waits out a turn running in its conversation too. Read by that turn, the check would be judged against
  whatever that turn was asked, and lost if it failed; on the terminal it may even be a scheduled task's run, with
  nobody there to approve the check.
- **The limit is what ends a loop.** A woken turn may set the next wake-up, so nothing else stops a model that
  checks forever. It counts per conversation since the user last typed, so a turn setting two at once spends
  two and cannot multiply.

Everything here but the job itself is synchronous, so no store write can interleave with a turn saving the same
conversation.
"""

from __future__ import annotations

import contextvars
import functools
import logging
import secrets
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Callable, Optional, get_args

from kokua.core.background import BackgroundOutcome, Outcome, Source

if TYPE_CHECKING:
    from kokua.core.conversations import ConversationBook

logger = logging.getLogger(__name__)

MIN_MINUTES, MAX_MINUTES = 1, 24 * 60
WAKE_UP_LIMIT = 20
MAX_SLEEP_SECONDS = 60.0
HELD_RETRY_SECONDS = 5.0
LATE_AFTER = timedelta(minutes=2)
LABEL_CHARS = 80


class WakeUpRefused(Exception):
    """A wake-up could not be set. One base so a caller can catch the family."""


class WakeUpLimitReached(WakeUpRefused):
    """The conversation has had ``WAKE_UP_LIMIT`` wake-ups since its user last typed."""


class WakeUpDelayInvalid(WakeUpRefused):
    """The delay is outside ``MIN_MINUTES`` to ``MAX_MINUTES``."""


@dataclass(frozen=True)
class WakeUp:
    """One pending wait. ``due`` and ``outcome`` are None only for a task run that has not ended; a timer's
    outcome is ``"due"`` from the start, since reaching its time is the only way it ends. ``request`` is the user's
    request in the turn that set it, which the woken turn judges gated calls against. ``position`` is how many messages
    the conversation had stored when it was set, which is where the turn that set it begins."""

    handle: str
    conversation_id: str
    source: Source
    label: str
    request: str
    due: Optional[datetime]
    outcome: Optional[Outcome]
    body: str
    position: int

    def to_record(self) -> dict:
        record = asdict(self)
        del record["conversation_id"]  # the record is stored inside that conversation
        record["due"] = self.due.isoformat() if self.due is not None else None
        return record

    @classmethod
    def from_record(cls, conversation_id: str, record: dict) -> "WakeUp":
        """Raises ``ValueError`` for a record no wake-up wrote (a hand edit): one bad field would otherwise surface
        later, inside a scheduler job or a turn."""
        try:
            due = datetime.fromisoformat(record["due"]) if record["due"] is not None else None
            wake = cls(**{**record, "conversation_id": conversation_id, "due": due})
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"not a wake-up record: {record!r}") from exc
        texts = (wake.handle, wake.label, wake.request, wake.body)
        if (
            not all(isinstance(text, str) for text in texts)
            or wake.source not in ("timer", "task")
            or not isinstance(wake.position, int)
            or wake.outcome not in (None, *get_args(Outcome))
            or (wake.outcome is None) != (due is None)
            or (wake.outcome == "due") != (wake.source == "timer")
            or (due is not None and due.tzinfo is None)
        ):
            raise ValueError(f"not a wake-up record: {record!r}")
        return wake


class WakeUps:
    """Every conversation's pending wake-ups.

    ``held`` says whether a wake-up may not reach the conversation it is given right now: a reload or restart is
    pending, Kokua is closing, or a turn is running in that conversation. ``now`` returns a timezone-aware time.
    """

    def __init__(
        self,
        book: "ConversationBook",
        scheduler: object,
        *,
        deliver: Callable[[BackgroundOutcome], None],
        held: Callable[[str], bool],
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ) -> None:
        self._book = book
        self._scheduler = scheduler
        self._deliver = deliver
        self._held = held
        self._now = now

    def set_timer(self, conversation_id: str, minutes: float, note: str, request: str) -> WakeUp:
        """Wake ``conversation_id`` in ``minutes`` with ``note``. Raises :class:`WakeUpRefused`."""
        if not MIN_MINUTES <= minutes <= MAX_MINUTES:  # false for NaN too
            raise WakeUpDelayInvalid(minutes)
        label = note.strip().split("\n", 1)[0][:LABEL_CHARS]
        due = self._now() + timedelta(minutes=minutes)
        wake = self._add(conversation_id, "timer", label, request, due=due, outcome="due", body=note)
        self._arm(wake)
        return wake

    def expect_task(self, conversation_id: str, task_name: str, request: str) -> WakeUp:
        """Wake ``conversation_id`` once :meth:`task_finished` is called with what this returns. Raises
        :class:`WakeUpLimitReached`."""
        return self._add(conversation_id, "task", task_name, request, due=None, outcome=None, body="")

    def task_finished(self, wake: WakeUp, outcome: Outcome, body: str) -> None:
        """Record how the run ended, then deliver it. Recorded first, so a result arriving while a restart is
        pending is delivered after it. Does nothing for a wake-up cancelled meanwhile."""
        finished = replace(wake, due=self._now(), outcome=outcome, body=body)
        if self._replace(wake.conversation_id, wake.handle, finished):
            self._arm(finished)

    def pending(self, conversation_id: str) -> list[WakeUp]:
        wakes = []
        for record in self._book.wake_ups(conversation_id)["pending"]:
            try:
                wakes.append(WakeUp.from_record(conversation_id, record))
            except ValueError:
                continue  # dropped, with a warning, by the next `restore`
        return wakes

    def cancel(self, conversation_id: str, handle: str) -> bool:
        """Cancel one, returning False when the conversation has no such wake-up pending."""
        if not self._replace(conversation_id, handle, None):
            return False
        self._scheduler.cancel(_job_name(handle))
        return True

    def cancel_all(self, conversation_id: str) -> int:
        """Cancel every one a conversation has pending and return how many there were."""
        return sum(self.cancel(conversation_id, wake.handle) for wake in self.pending(conversation_id))

    def cancel_from(self, conversation_id: str, message_index: int) -> int:
        """Cancel those set by the turn opening at ``message_index`` or a later one, for a cut that removes them.
        One an earlier turn set stays: the transcript still says it is coming."""
        # A first turn is set with nothing stored and opens at index 1, behind the system message saved with it.
        cut = [wake for wake in self.pending(conversation_id) if max(wake.position, 1) >= message_index]
        return sum(self.cancel(conversation_id, wake.handle) for wake in cut)

    def user_typed(self, conversation_id: str) -> None:
        """Start the limit over: someone is here. Those still pending stay counted."""
        state = self._book.wake_ups(conversation_id)
        if state["used"] != len(state["pending"]):
            state["used"] = len(state["pending"])
            self._book.save_wake_ups(conversation_id, state)

    def restore(self) -> None:
        """Arm what an earlier run of Kokua left pending. A task run it was waiting for ended with that process,
        so it is reported as stopped. A record that cannot be read is dropped."""
        for conversation_id in self._book.conversations_with_wake_ups():
            state = self._book.wake_ups(conversation_id)
            wakes = []
            for record in state["pending"]:
                try:
                    wake = WakeUp.from_record(conversation_id, record)
                except ValueError:
                    logger.warning("Dropped an unreadable wake-up in conversation %s.", conversation_id, exc_info=True)
                    continue
                if wake.outcome is None:
                    body = "Kokua stopped before the run ended."
                    wake = replace(wake, due=self._now(), outcome="stopped", body=body)
                wakes.append(wake)
            state["pending"] = [wake.to_record() for wake in wakes]
            self._book.save_wake_ups(conversation_id, state)
            for wake in wakes:
                self._arm(wake)

    def _add(self, conversation_id: str, source: Source, label: str, request: str, **fields) -> WakeUp:
        state = self._book.wake_ups(conversation_id)
        if state["used"] >= WAKE_UP_LIMIT:
            raise WakeUpLimitReached(conversation_id)
        # Random rather than numbered, so one kept across a restart cannot share a new one's handle.
        handle = f"wake-{secrets.token_hex(3)}"
        position = len(self._book.get(conversation_id).messages)
        wake = WakeUp(handle, conversation_id, source, label, request, position=position, **fields)
        state["used"] += 1
        state["pending"].append(wake.to_record())
        self._book.save_wake_ups(conversation_id, state)
        return wake

    def _replace(self, conversation_id: str, handle: str, wake: Optional[WakeUp]) -> bool:
        """Swap the stored record for ``wake``, or remove it for None. False when it is no longer stored."""
        state = self._book.wake_ups(conversation_id)
        for position, record in enumerate(state["pending"]):
            if isinstance(record, dict) and record.get("handle") == handle:
                state["pending"][position : position + 1] = [] if wake is None else [wake.to_record()]
                self._book.save_wake_ups(conversation_id, state)
                return True
        return False

    def _arm(self, wake: WakeUp, delay: Optional[float] = None) -> None:
        """Schedule the next look at ``wake``, from an empty context: the job's task would otherwise carry the
        setting turn's review context and the rest into an unrelated later turn (as ``TaskService._schedule``)."""
        if delay is None:
            delay = min(max((wake.due - self._now()).total_seconds(), 0), MAX_SLEEP_SECONDS)
        job = functools.partial(self._look, wake)
        contextvars.Context().run(self._scheduler.at, delay, job, name=_job_name(wake.handle))

    async def _look(self, wake: WakeUp) -> None:
        """Deliver ``wake`` if it is time, or arm another look. Never cancels its own job name, which would cancel
        the task this runs in. The store is read last, since a read parses the whole session file."""
        conversation_id, handle = wake.conversation_id, wake.handle
        if wake.due > self._now():
            self._arm(wake)
            return
        if self._held(conversation_id):
            self._arm(wake, HELD_RETRY_SECONDS)
            return
        # Removed before delivery, so a failure part way can lose a retry but never run the same one twice.
        if not self._replace(conversation_id, handle, None):
            return
        outcome = BackgroundOutcome(
            conversation_id, handle, wake.label, wake.outcome, self._body(wake), wake.request, source=wake.source
        )
        try:
            self._deliver(outcome)
        except Exception:
            logger.exception("Wake-up %s could not be delivered; it is owed instead.", handle)
            self._book.owe_background(conversation_id, outcome)

    def _body(self, wake: WakeUp) -> str:
        """The body, saying so when a timer is late: the model planned around the time it asked for."""
        now = self._now()
        if wake.source != "timer" or now - wake.due < LATE_AFTER:
            return wake.body
        due = wake.due.astimezone(now.tzinfo)
        shape = "%H:%M" if due.date() == now.date() else "%Y-%m-%d %H:%M"
        return f"{wake.body}\n\n(This was due at {due:{shape}} and is running late, at {now:{shape}}.)"


def _job_name(handle: str) -> str:
    return f"wake-up:{handle}"
