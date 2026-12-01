"""The side-effect-free config check and the report of what changed."""

import pytest

from kokua.config.file import ConfigError
from kokua.config.paths import config_path
from kokua.config.schema import AgentConfig, AssistantConfig
from kokua.core import lifecycle
from kokua.core.lifecycle import ChangeReport, flatten_toml, prepare

STARTUP = "[assistant]\ngenerate_titles = true\n"


def valid_config(**overrides):
    return AssistantConfig(agents={"assistant": AgentConfig(available=["time"])}, **overrides)


def check(now_text, *, config=None, resolve=None, flag_keys=frozenset(), pinned=None, running=None, startup=STARTUP):
    config_path().write_text(now_text, encoding="utf-8")
    config = config or valid_config()
    return prepare(
        running or config,
        resolve or (lambda: config),
        startup_text=startup,
        flag_keys=flag_keys,
        pinned_toolsets=lifecycle.installed_toolset_names() if pinned is None else pinned,
    )


def test_prepare_reports_changed_keys():
    prepared = check("[assistant]\ngenerate_titles = false\n")
    assert prepared.report.changed == ("assistant.generate_titles",)
    assert prepared.errors == ()
    assert prepared.config is not None
    assert prepared.text == "[assistant]\ngenerate_titles = false\n"


def test_prepare_marks_locked_keys():
    running = valid_config(locked_config_keys=["agents.*"])
    prepared = check('[agents.coder.tools]\navailable = ["web"]\n', running=running)
    assert "agents.coder.tools.available" in prepared.report.locked


def test_prepare_lists_process_level_keys():
    prepared = check("[web]\nport = 9000\n")
    assert "web.port" in prepared.report.process_level
    assert "web.port" in prepared.report.changed


def test_prepare_lists_flag_overridden_keys():
    prepared = check('[assistant]\nmodel = "x:y"\n', flag_keys=frozenset({"assistant.model"}))
    assert "assistant.model" in prepared.report.flag_overridden


def test_prepare_reports_plugin_drift(monkeypatch):
    pinned = lifecycle.installed_toolset_names()
    monkeypatch.setattr(lifecycle, "installed_toolset_names", lambda: pinned | {"newthing"})
    prepared = check(STARTUP, pinned=pinned)
    assert prepared.report.plugins_added == ("newthing",)
    assert prepared.report.plugins_removed == ()
    assert not prepared.report.empty


def test_prepare_refuses_unknown_toolset():
    config = AssistantConfig(agents={"assistant": AgentConfig(available=["nosuchtoolset"])})
    prepared = check(STARTUP, config=config)
    assert prepared.errors
    assert "nosuchtoolset" in prepared.errors[0]
    assert prepared.config is None


def test_prepare_refuses_malformed_gate_entry():
    from kokua.core.agents import gate_entry_grammar_fault

    config = valid_config(default_confirm=["a.b.c"])
    prepared = check(STARTUP, config=config)
    assert gate_entry_grammar_fault("a.b.c") in prepared.errors[0]
    assert prepared.config is None


def test_prepare_refuses_gate_entry_naming_no_toolset():
    prepared = check(STARTUP, config=valid_config(default_confirm=["nosuch.tool"]))
    assert "nosuch" in prepared.errors[0]


@pytest.mark.parametrize("error", [ConfigError("bad toml"), FileNotFoundError("config.toml is gone")])
def test_prepare_turns_parse_and_io_errors_into_errors(error):
    def resolve():
        raise error

    prepared = check(STARTUP, resolve=resolve)
    assert str(error) in prepared.errors[0]
    assert prepared.config is None


def test_prepare_reports_invalid_toml_in_the_file():
    prepared = check("[assistant\n")
    assert prepared.config is None
    assert "TOML" in prepared.errors[0]


def test_prepare_opens_nothing(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("prepare must open nothing")

    monkeypatch.setattr("kokua.registry.context.LiveState", boom)
    monkeypatch.setattr("kokua.registry.context.SemanticMemoryStore", boom)
    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", boom)
    assert check(STARTUP).errors == ()


def test_flatten_toml_keeps_array_of_tables_whole():
    text = '[agents.coder.tools]\navailable = ["web"]\n\n[[mcp.server]]\nname = "a"\n\n[[mcp.server]]\nname = "b"\n'
    flat = flatten_toml(text)
    assert flat["agents.coder.tools.available"] == ["web"]
    assert flat["mcp.server"] == [{"name": "a"}, {"name": "b"}]


def test_empty_report():
    assert ChangeReport().empty


def test_note_round_trip_and_consume_deletes(tmp_path):
    path = tmp_path / "data" / "lifecycle-note.json"
    lifecycle.write_note(path, lifecycle.Note(conversation_id="abc", text="Reloaded."))

    assert lifecycle.consume_note(path) == lifecycle.Note(conversation_id="abc", text="Reloaded.")
    assert not path.exists()
    assert lifecycle.consume_note(path) is None


def test_consume_note_drops_malformed_file(tmp_path):
    path = tmp_path / "lifecycle-note.json"
    path.write_text("{not json", encoding="utf-8")

    assert lifecycle.consume_note(path) is None
    assert not path.exists()


def test_consume_note_drops_a_file_with_the_wrong_shape(tmp_path):
    path = tmp_path / "lifecycle-note.json"
    path.write_text('{"conversation_id": 3, "text": "x"}', encoding="utf-8")

    assert lifecycle.consume_note(path) is None
    assert not path.exists()
