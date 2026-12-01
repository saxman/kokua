"""A small profile of the user, written into every turn's system message.

Memory is retrieved: the model has to think to search it, and a fact it does not think to look for is a
fact it does not have. Some facts are needed on every turn whether or not the model would have asked (the
user's name, their timezone, how they like answers), so the profile is embedded in the system message
instead, where it cannot be missed. The price is that it is paid for on every turn, which is why it is
capped at ``PROFILE_CAP`` characters, and why a write rebuilds the agent (the system message is fixed when
an agent is built, so a changed profile reaches the model only through a rebuild). Only the writing
conversation's agent is rebuilt, after its turn ends; another conversation's agent picks the file up when it
is next built.

The file is the user's as much as the assistant's, so they may edit it by hand. ``update_profile`` replaces
the whole file, which would silently discard such an edit, so it refuses when the file changed since this
agent last read or wrote it: the profile's analogue of ``save_document``'s read-before-replace.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from aimu.tools import tool

from kokua.channels.web import streaming_conversation
from kokua.config.schema import AssistantConfig
from kokua.registry import Toolset


PROFILE_CAP = 2000

_HEADER = "What the user has told you about themselves"


def profile_guidance(config: AssistantConfig) -> str:
    """The system-message text for the profile: its contents, or how to start one.

    An oversize file (a hand edit can exceed the cap the tool enforces) is cut at the cap with a note, so
    the per-turn cost stays bounded whatever the file holds.
    """
    path = config.profile_path
    try:
        text = _read(path).strip()
    except OSError:
        return f" The user's profile at {path} could not be read, so ignore it for now."
    if not text:
        return " The user has no profile yet. When they share an essential about themselves, record it with `update_profile`."
    note = ""
    if len(text) > PROFILE_CAP:
        note = f"(The profile is {len(text) - PROFILE_CAP} characters over its {PROFILE_CAP} limit and was cut.)\n"
        text = text[:PROFILE_CAP]
    # Delimited, and ended with a newline, because the next toolset's guidance is joined on directly and
    # would otherwise continue the user's last line, leaving no mark of where their words stop.
    return f" {_HEADER}:\n<profile>\n{text}\n</profile>\n{note}"


def _read(path: Path) -> str:
    """The file's text, or ``""`` when absent. Invalid bytes from a hand edit are replaced, not fatal."""
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def _stamp(path: Path) -> Optional[tuple[int, int]]:
    """The file's identity for the hand-edit guard: ``None`` when absent, else (mtime, size).

    Size is there because mtime alone misses an edit landing in the same clock tick as the last write on a
    coarse-mtime filesystem. An edit of the same size in the same tick still goes unnoticed; that residual
    is accepted, since the guard is a courtesy against a stale overwrite, not a lock.
    """
    if not path.is_file():
        return None
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


def make_profile_tools(path: Path, on_write: Callable[[], None]) -> list:
    """``read_profile`` and ``update_profile`` over one file; ``on_write`` runs after each successful write."""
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
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        last_seen = _stamp(path)
        on_write()
        return "Profile saved. It applies from the next turn of this conversation."

    return [read_profile, update_profile]


def _build(ctx) -> list:
    schedule = ctx.state.schedule_agent_rebuild

    def on_write() -> None:
        # The conversation is the one whose turn is calling the tool; outside any turn there is none to
        # rebuild, and a LiveState built bare has nothing to schedule with. The write stands either way.
        conversation_id = streaming_conversation.get()
        if schedule is not None and conversation_id is not None:
            schedule(conversation_id)

    return make_profile_tools(ctx.config.profile_path, on_write)


TOOLSET = Toolset(
    name="profile",
    description="A short profile of the user, always in context.",
    build=_build,
    compute_guidance=profile_guidance,
    cross_cutting=True,
)
