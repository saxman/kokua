"""What ``/reload`` and ``/restart`` accept and print, and every sentence a reload or restart reports.

The commands are dispatched in ``Assistant._serve_channel``, above the pending-answer check and beside
``/stop``, for the reason the conversation commands are (``core/conversation_commands.py``): a request
must still be reachable while one is pending, since ``/reload cancel`` is how a user calls it off. They
are always available and depend on no declared toolset, because a terminal user whose assistant holds no
``lifecycle`` toolset still needs a way to pick up a config edit.

The wording lives here and not in ``core/lifecycle.py``, which returns records. The same texts reach a
user three ways (the reply to a typed command, a note the next assistant delivers, and the alert a failed
carry-out raises), so one module owning them keeps the three from drifting apart.
"""

from __future__ import annotations

from typing import Literal

from kokua.core.conversation_commands import short_id
from kokua.core.lifecycle import (
    Action,
    AlreadyPending,
    Answer,
    ChangeReport,
    Refused,
    Scheduled,
    Unsupported,
)

COMMANDS = frozenset(action.value for action in Action)

Mode = Literal["go", "force", "cancel"]

USAGE = "Usage: /reload, /restart, /restart force, /reload cancel, or /restart cancel."

_FORCE_WARNING = "Forced: config.toml was not checked first, and a failed start leaves nothing running."


def parse(word: str, argument: str) -> tuple[Action, Mode] | None:
    """Read a command word and its argument, or None when the pair is not one of the five commands.

    ``force`` exists only for a restart: a reload that skips its check has no new process to fail into, so
    it would only apply a config that might not load.
    """
    if word not in COMMANDS:
        return None
    action = Action(word)
    match argument.strip().lower():
        case "":
            return action, "go"
        case "cancel":
            return action, "cancel"
        case "force" if action is Action.RESTART:
            return action, "force"
    return None


def describe_report(report: ChangeReport, *, restarted: bool = False) -> str:
    """How config.toml differs from what this process started with, one line per kind of difference.

    ``restarted`` is for the note a restart leaves, which the new process delivers after it has applied the
    process-level keys: there they are what the restart applied, not what still needs one.
    """
    if not report.computed:
        return "config.toml was not compared with what this assistant started with."
    if report.empty:
        return "config.toml has not changed since this assistant started."
    lines = []
    ordinary = [key for key in report.changed if key not in report.locked and key not in report.process_level]
    if ordinary:
        lines.append("Changed: " + ", ".join(ordinary) + ".")
    if report.locked:
        lines.append(
            "Locked (covered by locked_config_keys, so update_config did not write these): "
            + ", ".join(report.locked)
            + "."
        )
    # A flag beats the file on every start, so a restart neither needs to apply these nor applies them; the
    # flag line below is the one that is true of them.
    process_level = [key for key in report.process_level if key not in report.flag_overridden]
    if process_level and restarted:
        lines.append("Applied by the restart: " + ", ".join(process_level) + ".")
    elif process_level:
        lines.append("Needs a restart, because a reload leaves it as it was: " + ", ".join(process_level) + ".")
    if report.flag_overridden:
        lines.append(
            "A command-line flag overrides these, so the file's value does not apply: "
            + ", ".join(report.flag_overridden)
            + "."
        )
    if report.plugins_added:
        lines.append("Toolsets installed since start: " + ", ".join(report.plugins_added) + ".")
    if report.plugins_removed:
        lines.append("Toolsets no longer installed: " + ", ".join(report.plugins_removed) + ".")
    return "\n".join(lines)


def describe(answer: Answer) -> str:
    """The reply to a request, for whoever made it."""
    match answer:
        case Scheduled(report=report, waiting=waiting):
            lines = [describe_report(report)]
            if waiting:
                named = ", ".join(short_id(conversation_id) for conversation_id in waiting)
                lines.append(f"Waiting for turns or background tasks still running in: {named}. /stop ends them.")
            return "\n".join(lines)
        case Refused(errors=errors):
            return "config.toml would not load, so nothing was scheduled:\n" + "\n".join(errors)
        case Unsupported(action=action):
            return f"This front end cannot {action}, so nothing was scheduled."
        case AlreadyPending(action=action):
            return f"A {action} is already pending. /{action} cancel calls it off."
    raise TypeError(f"Not a lifecycle answer: {answer!r}")


def scheduled(action: Action, answer: Scheduled, *, force: bool) -> str:
    """The reply to a typed request that was scheduled: what happens next, then what the check found."""
    opening = f"A {action} is scheduled and runs once every turn has finished. /{action} cancel calls it off."
    parts = [opening, describe(answer)]
    if force:
        parts.append(_FORCE_WARNING)
    return "\n".join(parts)


def called_off(action: Action) -> str:
    return f"The pending {action} was called off."


def nothing_to_cancel(action: Action) -> str:
    return f"No {action} is pending."


def pending_reply(action: Action) -> str:
    """The reply to a message typed while a request is pending, which was not run."""
    return f"A {action} is pending, so that message was not run. Send it again once the {action} is done."


def skipped_firing(action: Action, task_name: str | None) -> str:
    """The alert for a scheduled task that came due while a request was pending, and so never ran."""
    named = f"The scheduled task {task_name!r}" if task_name else "A scheduled task"
    return (
        f"{named} came due while a {action} was pending, so it did not run. A recurring task runs again at its "
        "next time; a one-time task will not come due again, so schedule it again if it still matters."
    )


def reloaded(report: ChangeReport) -> str:
    """The note the assistant a reload built delivers, with what the reload found changed."""
    return "Reloaded: the assistant is now running config.toml as it is on disk.\n" + describe_report(report)


def reload_failed(error: str) -> str:
    """The note delivered when the assistant built from the new config failed to start."""
    return f"The reload failed, so the previous config is still running:\n{error}"


def restarted(report: ChangeReport) -> str:
    """The note the new process delivers once it has started on the config it read."""
    return "Restarted, and config.toml loaded.\n" + describe_report(report, restarted=True)


def failure_text(errors: tuple[str, ...]) -> str:
    """What a user is told when the check made after the drain failed and the assistant kept running."""
    return "The config check failed after the turns finished, so the assistant kept running as it was:\n" + "\n".join(
        errors
    )
