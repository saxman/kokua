"""What the approval gate decided about each gated call of a turn, kept under the call's id.

A live prompt or card says what happened only to whoever was looking, and a gated call that waited
off screen may be decided by a reviewer, a stopped turn, or the user long after it was asked. The log
is what lets a replay say it beside the call afterwards: ``HumanGate.approve`` records each decision
here, and ``TurnRunner`` persists the log into the turn's session metadata under ``approvals``.

Keyed by the tool call id AIMU sets while it asks the gate (``aimu.tools.approval.current_tool_call_id``),
because that id is what the stored call, its result, and a worker's tool row inside a spawn card
already carry. A call can be decided more than once (a reviewer escalates, then the user answers), so
each id maps to its events in order. The arguments are not stored: the transcript holds them beside
the call already, and replay reads them from there.

Per turn and reached through a ContextVar, for the reason ``current_artifacts`` is
(``core/artifacts.py``): turns on different conversations run concurrently, and a spawned worker's
task copies the context, so a worker's gated calls land in the log of the turn that spawned it. A
background worker, which outlives that turn, keeps a log of its own and hands it back when it finishes
(``core/background.py``).
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)


def timestamp() -> str:
    """Now, in the ISO form the web page's timestamp captions parse (the form persisted messages use).

    The same form ``channels/web.py`` stamps its frames with, written here rather than imported from
    there because the core does not import channels.
    """
    return datetime.now().isoformat()


class ApprovalLog:
    """One turn's approval decisions: each gated call's id, mapped to what was decided about it, in order."""

    def __init__(self) -> None:
        self.decisions: dict[str, list[dict]] = {}

    def record(
        self,
        call_id: Optional[str],
        *,
        by: str,
        outcome: str,
        agent: str,
        tool: str,
        model: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> Optional[dict]:
        """Record one decision and return the stored event, or None when there is no call to file it under.

        ``by`` is who decided (``"user"``, ``"reviewer"``, ``"unattended"``, ``"stopped"``) and ``outcome``
        what (``"allowed"``, ``"denied"``, ``"escalated"``). ``tool`` is the ``toolset.tool`` label the
        prompt showed. ``model`` and ``reason`` are a reviewer's, and stay out of the event otherwise.

        A ``call_id`` of None means an AIMU path asked the gate without setting the id. That decision
        still stands; only its record is dropped, because one that can attach to no call would replay
        as a decision about nothing in particular. The warning is what says a path is missing the id.
        """
        if call_id is None:
            logger.warning(
                "An approval decision about %s had no tool call id to record it under, so replay will not show it.",
                tool,
            )
            return None
        event = {"by": by, "outcome": outcome, "agent": agent, "tool": tool}
        if model is not None:
            event["model"] = model
        if reason is not None:
            event["reason"] = reason
        event["ts"] = timestamp()
        self.decisions.setdefault(call_id, []).append(event)
        return event

    def extend(self, decisions: dict[str, list[dict]]) -> None:
        """Add another log's decisions after this one's, each call's in order: a background worker's, handed back."""
        for call_id, events in decisions.items():
            self.decisions.setdefault(call_id, []).extend(events)


# The running turn's log, set by TurnRunner for the turn's duration and None outside one.
current_approval_log: ContextVar[Optional[ApprovalLog]] = ContextVar("current_approval_log", default=None)
