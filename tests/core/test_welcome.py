"""The setup skills are copied in once, on a first run, and never over a copy the user already has."""

from __future__ import annotations

import shutil

import pytest

from kokua.config.schema import BUILTIN_COLLECTION, DocumentCollectionConfig
from kokua.core import welcome
from kokua.core.assistant import Assistant
from tests.channels import FakeChannel, _config
from tests.helpers import MockAsyncModelClient


@pytest.fixture(autouse=True)
def _real_install(first_run):
    """Every test here exercises the real installer."""


def test_install_copies_missing_only(tmp_path):
    config = _config(tmp_path)
    mine = config.skills_dir / "about-you" / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine", encoding="utf-8")

    copied = welcome.install_setup_skills(config)

    assert copied == ["daily-tasks", "kokua-tour"]
    assert mine.read_text(encoding="utf-8") == "mine"
    for name in copied:
        assert (config.skills_dir / name / "SKILL.md").is_file()


async def test_a_failed_copy_skips_that_skill_and_the_welcome_still_opens(tmp_path, monkeypatch):
    import shutil

    real_copytree = shutil.copytree

    def copytree(source, destination, *args, **kwargs):
        if destination.name == "daily-tasks":
            (destination / "partial").mkdir(parents=True)
            raise OSError(28, "No space left on device")
        return real_copytree(source, destination, *args, **kwargs)

    monkeypatch.setattr("kokua.core.welcome.shutil.copytree", copytree)
    config = _config(tmp_path)
    installed = []
    monkeypatch.setattr(
        "kokua.core.welcome.install_setup_skills",
        lambda config, real=welcome.install_setup_skills: installed.extend(real(config)) or installed,
    )

    assistant = await Assistant.create(config, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["ok"]))

    assert installed == ["about-you", "kokua-tour"]
    assert not (config.skills_dir / "daily-tasks").exists()  # the partial copy is not left to pass for a skill
    assert assistant._book.session.metadata["title"] == "Welcome to Kokua"


def test_a_folder_that_appears_mid_install_is_skipped_and_left_alone(tmp_path, monkeypatch):
    """Another process creating the folder after the `exists()` check is not ours to delete."""
    real_copytree = shutil.copytree

    def copytree(source, destination, *args, **kwargs):
        if destination.name == "daily-tasks":
            destination.mkdir(parents=True)
            (destination / "theirs").write_text("keep", encoding="utf-8")
            raise FileExistsError(17, "File exists", str(destination))
        return real_copytree(source, destination, *args, **kwargs)

    monkeypatch.setattr("kokua.core.welcome.shutil.copytree", copytree)
    config = _config(tmp_path)

    copied = welcome.install_setup_skills(config)

    assert copied == ["about-you", "kokua-tour"]
    assert (config.skills_dir / "daily-tasks" / "theirs").read_text(encoding="utf-8") == "keep"


async def test_create_installs_on_first_run_only(tmp_path):
    config = _config(tmp_path)
    await Assistant.create(config, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    for name in welcome.SETUP_SKILLS:
        assert (config.skills_dir / name / "SKILL.md").is_file()

    assert config.sessions_path.exists()
    (config.skills_dir / "kokua-tour" / "SKILL.md").unlink()
    await Assistant.create(config, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    assert not (config.skills_dir / "kokua-tour" / "SKILL.md").exists()


def test_setup_skills_parse():
    from importlib.resources import files

    from aimu.skills import SkillManager

    root = files("kokua") / "setup_skills"
    skills = SkillManager(skill_dirs=[str(root)]).skills
    assert set(skills) == set(welcome.SETUP_SKILLS)
    assert all(skill.description.strip() for skill in skills.values())


# A published page's slug, with or without a trailing slash, ended by whitespace, punctuation, or the end.
_PAGE_LINK = r"https://saxman\.info/kokua/([\w/-]+?)/?(?=[\s).,;:!?\]]|$)"


def test_setup_skill_links_name_published_pages():
    import re
    from pathlib import Path

    docs = Path(__file__).resolve().parents[2] / "docs"
    links = []
    for name in welcome.SETUP_SKILLS:
        text = (Path(welcome.__file__).resolve().parents[1] / "setup_skills" / name / "SKILL.md").read_text("utf-8")
        links += re.findall(_PAGE_LINK, text)
    assert links
    for slug in links:
        assert (docs / f"{slug}.md").is_file() or (docs / slug / "index.md").is_file(), slug


def _built(config):
    from kokua.core.agents import validated_registry

    return welcome.build_welcome(config, validated_registry(config))


def test_build_welcome_reports_machine(tmp_path):
    config = _config(tmp_path, model="ollama:llama3.2")

    note = _built(config)

    assert "ollama:llama3.2" in note.text
    assert f"Document collections: {BUILTIN_COLLECTION}\n" in note.text
    assert "0 scheduled tasks" in note.text
    assert note.suggestions == welcome.SUGGESTIONS
    assert len(note.suggestions) == 3


def test_build_welcome_lists_a_configured_collection(tmp_path):
    (tmp_path / "notes").mkdir()
    config = _config(tmp_path / "home")
    config.document_collections = [DocumentCollectionConfig(name="notes", path=tmp_path / "notes")]

    note = _built(config)

    assert f"Document collections: {BUILTIN_COLLECTION}, notes\n" in note.text


def test_build_welcome_logs_a_task_table_it_could_not_read(tmp_path, caplog):
    config = _config(tmp_path)
    config.config_path.write_text("[scheduling.task.broken\n", encoding="utf-8")

    _built(config)

    assert "scheduled tasks for the welcome" in caplog.text


def test_build_welcome_when_no_model_resolves(tmp_path, monkeypatch, caplog):
    from kokua.config import AssistantConfig, ConfigError

    def refuse(self, agent_name):
        raise ConfigError("nothing configured")

    monkeypatch.setattr(AssistantConfig, "model_for", refuse)

    note = _built(_config(tmp_path))

    assert "[assistant].model" in note.text
    assert "model for the welcome" in caplog.text


def test_build_welcome_survives_a_broken_task_table(tmp_path):
    config = _config(tmp_path)
    config.config_path.write_text("[scheduling.task.broken\n", encoding="utf-8")

    note = _built(config)

    assert "could not be read" in note.text


def test_build_welcome_does_not_open_memory(tmp_path):
    config = _config(tmp_path)

    note = _built(config)

    assert not config.topics_path.exists()
    assert "nothing stored yet" in note.text


def test_welcome_says_memory_is_in_use_once_a_topic_is_saved(tmp_path):
    config = _config(tmp_path)
    config.topics_path.mkdir(parents=True)
    assert "Memory: nothing stored yet" in _built(config).text

    (config.topics_path / "travel.md").write_text("# travel\n", encoding="utf-8")
    assert "Memory: in use" in _built(config).text


def test_build_welcome_links_published_pages(tmp_path):
    import re
    from pathlib import Path

    docs = Path(__file__).resolve().parents[2] / "docs"
    links = re.findall(_PAGE_LINK, _built(_config(tmp_path)).text)

    assert len(links) == 3
    for slug in links:
        assert (docs / f"{slug}.md").is_file(), slug


async def test_create_opens_on_the_welcome_and_a_second_start_keeps_the_user_conversation(tmp_path):
    config = _config(tmp_path)
    first = await Assistant.create(config, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    assert first._book.session.metadata["title"] == "Welcome to Kokua"
    assert first._book.session.messages == []

    again = await Assistant.create(config, FakeChannel(), client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    assert len(again._book.summaries()) == 1


async def test_serve_offers_welcome_once(tmp_path):
    config = _config(tmp_path)
    channel = FakeChannel()
    assistant = await Assistant.create(config, channel, client_factory=lambda cid: MockAsyncModelClient(["ok"]))

    await assistant._serve_channel()
    assert channel.sent[0] == assistant._book.session.metadata["welcome"]["text"]
    assert channel.sent[1:4] == [f"  > {line}" for line in welcome.SUGGESTIONS]
    offered = len(channel.sent)

    # The user has written in: a later serve of this conversation has nothing to offer.
    session = assistant._book.session
    session.messages.append({"role": "user", "content": "hi"})
    assistant._book.save(session)
    await assistant._serve_channel()
    assert len(channel.sent) == offered


async def test_serve_offers_nothing_without_a_welcome(tmp_path):
    config = _config(tmp_path)
    channel = FakeChannel()
    assistant = await Assistant.create(config, channel, client_factory=lambda cid: MockAsyncModelClient(["ok"]))
    session = assistant._book.session
    session.metadata.pop("welcome")
    assistant._book.save(session)

    await assistant._serve_channel()

    assert channel.sent == []


@pytest.mark.parametrize("name", ["about-you", "daily-tasks"])
def test_a_suggested_setup_skill_tells_a_start_request_from_its_own_opening(name):
    """The welcome's first two requests ask for a conversation of its own, so the skill they match has to
    send the model to `start_conversation` there, and to the procedure in the conversation that opens,
    whose first message is the opening text `Assistant._start_opening` writes."""
    from pathlib import Path

    path = Path(welcome.__file__).resolve().parents[1] / "setup_skills" / name / "SKILL.md"
    text = " ".join(path.read_text("utf-8").split())
    assert f"call `start_conversation` with `skill` set to `{name}`" in text
    assert f'"Use the `{name}` skill to begin."' in text


def test_setup_skills_call_only_tools_the_entry_agent_can_reach():
    """A renamed tool would silently break a skill, so every tool a SKILL.md says to call is checked against
    the inventory `tests/core/test_build.py` pins for the shipped entry agent."""
    import re
    from pathlib import Path

    from tests.core.test_build import ENTRY_AGENT_TOOLS, LOADER_TOOLS, STORE_TOOLS

    reachable = {name for group in (ENTRY_AGENT_TOOLS, STORE_TOOLS) for names in group.values() for name in names}
    reachable |= LOADER_TOOLS
    root = Path(welcome.__file__).resolve().parents[1] / "setup_skills"
    called = set()
    for name in welcome.SETUP_SKILLS:
        text = (root / name / "SKILL.md").read_text("utf-8")
        called |= set(re.findall(r"[Cc]all\s+`(\w+)`", text))
        called |= {tool for tool in LOADER_TOOLS if f"`{tool}`" in text}
    assert {"start_conversation", "schedule_task", "update_profile", "load_tools"} <= called
    assert called <= reachable, called - reachable


def test_setup_skill_lines_stay_within_the_line_length():
    from pathlib import Path

    root = Path(welcome.__file__).resolve().parents[1] / "setup_skills"
    for name in welcome.SETUP_SKILLS:
        for number, line in enumerate((root / name / "SKILL.md").read_text("utf-8").splitlines(), 1):
            # The frontmatter description is one line by the format's own rule.
            if not line.startswith("description:"):
                assert len(line) <= 120, f"{name}/SKILL.md:{number}"
