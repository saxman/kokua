"""The setup skills are copied in once, on a first run, and never over a copy the user already has."""

from __future__ import annotations

import pytest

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


def test_setup_skill_links_name_published_pages():
    import re
    from pathlib import Path

    docs = Path(__file__).resolve().parents[2] / "docs"
    links = []
    for name in welcome.SETUP_SKILLS:
        text = (Path(welcome.__file__).resolve().parents[1] / "setup_skills" / name / "SKILL.md").read_text("utf-8")
        links += re.findall(r"https://saxman\.info/kokua/([\w/-]+?)/(?=[\s)]|$)", text)
    assert links
    for slug in links:
        assert (docs / f"{slug}.md").is_file() or (docs / slug / "index.md").is_file(), slug
