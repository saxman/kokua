"""The skills a first run installs, which guide the conversations the welcome suggests.

They ship inside the package, unlike the repository's ``skills/``, because a first run has to work from a
wheel: the welcome points a new user at them before they have any reason to have cloned anything. They are
copied only when no sessions file exists yet, and never over a folder that is already there, so a user's
edit is not undone.
"""

from __future__ import annotations

import shutil
from importlib.resources import as_file, files

from kokua.config import AssistantConfig

SETUP_SKILLS = ("about-you", "daily-tasks", "kokua-tour")


def install_setup_skills(config: AssistantConfig) -> list[str]:
    """Copy each setup skill missing from the skills folder into it, and return the names copied."""
    copied = []
    for name in SETUP_SKILLS:
        destination = config.skills_dir / name
        if destination.exists():
            continue
        with as_file(files("kokua") / "setup_skills" / name) as source:
            shutil.copytree(source, destination)
        copied.append(name)
    return copied
