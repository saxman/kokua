"""The document collections a front end lists, as the entry agent holds them, counted without reading a file."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import shutil

import pytest

from aimu.memory import DocumentStore

from kokua.config.schema import DocumentCollectionConfig
from kokua.core.assistant import Assistant
from tests.channels import FakeChannel, _config, example_agents
from tests.helpers import MockAsyncModelClient


def _notes(tmp_path):
    """A `notes` folder holding two documents and a dot-file that is not one."""
    folder = tmp_path / "notes"
    folder.mkdir()
    (folder / "a.md").write_text("alpha")
    (folder / "b.md").write_text("beta")
    (folder / ".hidden.md").write_text("not a document")
    return folder


async def _assistant(tmp_path, folder, available=None) -> Assistant:
    overrides = {
        # Apart from the collection, which may not overlap Kokua's own state.
        "data_dir": tmp_path / "data",
        "document_collections": [DocumentCollectionConfig("notes", folder, description="My notes")],
    }
    if available is not None:
        agents = example_agents()
        agents["assistant"] = dataclasses.replace(agents["assistant"], available=available, resident=None)
        overrides["agents"] = agents
    return await Assistant.create(_config(tmp_path, **overrides), FakeChannel(), client=MockAsyncModelClient([]))


def _by_name(records):
    return {record["name"]: record for record in records}


async def test_list_collections_reports_each_collection_with_counts(tmp_path):
    folder = _notes(tmp_path)
    assistant = await _assistant(tmp_path, folder)

    records = await assistant.list_collections()

    assert [record["name"] for record in records] == ["kokua", "notes"]
    assert _by_name(records)["notes"] == {
        "name": "notes",
        "description": "My notes",
        "path": str(folder),
        "builtin": False,
        "held": True,
        "writable": False,
        "documents": 2,
        "unreadable": 0,
        "error": None,
    }
    assert _by_name(records)["kokua"]["builtin"] is True and _by_name(records)["kokua"]["writable"] is True


async def test_list_collections_marks_a_collection_the_entry_agent_does_not_hold(tmp_path):
    assistant = await _assistant(tmp_path, _notes(tmp_path), available=["kokua"])

    notes = _by_name(await assistant.list_collections())["notes"]

    assert notes["held"] is False and notes["writable"] is False
    assert notes["documents"] == 2


async def test_list_collections_reports_a_folder_deleted_after_startup_as_missing(tmp_path):
    folder = _notes(tmp_path)
    assistant = await _assistant(tmp_path, folder)
    shutil.rmtree(folder)

    notes = _by_name(await assistant.list_collections())["notes"]

    assert notes["error"] == "missing" and notes["documents"] is None and notes["unreadable"] is None
    assert not folder.exists()


async def test_list_collections_reads_kokuas_own_missing_folder_as_empty(tmp_path):
    """Kokua's own folder is created on its first save, so its absence on a fresh install is not an error."""
    assistant = await _assistant(tmp_path, _notes(tmp_path))
    shutil.rmtree(assistant._config.documents_path, ignore_errors=True)

    kokua = _by_name(await assistant.list_collections())["kokua"]

    assert kokua["error"] is None and kokua["documents"] == 0 and kokua["unreadable"] == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder whatever its permissions")
async def test_list_collections_reports_a_folder_it_cannot_read_as_unlistable(tmp_path):
    """`os.walk` skips a folder it cannot open without raising, so this must not read as an empty folder."""
    folder = _notes(tmp_path)
    assistant = await _assistant(tmp_path, folder)
    folder.chmod(0)
    try:
        records = _by_name(await assistant.list_collections())
    finally:
        folder.chmod(0o755)

    assert records["notes"]["error"] == "unlistable" and records["notes"]["documents"] is None
    assert records["kokua"]["error"] is None and records["kokua"]["documents"] is not None


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder whatever its permissions")
async def test_list_collections_reports_a_folder_behind_an_unsearchable_parent_as_unlistable(tmp_path):
    """The folder may well exist; what is known is that it cannot be reached, which is not "not found"."""
    parent = tmp_path / "locked"
    parent.mkdir()
    folder = _notes(parent)
    assistant = await _assistant(tmp_path, folder)
    parent.chmod(0)
    try:
        notes = _by_name(await assistant.list_collections())["notes"]
    finally:
        parent.chmod(0o755)

    assert notes["error"] == "unlistable"


async def test_list_collections_never_touches_the_index(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("listing collections must not open the passage index")

    monkeypatch.setattr(DocumentStore, "index_status", forbidden)
    monkeypatch.setattr(DocumentStore, "search_passages", forbidden)
    assistant = await _assistant(tmp_path, _notes(tmp_path))

    records = await assistant.list_collections()

    assert all(record["error"] is None for record in records)


async def test_list_collections_does_not_build_the_shared_stores(tmp_path):
    """Building them creates every folder, which would turn a deleted collection into an empty one."""
    assistant = await _assistant(tmp_path, _notes(tmp_path))

    await assistant.list_collections()

    assert assistant._state.built_document_stores is None


async def test_list_collections_reads_the_shared_stores_once_built(tmp_path, monkeypatch):
    """A built store knows which files an earlier read found unreadable; a fresh one would not."""
    folder = _notes(tmp_path)
    (folder / "broken.pdf").write_bytes(b"not a pdf")
    assistant = await _assistant(tmp_path, folder)
    stores = assistant._state.document_stores()
    stores["notes"].unreadable()  # a read, as a search would make, records the broken PDF

    notes = _by_name(await assistant.list_collections())["notes"]

    assert notes["documents"] == 2 and notes["unreadable"] == 1


class _CollectionCapturingChannel(FakeChannel):
    def __init__(self):
        super().__init__()
        self.collection_pushes: list[list] = []

    async def send_collections(self, items):
        self.collection_pushes.append(items)


async def _until(condition) -> None:
    """Wait for a push that counts folders in a worker thread, which a few loop passes do not cover."""
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)


async def _added(tmp_path, channel) -> Assistant:
    assistant = await Assistant.create(
        _config(tmp_path, data_dir=tmp_path / "data"), channel, client=MockAsyncModelClient([])
    )
    await assistant.start()
    folder = tmp_path / "papers"
    folder.mkdir()
    (folder / "a.md").write_text("alpha")
    await assistant._state.add_collection(DocumentCollectionConfig("papers", folder, description="Papers."))
    return assistant


async def test_a_collection_added_through_chat_reaches_the_sidebar_held_and_read_only(tmp_path):
    """The model adds collections mid-chat, outside the page's own controls, so the add pushes the list."""
    channel = _CollectionCapturingChannel()
    assistant = await _added(tmp_path, channel)
    await _until(lambda: channel.collection_pushes)

    papers = _by_name(channel.collection_pushes[-1])["papers"]
    assert papers["held"] and not papers["writable"] and papers["description"] == "Papers."
    assert papers["documents"] == 1
    assistant._state.close()


async def test_a_channel_without_a_collection_list_is_not_told(tmp_path):
    assistant = await _added(tmp_path, FakeChannel())  # must not raise
    await asyncio.sleep(0.05)

    assert "papers" in _by_name(await assistant.list_collections())
    assistant._state.close()
