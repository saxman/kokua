"""What the terminal says while the assistant starts: nothing when startup is quick, each step when it is not.

Quiet by default because the web front end starts an assistant on every page load and reload, and a
line per step every time would bury the ones worth reading. Past ``delay`` seconds the notice names the
step startup is on and each one after it, then says how long startup took, so a slow start (a remote MCP
server taking its time, say) reads as waiting rather than as a hang.

The delay runs on a ``threading.Timer`` rather than ``loop.call_later``. The slowest step can be one
that blocks the event loop (``building`` wires the entry agent synchronously), and a loop timer would only
fire once that step had already finished, which is exactly when the notice stops being useful.

Each line goes to ``say``, which defaults to a bare line on stderr: right for the terminal front end, where
nothing else writes to the console. The web front end passes its console logger instead, so the notice
reads in the same format as the uvicorn lines around it.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from kokua.core.assistant import StartupStep


def describe(step: StartupStep) -> str:
    """The step in the words both the terminal and the page show."""
    if step.kind == "connecting":
        return f"connecting to MCP servers: {', '.join(step.servers)}"
    return "building the assistant's tools"


class StartupNotice:
    """A context manager around ``Assistant.start``, whose ``report`` is the ``progress`` it takes."""

    def __init__(self, *, delay: float = 2.0, say: Optional[Callable[[str], None]] = None):
        self._delay = delay
        self._say = say if say is not None else _print
        self._lock = threading.Lock()
        self._step: Optional[StartupStep] = None
        self._shown = False
        self._started = 0.0
        self._timer: Optional[threading.Timer] = None

    def __enter__(self) -> StartupNotice:
        self._started = time.monotonic()
        self._timer = threading.Timer(self._delay, self.show_now)
        self._timer.daemon = True
        self._timer.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if self._timer is not None:
            self._timer.cancel()
        with self._lock:
            # A failed start is reported by whoever catches it; "ready" would contradict that.
            if self._shown and exc_type is None:
                self._say(f"Kokua is ready (started in {time.monotonic() - self._started:.1f} s).")
            # Anything the timer thread might still print after this would land after "ready".
            self._shown = False
            self._step = None
            self._timer = None

    async def report(self, step: StartupStep) -> None:
        with self._lock:
            self._step = step
            if self._shown:
                self._say(f"Kokua is still starting: {describe(step)}...")

    def show_now(self) -> None:
        """Start naming steps: what the timer calls once ``delay`` has passed."""
        with self._lock:
            if self._shown or self._timer is None:
                return
            self._shown = True
            if self._step is None:
                self._say("Kokua is still starting...")
            else:
                self._say(f"Kokua is still starting: {describe(self._step)}...")


def _print(line: str) -> None:
    # sys.stderr is looked up per line, not bound once, so a test's captured stderr is the one written to.
    print(line, file=sys.stderr, flush=True)
