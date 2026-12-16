"""A durable record of each scheduled task's previous runs.

History is its own file rather than a query over conversations because retention prunes the
conversations a task opens, and the CLI fallback opens none to stamp. A run is recorded only when it
ends: a crash mid-run leaves no entry, so the next run re-covers the ground instead of a half-finished
run being mistaken for a completed one.

Every mutator holds one module lock across its whole read, modify, write cycle: ``os.replace`` makes a
write atomic but not the cycle, so two finishing runs could otherwise lose an update. Callers are on the
event loop today, but nothing enforces that.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import tempfile
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

RUNS_KEPT = 20

_lock = threading.Lock()

# The name of the task whose firing the current context belongs to, so a tool can find its own task
# without the model naming it.
current_task: ContextVar[Optional[str]] = ContextVar("current_task", default=None)


class RunOutcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class FiringResult:
    """What ``TaskService.fire`` reports back: how the firing ended, and where."""

    outcome: RunOutcome
    conversation_id: Optional[str]
    finished_at: datetime


@dataclass(frozen=True)
class TaskRun:
    started_at: datetime
    finished_at: datetime
    outcome: RunOutcome
    manual: bool
    conversation_id: Optional[str]


def _to_json(run: TaskRun) -> dict:
    return {
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat(),
        "outcome": run.outcome.value,
        "manual": run.manual,
        "conversation_id": run.conversation_id,
    }


def _aware(text: str) -> datetime:
    """Parse a stored time, refusing one without an offset: runs are sorted against each other, and a naive
    time cannot be compared with an aware one, so a hand-edited entry would otherwise raise mid-sort."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"time without a UTC offset: {text!r}")
    return moment


def _from_json(entry: dict) -> TaskRun:
    return TaskRun(
        started_at=_aware(entry["started_at"]),
        finished_at=_aware(entry["finished_at"]),
        outcome=RunOutcome(entry["outcome"]),
        manual=bool(entry["manual"]),
        conversation_id=entry["conversation_id"],
    )


def _read(path: Path) -> dict[str, list]:
    """The raw file, or ``{}`` when it is missing or unreadable (a bad file is logged, not raised)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable task run history %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("Ignoring task run history %s: expected a JSON object", path)
        return {}
    return data


def _write(path: Path, data: dict[str, list]) -> None:
    """Write through a temp file in the same directory so a crash never leaves a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _locked(mutator):
    @functools.wraps(mutator)
    def wrapper(*args, **kwargs):
        with _lock:
            return mutator(*args, **kwargs)

    return wrapper


def load_runs(path: Path, name: str) -> list[TaskRun]:
    """A task's recorded runs, newest start first: at most ``RUNS_KEPT``, and none if its entry is malformed."""
    entries = _read(path).get(name, [])
    try:
        runs = [_from_json(entry) for entry in entries]
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("Ignoring malformed run history for task %r in %s: %s", name, path, exc)
        return []
    return sorted(runs, key=lambda run: run.started_at, reverse=True)


@_locked
def append_run(path: Path, name: str, run: TaskRun) -> None:
    """Record a run, keeping the task's newest ``RUNS_KEPT`` by start time. A malformed entry is replaced."""
    data = _read(path)
    runs = load_runs(path, name) if name in data else []
    runs.append(run)
    runs.sort(key=lambda each: each.started_at, reverse=True)
    data[name] = [_to_json(each) for each in runs[:RUNS_KEPT]]
    _write(path, data)


@_locked
def rename_runs(path: Path, old: str, new: str) -> None:
    data = _read(path)
    if old not in data:
        return
    data[new] = data.pop(old)
    _write(path, data)


@_locked
def remove_runs(path: Path, name: str) -> None:
    data = _read(path)
    if data.pop(name, None) is None:
        return
    _write(path, data)


@_locked
def retain_runs(path: Path, names: set[str]) -> None:
    data = _read(path)
    kept = {name: runs for name, runs in data.items() if name in names}
    if kept.keys() == data.keys():
        return
    _write(path, kept)
