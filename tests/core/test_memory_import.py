"""The one-time import of the vector store `memory` used before topic files."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import threading

import pytest
from aimu.memory import DocumentStore, SemanticMemoryStore

from kokua.config.schema import AgentConfig, AssistantConfig
from kokua.core import memory_import
from kokua.core.agents import build_registry
from kokua.core.assistant import Assistant
from kokua.core.memory_import import import_notice_shown, import_semantic_memories
from kokua.core.startup_notices import memory_import_notice
from tests.channels import AlertCapturingChannel
from tests.helpers import MockAsyncModelClient


class _OneVector:
    """Embeds everything alike. Chroma's own model would load onnxruntime, which can abort Python as it exits."""

    def embed(self, texts, **_):
        return [[1.0, 0.0] for _ in texts]


def _config(tmp_path, *facts, available=("memory",)) -> AssistantConfig:
    """A config whose old store holds *facts*."""
    config = AssistantConfig(
        data_dir=tmp_path / "data",
        config_path=tmp_path / "config.toml",
        agents={"assistant": AgentConfig(available=list(available))},
        default_confirm=[],
        default_review=[],
    )
    old = SemanticMemoryStore(persist_path=str(config.memory_path), embedding_client=_OneVector())
    for fact in facts:
        old.store(fact)
    old.close()
    return config


def _import(config):
    return import_semantic_memories(config, build_registry(config))


def _import_and_tell(config):
    """An import whose notice reached the user."""
    result = _import(config)
    import_notice_shown(config)
    return result


def _files(folder) -> dict[str, str]:
    return {
        str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in folder.rglob("*")
        if path.is_file()
    }


def test_distinct_memories_become_undated_entries(tmp_path):
    config = _config(tmp_path, "Likes tea", "Likes tea", "Lives in Oslo")
    result = _import(config)
    text = (config.topics_path / "imported.md").read_text()
    assert result.count == 2 and text.count("## Undated") == 2 and text.count("Likes tea") == 1
    assert result.retired_names == () and not result.stale_skill and not result.error


def test_the_old_store_is_not_changed(tmp_path):
    config = _config(tmp_path, "Likes tea")
    before = _files(config.memory_path)
    _import(config)
    assert _files(config.memory_path) == before
    assert sorted(path.name for path in config.data_dir.iterdir()) == ["memory", "memory-import.json", "topics"]


def test_a_second_call_does_nothing_even_after_the_entries_are_sorted_away(tmp_path):
    config = _config(tmp_path, "Likes tea")
    assert _import_and_tell(config).count == 1
    (config.topics_path / "imported.md").unlink()
    assert _import(config) is None
    assert not (config.topics_path / "imported.md").exists()


def test_an_empty_old_store_is_opened_once(tmp_path, monkeypatch):
    config = _config(tmp_path)
    assert _import(config) is None

    monkeypatch.setattr(memory_import, "_old_memories", lambda path: pytest.fail("opened again"))
    assert _import(config) is None


def test_no_agent_with_memory_opens_nothing(tmp_path):
    config = _config(tmp_path, "Likes tea", available=("time",))
    assert _import(config) is None
    assert not config.topics_path.exists()


def test_a_fresh_install_has_nothing_to_import(tmp_path):
    config = AssistantConfig(data_dir=tmp_path, agents={"assistant": AgentConfig(available=["memory"])})
    assert _import(config) is None
    assert not config.topics_path.exists()


def test_a_failure_is_reported_and_the_next_start_tries_again(tmp_path, monkeypatch):
    """Between the two starts the agent's store creates the folder, and may already hold new topics."""
    config = _config(tmp_path, "Likes tea")

    def broken(*_):
        raise RuntimeError("disk on fire")

    with monkeypatch.context() as patch:
        patch.setattr(memory_import, "render_topic", broken)
        assert "disk on fire" in _import(config).error
    DocumentStore(persist_path=str(config.topics_path)).write("/travel.md", "# travel\n")

    assert _import(config).count == 1
    assert "Likes tea" in (config.topics_path / "imported.md").read_text()


def test_a_connection_that_finished_first_is_not_imported_twice(tmp_path, monkeypatch):
    """Two browser tabs opening after an upgrade each start an assistant."""
    config = _config(tmp_path, "Likes tea")
    real = memory_import._old_memories

    def finishes_second(path):
        monkeypatch.setattr(memory_import, "_old_memories", real)
        _import(config)
        return real(path)

    monkeypatch.setattr(memory_import, "_old_memories", finishes_second)
    _import(config)
    assert [path.name for path in config.topics_path.glob("*.md")] == ["imported.md"]


@pytest.mark.parametrize("already_there", ["", "# imported\n\n## 2026-01-02\nA topic of the user's own\n"])
def test_an_imported_topic_that_is_not_the_import_is_kept_beside_it(tmp_path, already_there):
    config = _config(tmp_path, "Likes tea")
    config.topics_path.mkdir()
    (config.topics_path / "imported.md").write_text(already_there)

    result = _import(config)
    assert result.path == config.topics_path / "imported-2.md" and "Likes tea" in result.path.read_text()
    assert (config.topics_path / "imported.md").read_text() == already_there


def test_deleting_the_topics_folder_does_not_bring_old_memories_back(tmp_path):
    config = _config(tmp_path, "Likes tea")
    _import_and_tell(config)
    shutil.rmtree(config.topics_path)
    assert _import(config) is None
    assert not config.topics_path.exists()


def test_the_result_is_repeated_until_the_notice_was_shown(tmp_path, monkeypatch):
    config = _config(tmp_path, "Likes tea")
    first = _import(config)
    monkeypatch.setattr(memory_import, "_old_memories", lambda path: pytest.fail("imported again"))
    assert _import(config) == first
    import_notice_shown(config)
    assert _import(config) is None


def test_the_notice_says_the_old_store_can_be_deleted(tmp_path):
    config = _config(tmp_path, "Likes tea")
    assert f"delete {config.memory_path}" in memory_import_notice(_import(config))


@pytest.mark.parametrize(
    "model, named", [("openai:text-embedding-3-small", True), ("hf:BAAI/bge-base-en-v1.5", False), ("", False)]
)
def test_the_notice_names_an_embedding_model_that_may_be_remote(tmp_path, model, named):
    config = _config(tmp_path, "Likes tea")
    config.toolset_settings["documents"] = {"embedding_model": model}
    notice = memory_import_notice(_import(config))
    assert ("[documents].embedding_model" in notice) is named
    assert not named or model in notice


def test_leftover_tool_names_and_an_old_skill_are_reported(tmp_path):
    config = _config(tmp_path, "Likes tea")
    config.config_path.write_text('[scheduling.task.collect]\nprompt = "Save it with store_memory."\n')
    skill = config.skills_dir / "about-you" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: about-you\ndescription: d\n---\nCall `store_memory` with one fact.")
    result = _import(config)
    assert result.retired_names == ("store_memory",) and result.stale_skill

    notice = memory_import_notice(result)
    assert "`store_memory`" in notice and "config.toml" in notice
    assert "kokua skills install about-you --force" in notice


async def test_the_first_agent_after_an_upgrade_is_told_about_the_import(tmp_path, monkeypatch):
    given = []

    def record(config, system_message, agent_name):
        given.append(system_message)
        return MockAsyncModelClient([])

    monkeypatch.setattr("kokua.core.assistant.build_model_client", record)
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(_config(tmp_path, "Likes tea"), channel)
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    assert "Topics so far: imported." in given[0]
    (notice,) = [text for text, *_ in channel.alerts if "imported.md" in text]
    assert "1 memory" in notice and str(assistant._config.topics_path / "imported.md") in notice


async def test_a_page_closed_during_the_first_start_leaves_the_notice_for_the_next(tmp_path, monkeypatch):
    config = _config(tmp_path, "Likes tea")
    real = memory_import._old_memories
    reading, closed = threading.Event(), threading.Event()

    def slow(path):
        reading.set()
        closed.wait(5)
        return real(path)

    monkeypatch.setattr(memory_import, "_old_memories", slow)
    first = await Assistant.create(config, AlertCapturingChannel(), client=MockAsyncModelClient([]))
    starting = asyncio.create_task(first.start())
    await asyncio.to_thread(reading.wait, 5)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    closed.set()
    first._state.close()

    seen = []
    for _ in range(2):
        channel = AlertCapturingChannel()
        assistant = await Assistant.create(config, channel, client=MockAsyncModelClient([]))
        try:
            await assistant.start()
        finally:
            assistant._state.close()
        seen.append(sum("imported.md" in text for text, *_ in channel.alerts))
    assert seen == [1, 0]


async def test_an_import_that_fails_does_not_stop_startup(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_import, "render_topic", lambda *_: 1 / 0)
    channel = AlertCapturingChannel()
    assistant = await Assistant.create(_config(tmp_path, "Likes tea"), channel, client=MockAsyncModelClient([]))
    try:
        await assistant.start()
    finally:
        assistant._state.close()
    (notice,) = [text for text, *_ in channel.alerts if "division by zero" in text]
    assert "next start" in notice
