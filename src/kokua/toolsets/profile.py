"""A small profile of the user, written into every turn's system message.

Memory is retrieved: the model has to think to search it, and a fact it does not think to look for is a
fact it does not have. Some facts are needed on every turn whether or not the model would have asked (the
user's name, their timezone, how they like answers), so the profile is embedded in the system message
instead, where it cannot be missed. The price is that it is paid for on every turn, which is why it is
capped at ``PROFILE_CAP`` characters, and why a write rewrites the owning agent's system message (it is fixed when
an agent is built, so a changed profile would otherwise never reach the model). Only the writing
conversation's agent is updated; another conversation's agent picks the file up when it is next built.

The file is the user's as much as the assistant's, so they may edit it by hand. ``update_profile`` replaces
the whole file, which would silently discard such an edit, so it refuses when the file changed since this
agent last read or wrote it: the profile's analogue of ``save_document``'s read-before-replace.

A write takes no gate slot and drops no agent, so a turn queued behind it runs on that same agent with the new
profile. The rewrite runs in a worker thread (AIMU dispatches a sync tool through ``asyncio.to_thread``), and the
gate is what keeps it from interleaving with a model call: the writing turn holds the slot while awaiting the result,
and every other conversation has its own client. A ``/stop`` is the exception: it releases the slot while the worker
runs on, so a queued turn can start mid-rewrite, which is harmless because the rewrite is a few assignments. Dropping
the agent for a rebuild instead would repeat ``truncate``'s hazard (invariant 1 in ``core/turns.py``) with no
running-turn refusal to guard it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from aimu.tools import tool

from kokua.config.schema import AssistantConfig
from kokua.config.store import write_atomically
from kokua.registry import Toolset

if TYPE_CHECKING:
    from kokua.registry.context import ToolsetContext


logger = logging.getLogger(__name__)

PROFILE_CAP = 2000
# How far past the cap a build reads: enough to say the file is over, without paying for a huge one on every build.
_READ_MARGIN = 1000

_HEADER = "What the user has told you about themselves"


def profile_guidance(config: AssistantConfig) -> str:
    """The system-message text for the profile: its contents, or how to start one.

    An oversize file (a hand edit can exceed the cap the tool enforces) is cut at the cap with a note, so
    the per-turn cost stays bounded whatever the file holds.
    """
    path = config.profile_path
    try:
        text = _read(path, limit=PROFILE_CAP + _READ_MARGIN + 1).strip()
    except OSError:
        return f" The user's profile at {path} could not be read, so ignore it for now."
    if not text:
        return (
            " The user has no profile yet. "
            "When they share an essential about themselves, record it with `update_profile`."
        )
    note = ""
    if len(text) > PROFILE_CAP:
        over = len(text) - PROFILE_CAP
        amount = f"more than {_READ_MARGIN}" if over > _READ_MARGIN else str(over)
        note = f"(The profile is {amount} characters over its {PROFILE_CAP} limit and was cut.)\n"
        text = text[:PROFILE_CAP]
    # The delimiter is a convention the model reads, so a literal closing tag in the text is defused
    # (a space breaks it) rather than allowed to end the block early and promote what follows to instructions.
    # Any case and spacing is defused (`</Profile >`): a model reads those as the end of the block too.
    text = re.sub(r"<\s*/\s*profile\s*>", "</ profile>", text, flags=re.IGNORECASE)
    # Delimited, and ended with a newline, because the next toolset's guidance is joined on directly and
    # would otherwise continue the user's last line, leaving no mark of where their words stop.
    return f" {_HEADER}:\n<profile>\n{text}\n</profile>\n{note}"


def _read(path: Path, limit: int | None = None) -> str:
    """The file's text (at most ``limit`` characters), or ``""`` when absent.

    Invalid bytes from a hand edit are replaced, not fatal.
    """
    if not path.is_file():
        return ""
    with path.open(encoding="utf-8", errors="replace") as file:
        return file.read(-1 if limit is None else limit)


def _stamp(path: Path) -> tuple[int, int] | None:
    """The file's identity for the hand-edit guard: ``None`` when absent, else (mtime, size).

    Size is there because mtime alone misses an edit landing in the same clock tick as the last write on a
    coarse-mtime filesystem. An edit of the same size in the same tick still goes unnoticed; that residual
    is accepted, since the guard is a courtesy against a stale overwrite, not a lock. A path that cannot
    be examined reads as absent, so building the tools never raises over it.
    """
    try:
        if not path.is_file():
            return None
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def make_profile_tools(path: Path, on_write: Callable[[], bool]) -> list:
    """``read_profile`` and ``update_profile`` over one file.

    ``on_write`` runs after each successful write and says whether it reached a live system message, which
    decides what the reply promises.
    """
    last_seen = _stamp(path)

    @tool
    def read_profile() -> str:
        """Read the user's profile in full. Read it before updating it, so the update keeps what is there."""
        nonlocal last_seen
        last_seen = _stamp(path)
        try:
            return _read(path) or "(no profile yet)"
        except OSError:
            return f"The profile at {path} could not be read."

    @tool
    def update_profile(text: str) -> str:
        """Replace the user's profile with ``text``.

        The profile is shown to you on every turn, so keep it to short essentials (name, timezone, how they
        like answers), at most 2,000 characters. This replaces the whole file: call `read_profile` first and
        include what should stay.
        """
        nonlocal last_seen
        if len(text) > PROFILE_CAP:
            return f"Not saved: the profile is {len(text)} characters and the limit is {PROFILE_CAP}. Shorten it."
        if _stamp(path) != last_seen:
            return "Not saved: the profile changed since you last read it. Call `read_profile`, then update it."
        try:
            write_atomically(path, text)
        except OSError as error:
            return f"Not saved: {path} could not be written ({error})."
        last_seen = _stamp(path)
        if on_write():
            return "Profile saved. It applies from the next turn of this conversation."
        return (
            "Profile saved. This conversation keeps the profile text it loaded until its agent is rebuilt "
            "(for example by /reload); other conversations see the new text when their agent is next built."
        )

    return [read_profile, update_profile]


def _build(ctx: ToolsetContext) -> list:
    config = ctx.config
    # The text this agent's system message was assembled with, so a write can swap it for the new text.
    applied = profile_guidance(config)

    def on_write() -> bool:
        """Rewrite the profile's part of the owning agent's system message, in place; whether it did.

        In place, not by dropping the agent for a rebuild: a turn queued on this conversation has already
        fetched this agent object and will run on it, and an agent dropped from under it would persist
        that turn's output to a different, freshly built agent (the hazard ``truncate`` has, in invariant 1
        of ``core/turns.py``). It runs in AIMU's worker thread for a sync tool, not on the event loop, and
        what keeps it from interleaving with a model call is that nothing else starts one on this client
        while the writing turn, holding the conversation's gate slot, awaits the tool; a turn queued behind
        it waits on that slot and then runs on the same object, so it sees the new text. A ``/stop``
        releases the slot while this worker thread still runs, so that guarantee holds for a turn that
        finishes, not for one cancelled mid-write; the swap is a few short assignments, so the worst a
        late one does is land beside the next turn's start. Setting ``system_message`` rewrites the stored
        system entry too, and AIMU's skill catalogue (a suffix) is kept because only the profile's part is
        swapped.
        """
        nonlocal applied
        agent = ctx.agent
        if agent is None:
            return False
        client = agent.model_client
        message = client.system_message or ""
        if applied not in message:
            logger.info("The profile's text is not in this agent's system message (a deferred profile); not swapped")
            return False
        applied_new = profile_guidance(config)
        client.system_message = message.replace(applied, applied_new, 1)
        applied = applied_new
        return True

    return make_profile_tools(config.profile_path, on_write)


TOOLSET = Toolset(
    name="profile",
    description="A short profile of the user, always in context.",
    build=_build,
    compute_guidance=profile_guidance,
    cross_cutting=True,
    # A policy, not a constraint: a worker could build these tools, but its write would never reach the entry
    # agent's system message, and rewriting the user's profile is not a task's business.
    entry_point_only=True,
    entry_point_only_reason=(
        "A worker's write would never reach the entry agent's system message, and a worker rewriting the "
        "user's profile is out of reach by design."
    ),
)
