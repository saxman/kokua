"""The profile toolset: a small file the user's essentials live in, embedded in every turn's system message."""

from __future__ import annotations

import os

from kokua.config.schema import AssistantConfig
from kokua.toolsets.profile import PROFILE_CAP, TOOLSET, make_profile_tools, profile_guidance


def _config(tmp_path) -> AssistantConfig:
    return AssistantConfig(data_dir=tmp_path, model="anthropic:claude-sonnet-4-6")


def _tools(path, on_write=lambda: None):
    return {fn.__name__: fn for fn in make_profile_tools(path, on_write)}


def test_guidance_embeds_profile(tmp_path):
    config = _config(tmp_path)
    config.profile_path.write_text("Name: Ada", encoding="utf-8")
    guidance = profile_guidance(config)
    assert "Name: Ada" in guidance
    assert "What the user has told you about themselves" in guidance


def test_guidance_without_profile_names_update_profile(tmp_path):
    assert "update_profile" in profile_guidance(_config(tmp_path))


def test_guidance_truncates_oversize_hand_edit(tmp_path):
    config = _config(tmp_path)
    config.profile_path.write_text("a" * 1999 + "b" * 501, encoding="utf-8")
    guidance = profile_guidance(config)
    assert "a" * 1999 + "b" in guidance
    assert "a" * 1999 + "bb" not in guidance
    assert "500 characters over" in guidance


def test_update_profile_refuses_over_cap(tmp_path):
    path = _config(tmp_path).profile_path
    path.write_text("keep", encoding="utf-8")
    tools = _tools(path)
    result = tools["update_profile"]("x" * (PROFILE_CAP + 1))
    assert "2001" in result and "2000" in result
    assert path.read_text(encoding="utf-8") == "keep"


def test_update_profile_writes_and_calls_on_write(tmp_path):
    path = _config(tmp_path).profile_path
    calls = []
    tools = _tools(path, lambda: calls.append(1))
    tools["update_profile"]("Name: Ada")
    assert path.read_text(encoding="utf-8") == "Name: Ada"
    assert calls == [1]
    assert tools["read_profile"]() == "Name: Ada"


def test_update_profile_refuses_after_hand_edit(tmp_path):
    path = _config(tmp_path).profile_path
    path.write_text("one", encoding="utf-8")
    tools = _tools(path)
    path.write_text("two", encoding="utf-8")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000_000))
    assert "read_profile" in tools["update_profile"]("x")
    assert path.read_text(encoding="utf-8") == "two"
    assert tools["read_profile"]() == "two"
    tools["update_profile"]("x")
    assert path.read_text(encoding="utf-8") == "x"


def test_toolset_is_cross_cutting_with_computed_guidance():
    assert TOOLSET.cross_cutting
    assert TOOLSET.compute_guidance is profile_guidance


def test_guidance_that_follows_does_not_continue_on_the_profiles_last_line(tmp_path):
    config = _config(tmp_path)
    config.profile_path.write_text("Timezone: Pacific", encoding="utf-8")
    joined = profile_guidance(config) + " You can see the user's other conversations."
    assert "<profile>\nTimezone: Pacific\n</profile>\n" in joined
    assert "Pacific You" not in joined
    assert joined.index("</profile>") < joined.index("You can see")


def test_guidance_survives_a_profile_that_is_not_utf8(tmp_path):
    config = _config(tmp_path)
    config.profile_path.write_bytes(b"Name: Ada \xff\xfe")
    assert "Name: Ada" in profile_guidance(config)


def test_guidance_names_the_path_of_an_unreadable_profile(tmp_path, monkeypatch):
    config = _config(tmp_path)
    config.profile_path.write_text("Name: Ada", encoding="utf-8")

    def refuse(self, *args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(type(config.profile_path), "read_text", refuse)
    assert str(config.profile_path) in profile_guidance(config)
    assert str(config.profile_path) in _tools(config.profile_path)["read_profile"]()
