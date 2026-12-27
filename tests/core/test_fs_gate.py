"""The `fs` gate asks by path: free inside the folders an agent may read, a prompt everywhere else."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses

import pytest

from kokua.channels.web import proactive_turn, streaming_conversation
from kokua.config.schema import AgentConfig, DocumentCollectionConfig
from kokua.core.assistant import Assistant
from tests.channels import FakeChannel, _config
from tests.helpers import MockAsyncModelClient


@pytest.fixture
def folders(tmp_path):
    for name in ("notes", "private", "extra"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.md").write_text("text")
    return tmp_path


async def _assistant(tmp_path, *, available=("fs", "documents"), extra="", confirm=("fs",), **overrides):
    channel = FakeChannel()
    config = _config(
        tmp_path,
        data_dir=tmp_path / "data",
        agents={"assistant": AgentConfig(available=list(available))},
        default_confirm=list(confirm),
        default_review=[],
        document_collections=[DocumentCollectionConfig("notes", tmp_path / "notes")],
        **overrides,
    )
    config.toolset_settings["fs"] = {"folders": extra}
    assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
    await assistant.start()
    channel.sent.clear()
    return assistant, channel


async def _asks(assistant, channel, path, tool="read_file") -> str:
    """The prompt a call raises, or "" when it runs without one."""
    token = streaming_conversation.set(assistant._active_id)
    call = asyncio.create_task(assistant._gate_for("assistant")(tool, {"path": path}))
    streaming_conversation.reset(token)
    try:
        async with asyncio.timeout(5):
            while not call.done() and not channel.sent:
                await asyncio.sleep(0.005)
        if call.done():
            assert call.result() is True
            return ""
        return "".join(channel.sent)
    finally:
        channel.sent.clear()
        call.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await call


async def test_reads_run_inside_the_allowed_folders_and_ask_outside(folders):
    assistant, channel = await _assistant(folders, extra=f"{folders}/extra")
    data = assistant._config.data_dir
    for allowed in (
        folders / "notes" / "a.md",
        folders / "extra" / "a.md",
        folders / "extra",
        data / "documents" / "x.md",
        data / "skills" / "roll" / "SKILL.md",
        data / "downloads" / "export.md",
    ):
        assert await _asks(assistant, channel, str(allowed)) == "", allowed
    assert await _asks(assistant, channel, str(folders / "notes"), tool="list_directory") == ""

    for outside in (folders / "private" / "a.md", data / "mcp-oauth" / "token", data / "sessions.json", "~/.ssh/id"):
        assert "fs.read_file" in await _asks(assistant, channel, str(outside)), outside
    assert "fs.list_directory" in await _asks(assistant, channel, str(folders), tool="list_directory")


async def test_a_path_that_leaves_an_allowed_folder_asks_and_shows_where_it_leads(folders):
    (folders / "notes" / "link").symlink_to(folders / "private")
    (folders / "notes-old").mkdir()
    assistant, channel = await _assistant(folders)
    target = str((folders / "private" / "a.md").resolve())
    assert target in await _asks(assistant, channel, f"{folders}/notes/../private/a.md")
    assert target in await _asks(assistant, channel, f"{folders}/notes/link/a.md")
    assert await _asks(assistant, channel, f"{folders}/notes-old/a.md")


@pytest.mark.parametrize("path", [None, 7, "bad\0path", "~nobody-by-this-name/x"])
async def test_a_path_that_cannot_be_resolved_asks(folders, path):
    assistant, channel = await _assistant(folders)
    assert await _asks(assistant, channel, path)


async def test_an_agent_reads_only_the_collections_it_holds(folders):
    assistant, channel = await _assistant(folders, available=("fs", "kokua"))
    assert await _asks(assistant, channel, str(folders / "notes" / "a.md"))
    assert await _asks(assistant, channel, str(assistant._config.documents_path / "x.md")) == ""


async def test_a_composed_worker_is_not_given_the_collections(folders):
    assistant, _ = await _assistant(folders)
    token = proactive_turn.set(True)
    try:
        assert not await assistant._human.approve("composed:x", "read_file", {"path": str(folders / "notes" / "a.md")})
    finally:
        proactive_turn.reset(token)


async def test_an_unattended_read_runs_inside_and_is_refused_outside_naming_the_setting(folders):
    assistant, _ = await _assistant(folders)
    gate = assistant._gate_for("assistant")
    token = proactive_turn.set(True)
    try:
        assert await gate("read_file", {"path": str(folders / "notes" / "a.md")}) is True
        denied = await gate("read_file", {"path": str(folders / "private" / "a.md")})
    finally:
        proactive_turn.reset(token)
    assert not denied
    assert "unattended" in str(denied) and "[fs].folders" in str(denied)


async def test_without_the_entry_reads_do_not_ask(folders):
    assistant, channel = await _assistant(folders, confirm=("documents.add_document_collection",))
    assert await _asks(assistant, channel, str(folders / "private" / "a.md")) == ""


async def test_a_rule_that_fails_asks(folders, monkeypatch):
    def broken(*_):
        raise RuntimeError("no")

    assistant, channel = await _assistant(folders)
    fs = assistant._state.registry["fs"]
    monkeypatch.setitem(assistant._state.registry, "fs", dataclasses.replace(fs, asks_because=broken))
    assert await _asks(assistant, channel, str(folders / "notes" / "a.md"))


async def test_a_listed_folder_that_cannot_match_is_reported(folders):
    from kokua.core.startup_notices import startup_notices

    assistant, _ = await _assistant(folders, extra=f"projects, {folders}/gone, {folders}/extra")
    notices = [n for n in startup_notices(assistant._config, assistant._state) if "[fs].folders lists" in n]
    assert len(notices) == 2 and "'projects'" in notices[0] and "gone" in notices[1]
