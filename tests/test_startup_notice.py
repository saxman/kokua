"""The terminal's startup notice: quiet when startup is fast, specific when it is not."""

from __future__ import annotations

import asyncio
import io
import re
import time

import pytest

from kokua.core.assistant import StartupStep
from kokua.startup_notice import StartupNotice, describe

CONNECTING = StartupStep("connecting", ("github", "stocks"))
BUILDING = StartupStep("building")


def test_describe_names_the_servers():
    assert describe(CONNECTING) == "connecting to MCP servers: github, stocks"
    assert describe(BUILDING) == "building the assistant's tools"


async def test_a_fast_start_prints_nothing():
    """The web front end starts an assistant on every page load, so a quick one must not print."""
    stream = io.StringIO()
    with StartupNotice(delay=60, stream=stream) as notice:
        await notice.report(CONNECTING)

    assert stream.getvalue() == ""


async def test_a_slow_start_names_each_step_then_says_ready():
    stream = io.StringIO()
    with StartupNotice(delay=60, stream=stream) as notice:
        await notice.report(CONNECTING)
        notice.show_now()
        await notice.report(BUILDING)

    lines = stream.getvalue().splitlines()
    assert lines[:2] == [
        "Kokua is still starting: connecting to MCP servers: github, stocks...",
        "Kokua is still starting: building the assistant's tools...",
    ]
    assert re.fullmatch(r"Kokua is ready \(started in \d+\.\d s\)\.", lines[2])
    assert len(lines) == 3


async def test_a_notice_shown_before_any_step_says_only_that_it_is_starting():
    stream = io.StringIO()
    with StartupNotice(delay=60, stream=stream) as notice:
        notice.show_now()

    assert stream.getvalue().splitlines()[0] == "Kokua is still starting..."


async def test_a_failed_start_does_not_say_ready():
    stream = io.StringIO()
    with pytest.raises(RuntimeError):
        with StartupNotice(delay=60, stream=stream) as notice:
            await notice.report(BUILDING)
            notice.show_now()
            raise RuntimeError("no model")

    assert "ready" not in stream.getvalue()


def test_the_notice_prints_while_the_event_loop_is_blocked():
    """The slow step can be a synchronous toolset build on the event loop, which a loop timer would only
    get to after the build finished: the notice has to come from a thread of its own."""
    stream = io.StringIO()
    with StartupNotice(delay=0.05, stream=stream) as notice:
        asyncio.run(notice.report(BUILDING))
        time.sleep(0.5)  # a blocked loop, standing in for the build
        printed_during = stream.getvalue()

    assert "building the assistant's tools" in printed_during
