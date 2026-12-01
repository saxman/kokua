"""The terminal's startup notice: quiet when startup is fast, specific when it is not."""

from __future__ import annotations

import asyncio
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
    lines = []
    with StartupNotice(delay=60, say=lines.append) as notice:
        await notice.report(CONNECTING)

    assert lines == []


async def test_a_slow_start_names_each_step_then_says_ready():
    lines = []
    with StartupNotice(delay=60, say=lines.append) as notice:
        await notice.report(CONNECTING)
        notice.show_now()
        await notice.report(BUILDING)

    assert lines[:2] == [
        "Kokua is still starting: connecting to MCP servers: github, stocks...",
        "Kokua is still starting: building the assistant's tools...",
    ]
    assert re.fullmatch(r"Kokua is ready \(started in \d+\.\d s\)\.", lines[2])
    assert len(lines) == 3


async def test_a_notice_shown_before_any_step_says_only_that_it_is_starting():
    lines = []
    with StartupNotice(delay=60, say=lines.append) as notice:
        notice.show_now()

    assert lines[0] == "Kokua is still starting..."


async def test_a_failed_start_does_not_say_ready():
    lines = []
    with pytest.raises(RuntimeError):
        with StartupNotice(delay=60, say=lines.append) as notice:
            await notice.report(BUILDING)
            notice.show_now()
            raise RuntimeError("no model")

    assert not any("ready" in line for line in lines)


def test_the_notice_prints_while_the_event_loop_is_blocked():
    """The slow step can be a synchronous toolset build on the event loop, which a loop timer would only
    get to after the build finished: the notice has to come from a thread of its own."""
    lines = []
    with StartupNotice(delay=0.05, say=lines.append) as notice:
        asyncio.run(notice.report(BUILDING))
        time.sleep(0.5)  # a blocked loop, standing in for the build
        printed_during = list(lines)

    assert any("building the assistant's tools" in line for line in printed_during)


async def test_by_default_the_notice_is_a_bare_line_on_stderr(capsys):
    """The terminal front end's form: nothing else writes to its console, so there is no format to match."""
    with StartupNotice(delay=60) as notice:
        notice.show_now()

    assert capsys.readouterr().err.splitlines()[0] == "Kokua is still starting..."
