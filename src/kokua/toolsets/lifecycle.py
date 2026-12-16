"""The ``lifecycle`` toolset: ``reload`` and ``restart``, so the assistant can pick up a config edit it made.

An agent that edits ``config.toml`` through ``update_config`` or a hand-off from the user has no way to
make the running process notice anything a hot setting does not cover. These two tools ask the same
``Assistant.request_lifecycle`` the typed ``/reload`` and ``/restart`` commands do, so a request from the
model and one from the user are checked, scheduled, and carried out identically. Neither tool acts inside
the call: the request is held until this reply and every other running turn has finished, which is why the
tools can promise "after this reply" and not "now".

There is no ``force`` parameter. Skipping the config check is the user's call to make by typing
``/restart force``; a model that could skip it could restart into a config that does not load.

Approval is blind today. The shipped config gates the whole toolset (``confirm``) and keeps a reviewer from
ever answering for the user (``never_auto_approve``), but the prompt shows ``lifecycle.reload()`` and nothing
about what the file now says, so the user approves a reload without seeing the edit it will apply. Binding an
approval to the config revision the user was shown is GitHub issue #37.

Model-facing text lives here; the change report is rendered by ``core/lifecycle_commands.py`` so the model
and the user are told the same facts.
"""

from __future__ import annotations

from typing import Awaitable, Callable

from aimu.tools import tool

from kokua.core.conversation_commands import short_id
from kokua.core.lifecycle import Action, AlreadyPending, Answer, Refused, Scheduled, Unsupported
from kokua.core.lifecycle_commands import describe_report
from kokua.registry.registry import Toolset

NOT_AVAILABLE = (
    "Reloading and restarting are not available here: this assistant was built without a host to carry them out."
)


def _tell(action: Action, answer: Answer) -> str:
    match answer:
        case Scheduled(report=report, waiting=waiting):
            lines = [
                f"Scheduled. It runs after this reply, once every other running turn has finished. {describe_report(report)}"
            ]
            if waiting:
                named = ", ".join(short_id(conversation_id) for conversation_id in waiting)
                lines.append(f"Still waiting on turns or background tasks in: {named}.")
            lines.append(f"Tell the user it is pending: they can call it off by typing /{action} cancel.")
            return "\n".join(lines)
        case Refused(errors=errors):
            return "config.toml would not load, so nothing was scheduled:\n" + "\n".join(errors)
        case Unsupported(action=action):
            return f"This front end cannot {action}, so nothing was scheduled."
        case AlreadyPending(action=action):
            return f"A {action} is already pending, so nothing more was scheduled."
    raise TypeError(f"Not a lifecycle answer: {answer!r}")


def make_lifecycle_tools(request_lifecycle: Callable[..., Awaitable[Answer]]) -> list:
    # Read inside the call: the contextvar is set per turn, and importing the web channel at module
    # scope would run it during entry-point discovery.
    from kokua.channels.web import streaming_conversation

    async def ask(action: Action) -> str:
        answer = await request_lifecycle(action, source="tool", conversation_id=streaming_conversation.get())
        return _tell(action, answer)

    @tool
    async def reload() -> str:
        """Apply the current config.toml to the running assistant without restarting the process.

        Use this after config.toml was edited and a change needs to take effect. config.toml is checked
        first, and nothing is scheduled if it would not load. The reload does not run during this call:
        it waits for this reply and for any other running turn to finish, so finish your answer to the
        user as usual. The user may prefer to type /reload themselves.
        """
        return await ask(Action.RELOAD)

    @tool
    async def restart() -> str:
        """Restart the assistant process, for a change a reload leaves alone (the port, the front end).

        config.toml is checked first, and nothing is scheduled if it would not load. The restart does
        not run during this call: it waits for this reply and for any other running turn to finish, and
        then the assistant is unavailable for a moment while the process starts again. Prefer reload
        unless the change needs a restart. The user may prefer to type /restart themselves.
        """
        return await ask(Action.RESTART)

    return [reload, restart]


def _build(ctx) -> list:
    request_lifecycle = ctx.state.request_lifecycle
    if request_lifecycle is None:

        @tool
        async def reload() -> str:
            """Apply the current config.toml to the running assistant without restarting the process."""
            return NOT_AVAILABLE

        @tool
        async def restart() -> str:
            """Restart the assistant process."""
            return NOT_AVAILABLE

        return [reload, restart]
    return make_lifecycle_tools(request_lifecycle)


TOOLSET = Toolset(
    name="lifecycle",
    description="Reload the running assistant's config, or restart its process, once the current replies finish.",
    build=_build,
    cross_cutting=True,
    # Only the entry agent's turn carries a conversation to wait for, and a worker asking for a restart
    # would be asking on the strength of a task and not of the user.
    entry_point_only=True,
)
