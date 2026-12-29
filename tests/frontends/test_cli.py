"""The terminal front end: building and serving the assistant, and its half of /reload and /restart."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest
from aimu.aio.channels.base import ChannelMessage

from kokua.cli import build_arg_parser, resolve_config
from kokua.config import AssistantConfig
from kokua.config.paths import config_path
from kokua.core import lifecycle, lifecycle_commands
from kokua.frontends import cli as cli_frontend
from kokua.frontends.cli import FRONTEND
from kokua.plugins import pinned_toolset_names
from tests.channels import FakeChannel, example_agents
from tests.fakes import _FakeMCP
from tests.helpers import MockAsyncModelClient


def _config(tmp_path: Path) -> AssistantConfig:
    return AssistantConfig(data_dir=tmp_path, agents=example_agents(), entry_agent="assistant")


def test_frontend_is_registered_with_a_name_and_description():
    assert FRONTEND.name == "cli"
    assert FRONTEND.description and FRONTEND.run is cli_frontend.run


async def test_run_builds_the_assistant_and_serves_until_the_channel_closes(tmp_path, monkeypatch, capsys):
    """The happy path: a startup notice on stderr, then serve, then return cleanly on close."""
    served = []

    class _ImmediatelyClosingChannel:
        name = "cli"

        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start_reading(self):
            pass

        async def receive(self):
            return
            yield  # pragma: no cover -- makes this an async generator

        async def send(self, content, *, reply_to=None):
            pass

    monkeypatch.setattr(cli_frontend, "CLIChannel", _ImmediatelyClosingChannel)

    real_create = cli_frontend.Assistant.create

    async def create(config, channel, **kwargs):
        assistant = await real_create(config, channel, client=MockAsyncModelClient([]))
        served.append(assistant)
        return assistant

    monkeypatch.setattr(cli_frontend.Assistant, "create", create)

    await cli_frontend.run(_config(tmp_path), args=build_arg_parser().parse_args([]))

    assert served, "the front end never built an assistant"
    assert "[notice]" in capsys.readouterr().err  # the no-sandbox warning reaches the user


async def test_run_constructs_the_channel_with_only_where_attachments_go(tmp_path, monkeypatch):
    captured = {}

    class _Channel:
        name = "cli"

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def start_reading(self):
            pass

        async def receive(self):
            return
            yield  # pragma: no cover

        async def send(self, content, *, reply_to=None):
            pass

    monkeypatch.setattr(cli_frontend, "CLIChannel", _Channel)

    real_create = cli_frontend.Assistant.create
    monkeypatch.setattr(
        cli_frontend.Assistant,
        "create",
        lambda config, channel, **kw: real_create(config, channel, client=MockAsyncModelClient([])),
    )

    config = AssistantConfig(
        data_dir=tmp_path,
        agents=example_agents(),
        entry_agent="assistant",
    )
    await cli_frontend.run(config, args=build_arg_parser().parse_args([]))

    # Nothing else to thread: what reaches the terminal is AIMU's channel default, not a Kokua setting,
    # and the one argument is where `/attach` stores a document. This fails the moment a display flag is
    # threaded back in without a config key and a doc to go with it.
    assert captured == {"attachments_path": config.attachments_path}


async def test_run_reports_an_unbuildable_model_and_exits_nonzero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    async def explode(*args, **kwargs):
        raise cli_frontend.ModelClientError("no model configured")

    monkeypatch.setattr(cli_frontend.Assistant, "create", explode)

    with pytest.raises(SystemExit) as exit_info:
        await cli_frontend.run(_config(tmp_path), args=build_arg_parser().parse_args([]))

    assert exit_info.value.code == 1
    assert "no model configured" in capsys.readouterr().err


# --- /reload and /restart: the terminal's loop and its host ---------------------------------------------


class _Terminal(FakeChannel):
    """One terminal shared by every assistant the loop builds, the way the real ``CLIChannel`` is.

    ``inbox`` feeds each assistant's serve loop in turn, and None is end of input, which stays ended for
    every reader after it, as stdin does.
    """

    name = "cli"

    def __init__(self):
        super().__init__()
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.at_eof = False
        self.reading = False

    def start_reading(self) -> None:
        self.reading = True

    async def receive(self):
        while not self.at_eof:
            text = await self.inbox.get()
            if text is None:
                self.at_eof = True
                return
            yield ChannelMessage(text=text, sender="cli", channel="cli")


def _terminal_session(monkeypatch, *, fail_starts=()):
    """Put a ``_Terminal`` behind the front end, and record every assistant it builds.

    The ``n``th build's ``start`` fails, the way an unresolvable model does, when ``n`` is in ``fail_starts``.
    ``assistants`` holds every assistant ``create`` returned, the failed ones included.
    """
    terminal = _Terminal()
    builds: list[tuple[AssistantConfig, object, dict]] = []
    assistants: list = []
    real_create = cli_frontend.Assistant.create

    def unresolvable(conversation_id):
        raise cli_frontend.ModelClientError("the new model does not resolve")

    async def create(config, channel, **kwargs):
        builds.append((config, channel, kwargs))
        if len(builds) in fail_starts:
            assistant = await real_create(config, channel, client_factory=unresolvable, **kwargs)
        else:
            assistant = await real_create(config, channel, client=MockAsyncModelClient([]), **kwargs)
        assistants.append(assistant)
        return assistant

    monkeypatch.setattr(cli_frontend, "CLIChannel", lambda **kwargs: terminal)
    monkeypatch.setattr(cli_frontend.Assistant, "create", create)
    monkeypatch.setattr(lifecycle, "_restart_requested", False)
    return terminal, builds, assistants


def _edit_config(old: str, new: str) -> None:
    path = config_path()
    text = path.read_text(encoding="utf-8")
    assert old in text, f"the shipped config no longer has {old!r}; this edit would change nothing"
    path.write_text(text.replace(old, new), encoding="utf-8")


def _add_mcp_server(monkeypatch, clients: list[_FakeMCP]) -> None:
    """Declare an MCP server in config.toml, connected through a fake that appends each client to ``clients``."""

    async def connect(url, **kwargs):
        clients.append(_FakeMCP([]))
        return clients[-1], "none"

    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", connect)
    path = config_path()
    path.write_text(
        path.read_text(encoding="utf-8") + '\n[[mcp.server]]\nurl = "https://broker/mcp"\nname = "stocks"\n',
        encoding="utf-8",
    )


async def _run_terminal(monkeypatch, *commands, builds_expected=None, fail_starts=(), edit=lambda: None):
    """Run the front end on the shipped config, typing ``commands[n - 1]`` once build ``n`` has been made.

    The file is edited once the first assistant is built, after the front end has read it, as a user would
    edit it: ``agent_cache_cap`` and the process-level ``web.port`` change, and ``edit`` runs. Input ends as
    build ``builds_expected`` is made, so the loop returns once that assistant has started and delivered
    its note, rather than whenever a test guesses it is done. None never ends input, for a command after
    which the loop returns on its own: ending input while a request drains would race it.
    """
    terminal, builds, assistants = _terminal_session(monkeypatch, fail_starts=fail_starts)
    args = build_arg_parser().parse_args([])
    config = resolve_config(args)
    real_create = cli_frontend.Assistant.create

    async def create(config_, channel, **kwargs):
        assistant = await real_create(config_, channel, **kwargs)
        if len(builds) == 1:
            _edit_config("agent_cache_cap = 8", "agent_cache_cap = 3")
            _edit_config("port = 8000", "port = 9001")
            edit()
        if len(builds) <= len(commands):
            terminal.inbox.put_nowait(commands[len(builds) - 1])
        if len(builds) == builds_expected:
            terminal.inbox.put_nowait(None)
        return assistant

    monkeypatch.setattr(cli_frontend.Assistant, "create", create)
    await asyncio.wait_for(cli_frontend.run(config, args), timeout=30)
    return config, terminal, builds, assistants


def _note_report(running: AssistantConfig, kwargs: dict) -> lifecycle.ChangeReport:
    """The report the front end's own check makes, which is the one its note carries."""
    return lifecycle.prepare(
        running,
        kwargs["resolve"],
        startup_text=kwargs["startup_text"],
        process_text=kwargs["process_text"],
        flag_keys=kwargs["flag_keys"],
        pinned_toolsets=pinned_toolset_names(),
    ).report


async def test_cli_reload_rebuilds_on_same_channel_with_new_config(monkeypatch):
    config, terminal, builds, _ = await _run_terminal(monkeypatch, "/reload", builds_expected=2)

    assert len(builds) == 2
    (first, first_channel, first_kwargs), (second, second_channel, second_kwargs) = builds
    assert second_channel is first_channel is terminal
    assert first.agent_cache_cap == 8 and second.agent_cache_cap == 3
    # A process-level key is left as it was, which is what the report says a reload does.
    assert second.port == config.port == 8000
    # The next reload compares against what is now running, not against what the process started with.
    assert "agent_cache_cap = 3" in second_kwargs["startup_text"]
    assert "agent_cache_cap = 8" in first_kwargs["startup_text"]
    assert second_kwargs["lifecycle"] is first_kwargs["lifecycle"]
    note = terminal.sent[-1]
    assert note == lifecycle_commands.reloaded(_note_report(first, first_kwargs))
    assert "assistant.agent_cache_cap" in note and "web.port" in note
    assert not lifecycle.restart_requested()


async def test_cli_reload_falls_back_when_build_fails(monkeypatch):
    mcp_clients = []

    def declare_a_server():
        # On the new config only, so the one client connected is the failed start's.
        _add_mcp_server(monkeypatch, mcp_clients)

    config, terminal, builds, assistants = await _run_terminal(
        monkeypatch, "/reload", builds_expected=3, fail_starts={2}, edit=declare_a_server
    )

    assert len(builds) == 3
    assert builds[1][0].agent_cache_cap == 3
    # Rebuilt on the config that was running, diffing against the text that config was read from.
    assert builds[2][0] is config
    assert builds[2][2]["startup_text"] == builds[0][2]["startup_text"]
    assert terminal.sent[-1] == lifecycle_commands.reload_failed("the new model does not resolve")
    assert "previous config is still running" in terminal.sent[-1]
    # Nothing the failed start opened is left behind beside the fallback's own handles.
    failed = assistants[1]
    assert failed._store._db._opened is False
    assert len(mcp_clients) == 1 and mcp_clients[0].closed


async def test_a_process_level_change_still_needs_a_restart_after_another_reload(monkeypatch):
    """A reload leaves web.port as the process started, so a second reload with no further edit still says it
    needs a restart, though the file now matches what the first reload read."""
    config, terminal, builds, _ = await _run_terminal(monkeypatch, "/reload", "/reload", builds_expected=3)

    assert len(builds) == 3
    third_kwargs = builds[2][2]
    assert third_kwargs["process_text"] == builds[0][2]["startup_text"]
    assert third_kwargs["startup_text"] == builds[1][2]["startup_text"]
    report = _note_report(builds[1][0], third_kwargs)
    assert report.changed == ()
    assert report.process_level == ("web.port",)
    assert terminal.sent[-1] == lifecycle_commands.reloaded(report)
    assert "Needs a restart" in terminal.sent[-1] and "web.port" in terminal.sent[-1]


async def test_cli_restart_writes_note_and_returns(monkeypatch):
    config, terminal, builds, _ = await _run_terminal(monkeypatch, "/restart")

    # Returned without building another assistant: the next one is the new process's.
    assert len(builds) == 1
    assert lifecycle.restart_requested()
    note = lifecycle.consume_note(config.lifecycle_note_path)
    assert note is not None
    assert note.text == lifecycle_commands.restarted(_note_report(config, builds[0][2]))
    # Delivered by the process that applied web.port, so it must not say web.port still needs a restart.
    assert "Needs a restart" not in note.text
    assert "Applied by the restart: web.port." in note.text


async def test_cli_restart_leaves_its_note_where_the_new_data_dir_puts_it(monkeypatch, tmp_path):
    moved = tmp_path / "moved-data"

    def move_data_dir():
        _edit_config("[paths]\n", f'[paths]\ndata_dir = "{moved}"\n')

    config, _, _, _ = await _run_terminal(monkeypatch, "/restart", edit=move_data_dir)

    assert not config.lifecycle_note_path.exists()
    note = lifecycle.consume_note(moved / config.lifecycle_note_path.name)
    assert note is not None and "paths.data_dir" in note.text


async def test_cli_exits_leaving_no_note_when_the_fallback_fails_too(monkeypatch, capsys):
    """The previous config no longer starts either (its model endpoint went away, say), so nothing is left to
    run. A note left on disk would be delivered by the next launch, about a reload it did not see."""
    note_path = resolve_config(build_arg_parser().parse_args([])).lifecycle_note_path

    with pytest.raises(SystemExit) as exit_info:
        await _run_terminal(monkeypatch, "/reload", fail_starts={2, 3})

    assert exit_info.value.code == 1
    assert "the new model does not resolve" in capsys.readouterr().err
    assert not note_path.exists()


async def test_cli_does_not_carry_out_a_request_once_input_has_ended(monkeypatch):
    """End of input during the drain ends the session: there is no terminal left to rebuild on."""
    terminal, builds, _ = _terminal_session(monkeypatch)
    args = build_arg_parser().parse_args([])
    config = resolve_config(args)
    real_create = cli_frontend.Assistant.create

    async def create(config_, channel, **kwargs):
        assistant = await real_create(config_, channel, **kwargs)
        kwargs["lifecycle"].hold(
            lifecycle.Request(lifecycle.Action.RESTART, "command", None, force=False, report=lifecycle.ChangeReport())
        )
        terminal.inbox.put_nowait(None)
        return assistant

    monkeypatch.setattr(cli_frontend.Assistant, "create", create)
    await asyncio.wait_for(cli_frontend.run(config, args), timeout=30)

    assert len(builds) == 1
    assert not lifecycle.restart_requested()
    assert lifecycle.consume_note(config.lifecycle_note_path) is None


async def test_cli_rechecks_the_config_before_carrying_out_a_request(monkeypatch):
    """A file that stops loading after the assistant's own check is caught by the front end's, and the
    config that was running is rebuilt and says why."""
    calls = []

    def resolve(args):
        calls.append(None)
        # The first two are the assistant's: when the request is made, and after the drain.
        if len(calls) > 2:
            raise cli_frontend.ConfigError("config.toml broke after the drain")
        return resolve_config(args)

    monkeypatch.setattr(cli_frontend, "resolve_config", resolve)
    config, terminal, builds, _ = await _run_terminal(monkeypatch, "/reload", builds_expected=2)

    assert len(calls) == 3
    assert builds[1][0] is config
    assert terminal.sent[-1] == lifecycle_commands.failure_text(("config.toml broke after the drain",))


async def test_a_start_cancelled_part_way_releases_what_the_assistant_opened(monkeypatch):
    """Ctrl-C during `start` cancels the build, which a release on `Exception` alone never saw: the session
    store and every MCP connection `start` had reached stayed open."""
    _terminal_session(monkeypatch)
    starting, started = [], asyncio.Event()

    async def start_that_hangs(self, progress=None):
        starting.append(self)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(cli_frontend.Assistant, "start", start_that_hangs)
    args = build_arg_parser().parse_args([])
    running = asyncio.create_task(cli_frontend.run(resolve_config(args), args))
    await asyncio.wait_for(started.wait(), timeout=5)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)

    (assistant,) = starting
    assert assistant._closed
    assert assistant._store._db._opened is False


async def test_the_terminal_is_read_while_the_assistant_starts(tmp_path, monkeypatch):
    """`/authorize` answers a sign-in that `start` itself is waiting on, so reading cannot begin after it."""
    terminal, _, _ = _terminal_session(monkeypatch)
    reading_at_start = []
    real_start = cli_frontend.Assistant.start

    async def start(self, *args, **kwargs):
        reading_at_start.append(terminal.reading)
        await real_start(self, *args, **kwargs)

    monkeypatch.setattr(cli_frontend.Assistant, "start", start)
    terminal.inbox.put_nowait(None)
    await cli_frontend.run(_config(tmp_path), args=build_arg_parser().parse_args([]))

    assert reading_at_start and all(reading_at_start)
