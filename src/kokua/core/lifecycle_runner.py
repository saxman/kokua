"""Carrying out a reload or restart: hold the request, drain every turn, check config.toml again, then end.

`Assistant` owns one `LifecycleRunner`. While a request is pending (:attr:`LifecycleRunner.pending`), nothing
starts a new turn: the serve loop refuses messages, the front-end operations that take the turn gate raise
``LifecyclePending`` (:meth:`LifecycleRunner.refuse_while_pending`), and a scheduled firing is skipped. That is
invariant 11 in ``core/turns.py``; read it before changing anything here. ``core/lifecycle.py`` holds the
side-effect-free check and the records this module passes around, and ``core/lifecycle_commands.py`` holds the
words.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Callable, Literal, Optional

from kokua.core import lifecycle_commands
from kokua.core.lifecycle import (
    Action,
    AlreadyPending,
    Answer,
    ChangeReport,
    LifecycleHost,
    LifecyclePending,
    Prepared,
    Refused,
    Request,
    Scheduled,
    Unsupported,
    consume_note,
)

if TYPE_CHECKING:
    from pathlib import Path

    from kokua.channels.ui import ChannelUI
    from kokua.core.background import BackgroundWorkers
    from kokua.core.conversations import ConversationBook
    from kokua.core.turn_gate import TurnGate
    from kokua.core.turn_registry import TurnTracker

logger = logging.getLogger(__name__)

# One card for every report, so an outcome replaces the "scheduled" card it answers.
ALERT_GROUP = "lifecycle"


class LifecycleRunner:
    """Holds the pending reload or restart and the task waiting for the turns in flight to drain.

    ``host`` is the front end's seam; without one, both actions are unsupported. ``check`` answers "would
    config.toml as it is now load?" (``lifecycle.prepare`` bound to what the process started with).
    ``stop_serving`` ends the serve loop once the drain succeeds, so ``Assistant.run`` returns through its
    usual teardown and the front end carries the request out. ``background`` is waited on separately
    (``wait_idle``): a worker holds no gate reader, so the exclusive hold alone would not wait for it.
    """

    def __init__(
        self,
        *,
        host: Optional[LifecycleHost],
        check: Optional[Callable[[], Prepared]],
        gate: TurnGate,
        book: ConversationBook,
        ui: ChannelUI,
        tracker: TurnTracker,
        note_path: Path,
        stop_serving: Callable[[], None],
        background: BackgroundWorkers,
    ):
        self._host = host
        self._check = check
        self._gate = gate
        self._book = book
        self._ui = ui
        self._tracker = tracker
        self._note_path = note_path
        self._stop_serving = stop_serving
        self._background = background
        self._pending: Optional[Request] = None
        self._carry_out_task: Optional[asyncio.Task] = None
        self._ending = False

    @property
    def pending(self) -> Optional[Request]:
        """The request waiting for the turns in flight to drain, or None."""
        return self._pending

    @property
    def ending(self) -> bool:
        """Whether the drain has finished and the assistant is tearing down for it.

        Set before the serve loop is cancelled and never cleared, so it covers the whole teardown. A front
        end handing work in on a path of its own (the web page's controls) reads it to stop doing so.
        """
        return self._ending

    def refuse_while_pending(self) -> None:
        """Raise ``LifecyclePending`` while a request waits; the front-end operations' shared guard.

        Each caller takes the turn gate, which writer preference queues behind the drain. The web front end
        awaits these on the task reading its socket, so a queued one would leave an approval reply unread,
        and a drain waiting on a turn that waits on that approval would never finish (invariant 11).
        """
        if self._pending is not None:
            raise LifecyclePending(self._pending.action)

    async def request(
        self,
        action: Action,
        *,
        source: Literal["tool", "command"],
        conversation_id: Optional[str],
        force: bool = False,
    ) -> Answer:
        """Schedule a reload or restart for once every turn in flight has finished, and return at once.

        Returning at once is what lets the lifecycle tool call this from inside its own turn: the drain is
        taken by :meth:`_carry_out` on a task outside every turn (invariants 1 and 11).

        config.toml is checked now (unless ``force``), so a broken file is refused while the asker can be
        told why, and again after the drain, since the file can change meanwhile. No ``await`` comes between
        the pending check and setting ``_pending``, so two requests cannot both pass it.
        ``Scheduled.waiting`` leaves out the asking conversation only when ``source`` is ``"tool"``, and only for its
        turn: a background worker running there is waited on like any other.
        """
        if self._host is None or action not in self._host.supports:
            return Unsupported(action)
        if self._pending is not None:
            return AlreadyPending(self._pending.action)
        report = ChangeReport(computed=False)
        if not force:
            prepared = self._check()
            if prepared.errors:
                return Refused(prepared.errors)
            report = prepared.report
        request = Request(action=action, source=source, conversation_id=conversation_id, force=force, report=report)
        self._host.hold(request)
        self._pending = request
        self._carry_out_task = asyncio.create_task(self._carry_out(request))
        # A tool's own turn is waited on by design, so naming it says nothing. A typed command names every
        # conversation with a turn in flight, the one in view included, and both name every one with a worker.
        turns = [cid for cid in self._tracker.live_conversations() if source != "tool" or cid != conversation_id]
        waiting = tuple(dict.fromkeys([*turns, *self._background.live_conversations()]))
        return Scheduled(report=report, waiting=waiting)

    def withdraw(self) -> bool:
        """Call off the pending request and let turns start again. Returns whether one was called off.

        ``False`` once the drain has finished, as well as when nothing is pending: by then the serve loop
        is ending and the front end is about to carry the request out.
        """
        if self._pending is None or self._ending:
            return False
        # Waiting on the gate, so cancelling it withdraws the writer and lets queued turns through.
        self._carry_out_task.cancel()
        self._pending = None
        self._host.withdraw()
        return True

    async def run_command(self, word: str, argument: str, *, conversation_id: str) -> None:
        """Run `/reload`, `/restart`, or either one's `cancel`, and report the outcome on the channel.

        Always available, whatever the entry agent declares. The request names ``conversation_id`` (the
        viewed one), so a restart's outcome lands where the user typed it.
        """
        parsed = lifecycle_commands.parse(word, argument)
        if parsed is None:
            await self._ui.send(lifecycle_commands.USAGE)
            return
        action, mode = parsed
        if mode == "cancel":
            pending = self._pending
            if self.withdraw():
                await self._report(lifecycle_commands.called_off(pending.action))
            else:
                await self._report(lifecycle_commands.nothing_to_cancel(action))
            return
        answer = await self.request(action, source="command", conversation_id=conversation_id, force=mode == "force")
        if isinstance(answer, Scheduled):
            await self._report(lifecycle_commands.scheduled(action, answer, force=mode == "force"))
        else:
            await self._report(lifecycle_commands.describe(answer))

    async def _report(self, text: str, *, conversation_id: str | None = None) -> None:
        """Raise what became of a request as an alert, one card that each later report replaces.

        An alert and not a line in the transcript, because it is about the assistant and not the conversation,
        and because a reload repaints the transcript it would have been written in.
        """
        await self._ui.alert(text, conversation_id=conversation_id, group=ALERT_GROUP)

    async def _carry_out(self, request: Request) -> None:
        """Wait for every turn to finish, check config.toml again, then end the serve loop or stand down.

        The exclusive hold is the wait, granted once every turn (the asking one included) has saved; writer
        preference keeps a queued firing from starting meanwhile.

        On success the serve loop is ended (``stop_serving``). The hold is kept until the assistant's teardown
        cancels this task (:meth:`end_carry_out`), so nothing queued on the gate reaches an assistant being
        torn down.

        On failure the assistant keeps its current config and reports the check's errors here, the only
        place left to: the asker was already told the request was scheduled.
        """
        async with self._gate.exclusive():
            # Inside the hold, so no turn can start a new worker meanwhile; ``start`` refuses while pending too.
            await self._background.wait_idle()
            if request.force:
                errors: tuple[str, ...] = ()
            else:
                try:
                    errors = self._check().errors
                except Exception as error:
                    # `prepare` reports config faults rather than raising, so this is a bug; standing down keeps
                    # it from leaving every message refused for the life of the process.
                    logger.exception("The config check before a %s raised", request.action)
                    errors = (str(error) or type(error).__name__,)
            if not errors:
                self._ending = True
                self._stop_serving()
                await asyncio.Event().wait()  # never set: the assistant's teardown cancels this task
            # Only a failed check reaches here.
            self._pending = None
            try:
                self._host.withdraw()
            except Exception:
                logger.warning("The front end could not withdraw a failed %s.", request.action, exc_info=True)
            text = lifecycle_commands.failure_text(errors)
            if request.conversation_id is not None:
                try:
                    self._book.record_lifecycle(request.conversation_id, text)
                except Exception:
                    logger.warning("Could not record a failed %s.", request.action, exc_info=True)
        logger.warning("A %s was called off, config.toml no longer loads: %s", request.action, text)
        try:
            await self._report(text, conversation_id=request.conversation_id)
        except Exception:
            logger.warning("Could not raise the failed-%s notice.", request.action, exc_info=True)

    async def end_carry_out(self) -> None:
        """Cancel the carry-out task, whether it holds the gate or is still waiting for it, and let it settle.

        Still waiting means the channel closed during the drain (a web page disconnecting); the front end
        still holds the request and carries it out after teardown. A no-op once the task has ended, so
        ``Assistant.run``'s teardown calls it at both points it needs.
        """
        task = self._carry_out_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def deliver_note(self, *, active_id: str) -> None:
        """Tell the user, once, about the reload or restart that built this assistant.

        Called last in ``Assistant.start``, once nothing left can fail, so an assistant whose start fails does
        not consume a note saying the new config loaded (a front end falling back to the old config reports
        that itself).

        The note is recorded in the asking conversation, for its export, and raised as an alert even when that
        conversation is gone. The alert links to the asker unless that is the conversation the new assistant
        opened on (``active_id``), where the link would lead nowhere.
        """
        note = consume_note(self._note_path)
        if note is None:
            return
        exists = note.conversation_id is not None and self._book.exists(note.conversation_id)
        if exists:
            # Display-only: a store error here must not fail `start()` after everything else succeeded.
            try:
                self._book.record_lifecycle(note.conversation_id, note.text)
            except Exception:
                logger.warning("Could not record the lifecycle note.", exc_info=True)
        elif note.conversation_id is not None:
            logger.info("The conversation %s a lifecycle note was for is gone; sending it only.", note.conversation_id)
        try:
            linked = exists and note.conversation_id != active_id
            await self._report(note.text, conversation_id=note.conversation_id if linked else None)
        except Exception:
            logger.warning("Could not send the lifecycle note.", exc_info=True)
