"""The terminal front end: Kokua's `CLIChannel` driving the assistant in the shell.

It is also the terminal's half of `/reload` and `/restart` (see `core/lifecycle.py`). The assistant
schedules a request, waits for its turns to finish, and returns from `run`; what happens next is this
module's job, because only the front end knows what rebuilding means here. A reload builds the next
assistant from the new config on the same channel, and a restart returns so `kokua.cli` can exec.
"""

from __future__ import annotations

import argparse
import functools
import logging
import sys
from typing import Optional

from kokua.channels.cli import CLIChannel
from kokua.cli import flag_keys, print_access_summary, resolve_config
from kokua.config import AssistantConfig, ConfigError
from kokua.config.store import read_text
from kokua.core import lifecycle_commands
from kokua.core.assistant import Assistant, ModelClientError
from kokua.core.lifecycle import Note, Restarting, RequestHolder, carry_out, discard_note, write_note
from kokua.plugins import FrontEnd
from kokua.startup_notice import StartupNotice

logger = logging.getLogger(__name__)

_STARTUP_NOTICE = (
    "[notice] This assistant can author and run Python/shell scripts with full access to this "
    "machine (no sandbox), and can connect to remote MCP servers and run whatever tools they "
    "expose. Only use it with a model, inputs, and MCP servers you trust."
)


async def run(config: AssistantConfig, args: argparse.Namespace) -> None:
    print_access_summary(config)
    print(_STARTUP_NOTICE, file=sys.stderr)
    # One channel for every assistant this loop builds, which `CLIChannel` is written to survive.
    channel = CLIChannel(attachments_path=config.attachments_path)
    channel.start_reading()
    host = RequestHolder()
    resolve = functools.partial(resolve_config, args)
    keys = flag_keys(args)
    # The config being served, and what the next reload diffs against: the file it was read from.
    running, running_text = config, read_text(config.config_path) or ""
    # The file as this process first read it, which a reload never replaces: a process-level key changed
    # since then still needs a restart, however many reloads have run.
    process_text = running_text

    async def build(config: AssistantConfig, startup_text: str, note: Optional[Note] = None) -> Assistant:
        """Build and start an assistant on ``config``, whose ``start`` delivers ``note`` if one is given.

        The note is written first, since it is that ``start`` which reads it. A failed build removes
        whatever note is waiting for ``config``, this one or one a restarting process left: the next
        assistant to start there may be a manual launch on another config, which would deliver it falsely.
        """
        if note is not None:
            write_note(config.lifecycle_note_path, note)
        try:
            assistant = await Assistant.create(
                config,
                channel,
                lifecycle=host,
                resolve=resolve,
                startup_text=startup_text,
                process_text=process_text,
                flag_keys=keys,
            )
            try:
                with StartupNotice() as notice:
                    await assistant.start(progress=notice.report)
            except BaseException:
                # Released before anything is built in its place: the fallback would otherwise open a second
                # handle on the sessions file beside this one, with this one's MCP connections still open. A
                # cancellation (Ctrl-C mid-start) is released too, or the store and those connections leak.
                await assistant.aclose()
                raise
        except BaseException:
            discard_note(config.lifecycle_note_path)
            raise
        return assistant

    async def build_or_exit(config: AssistantConfig, startup_text: str, note: Optional[Note] = None) -> Assistant:
        # `start` is inside the `try` with `create` because resolving the model happens there, so it is where
        # a bad `[assistant].model` surfaces, and that has to print as a message rather than a traceback. A
        # `ConfigError` is left to `kokua.cli.main`, which prints it the same way.
        try:
            return await build(config, startup_text, note)
        except ModelClientError as e:
            print(f"[error] {e}", file=sys.stderr)
            raise SystemExit(1)

    assistant = await build_or_exit(running, running_text)
    while True:
        await assistant.run()
        request = host.held
        host.withdraw()
        if request is None:
            return  # input ended with nothing pending: the user is done
        if channel.at_eof:
            # Input ended during the drain. There is no terminal left to serve a rebuilt assistant on, and a
            # restarted process would read the same end of input and exit, so the session ends here.
            logger.info("Input ended while a %s was pending, so it was not carried out.", request.action)
            return

        outcome = carry_out(
            request, running, resolve, startup_text=running_text, process_text=process_text, flag_keys=keys
        )
        if isinstance(outcome, Restarting):
            return
        if not outcome.reloaded:
            assistant = await build_or_exit(running, running_text, outcome.note)
            continue
        try:
            assistant = await build(outcome.config, outcome.text, outcome.note)
        except (ConfigError, ModelClientError) as e:
            # The check opens nothing, so a model that does not resolve or a gate entry naming an MCP
            # toolset only fails here. The previous config is rebuilt; if even that fails now (its model
            # endpoint has gone away, say), there is nothing left to run, and `build_or_exit` exits the way
            # startup does.
            note = Note(request.conversation_id, lifecycle_commands.reload_failed(str(e)))
            assistant = await build_or_exit(running, running_text, note)
            continue
        running, running_text = outcome.config, outcome.text


FRONTEND = FrontEnd(name="cli", description="Chat in the terminal (stdin/stdout).", run=run)
