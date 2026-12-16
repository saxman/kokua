"""Durable scheduled tasks: recurrence math and the task lifecycle over the tables in config.toml.

The agent tools that drive this live in ``kokua.toolsets.scheduling``; nothing here formats a sentence.
"""

from .history import (
    RUNS_KEPT,
    FiringResult,
    RunOutcome,
    TaskRun,
    append_run,
    current_task,
    load_runs,
    remove_runs,
    rename_runs,
    retain_runs,
)
from .recurrence import WEEKDAYS, next_fire
from .tasks import (
    DuplicateName,
    EnabledResult,
    FiringContext,
    InvalidRetention,
    RunRefused,
    ScheduleInvalid,
    SchedulePast,
    StopResult,
    TaskError,
    TaskNotFound,
    TaskService,
)

__all__ = [
    "RUNS_KEPT",
    "FiringResult",
    "RunOutcome",
    "TaskRun",
    "append_run",
    "current_task",
    "load_runs",
    "remove_runs",
    "rename_runs",
    "retain_runs",
    "next_fire",
    "WEEKDAYS",
    "TaskService",
    "EnabledResult",
    "FiringContext",
    "StopResult",
    "TaskError",
    "TaskNotFound",
    "ScheduleInvalid",
    "SchedulePast",
    "DuplicateName",
    "InvalidRetention",
    "RunRefused",
]
