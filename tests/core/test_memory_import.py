"""The one-time import of the vector store `memory` used before topic files."""

from __future__ import annotations

import hashlib

import pytest
from aimu.memory import DocumentStore, SemanticMemoryStore

from kokua.config.schema import AgentConfig, AssistantConfig
from kokua.core import memory_import
from kokua.core.agents import build_registry
from kokua.core.assistant import Assistant
from kokua.core.memory_import import import_semantic_memories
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
    assert sorted(path.name for path in config.data_dir.iterdir()) == ["memory", "topics"]


def test_a_second_call_does_nothing_even_after_the_entries_are_sorted_away(tmp_path):
    config = _config(tmp_path, "Likes tea")
    assert _import(config).count == 1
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


def test_a_connection_that_finished_first_is_not_overwritten(tmp_path, monkeypatch):
    """Two browser tabs opening after an upgrade each start an assistant."""
    config = _config(tmp_path, "Likes tea")
    real = memory_import._old_memories

    def finishes_second(path):
        config.topics_path.mkdir()
        (config.topics_path / "imported.md").write_text("theirs")
        return real(path)

    monkeypatch.setattr(memory_import, "_old_memories", finishes_second)
    assert _import(config) is None
    assert (config.topics_path / "imported.md").read_text() == "theirs"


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
