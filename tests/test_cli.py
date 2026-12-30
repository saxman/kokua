"""The CLI surface: argument parsing and the defaults < file < flags precedence."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest


from kokua.cli import build_arg_parser, resolve_config
from kokua.config import paths
from tests.channels import _config


def test_arg_parser_defaults():
    args = build_arg_parser().parse_args([])
    assert args.model is None
    assert args.config is None
    assert args.frontend is None  # resolve_config falls back to the "cli" default


def test_default_config_lives_under_state_dir():
    cfg = resolve_config(build_arg_parser().parse_args([]))
    assert cfg.data_dir == paths.data_dir()
    assert cfg.frontend == "cli"


def test_arg_parser_overrides():
    args = build_arg_parser().parse_args(
        [
            "--model",
            "anthropic:claude-sonnet-4-6",
            "--frontend",
            "web",
            "--host",
            "0.0.0.0",
            "--port",
            "9000",
        ]
    )
    cfg = resolve_config(args)
    assert cfg.model == "anthropic:claude-sonnet-4-6"
    assert cfg.frontend == "web"
    assert cfg.host == "0.0.0.0"
    assert cfg.port == 9000


def test_system_flag_sets_the_override_not_the_fallback():
    """--system lands in system_message_override, distinct from system_message (the [assistant].
    system_message fallback), so an override can be told apart from that field merely being at its
    default. tests/toolsets/test_guidance.py covers the assembly-time half of that hop."""
    cfg = resolve_config(build_arg_parser().parse_args(["--system", "Be terse."]))
    assert cfg.system_message_override == "Be terse."


def test_system_flag_unset_leaves_no_override():
    assert resolve_config(build_arg_parser().parse_args([])).system_message_override is None


def test_two_mcp_urls_on_one_host_get_distinct_names():
    """Two endpoints on one host derive the same base name (see mcp.servers.name_from_url); the flag has
    to disambiguate them itself, since there is no way to name a --mcp-derived server explicitly."""
    args = build_arg_parser().parse_args(
        ["--mcp", "https://broker.example.com/mcp/quotes", "--mcp", "https://broker.example.com/mcp/orders"]
    )
    servers = resolve_config(args).mcp_servers
    names = [s.name for s in servers]
    assert names == ["broker-example-com", "broker-example-com-2"]

    from kokua.config.schema import AgentConfig, AssistantConfig
    from kokua.core.agents import build_registry

    config = AssistantConfig(
        agents={"assistant": AgentConfig(available=names)},
        entry_agent="assistant",
        mcp_servers=servers,
    )
    registry = build_registry(config)  # must not raise a collision
    assert set(names) <= set(registry)


def test_confirm_tools_flag_parses():
    cfg = resolve_config(build_arg_parser().parse_args(["--confirm-tools", "add_skill_script, execute_python"]))
    assert cfg.default_confirm == ["add_skill_script", "execute_python"]


def test_confirm_tools_flag_empty_disables():
    assert resolve_config(build_arg_parser().parse_args(["--confirm-tools", ""])).default_confirm == []


def test_cli_frontend_reports_model_client_error(tmp_path, monkeypatch, capsys):
    from kokua.core.assistant import ModelClientError
    from kokua.frontends import cli as cli_frontend

    async def boom(*args, **kwargs):
        raise ModelClientError("no default could be resolved; set AIMU_LANGUAGE_MODEL")

    monkeypatch.setattr(cli_frontend.Assistant, "create", boom)
    args = build_arg_parser().parse_args([])
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    with pytest.raises(SystemExit) as exc:
        asyncio.run(cli_frontend.run(_config(tmp_path), args))
    assert exc.value.code == 1
    assert "no default could be resolved" in capsys.readouterr().err


# --- main() dispatch --------------------------------------------------------------------------


def _run_main(monkeypatch, argv: list[str], expect_exit: int | None = None):
    """Run `main()` with argv. Pass ``expect_exit`` for a subcommand that exits with a status code."""
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr("sys.argv", ["kokua", *argv])
    from kokua.cli import main

    if expect_exit is None:
        return main()
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == expect_exit
    return None


def test_main_lists_frontends(monkeypatch, capsys):
    _run_main(monkeypatch, ["--list-frontends"])
    out = capsys.readouterr().out
    assert "cli:" in out and "web:" in out


def test_main_lists_every_provider_kind_of_toolset(monkeypatch, capsys):
    """The single namespace needs one discovery command, so this lists the whole registry rather than the
    plugin entry points: a list omitting the built-in groups and core capabilities would read as "web and
    scheduling are not available to you", which is the opposite of true. Asserted one name per provider
    kind so the flag cannot silently narrow back to plugins only."""
    path = paths.config_path()
    path.write_text(
        path.read_text(encoding="utf-8") + '\n[[mcp.server]]\nurl = "https://broker/mcp"\nname = "stocks"\n',
        encoding="utf-8",
    )
    _run_main(monkeypatch, ["--list-toolsets"])
    out = capsys.readouterr().out

    assert "web:" in out  # a wrapper over an AIMU tool group
    assert "scheduling:" in out  # a Kokua capability over one of its own subsystems
    assert "aimu_agents:" in out  # a toolset carrying a whole AIMU agent
    assert "stocks:" in out  # a server configured in [[mcp.server]]
    # Grouped, because a flat list of names would not tell a user where any of them comes from. Every
    # shipped toolset now arrives through the one entry-point group, so they share a heading; what the
    # grouping still separates is a shipped toolset from a configured server, an installed skill, and a
    # third party's package. No third-party plugin is installed in this test environment, so "plugin:"
    # itself is not asserted here; test_agents.py's collision test covers that label with a synthetic one.
    for provider in ("built-in toolset:", "MCP server:"):
        assert provider in out, provider


def test_listing_frontends_does_not_read_the_config(monkeypatch, capsys):
    """Which front ends exist is a property of the install, not of config.toml, so this listing answers
    before anything is configured. (--list-toolsets deliberately differs: the registry it prints depends
    on the file, so it resolves the config first.)"""

    def explode(*args, **kwargs):
        raise AssertionError("main() built a config/assistant for a plain listing")

    monkeypatch.setattr("kokua.cli.resolve_config", explode)
    _run_main(monkeypatch, ["--list-frontends"])
    assert "cli:" in capsys.readouterr().out


def test_main_reports_an_unknown_frontend_with_the_available_ones(monkeypatch, tmp_path):
    import pytest

    from kokua.config import file as settings

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(settings.example_text(), encoding="utf-8")  # config is required
    with pytest.raises(KeyError) as caught:
        _run_main(monkeypatch, ["--frontend", "nope"])
    message = str(caught.value)
    assert "nope" in message and "cli" in message  # names the miss and lists the choices


def test_main_reports_a_missing_config_without_a_traceback(monkeypatch, capsys, tmp_path):
    """Starting with no config.toml is now the ordinary first-run mistake, so it has to read as an
    instruction rather than as a crash."""
    import pytest

    from kokua.config import paths

    paths.config_path().unlink()
    with pytest.raises(SystemExit) as caught:
        _run_main(monkeypatch, [])
    assert caught.value.code != 0
    err = capsys.readouterr().err
    assert "config file not found" in err
    assert "kokua config init" in err
    assert "Traceback" not in err


def test_main_reports_a_config_with_no_agents_without_a_traceback(monkeypatch, capsys):
    import pytest

    from kokua.config import paths

    # configure_logging runs before the front end and calls faulthandler.enable(), which needs a real
    # stderr file descriptor that pytest's capture does not provide. Logging is not what is under test.
    monkeypatch.setattr("kokua.cli.configure_logging", lambda config: None)
    paths.config_path().write_text('[assistant]\nagent = "assistant"\n', encoding="utf-8")
    with pytest.raises(SystemExit) as caught:
        _run_main(monkeypatch, ["--frontend", "cli"])
    assert caught.value.code != 0
    err = capsys.readouterr().err
    assert "[agents." in err and "Traceback" not in err


# ---------------------------------------------------------------------------
# kokua skills
#
# The bundled skills ship with the repository rather than the package, so both commands work from a
# checkout and say where to get one otherwise. Both run before the preflight: copying files needs no
# AIMU surface, so an out-of-date sibling should not block installing a skill.
# ---------------------------------------------------------------------------


def test_skills_list_names_every_bundled_skill_with_its_description(monkeypatch, capsys):
    _run_main(monkeypatch, ["skills", "list"], expect_exit=0)
    out = capsys.readouterr().out
    for name in ("dice-roller", "email-report", "markdown-to-pdf"):
        assert name in out
    assert "Render Markdown to a PDF" in out  # the description, read from the frontmatter


def test_cli_lists_packaged_setup_skills(monkeypatch, capsys):
    monkeypatch.setattr("kokua.cli._bundled_skills_dir", lambda: None)
    _run_main(monkeypatch, ["skills", "list"], expect_exit=0)
    out = capsys.readouterr().out
    for name in ("about-you", "daily-tasks", "kokua-tour"):
        assert name in out


def test_skills_list_header_does_not_name_the_checkout(monkeypatch, capsys):
    _run_main(monkeypatch, ["skills", "list"], expect_exit=0)
    header = capsys.readouterr().out.splitlines()[0]
    assert header == "Skills. Install with `kokua skills install <name>`."


def test_skills_install_works_from_the_packaged_copy_alone(monkeypatch, tmp_path, capsys):
    """No checkout (a wheel install): the setup skills still install from `kokua/setup_skills`."""
    from kokua.config import file as settings

    monkeypatch.setattr("kokua.cli._bundled_skills_dir", lambda: None)
    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(settings.example_text(), encoding="utf-8")

    _run_main(monkeypatch, ["skills", "install"], expect_exit=0)

    for name in ("about-you", "daily-tasks", "kokua-tour"):
        assert (tmp_path / "data" / "skills" / name / "SKILL.md").is_file()


def test_skills_install_copies_into_the_configured_skills_folder(monkeypatch, tmp_path, capsys):
    from kokua.config import file as settings

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(settings.example_text(), encoding="utf-8")

    _run_main(monkeypatch, ["skills", "install", "dice-roller"], expect_exit=0)

    installed = tmp_path / "data" / "skills" / "dice-roller"
    assert (installed / "SKILL.md").is_file()
    assert (installed / "scripts" / "roll.py").is_file()
    assert "dice-roller" in capsys.readouterr().out


def test_skills_install_refuses_to_overwrite_without_force(monkeypatch, tmp_path, capsys):
    from kokua.config import file as settings

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(settings.example_text(), encoding="utf-8")
    _run_main(monkeypatch, ["skills", "install", "dice-roller"], expect_exit=0)
    marker = tmp_path / "data" / "skills" / "dice-roller" / "EDITED"
    marker.write_text("a local edit", encoding="utf-8")
    capsys.readouterr()

    _run_main(monkeypatch, ["skills", "install", "dice-roller"], expect_exit=0)

    assert marker.is_file()  # a local edit survives, because nothing was overwritten
    assert "already installed" in capsys.readouterr().out


def test_skills_install_overwrites_with_force(monkeypatch, tmp_path):
    from kokua.config import file as settings

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(settings.example_text(), encoding="utf-8")
    _run_main(monkeypatch, ["skills", "install", "dice-roller"], expect_exit=0)
    marker = tmp_path / "data" / "skills" / "dice-roller" / "EDITED"
    marker.write_text("a local edit", encoding="utf-8")

    _run_main(monkeypatch, ["skills", "install", "dice-roller", "--force"], expect_exit=0)

    assert not marker.exists()  # replaced wholesale, so a stale file cannot linger


def test_skills_install_names_the_available_skills_on_a_typo(monkeypatch, tmp_path, capsys):
    from kokua.config import file as settings

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(settings.example_text(), encoding="utf-8")

    _run_main(monkeypatch, ["skills", "install", "dice-rollr"], expect_exit=1)

    out = capsys.readouterr().out
    assert "dice-rollr" in out
    assert "dice-roller" in out  # so the fix is in the same message as the mistake


def test_an_installed_skill_is_discoverable_in_the_namespace(monkeypatch, tmp_path, capsys):
    """Installing is only useful if the registry then sees it, which is what makes it declarable."""
    from kokua.config import file as settings

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(settings.example_text(), encoding="utf-8")
    _run_main(monkeypatch, ["skills", "install", "dice-roller"], expect_exit=0)
    capsys.readouterr()

    _run_main(monkeypatch, ["--list-toolsets"])

    out = capsys.readouterr().out
    assert "skill:" in out
    assert "dice-roller" in out


def test_main_web_reports_a_broken_agents_table_as_an_instruction(monkeypatch, tmp_path, capsys):
    """`kokua-web` reports an unresolvable [agents.*] table the way `kokua` does.

    The two console scripts reach the web front end by different routes, so the ConfigError that
    `main` prints as one line used to leave `main_web` dumping a traceback for the same mistake.
    """
    from kokua.config import file as settings

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    # Added to the shipped example rather than written out, so this exercises the real file.
    broken = _with_coder('available = ["fs", "nope", "time"]')(settings.example_text())
    (tmp_path / "config.toml").write_text(broken, encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["kokua-web"])

    from kokua.cli import main_web

    with pytest.raises(SystemExit) as excinfo:
        main_web()

    assert excinfo.value.code == 2
    assert "nope" in capsys.readouterr().err


def test_the_retired_plugins_flag_is_rejected():
    """Removed with `[assistant].load_plugins`, the setting it overrode. argparse refusing the flag is
    better than accepting one that no longer reaches anything."""
    with pytest.raises(SystemExit):
        build_arg_parser().parse_args(["--no-plugins"])


# --- config check -----------------------------------------------------------------------------


def _check(monkeypatch, tmp_path, transform=lambda text: text, argv=("config", "check")) -> int:
    """Write the shipped example with ``transform`` applied to $KOKUA_HOME and run the check on it."""
    from kokua.config import file as settings

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(transform(settings.example_text()), encoding="utf-8")
    with pytest.raises(SystemExit) as caught:
        _run_main(monkeypatch, list(argv))
    return caught.value.code


def test_config_check_reports_nothing_for_a_fresh_init_file(monkeypatch, tmp_path, capsys):
    """The file `kokua config init` writes is the baseline, so it has to come back clean: a report that
    found fault with the shipped scaffold would teach a first-time reader to ignore it."""
    code = _check(monkeypatch, tmp_path)

    out = capsys.readouterr().out
    assert code == 0
    assert "Nothing to report" in out
    assert str(tmp_path / "config.toml") in out
    assert "Startup checks all three." in out  # says what it cannot see, having started nothing


def test_config_check_reports_drift_and_exits_0(monkeypatch, tmp_path, capsys):
    """Drift is reported but does not fail the check: a list shortened on purpose is drift for good,
    and a check that could never pass for a deliberate choice teaches a script to ignore it."""

    def behind(text: str) -> str:
        return text.replace('    "documents.embedding_model",\n', "", 1)

    code = _check(monkeypatch, tmp_path, behind)

    out = capsys.readouterr().out
    assert code == 0
    assert "Drift from the shipped defaults (1)" in out
    assert '[security].locked_config_keys does not cover "documents.embedding_model"' in out
    assert "there is no migration command" in out


def test_config_check_names_the_lines_to_add_for_an_ungated_profile(monkeypatch, tmp_path, capsys):
    """The advice comes from `core.approval.confirm_advice`, the same wording the startup notice uses,
    so a user who saw one and runs the other is told the same edit."""
    code = _check(monkeypatch, tmp_path, lambda text: text.replace('    "profile.update_profile",\n', "", 1))

    out = capsys.readouterr().out
    assert code == 1
    assert "Safety gaps (1)" in out
    assert 'add "profile.update_profile" to [assistant.tools].confirm.' in out


def test_config_check_names_the_line_to_add_for_ungated_memory_edits(monkeypatch, tmp_path, capsys):
    code = _check(monkeypatch, tmp_path, lambda text: text.replace('    "memory.edit_topic",\n', "", 1))

    out = capsys.readouterr().out
    assert code == 1
    assert 'add "memory.edit_topic" to [assistant.tools].confirm.' in out


def test_config_check_says_a_deferred_profile_is_not_in_context_and_exits_0(monkeypatch, tmp_path, capsys):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "profile.md").write_text("Name: Ana", encoding="utf-8")

    def defer(text: str) -> str:
        assert text.count('resident = ["memory", "profile", ') == 1
        return text.replace('resident = ["memory", "profile", ', 'resident = ["memory", ', 1)

    code = _check(monkeypatch, tmp_path, defer)

    out = capsys.readouterr().out
    assert code == 0
    assert "profile is not in context" in out and "[agents.assistant.tools].resident" in out


def test_config_check_exits_2_naming_what_would_fail_startup(monkeypatch, tmp_path, capsys):
    code = _check(monkeypatch, tmp_path, lambda text: text.replace('"benchmark",', '"nope",', 1))

    captured = capsys.readouterr()
    assert code == 2
    assert "would not start" in captured.err and "nope" in captured.err
    assert captured.out == ""


def test_config_check_exits_2_for_an_entry_naming_a_toolset_no_agent_declares(monkeypatch, tmp_path, capsys):
    code = _check(monkeypatch, tmp_path, lambda text: text.replace('"config", "mcp", ', '"config", ', 1))

    captured = capsys.readouterr()
    assert code == 2
    assert "would not start: startup refuses 1 approval entry." in captured.err
    assert "[assistant.tools].confirm: 'mcp.add_mcp_server' names the 'mcp' toolset, which no agent declares" in (
        captured.err
    )
    assert captured.out == ""


def test_config_check_exits_2_for_a_missing_file(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    with pytest.raises(SystemExit) as caught:
        _run_main(monkeypatch, ["config", "check"])

    assert caught.value.code == 2
    assert "config file not found" in capsys.readouterr().err


def test_config_check_reads_the_file_named_by_path(monkeypatch, tmp_path, capsys):
    """`--path` picks the file to check exactly as `config init --path` picks the file to write."""
    from kokua.config import file as settings

    elsewhere = tmp_path / "elsewhere.toml"
    elsewhere.write_text(settings.example_text(), encoding="utf-8")
    monkeypatch.setenv("KOKUA_HOME", str(tmp_path / "unwritten"))

    with pytest.raises(SystemExit) as caught:
        _run_main(monkeypatch, ["config", "check", "--path", str(elsewhere)])

    assert caught.value.code == 0
    assert str(elsewhere) in capsys.readouterr().out


def test_config_check_builds_nothing(monkeypatch, tmp_path):
    """Read-only and offline: no toolset is built, no model client is constructed, and the session
    store is never opened, so the check answers with the model server down."""

    def refuse(*args, **kwargs):
        raise AssertionError("kokua config check must build nothing")

    monkeypatch.setattr("kokua.registry.registry.build_tools", refuse)
    monkeypatch.setattr("kokua.core.build.build_tools", refuse)
    monkeypatch.setattr("kokua.core.build.build_model_client", refuse)
    monkeypatch.setattr("kokua.cli.TinyDBSessionStore", refuse)

    assert _check(monkeypatch, tmp_path) == 0


# --- export -----------------------------------------------------------------------------------


def _seeded_home(monkeypatch, tmp_path, messages, metadata=None, key="abcdef0123456789"):
    """A KOKUA_HOME holding a config and one stored conversation, and that conversation's key.

    Calling this more than once against the same `tmp_path` (with a different `key`) seeds a second
    conversation into the same store, which is how the ambiguous-prefix test below gets two real,
    store-saved sessions sharing a fragment rather than two hand-built ones.
    """
    from aimu.sessions import Session, TinyDBSessionStore

    from kokua.config import file as settings  # the alias this file already uses, see line 170

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    config_path = tmp_path / "config.toml"
    if not config_path.exists():
        config_path.write_text(settings.example_text(), encoding="utf-8")
    sessions_path = tmp_path / "data" / "sessions.json"
    sessions_path.parent.mkdir(parents=True, exist_ok=True)
    store = TinyDBSessionStore(str(sessions_path))
    meta = {"created_at": "2026-08-25T14:00:00", "updated_at": "2026-08-25T15:00:00", "title": "A run"}
    meta.update(metadata or {})
    session = Session(key=key, metadata=meta, messages=list(messages))
    store.save(session)
    return session.key


_TWO_MESSAGES = [
    {"role": "user", "content": "what is it", "timestamp": "2026-08-25T14:19:07"},
    {"role": "assistant", "content": "it is this", "timestamp": "2026-08-25T14:19:59"},
]


def test_export_writes_a_markdown_file_and_prints_its_path(monkeypatch, tmp_path, capsys):
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    _run_main(monkeypatch, ["export", "latest"], expect_exit=0)
    printed = capsys.readouterr().out.strip()
    assert printed.endswith(".md")
    written = Path(printed).read_text(encoding="utf-8")
    assert written.startswith("# ")
    assert "it is this" in written


def test_export_resolves_a_unique_id_prefix(monkeypatch, tmp_path, capsys):
    """Anyone who read an id out of a listing will shorten it, so a prefix has to resolve."""
    key = _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    _run_main(monkeypatch, ["export", key[:8]], expect_exit=0)
    assert capsys.readouterr().out.strip().endswith(".md")


def test_export_to_stdout_with_a_dash(monkeypatch, tmp_path, capsys):
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    _run_main(monkeypatch, ["export", "latest", "-o", "-"], expect_exit=0)
    out = capsys.readouterr().out
    assert out.startswith("# ")
    assert "what is it" in out


def test_export_full_reads_a_spilled_sub_agent_response_back_off_disk(monkeypatch, tmp_path, capsys):
    """`_export` must pass `config.payloads_path` through to `render_markdown`: without it, `--full`
    on a conversation carrying a spilled sub-agent tool response (core/subagents.py) could only ever
    show the RESPONSE_PREVIEW_CHARS preview already stored in metadata, silently abridging what the
    flag promises to keep whole."""
    from kokua import payloads

    full_text = "w" * 9000
    reference = payloads.save_text(tmp_path / "data" / "payloads", full_text)
    key = _seeded_home(
        monkeypatch,
        tmp_path,
        [{"role": "user", "content": "go"}, {"role": "assistant", "content": "done"}],
        metadata={
            "subagent": {
                "0": [
                    {"id": "s1", "role": "worker", "task": "fetch", "status": "running"},
                    {
                        "id": "s1",
                        "append": {
                            "kind": "tool",
                            "name": "fetch_url",
                            "arguments": "{}",
                            "response": full_text[:4000],
                            "response_ref": reference,
                            "response_bytes": len(full_text),
                        },
                    },
                    {"id": "s1", "status": "done"},
                ]
            }
        },
    )
    _run_main(monkeypatch, ["export", key, "--full", "-o", "-"], expect_exit=0)
    assert full_text in capsys.readouterr().out


def test_export_of_an_unknown_id_reports_it_and_exits_nonzero(monkeypatch, tmp_path, capsys):
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    _run_main(monkeypatch, ["export", "999999999999"], expect_exit=2)
    assert "999999999999" in capsys.readouterr().err


def test_export_of_an_ambiguous_prefix_reports_the_count_and_writes_nothing(monkeypatch, tmp_path, capsys):
    """Two real, store-saved conversations sharing a fragment must not silently open either one:
    `resolve()` itself refuses to guess between them, and the message has to say so, distinctly from
    an unknown id, or a reader goes hunting for a typo that isn't there."""
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES, key="abcdef01aaaaaaaa")
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES, key="abcdef01bbbbbbbb")

    _run_main(monkeypatch, ["export", "abcdef01"], expect_exit=2)

    err = capsys.readouterr().err
    assert "2" in err  # names how many conversations shared the fragment
    assert "abcdef01" in err
    assert "no conversation found" not in err  # distinct from the unknown-id message above
    # Neither candidate was opened: `_export` never reaches the write step on this path, so the
    # downloads folder it would have written into was never even created.
    assert not (tmp_path / "data" / "downloads").exists()


def test_export_reports_a_busy_store_rather_than_a_truncated_conversation(monkeypatch, tmp_path, capsys):
    """TinyDB rewrites the whole file on save, so a read racing the daemon's persist can land on a
    partial one. Presenting half a conversation as the conversation is the failure to avoid."""
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)

    def torn(*args, **kwargs):
        raise ValueError("Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr("kokua.cli.TinyDBSessionStore", torn)
    _run_main(monkeypatch, ["export", "latest"], expect_exit=2)
    assert "busy" in capsys.readouterr().err.lower()


def test_export_builds_no_assistant(monkeypatch, tmp_path):
    """`export` never reaches `Assistant.create`, since an export must work with the model server down.

    Narrow to what this actually checks: patching `Assistant.create` alone does not prove no model
    client or agent is built by any other route (a direct `aio.client()` call would pass this test
    undetected). It pins the one construction path `_export` is documented to avoid.
    """
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)

    def boom(*args, **kwargs):
        raise AssertionError("export must not build an assistant")

    monkeypatch.setattr("kokua.core.assistant.Assistant.create", boom)
    _run_main(monkeypatch, ["export", "latest", "-o", "-"], expect_exit=0)


def test_export_full_and_trimmed_land_in_different_files(monkeypatch, tmp_path, capsys):
    """`kokua export X --full` then `kokua export X` must not leave one file.

    The CLI derives its default path the same way the `export_conversation` tool does, so it had the
    same collision: the second run replaced the full export with a trimmed one, under a name that
    says nothing about which it is.
    """
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)

    _run_main(monkeypatch, ["export", "latest", "--full"], expect_exit=0)
    full_path = capsys.readouterr().out.strip()
    _run_main(monkeypatch, ["export", "latest"], expect_exit=0)
    trimmed_path = capsys.readouterr().out.strip()

    assert full_path != trimmed_path
    assert Path(full_path).exists()
    assert Path(trimmed_path).exists()


def test_export_output_flag_still_wins_over_the_fidelity_name(monkeypatch, tmp_path, capsys):
    """`-o` names the file outright, so fidelity never renames what the caller asked for."""
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    target = tmp_path / "mine.md"

    _run_main(monkeypatch, ["export", "latest", "--full", "-o", str(target)], expect_exit=0)

    assert capsys.readouterr().out.strip() == str(target)
    assert target.exists()


def test_export_turn_prints_the_per_turn_document(monkeypatch, tmp_path, capsys):
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    _run_main(monkeypatch, ["export", "latest", "--turn", "1", "-o", "-"], expect_exit=0)
    out = capsys.readouterr().out
    assert out.startswith("# A run: turn 1")
    assert "what is it" in out


def test_export_turn_out_of_range_exits_two_with_the_range(monkeypatch, tmp_path, capsys):
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    _run_main(monkeypatch, ["export", "latest", "--turn", "9"], expect_exit=2)
    assert "turns 1 to 1" in capsys.readouterr().err


def test_export_turn_default_path_ends_in_turn_suffix(monkeypatch, tmp_path, capsys):
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    _run_main(monkeypatch, ["export", "latest", "--turn", "1", "--full"], expect_exit=0)
    assert capsys.readouterr().out.strip().endswith(".turn-1.md")


def test_export_turn_with_full_notes_on_stderr_that_full_has_no_effect(monkeypatch, tmp_path, capsys):
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    _run_main(monkeypatch, ["export", "latest", "--turn", "1", "--full", "-o", "-"], expect_exit=0)
    captured = capsys.readouterr()
    assert "--full has no effect with --turn" in captured.err
    assert "--full" not in captured.out


def test_export_turn_without_full_prints_no_note_and_says_when_no_calls_were_recorded(monkeypatch, tmp_path, capsys):
    _seeded_home(monkeypatch, tmp_path, _TWO_MESSAGES)
    _run_main(monkeypatch, ["export", "latest", "--turn", "1", "-o", "-"], expect_exit=0)
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "_No model calls were recorded for this turn._" in captured.out


# --- kokua agents and the startup summary -----------------------------------------------------


def _write_example_config(monkeypatch, tmp_path, transform=lambda text: text):
    from kokua.config import file as settings

    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(transform(settings.example_text()), encoding="utf-8")


def _with_coder(tools: str):
    """A transform declaring a `coder` the shipped assistant delegates to, with ``tools`` as its tools table.

    The shipped example is a single agent, so a test about a worker's table adds one rather than editing a
    line the example no longer has. Anchored on the `[agents.assistant]` header, the one line of that
    table no edit to its keys can move.
    """

    def transform(text: str) -> str:
        anchor = "[agents.assistant]\n"
        assert anchor in text, "the shipped example lost its [agents.assistant] header"
        text = text.replace(anchor, anchor + 'delegates_to = ["coder"]\n', 1)
        return text + f'\n[agents.coder]\ndescription = "Writes code."\n[agents.coder.tools]\n{tools}\n'

    return transform


def test_summary_line_per_agent():
    from kokua.cli import access_summary_lines
    from kokua.registry.registry import register
    from kokua.config.schema import AgentConfig

    config = _config(
        Path("/tmp"),
        agents={
            "assistant": AgentConfig(available=[f"a{n}" for n in range(12)], resident=[f"a{n}" for n in range(7)]),
            "coder": AgentConfig(available=[f"b{n}" for n in range(5)], confirm=["compute.run_command"], review=[]),
        },
        default_confirm=["x", "y", "z"],
        default_review=["p", "q", "r"],
    )

    assert access_summary_lines(config, register([])) == [
        "assistant: 12 available, 7 resident, 3 confirm, 3 review (from [assistant.tools])",
        "coder: 5 available, 5 resident, 1 confirm, 0 review (from [agents.coder.tools])",
    ]


def test_agents_command_prints_each_agents_three_axes(monkeypatch, tmp_path, capsys):
    _write_example_config(monkeypatch, tmp_path)

    _run_main(monkeypatch, ["agents"])

    out = capsys.readouterr().out
    assert "assistant\n  available: " in out
    assert "  resident:  memory, profile, config, conversations, planning, time, web" in out
    confirm = (
        "skills.add_skill_script, mcp.add_mcp_server, config.update_config, profile.update_profile, "
        "memory.edit_topic, documents.save_document, documents.edit_document, documents.delete_document, documents.add_document_collection, fs, lifecycle"
    )
    review = "compute.run_command, compute.execute_python, fs_write"
    assert f"  confirm:   {confirm}  (from [assistant.tools])" in out
    assert f"  review:    {review}  (from [assistant.tools])" in out
    assert f"composed workers, confirm (from [assistant.tools]): {confirm}" in out
    assert f"composed workers, review (from [assistant.tools]): {review}" in out


def test_agents_command_says_an_agent_without_a_resident_list_holds_everything(monkeypatch, tmp_path, capsys):
    """No `resident` key means every available toolset is resident, which the command says in words rather
    than repeating the available list, so a reader can tell "declared all of them" from "declared none"."""
    _write_example_config(monkeypatch, tmp_path, _with_coder('available = ["fs", "time"]'))

    _run_main(monkeypatch, ["agents"])

    out = capsys.readouterr().out
    assert "coder\n  available: fs, time\n  resident:  every available toolset" in out


def test_agents_command_shows_a_declared_pair_source(monkeypatch, tmp_path, capsys):
    declare_pair = _with_coder('available = ["fs", "compute", "time"]\nconfirm = ["compute.run_command"]\nreview = []')
    _write_example_config(monkeypatch, tmp_path, declare_pair)

    _run_main(monkeypatch, ["agents"])

    assert "  confirm:   compute.run_command  (from [agents.coder.tools])" in capsys.readouterr().out


_declare_coder_all = _with_coder('available = "all"\nresident = ["time"]')


def _coder_config_and_registry():
    from kokua.core.agents import build_registry

    config = resolve_config(build_arg_parser().parse_args([]))
    return config, build_registry(config)


def test_agents_command_expands_all_in_trust_order(monkeypatch, tmp_path, capsys):
    from kokua.core.agents import available_for

    _write_example_config(monkeypatch, tmp_path, _declare_coder_all)
    config, registry = _coder_config_and_registry()
    expanded = available_for(config, registry, "coder")

    _run_main(monkeypatch, ["agents"])

    out = capsys.readouterr().out
    assert f"  available: all ({len(expanded)}): {', '.join(expanded)}" in out
    assert "  resident:  time" in out


def test_summary_counts_an_all_agent(monkeypatch, tmp_path):
    from kokua.cli import access_summary_lines
    from kokua.core.agents import available_for

    _write_example_config(monkeypatch, tmp_path, _declare_coder_all)
    config, registry = _coder_config_and_registry()
    expanded = available_for(config, registry, "coder")

    lines = access_summary_lines(config, registry)

    coder = next(line for line in lines if line.startswith("coder:"))
    assert coder.startswith(f"coder: all ({len(expanded)}) available, 1 resident, ")


def test_summary_is_skipped_when_the_registry_cannot_assemble(monkeypatch, tmp_path, capsys):
    from kokua.cli import print_access_summary
    from kokua.registry.registry import ToolsetError

    def collide(config):
        raise ToolsetError("two toolsets claim the name 'dup'")

    _write_example_config(monkeypatch, tmp_path)
    config, _ = _coder_config_and_registry()
    monkeypatch.setattr("kokua.core.agents.build_registry", collide)

    print_access_summary(config)

    assert capsys.readouterr().err == ""


def test_agents_command_reports_a_bad_config_and_exits_2(monkeypatch, tmp_path, capsys):
    _write_example_config(monkeypatch, tmp_path, _with_coder('available = ["fs", "nope", "time"]'))

    _run_main(monkeypatch, ["agents"], expect_exit=2)

    assert "nope" in capsys.readouterr().err


def test_agents_command_builds_no_toolset(monkeypatch, tmp_path):
    _write_example_config(monkeypatch, tmp_path)

    def refuse(*args, **kwargs):
        raise AssertionError("kokua agents must not build a toolset")

    monkeypatch.setattr("kokua.registry.registry.build_tools", refuse)
    monkeypatch.setattr("kokua.core.build.build_tools", refuse)

    _run_main(monkeypatch, ["agents"])


def _start(monkeypatch, capsys, argv: list[str]) -> tuple[str, list]:
    """Run startup against a stub front end that prints the summary as both shipped ones do; return stderr
    as it stood once the summary was printed, and the config the front end was handed."""
    from kokua import plugins
    from kokua.cli import print_access_summary
    from kokua.plugins import FrontEnd

    stderr_at_run: list[str] = []
    configs: list = []

    async def run(config, args):
        print_access_summary(config)
        stderr_at_run.append(capsys.readouterr().err)
        configs.append(config)

    # configure_logging enables faulthandler, which needs a real stderr fileno that capture does not give.
    monkeypatch.setattr("kokua.cli.configure_logging", lambda config: None)
    monkeypatch.setattr(plugins, "get_frontend", lambda name: FrontEnd(name="stub", description="", run=run))
    _run_main(monkeypatch, argv)
    return stderr_at_run[0], configs


def test_startup_keeps_the_summary_off_stderr_by_default(monkeypatch, tmp_path, capsys):
    _write_example_config(monkeypatch, tmp_path)

    stderr, _ = _start(monkeypatch, capsys, [])

    assert "assistant: " not in stderr


def test_debug_flag_prints_the_summary_and_logs_at_debug(monkeypatch, tmp_path, capsys):
    _write_example_config(monkeypatch, tmp_path)

    stderr, configs = _start(monkeypatch, capsys, ["--debug"])

    assert "assistant: " in stderr and "resident" in stderr
    assert configs[0].log_level == "DEBUG"


def test_logging_level_debug_prints_the_summary(monkeypatch, tmp_path, capsys):
    _write_example_config(monkeypatch, tmp_path, lambda text: text.replace('level = "INFO"', 'level = "DEBUG"'))

    stderr, _ = _start(monkeypatch, capsys, [])

    assert "assistant: " in stderr


def test_the_summary_is_logged_whatever_the_level(monkeypatch, tmp_path, capsys, caplog):
    _write_example_config(monkeypatch, tmp_path)

    with caplog.at_level("INFO", logger="kokua.cli"):
        _start(monkeypatch, capsys, [])

    assert any(record.getMessage().startswith("assistant: ") for record in caplog.records)


def _shelf_registry(monkeypatch, config):
    from kokua.core.agents import build_registry
    from tests.fakes import install_shelf

    install_shelf(monkeypatch)
    return build_registry(config)


def test_agents_command_names_a_toolset_granted_by_parts_with_its_parts(monkeypatch):
    """One toolset per entry, so the line reads as the toolsets an agent holds, and the parts it was
    granted by stay visible beside it, since that is the scope it reaches."""
    from kokua.cli import access_summary_lines, format_agent_access
    from kokua.config.schema import AgentConfig

    config = _config(
        Path("/tmp"),
        agents={"assistant": AgentConfig(available=["a", "time", "b"], resident=["a", "b"])},
        default_confirm=[],
        default_review=[],
    )
    registry = _shelf_registry(monkeypatch, config)

    lines = format_agent_access(config, registry)
    assert "  available: shelf (a, b), time" in lines
    assert "  resident:  shelf (a, b)" in lines
    assert access_summary_lines(config, registry)[0].startswith("assistant: 2 available, 1 resident, ")


def test_list_toolsets_names_each_part_under_its_toolset(monkeypatch, capsys):
    from kokua.cli import _print_toolsets
    from kokua.config.schema import AssistantConfig

    config = AssistantConfig()
    _shelf_registry(monkeypatch, config)

    _print_toolsets(config)

    assert "  shelf: Shelves.\n    parts: a, b\n" in capsys.readouterr().out


# --- the restart exec, and the keys a flag overrides ----------------------------------------------------


def _exec_calls(monkeypatch, frontend_run) -> list[tuple]:
    """Run `main()` against a stub front end with `execv` replaced, and return what it was called with."""
    from kokua import cli, plugins
    from kokua.core import lifecycle
    from kokua.plugins import FrontEnd

    calls: list[tuple] = []
    monkeypatch.setattr(cli, "execv", lambda *call: calls.append(call))
    monkeypatch.setattr(lifecycle, "_restart_requested", False)
    # configure_logging enables faulthandler, which needs a real stderr fileno that capture does not give.
    monkeypatch.setattr("kokua.cli.configure_logging", lambda config: None)
    monkeypatch.setattr(plugins, "get_frontend", lambda name: FrontEnd(name="stub", description="", run=frontend_run))
    _run_main(monkeypatch, [])
    return calls


def test_main_execs_after_restart_requested(monkeypatch):
    import sys

    from kokua.core import lifecycle

    async def run(config, args):
        lifecycle.request_restart()

    assert _exec_calls(monkeypatch, run) == [(sys.executable, sys.orig_argv)]


def test_main_does_not_exec_on_plain_exit(monkeypatch):
    async def run(config, args):
        pass

    assert _exec_calls(monkeypatch, run) == []


def test_main_web_execs_once_the_web_front_end_returns_asking_for_a_restart(monkeypatch):
    import sys

    from kokua import cli
    from kokua.core import lifecycle

    calls: list[tuple] = []
    monkeypatch.setattr(cli, "execv", lambda *call: calls.append(call))
    monkeypatch.setattr(lifecycle, "_restart_requested", False)
    monkeypatch.setattr("kokua.frontends.web.serve_command_line", lifecycle.request_restart)

    cli.main_web()

    assert calls == [(sys.executable, sys.orig_argv)]


def test_python_dash_m_web_execs_a_restart_as_the_console_script_does(monkeypatch):
    """`python -m kokua.frontends.web` used to serve from the module's own `main`, which never reached the
    exec, so a /restart there stopped the server and ended the process."""
    import sys

    from kokua import cli
    from kokua.core import lifecycle
    from kokua.frontends import web

    calls: list[tuple] = []
    preflights: list[None] = []
    monkeypatch.setattr(cli, "execv", lambda *call: calls.append(call))
    monkeypatch.setattr(cli, "preflight", lambda: preflights.append(None))
    monkeypatch.setattr(lifecycle, "_restart_requested", False)
    monkeypatch.setattr(web, "serve_command_line", lifecycle.request_restart)

    web.main()

    assert preflights == [None]
    assert calls == [(sys.executable, sys.orig_argv)]


def test_main_web_does_not_exec_after_an_interrupt_even_with_a_restart_requested(monkeypatch):
    """Ctrl-C while a restart was being carried out means the user wants out: `serve` lets the interrupt
    through rather than returning, so `main_web` cannot mistake it for the server stopping to restart."""
    import sys

    from kokua import cli
    from kokua.core import lifecycle

    class _InterruptedServer:
        started = True

        def run(self):
            lifecycle.request_restart()
            raise KeyboardInterrupt

    calls: list[tuple] = []
    monkeypatch.setattr(cli, "execv", lambda *call: calls.append(call))
    monkeypatch.setattr(lifecycle, "_restart_requested", False)
    monkeypatch.setattr(sys, "argv", ["kokua-web"])
    monkeypatch.setattr("kokua.frontends.web._server", lambda config, args, **kwargs: _InterruptedServer())

    cli.main_web()

    assert calls == []


def test_flag_keys_name_the_config_file_key_each_flag_overrides():
    from kokua.cli import flag_keys

    args = build_arg_parser().parse_args(
        ["--model", "ollama:x", "--confirm-tools", "fs_write", "--debug", "--frontend", "web", "--port", "9000"]
    )
    assert flag_keys(args) == {
        "assistant.model",
        "assistant.tools.confirm",
        "logging.level",
        "frontend.name",
        "web.port",
    }
    assert flag_keys(build_arg_parser().parse_args(["--host", "0.0.0.0"])) == {"web.host"}
    assert flag_keys(build_arg_parser().parse_args([])) == frozenset()


def test_flag_keys_cover_mcp_and_leave_out_system():
    """`--mcp` replaces the whole `[[mcp.server]]` array, so the file's servers do not apply while it is given.
    `--system` overrides no one key: what it beats depends on which agent is the entry agent."""
    from kokua.cli import flag_keys

    assert flag_keys(build_arg_parser().parse_args(["--mcp", "https://example.com/mcp"])) == {"mcp.server"}
    assert flag_keys(build_arg_parser().parse_args(["--system", "Be terse."])) == frozenset()
