"""Shared channel doubles and the standard test config.

These live here rather than in one test module because several packages' tests need the same
fakes -- and because a test importing another test module makes the suite's layout load-bearing.
"""

from __future__ import annotations

import tomllib
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import AsyncIterator

from aimu.aio import Channel
from aimu.aio.channels.base import ChannelMessage
from aimu.models import StreamingContentType

from kokua.config import AssistantConfig
from kokua.config import file as settings
from kokua.config.schema import AgentConfig
from kokua.toolsets.planning import PLANNING_SETTINGS


class FakeChannel(Channel):
    name = "fake"

    def __init__(self, inbound: list[str] | None = None):
        self._inbound = inbound or []
        self.sent: list[str] = []
        self.turns: list[int] = []

    async def send_turn(self, number: int) -> None:
        # Recorded apart from `sent` so a test of what the user was told is not about the turn marker;
        # a bare channel with no `send_turn` hears nothing about turn numbers (see ChannelUI).
        self.turns.append(number)

    async def receive(self) -> AsyncIterator[ChannelMessage]:
        for text in self._inbound:
            yield ChannelMessage(text=text, sender="fake", channel="fake")

    async def send(self, content, *, reply_to=None) -> None:
        if isinstance(content, str):
            self.sent.append(content)
            return
        parts = []
        async for chunk in content:
            if chunk.phase == StreamingContentType.GENERATING:
                parts.append(chunk.content)
        self.sent.append("".join(parts))


class _ConvCapturingChannel(FakeChannel):
    def __init__(self):
        super().__init__()
        self.conversation_pushes: list[list] = []

    async def send_conversations(self, items):
        self.conversation_pushes.append(items)


class _TurnSavedChannel(FakeChannel):
    """Captures the turn_saved frames a turn publishes, including the bubble token it echoes."""

    def __init__(self):
        super().__init__()
        self.turns_saved: list[tuple[str, int, str | None]] = []
        self.turn_ordinals: list[int | None] = []

    async def send_turn_saved(
        self, conversation_id: str, message_index: int, *, token: str | None = None, turn: int | None = None
    ) -> None:
        self.turns_saved.append((conversation_id, message_index, token))
        self.turn_ordinals.append(turn)


class SubagentCapturingChannel(FakeChannel):
    """A channel that records ``subagent`` frames."""

    def __init__(self):
        super().__init__()
        self.subagent_frames: list[dict] = []
        self.request_frames: list[dict] = []
        self.ending_frames: list[dict] = []

    async def send_subagent(self, event: dict) -> None:
        self.subagent_frames.append(event)

    async def send_request(self, record: dict) -> None:
        self.request_frames.append(record)

    async def send_ending(self, ending: dict) -> None:
        self.ending_frames.append(ending)


@lru_cache(maxsize=1)
def _shipped_agents() -> dict[str, dict]:
    return tomllib.loads(settings.example_text())["agents"]


def example_agents() -> dict[str, AgentConfig]:
    """The agents Kokua ships in config.example.toml, parsed from that file.

    Read rather than copied on purpose: agents live only in config.toml now, so a Python copy here
    would drift from the shipped ones and the tests would stop describing what users run. Deep-copied
    off the cached parse so a caller mutating one agent's `tools` list cannot corrupt another test's
    config.
    """
    return {name: settings._parse_agent(name, deepcopy(spec)) for name, spec in _shipped_agents().items()}


_DELEGATING_AGENTS_PATH = Path(__file__).parent / "fixtures" / "delegating_agents.toml"


@lru_cache(maxsize=1)
def _delegating_agent_specs() -> dict[str, dict]:
    return tomllib.loads(_DELEGATING_AGENTS_PATH.read_text(encoding="utf-8"))["agents"]


def delegating_agents() -> dict[str, AgentConfig]:
    """An entry assistant delegating to three declared specialists, for tests about delegation itself.

    The roster Kokua shipped before its single-agent default, kept as a fixture so delegation, messaging,
    and sub-agent card tests have specialists to run against. Unlike `example_agents` it is not meant to
    follow config.example.toml: those tests are about the machinery, which works the same for any roster.
    Deep-copied per call for the same reason `example_agents` is.
    """
    return {name: settings._parse_agent(name, deepcopy(spec)) for name, spec in _delegating_agent_specs().items()}


def planning_settings(**overrides) -> dict[str, dict]:
    """A complete ``toolset_settings`` carrying the ``[planning]`` section, with these overrides applied.

    Derived from the planning toolset's own declarations rather than hard-coded, for two reasons. A test
    constructing an ``AssistantConfig`` directly skips ``seed_toolset_defaults`` (only ``resolve_config``
    runs it), so without every declared key the workflow's ``ctx.settings`` raises on the first one it
    reads; and deriving means a newly declared setting cannot break these tests.

    An override the toolset does not declare raises, so a typo fails here rather than being silently
    dropped into a bucket nothing reads.
    """
    declared = {setting.key: setting.default for setting in PLANNING_SETTINGS}
    unknown = set(overrides) - set(declared)
    if unknown:
        raise AssertionError(
            f"the planning toolset declares no setting(s) {', '.join(sorted(unknown))}. "
            f"It declares: {', '.join(declared)}."
        )
    return {"planning": {**declared, **overrides}}


def shipped_default_confirm(agents) -> list[str]:
    """The shipped example gates profile writes, memory edits, and file reads, and the schema default cannot (an entry
    naming a toolset no agent declares fails startup), so a test config holding one of those toolsets adds its
    entry itself rather than start with the ungated notice in every alert list."""
    declared = [a.available for a in agents.values() if isinstance(a.available, list)]
    entries = {"profile": "profile.update_profile", "memory": "memory.edit_topic", "fs": "fs"}
    held = [entry for toolset, entry in entries.items() if any(toolset in available for available in declared)]
    return [*AssistantConfig().default_confirm, *held]


def _config(tmp_path: Path, **overrides) -> AssistantConfig:
    base = {
        # All leaf paths derive from data_dir; point it at the test's tmp dir.
        "data_dir": tmp_path,
        # At least one agent is required (Assistant.create refuses an empty set), and an agent's `tools`
        # list is the only route to a built-in group, a plugin toolset, or an MCP server. Mirror what a
        # real install runs by using the agents config.example.toml ships, rather than a Python copy
        # that could drift.
        "agents": example_agents(),
        "entry_agent": "assistant",
        # A resolved config carries a section for every declared toolset, and planning's is the one Kokua
        # ships, so a planned turn through this config reads its settings the way a real one does. A caller
        # needing a non-default flag replaces this wholesale:
        # `_config(tmp_path, toolset_settings=planning_settings(plan_review=True))`.
        "toolset_settings": planning_settings(),
    }
    base.update(overrides)
    if "default_confirm" not in base:
        base["default_confirm"] = shipped_default_confirm(base["agents"])
    return AssistantConfig(**base)


class AlertCapturingChannel(_ConvCapturingChannel):
    """Captures alert cards with the link each one carries, and the sidebar pushes beside them."""

    def __init__(self):
        super().__init__()
        self.alerts: list[tuple[str, str | None, str | None, str | None]] = []
        self.retired_groups: list[str] = []

    async def send_notification(self, text: str, *, conversation_id=None, url=None, group=None) -> None:
        self.alerts.append((text, conversation_id, url, group))

    async def send_alert_retired(self, group: str) -> None:
        self.retired_groups.append(group)
