"""The web front end: a Starlette + uvicorn WebSocket server hosting the assistant.

Serves a static chat page and bridges one browser onto a per-connection Assistant session via
`WebChannel`. Async-native, so scheduler-pushed proactive messages reach the browser unprompted.
Requires the ``web`` extra (``pip install 'kokua[web]'``). Single user by design: one session per
connection, sharing one history / skills / memory; a second simultaneous connection is refused unless it
asks to take the session over, which ends the first.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import json
import logging
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Callable, Optional

from starlette.applications import Starlette
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from kokua import attachments, images, payloads
from kokua.core import lifecycle_commands
from kokua.core.assistant import (
    Assistant,
    DecisionWaiting,
    ImagesUnavailable,
    LifecyclePending,
    ModelClientError,
    StartupStep,
    WorkflowUnavailable,
)
from kokua.core.conversations import ID_PREFIX_MIN, ConversationNotFound, TurnInFlight, TurnNotFound
from kokua.core.lifecycle import (
    Action,
    Note,
    Request,
    RequestHolder,
    Restarting,
    carry_out,
    discard_note,
    write_note,
)
from kokua.core.messages import derive_title
from kokua.channels.web import WebChannel
from kokua.config import AssistantConfig, ConfigError
from kokua.config.store import read_text
from kokua.mcp.auth import CallbackNotAccepted, deliver_callback
from kokua.plugins import FrontEnd
from kokua.startup_notice import StartupNotice, describe
from kokua.core.agents import validated_registry
from kokua.transcript_export import DEFAULT_MAX_PAYLOAD_CHARS, render_markdown

logger = logging.getLogger(__name__)

# Marks the handler `_console` installs, so building a second app replaces it rather than stacking a duplicate.
_CONSOLE_HANDLER = "_kokua_web_console"


class _StderrHandler(logging.StreamHandler):
    """A handler writing to whatever ``sys.stderr`` is when a line is written, as ``print`` does.

    ``StreamHandler()`` binds the stream it was built with, so one built under one test's captured stderr
    would go on writing there for every test after it.
    """

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def _console() -> logging.Logger:
    """The logger for what the web front end tells the person who launched it, formatted as uvicorn's lines are.

    uvicorn writes its own lines through its own logging config (``INFO:     ...``, colored on a terminal),
    so a bare ``print`` beside them read as if from a different program. This uses uvicorn's own formatter
    and format string. It does not propagate: the ``kokua`` logger's only handler is the file log, which has
    its own records of these events, and its level (``[assistant].log_level``) is not meant to silence the
    console. Idempotent.
    """
    from uvicorn.logging import DefaultFormatter

    console = logging.getLogger(f"{__name__}.console")
    console.setLevel(logging.INFO)
    console.propagate = False
    for existing in [h for h in console.handlers if getattr(h, _CONSOLE_HANDLER, False)]:
        console.removeHandler(existing)
    handler = _StderrHandler()
    handler.setFormatter(DefaultFormatter("%(levelprefix)s %(message)s"))
    setattr(handler, _CONSOLE_HANDLER, True)
    console.addHandler(handler)
    return console


def _index_html() -> str:
    """Read the bundled chat page from package data (works for installed + source layouts)."""
    return files("kokua").joinpath("web_static/index.html").read_text(encoding="utf-8")


# Browser assets served at the page's root (the page loads them by relative URL). Text assets map
# filename -> media type; the KaTeX fonts (binary woff2) are served from the /fonts/ subpath.
# app.css/app.js are the page's own stylesheet and script, split out of index.html so each file holds
# one language; the rest are vendored libraries.
_STATIC_ASSETS = {
    "app.css": "text/css",
    "app.js": "text/javascript",
    "favicon.svg": "image/svg+xml",
    "marked.min.js": "text/javascript",
    "purify.min.js": "text/javascript",
    "katex.min.js": "text/javascript",
    "auto-render.min.js": "text/javascript",
    "katex.min.css": "text/css",
}


def _static_text(filename: str) -> str:
    return files("kokua").joinpath(f"web_static/{filename}").read_text(encoding="utf-8")


# Where `index.html` names its own version, filled in as the page is served (see `_page_version`).
PAGE_VERSION_PLACEHOLDER = "__KOKUA_PAGE_VERSION__"


def _page_version() -> str:
    """A short hash of everything the page is built from: ``index.html`` and every served asset.

    The page is told the version it was served with (written into ``index.html``) and the version the
    server serves now (the first frame on every connection), and reloads itself when the two differ.
    That is what an open tab needs after a restart: it reconnects on its own and resyncs its data, but it
    keeps running the script it loaded, so a restart that changed the page would otherwise leave the tab
    drawing new frames with old code until someone thought to reload it. A hash of the content rather
    than a per-process id, so a restart that changed nothing leaves the tab and its scroll position
    alone. Read fresh each time, as the assets themselves are, so the two halves agree on any one
    request; the files are a few hundred kilobytes, so hashing them costs about a millisecond.
    """
    digest = hashlib.sha256(_index_html().encode("utf-8"))
    for name in sorted(_STATIC_ASSETS):
        digest.update(_static_text(name).encode("utf-8"))
    return digest.hexdigest()[:12]


_CONTROL_TYPES = (
    "new",
    "select",
    "delete",
    "branch",
    "truncate",
    "retry",
    "duplicate",
    "rename",
    "retitle",
    "settings",
    "get_settings",
    "get_tasks",
    "task",
    "get_collections",
    "export",
    "stop_background",
    "delete_task_with_conversations",
)

# The frame the page's Allow and Deny send. Not a control: an answer has to travel the serve loop's own
# path (`HumanGate.resolve_reply`), in order with the messages around it, so it is fed to the channel.
APPROVAL_REPLY = "approval_reply"


def _pending_refusal(error: LifecyclePending, outcome: str) -> str:
    """The reply to a control refused while a reload or restart waits; ``outcome`` says what did not happen."""
    return f"A {error.action} is pending, so {outcome}. Try again once the {error.action} is done."


def _waiting_refusal(error: DecisionWaiting) -> str:
    """The reply to a settings save refused while an answer is waiting, naming where it is wanted."""
    titles = ", ".join(repr(title) for title in error.titles)
    verb, pronoun = ("is", "it") if len(error.titles) == 1 else ("are", "them")
    return (
        f"Those settings were not applied: {titles} {verb} waiting for your answer. Answer {pronoun}, then save again."
    )


def _parse_control(raw: str) -> Optional[dict]:
    """Return a control object ({"type": "new"/"select"/"delete"/"branch"/"truncate"/"retry"/"duplicate"/
    "rename"/"retitle"/"settings"/"task"/"export"/...}), else None.

    Anything that is not exactly such a JSON object is a normal channel message (chat, "/stop", a
    typed "y"/"n") and is fed to the channel unchanged.
    """
    try:
        obj = json.loads(raw)
    except ValueError, TypeError:
        return None
    if isinstance(obj, dict) and obj.get("type") in _CONTROL_TYPES:
        return obj
    return None


def _parse_approval_reply(raw: str) -> Optional[tuple[int, bool]]:
    """Return ``(prompt_id, allowed)`` for a well-formed ``{"type": "approval_reply", ...}`` frame, else None.

    Strict on both fields: ``id`` must be an int and not a bool (``True`` is an int in Python, and
    would name prompt 1), and ``allow`` must be a bool, since a reply that cannot say which call it
    answers, or what it says about it, must answer nothing.
    """
    try:
        obj = json.loads(raw)
    except ValueError, TypeError:
        return None
    if not (isinstance(obj, dict) and obj.get("type") == APPROVAL_REPLY):
        return None
    prompt_id, allowed = obj.get("id"), obj.get("allow")
    if not isinstance(prompt_id, int) or isinstance(prompt_id, bool) or not isinstance(allowed, bool):
        return None
    return prompt_id, allowed


def _is_approval_reply(raw: str) -> bool:
    """Whether ``raw`` claims to be an approval reply, well-formed or not: a malformed one is dropped
    rather than fed on as text, which would start a turn made of raw JSON."""
    try:
        obj = json.loads(raw)
    except ValueError, TypeError:
        return False
    return isinstance(obj, dict) and obj.get("type") == APPROVAL_REPLY


def _parse_input(
    raw: str,
) -> Optional[tuple[str, list[str], Optional[str], Optional[str], list[tuple[str, str]]]]:
    """Return ``(text, image_data_urls, thinking, token, documents)`` for an ``{"type": "input", ...}``
    frame, else None. ``documents`` is ``(name, data_url)`` pairs, the name travelling because a document,
    unlike an image, is shown and read under the name the user gave it.

    Every message the page composes has this shape, carrying whatever that message needs: attached
    images, a per-turn reasoning effort, the page's own id for the bubble it drew, or any combination.
    A frame carrying none of them still parses, into an empty list and two Nones, because declining it
    here would drop its text back to the plain-string path, which would then feed the raw JSON to the
    model as if the user had typed it.

    A non-string ``thinking`` or ``token`` is dropped rather than passed on. The core normalizes the
    effort anyway, so this is not the check that makes it safe; it is what keeps a malformed frame from
    travelling, and for the token it is the only such check, since nothing downstream reads it except
    the frame that echoes it back.
    """
    try:
        obj = json.loads(raw)
    except ValueError, TypeError:
        return None
    if not (isinstance(obj, dict) and obj.get("type") == "input"):
        return None
    images_field = obj.get("images")
    urls = [u for u in images_field if isinstance(u, str)] if isinstance(images_field, list) else []
    thinking = obj.get("thinking")
    token = obj.get("token")
    documents_field = obj.get("documents")
    documents = [
        (entry["name"], entry["dataUrl"])
        for entry in (documents_field if isinstance(documents_field, list) else [])
        if isinstance(entry, dict) and isinstance(entry.get("name"), str) and isinstance(entry.get("dataUrl"), str)
    ]
    return (
        str(obj.get("text", "")),
        urls,
        thinking if isinstance(thinking, str) else None,
        token if isinstance(token, str) else None,
        documents,
    )


async def _prepare_documents(
    channel: WebChannel, attachments_path: Path, documents: list[tuple[str, str]], used_bytes: int
) -> list[attachments.Attachment]:
    """Save and read one message's documents, telling the user about each one that will not reach the model
    whole. *used_bytes* is what the message's images already took of :data:`attachments.MAX_MESSAGE_BYTES`.

    The page refuses an oversized message before sending it; this is the same limit for a frame that did
    not come from the page."""
    files: list[tuple[str, bytes]] = []
    for name, data_url in documents:
        raw = attachments.decode_data_url(data_url)
        if raw is None:
            await channel.send_notice(f"{name} was not attached: it did not arrive as a readable file.")
            continue
        # A suffix `prepare` will refuse costs nothing against the limit, so it cannot crowd out a document
        # after it; `prepare` names it in its own notice.
        if attachments.allowed(name):
            if used_bytes + len(raw) > attachments.MAX_MESSAGE_BYTES:
                await channel.send_notice(f"{name} was not attached: {attachments.MESSAGE_LIMIT_WORDS}.")
                continue
            used_bytes += len(raw)
        files.append((name, raw))
    if not files:
        return []
    prepared, notices = await asyncio.to_thread(attachments.prepare, attachments_path, files)
    for notice in notices:
        await channel.send_notice(notice)
    return prepared


async def _sync_view(channel: WebChannel, assistant: Assistant) -> None:
    """Point the channel at the conversation being viewed and refresh the sidebar/history for it.

    Sets ``channel.active_conversation_id`` before pushing conversations/history, so a turn on this
    conversation streams from now on. The assistant keeps this in sync on every later select/new/delete
    (``Assistant._sync_channel_active_id``); this call covers the connect-time case that precedes any of
    those (otherwise a fresh connection's channel would default to ``None``), and calling it again after
    an op is a harmless re-assignment of the value the assistant already set.

    If the conversation being switched into already has an in-flight turn (started before this switch,
    still running in the background), tell the page so it shows a "working" indicator instead of looking
    idle until that turn's next frame arrives.

    Whatever waits on the user in that conversation (a gated call, a plan review) is asked last, once the
    history frame has replaced the transcript: a prompt sent before it would be wiped unseen.
    """
    channel.active_conversation_id = assistant.active_id
    await channel.send_conversations(assistant.list_conversations())
    # Read together, with no await between, so the id passed on below names the history sent: a move
    # landing during these awaits brings its own repaint, and this one must not show its prompts early.
    repainted, history = assistant.active_id, assistant.history_view()
    await channel.send_history(*history)
    elapsed = assistant.turn_elapsed(repainted)
    if elapsed is not None:
        await channel.send_working(elapsed)
    await assistant.show_waiting_prompts(repainted)


# How many words of a conversation's title become its exported filename's slug. Enough to tell two
# exports of the same day apart at a glance in a downloads folder; the id fragment appended after it
# is what actually guarantees uniqueness.
_EXPORT_SLUG_WORDS = 6

_DOWNLOAD_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}\Z")


def _export_filename(session_key: str, title: str) -> str:
    """A bare filename (no directory component) for one conversation's Markdown export.

    Built from today's date, a slug of the title, and a short leading fragment of the conversation's
    id: readable in a downloads folder and, unlike the title itself, always safe to hand to the
    ``/download/{name}`` route. The slug keeps only ``[a-z0-9]`` runs from the title and joins them
    with hyphens, which is an allowlist rather than an escape: a title holding a "/" or a ".."
    segment (either of which the route's ``name != Path(name).name`` check rejects) contributes
    nothing to the slug rather than surviving in some encoded form, so the result can never fail that
    check no matter what the conversation was named.
    """
    words = re.findall(r"[a-z0-9]+", title.lower())[:_EXPORT_SLUG_WORDS]
    slug = "-".join(words) or "conversation"
    date = datetime.now().strftime("%Y-%m-%d")
    return f"{date}-{slug}-{session_key[:ID_PREFIX_MIN]}.md"


async def _export_conversation(
    channel: WebChannel, assistant: Assistant, config: AssistantConfig, conversation_id: str
) -> None:
    """Render one conversation to Markdown, write it under ``downloads_path``, and point the page at it.

    Resolves through ``assistant.resolve_conversation`` rather than ``select_conversation``: an export
    reads a conversation, it does not switch the view onto it, so the sidebar's active row and the
    displayed history must stay exactly as they were. Raises when the id names none (or more than
    one); the caller in ``serve_connection`` turns that into a spoken apology rather than a closed
    socket, the same "answer, don't drop the connection" contract every other control in that loop
    keeps.
    """
    session = assistant.resolve_conversation(conversation_id)
    if session is None:
        raise ValueError(f"no conversation found matching {conversation_id!r} to export")
    # Off the event loop: rendering reads and parses every recorded payload file, which would otherwise
    # stall every connection's socket for as long as a large conversation takes.
    markdown = await asyncio.to_thread(
        render_markdown, session, max_payload_chars=DEFAULT_MAX_PAYLOAD_CHARS, payloads_path=config.payloads_path
    )
    title = session.metadata.get("title") or derive_title(session.messages) or ""
    name = _export_filename(session.key, title)
    # The download route serves out of this directory and expects it to already exist (it 404s
    # rather than creating anything); a fresh $KOKUA_HOME may never have had a file written into it.
    config.downloads_path.mkdir(parents=True, exist_ok=True)
    (config.downloads_path / name).write_text(markdown, encoding="utf-8")
    await channel.send_download(name, f"/download/{name}")


# How long a new connection waits for the one it replaced to finish closing. Bounded because a teardown
# that never ends (an MCP server that stops answering mid-close) would otherwise leave the page showing
# itself as starting forever, with nothing to say why.
TEARDOWN_WAIT_SECONDS = 10.0

# The alert card saying why a connection was refused.
CONNECTION_ALERT_GROUP = "connection"

# Close codes the page acts on, from the range left to applications. Codes rather than frames, because each
# says why the socket is closing and what the page may do next: none is an outage to retry.
CLOSE_TAKEN_OVER = 4001
CLOSE_IN_USE = 4002
CLOSE_STILL_CLOSING = 4003


def _foreign_origin(websocket: WebSocket, allowed: list[str]) -> Optional[str]:
    """The website a socket was opened from, if it is neither Kokua's own page nor one in ``allowed``.

    Browsers let any page open a WebSocket to any host, localhost included, and leave it to the server to check
    where it came from. Kokua has no login, so without this every site the user visits could talk to the
    assistant. The page's own origin is the one naming the host the request was sent to, which holds whatever
    address or tunnel the page was reached by. A client that sends no ``Origin`` is not a browser, and so is
    not a website acting behind the user's back.
    """
    origin = websocket.headers.get("origin")
    if origin is None:
        return None
    host = websocket.headers.get("host", "")
    own = host and origin.lower().partition("://")[2] == host.lower()
    return None if own or origin.lower() in allowed else origin


@dataclass
class _Served:
    """The config the next connection builds on, held by the app because a reload outlives the connection.

    ``text`` is the file ``config`` was read from, which the next reload diffs against. ``fallback`` is the
    config a reload replaced, with its text, kept until a connection has built on ``config``: a reloaded
    config that fails to build falls back to it, rather than leaving every reconnect refused. ``note`` is
    what the next build delivers. It is held here and written only just before that build, so a process
    that exits before the page reconnects leaves no note about a reload the next launch never saw.
    """

    config: AssistantConfig
    text: str
    fallback: Optional[tuple[AssistantConfig, str]] = None
    note: Optional[Note] = None


def build_app(
    config: AssistantConfig,
    *,
    client=None,
    client_factory=None,
    resolve: Optional[Callable[[], AssistantConfig]] = None,
    startup_text: str = "",
    flag_keys: frozenset[str] = frozenset(),
    on_restart: Optional[Callable[[], None]] = None,
    stopping: Callable[[], bool] = lambda: False,
) -> Starlette:
    """Build the Starlette app serving the chat page (``/``) and the WebSocket (``/ws``).

    ``client`` injects a single model client (single-conversation tests pass a mock);
    ``client_factory`` injects a per-conversation client factory (multi-conversation tests);
    production leaves both None so each conversation builds its own via ``Assistant.create``.

    ``resolve`` is what makes ``/reload`` possible: the caller's own path from file to config, with
    ``startup_text``, the file ``config`` was read from, and ``flag_keys``, the keys its command-line flags
    override (see ``lifecycle.prepare``). ``on_restart`` makes ``/restart`` possible too: it is called once
    a restart is carried out, and has to make the server return so ``kokua.cli`` can exec. Without
    ``resolve`` both commands answer that this front end cannot carry them out. ``stopping`` says the
    server is already exiting (Ctrl-C, or a termination signal), in which case a pending request is
    dropped rather than carried out: the user wants out, whatever was pending, which is the rule
    ``kokua.cli.main`` keeps for an interrupt.

    A reload swaps the config every later connection builds on (and every route below reads) and ends
    the connection, and the page's own reconnect builds the assistant afresh. The request lives here, not
    in the connection's assistant, because a page closing during the drain ends that connection first:
    the request is then carried out once its teardown has finished.

    Raises ``ConfigError`` if the agents in ``config.toml`` cannot resolve. This front end builds its
    assistant per connection, so without a check here the only report of a broken ``[agents.*]`` table
    would be a WebSocket that closes: the server would come up, serve the page, and refuse every
    connection it made. Failing while the app is built puts the message on the terminal, which is where
    the CLI front end already reports the same mistake. The registry is discarded because each
    connection's ``Assistant.create`` builds its own; this call is for its error.
    """
    validated_registry(config)

    console = _console()
    served = _Served(config, startup_text)
    # The file as this process first read it, which a reload never replaces: a process-level key changed
    # since then still needs a restart, however many reloads have run.
    process_text = startup_text
    host: Optional[RequestHolder] = None
    if resolve is not None:
        host = RequestHolder(frozenset(Action) if on_restart is not None else frozenset({Action.RELOAD}))

    # The one-active-connection guard (single user, single process). `closing` is set once the holder's
    # socket is gone and only its teardown remains; `released` fires when the guard is let go. `hand_over` ends
    # the holder's connection for one taking over.
    guard: dict = {"held": False, "closing": False, "hand_over": None}
    released = asyncio.Event()

    async def claim_guard(take_over: bool) -> Optional[int]:
        """Take the one-connection guard, or return the code to close the new connection with instead.

        A live holder is another tab, and ``take_over`` decides which of the two ends. A closing one is what a reload always connects
        into: the page navigating away closes its socket at once, but the server still has to close
        every remote MCP session, which is a network round trip, and the reloaded page connects inside
        that window. Refusing it then told the user about a tab that did not exist, and a second reload
        appeared to fix it only by landing later. So that case waits for the teardown instead of
        overlapping it, since two assistants would share one session store. A loop rather than one wait
        because two connections can be waiting on the same release, and only the first takes it.
        """
        while guard["held"]:
            if not guard["closing"]:
                if not take_over:
                    return CLOSE_IN_USE
                guard["hand_over"]()
                take_over = False  # spent: another connection that gets in first is not ended by this one
            try:
                await asyncio.wait_for(released.wait(), TEARDOWN_WAIT_SECONDS)
            except TimeoutError:
                return CLOSE_STILL_CLOSING
        guard.update(held=True, closing=False)
        released.clear()
        return None

    async def index(request):
        return HTMLResponse(_index_html().replace(PAGE_VERSION_PLACEHOLDER, _page_version()))

    async def static_asset(request):
        name = request.path_params["name"]
        media = _STATIC_ASSETS.get(name)  # allowlist -> only the known vendored files
        if media is None:
            return Response(status_code=404)
        return Response(_static_text(name), media_type=media)

    async def static_font(request):
        # Serve a vendored KaTeX woff2 font referenced by katex.min.css (url(fonts/KaTeX_*.woff2)).
        # The name must be a bare KaTeX woff2 filename; the allowlist pattern blocks any traversal.
        name = request.path_params["name"]
        if name != Path(name).name or not (name.startswith("KaTeX_") and name.endswith(".woff2")):
            return Response(status_code=404)
        resource = files("kokua").joinpath(f"web_static/fonts/{name}")
        if not resource.is_file():
            return Response(status_code=404)
        return Response(resource.read_bytes(), media_type="font/woff2")

    async def download(request):
        # Serve a file from the downloads folder (e.g. a PDF from the markdown_to_pdf tool). The
        # {name:str} route converter already excludes "/"; the basename check and is_file() guard
        # against any remaining traversal, and nothing outside downloads_path is reachable.
        name = request.path_params["name"]
        if name != Path(name).name:
            return Response(status_code=404)
        path = served.config.downloads_path / name
        if not path.is_file():
            return Response(status_code=404)
        return FileResponse(path, filename=name)

    async def image(request):
        # Serve an uploaded or generated image from the images folder. Same traversal guard as
        # download; nothing outside images_path is reachable. Referenced by the page as /images/<name>.
        name = request.path_params["name"]
        if name != Path(name).name:
            return Response(status_code=404)
        path = served.config.images_path / name
        if not path.is_file():
            return Response(status_code=404)
        return FileResponse(path)

    async def attachment(request):
        # Serve a document attached to a message. `attachments.reference_to_path` is the allowlist: only
        # a name `attachments.save` could have produced resolves, so no traversal and no suffix outside
        # PDF, text, and Markdown. Served with its own type and `nosniff`, so no browser can be talked
        # into reading one as a page on this origin.
        path = attachments.reference_to_path(
            served.config.attachments_path, attachments.ROUTE_PREFIX + request.path_params["name"]
        )
        if path is None or not path.is_file():
            return Response(status_code=404)
        return FileResponse(
            path,
            media_type=attachments.CONTENT_TYPES[path.suffix],
            headers={"X-Content-Type-Options": "nosniff"},
        )

    async def payload(request):
        # Serve a stored oversized sub-agent tool response, fetched only when a reader expands a
        # card. Routed through payloads.reference_to_path rather than a basename check of its own:
        # that function is the allowlist (a name is legitimate only if it is exactly the sha256
        # save_text could have produced), documented as the check made once for every caller, so this
        # route holding a second, separate traversal guard would be the one caller not actually using
        # it despite claiming to.
        name = request.path_params["name"]
        path = payloads.reference_to_path(served.config.payloads_path, payloads.ROUTE_PREFIX + name)
        if path is None or not path.is_file():
            return Response(status_code=404)
        download = request.query_params.get("download", "")
        if not _DOWNLOAD_NAME.match(download):
            return FileResponse(path, media_type="text/plain; charset=utf-8")
        # The name is echoed into a header, so only the allowlist above reaches it: no separator,
        # quote, or newline can get through. Anything else is served inline rather than refused.
        media_type = "application/json" if download.endswith(".json") else "text/plain; charset=utf-8"
        return FileResponse(path, media_type=media_type, filename=download, content_disposition_type="attachment")

    async def oauth_callback(request):
        # The address pasted into an authorization card, as the raw body. A request of its own because the
        # socket is not read until `start()` returns, and a link can be posted before then. It never becomes
        # a message, so the code in it reaches neither the model nor a transcript. Another site posting here
        # gains nothing: it would need the `state` of the flow that is waiting.
        try:
            await deliver_callback((await request.body()).decode(errors="replace"))
        except CallbackNotAccepted as error:
            return PlainTextResponse(str(error), status_code=409)
        return Response(status_code=204)

    async def ws_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        foreign = _foreign_origin(websocket, served.config.allowed_origins)
        if foreign is not None:
            # Accepted first so that Kokua's own page, reached through a proxy, can say what to change. A socket
            # refused at the handshake tells its page nothing, and the page would retry it forever.
            refusal = (
                f"Kokua refused a connection from {foreign!r}, because that is not the address it was reached at. "
                "If this is your own proxy, add that origin to [web].allowed_origins in config.toml and restart Kokua."
            )
            console.warning(refusal)
            await WebChannel(websocket).send_notification(refusal, group=CONNECTION_ALERT_GROUP)
            await websocket.close(code=1008)
            return
        refusal = await claim_guard(websocket.query_params.get("takeover") == "1")
        if refusal is not None:
            await websocket.close(code=refusal)
            return
        if stopping():
            # The server is exiting, most often for a restart the connection this one waited behind just
            # carried out: a refreshed page always connects into that teardown. An assistant built here would
            # run on the old config, and its `start()` would consume the note the new process is meant to
            # deliver. So the guard is let go and the socket closed before any frame: the page reconnects on
            # a close it heard nothing on, and treats any frame then a close as a refusal it does not
            # retry, which would strand it on a process that is going away. 1012 is "service restart".
            guard.update(held=False, closing=False)
            released.set()
            await websocket.close(code=1012)
            return
        channel = WebChannel(websocket)

        async def serve() -> None:
            # First, before anything slow, so a tab running an older page reloads at once rather than
            # after the whole connect sequence it is about to throw away.
            await channel.send_page_version(_page_version())
            await serve_connection(websocket, channel)

        # A task of its own so a takeover can end it at any stage, a slow start included, without waiting on the
        # browser at the other end: it may be asleep or offline.
        serving = asyncio.create_task(serve())
        farewell: Optional[asyncio.Task] = None

        def hand_over() -> None:
            nonlocal farewell
            guard["closing"] = True
            # Sent now rather than after the teardown, so the page being replaced stops looking live at once.
            farewell = asyncio.create_task(websocket.close(code=CLOSE_TAKEN_OVER))
            serving.cancel()

        guard["hand_over"] = hand_over
        try:
            await serving
        except asyncio.CancelledError:
            if farewell is None:
                raise
        finally:
            # Released on every exit, not only the serve loop's. The guard is taken before the assistant
            # exists, so a failure in between leaks it and refuses every later connection as "busy in
            # another tab" -- a confident wrong diagnosis of a fault no other tab had anything to do with.
            guard.update(held=False, closing=False, hand_over=None)
            released.set()
            await channel.aclose()
            if farewell is not None:
                # After the release, since a browser that is gone can take the whole close timeout to answer.
                await asyncio.gather(farewell, return_exceptions=True)

    async def refuse_connection(websocket: WebSocket, channel: WebChannel, error: Exception) -> None:
        """Report a user mistake that stops the assistant being built, and close the socket.

        Both readers are told. The browser gets it because closing the socket on its own leaves the page
        able to say only "Disconnected." The terminal gets it as an ``ERROR:`` line beside uvicorn's own because the
        `kokua` logger writes only to the file log, so without this the person who launched the server
        learns nothing until a page is open, and then only in that page.
        """
        console.error(str(error))
        await channel.send_notification(str(error), group=CONNECTION_ALERT_GROUP)
        await websocket.close()

    async def build(channel: WebChannel, config: AssistantConfig, text: str, note: Optional[Note]) -> Assistant:
        """Build and start this connection's assistant on ``config``, whose ``start`` delivers ``note`` if given.

        The note is written first, since it is that ``start`` which reads it, and removed by a failed build,
        as the terminal front end does and for its reason: the next start on that config may be a manual
        launch, which would deliver it falsely. A failed start releases what the assistant opened before
        anything is built in its place, since a fallback would otherwise open a second handle on the same
        sessions file.
        """
        if note is not None:
            write_note(config.lifecycle_note_path, note)
        try:
            assistant = await Assistant.create(
                config,
                channel,
                client=client,
                client_factory=client_factory,
                lifecycle=host,
                resolve=resolve,
                startup_text=text,
                process_text=process_text,
                flag_keys=flag_keys,
            )
            try:
                # Sent BEFORE `start()`, which is the point of the split: the conversation list, the active
                # conversation's history and the current settings all read the store and the config, so
                # they are ready in well under a second, while `start()` builds the agent and may
                # wait a few seconds for an MCP server. Painting them first is what turns a reload from
                # seconds of empty sidebar into an immediate one, with the page showing that it is still
                # starting until `send_ready` in `serve_connection`.
                await _sync_view(channel, assistant)
                await channel.send_settings(assistant.current_settings())

                async def progress(step: StartupStep) -> None:
                    await notice.report(step)
                    await channel.send_starting(describe(step))

                with StartupNotice(say=console.info) as notice:
                    await assistant.start(progress=progress)
            except BaseException:
                # A cancellation too (the page closing mid-connect), which would otherwise leave the store and
                # every MCP connection `start` reached open for the life of the process.
                await assistant.aclose()
                raise
        except BaseException:
            discard_note(config.lifecycle_note_path)
            raise
        return assistant

    def carry_out_held(request: Request) -> None:
        """Carry out the request the connection's assistant left held, for the next connection to build on.

        Synchronous, so a connection torn down by cancellation (as a test client does on disconnect) still
        carries it out from its ``finally``: nothing here waits on anything.
        """
        try:
            outcome = carry_out(
                request,
                served.config,
                resolve,
                startup_text=served.text,
                process_text=process_text,
                flag_keys=flag_keys,
            )
        except Exception as error:
            # `prepare` reports a config fault as an error rather than raising, so this is a bug or the note
            # failing to write. The running config is served on, and the next connection says why, as
            # `LifecycleRunner._carry_out` does for the same failure in its own check.
            logger.exception("Carrying out a %s raised, so the running config is still served", request.action)
            failure = lifecycle_commands.failure_text((str(error) or type(error).__name__,))
            served.note = Note(request.conversation_id, failure)
            return
        if isinstance(outcome, Restarting):
            on_restart()
            return
        if outcome.reloaded:
            served.fallback = (served.config, served.text)
            served.config, served.text = outcome.config, outcome.text
        served.note = outcome.note

    async def serve_connection(websocket: WebSocket, channel: WebChannel) -> None:
        # Either the model client could not be built (no model resolved, or a bad model string) or
        # config.toml no longer resolves (an [agents.*] table naming a toolset since renamed, or moved out
        # to a skill); the latter can surface in `start()`, which builds the tools an approval gate is
        # checked against. Both are user mistakes whose message states the fix, so they are reported rather
        # than raised, and the page has been told nothing about being ready.
        fallback, note = served.fallback, served.note
        served.note = None
        try:
            try:
                assistant = await build(channel, served.config, served.text, note)
            except (ModelClientError, ConfigError) as error:
                if fallback is None:
                    await refuse_connection(websocket, channel, error)
                    return
                # The config a reload just installed, whose check could not open what this build needed (a
                # model, an MCP-backed gate entry). The previous one is served again and the reload dropped.
                logger.warning("The reloaded config did not build, so the previous one is served again: %s", error)
                served.config, served.text = fallback
                served.fallback = None
                note = Note(note.conversation_id if note else None, lifecycle_commands.reload_failed(str(error)))
                try:
                    assistant = await build(channel, served.config, served.text, note)
                except (ModelClientError, ConfigError) as fallback_error:
                    await refuse_connection(websocket, channel, fallback_error)
                    return
        except BaseException:
            # A failure the note does not describe (the page closing mid-connect, say): the note is held again
            # for the next connection, which `build` deleting the file on its way out would otherwise lose.
            served.note = note
            raise
        served.fallback = None
        # What this connection's controls read, which a reload carried out after it ends does not change.
        connection_config = served.config
        # After `start()` too, and for a sharper reason than the tasks below: resolving the entry
        # agent's model asks AIMU what is locally available when no table names one, which raises when
        # the answer is nothing. `start()` has just built a client on that same answer, so by here it is
        # cached and the failure has already been reported above as the message it is.
        await channel.send_models(assistant.current_models())
        # After `start()`, and one frame rather than two: `arm_all` retires a past-due one-shot as it
        # arms, so a list sent before it can be wrong with nothing to correct it. Unguarded, because
        # `arm_all` just read the same file successfully.
        await channel.send_tasks(assistant.list_tasks())
        # Last of what the page needs before it is usable, so it can treat it as "everything a working page
        # depends on has arrived" and stop showing itself as starting. Only the collection list follows it.
        await channel.send_ready()

        async def send_collections() -> None:
            """Send the collection list, or say it could not be loaded. Never raises: the list is something
            to look at and nothing waits on it, so neither a failed walk nor a page gone mid-walk may end the
            connection's task group."""
            try:
                items = await assistant.list_collections()
            except Exception:
                logger.warning("Could not list document collections", exc_info=True)
                items = None
            try:
                if items is None:
                    await channel.send("Sorry, the collection list could not be loaded.")
                else:
                    await channel.send_collections(items)
            except Exception:
                # The page closed during the walk; the pump is the task that notices and ends the connection.
                logger.debug("The collection list had no page to go to", exc_info=True)

        # The walk visits every collection's folder, and a large vault, a slow drive, or a stale network mount
        # can make that take as long as it likes. So it runs beside the connection rather than in its way:
        # after `ready`, so the page never waits in its starting state for it, and as a task of its own rather
        # than awaited, so the socket is read and controls are answered meanwhile (awaited, it would hold the
        # reader the pump below exists for). A refresh starts one the same way, for the same reason. Teardown
        # cancels any still running; the thread under a hung walk cannot be stopped, but nothing waits on it.
        listings: set[asyncio.Task] = set()

        def refresh_collections() -> None:
            listing = asyncio.create_task(send_collections())
            listings.add(listing)
            listing.add_done_callback(listings.discard)

        refresh_collections()

        async def pump() -> None:
            """Read the socket in this task and apply what arrives in another, in arrival order.

            The two halves are split because they fail differently. Applying a frame can take arbitrarily
            long: a control that waits on the turn gate waits for in-flight turns to drain, which on a
            local model is minutes. Reading has to keep happening anyway, because a disconnect *is* a
            read, and this is the only task positioned to notice one. Handled inline (as this loop used to
            be), a slow control stopped the reading too: the disconnect behind it was never seen, so the
            one-connection guard in ``ws_endpoint`` was never released and the reload that would have
            recovered the page was refused as "busy in another tab". Killing the process was the only way
            out of a UI that had merely been asked to wait.

            One queue and one applying task, rather than a task per frame, because order is part of the
            contract: selecting a conversation and then sending a message has to bind the message to the
            conversation just selected. So a slow control still delays the frames behind it, including a
            ``/stop``. That is the honest cost of ordering, and it is now a delay rather than a wedge:
            reloading always works, and the reload tears the blocked handler down with the connection.
            """
            inbound: asyncio.Queue = asyncio.Queue()  # unbounded: a reader that blocks is the bug above

            # Conversation controls (new/select/delete) are handled here and never reach the channel; an
            # "input" frame (every message the composer sends, with whatever that message carries) is
            # decoded and fed with its text; an "approval_reply" frame (the Allow and Deny buttons) is fed
            # as the answer it carries, naming its prompt; all other frames ("/stop", a typed "y"/"n", and
            # anything another client sends as bare text) are fed to the channel as today.
            async def apply_frames() -> None:
                while True:
                    raw = await inbound.get()
                    # Once the assistant has drained for a reload or restart it tears down, closing its
                    # store before `run` returns and the pump is ended, so a frame applied to it then can
                    # raise against what it already closed. The page is about to reconnect onto the
                    # assistant that replaces this one, so the frame is dropped rather than applied.
                    if assistant.ending:
                        logger.debug("Dropped a frame sent while the assistant was ending: %.200s", raw)
                        continue
                    parsed = _parse_input(raw)
                    if parsed is not None:
                        text, data_urls, thinking, token, document_urls = parsed
                        # Save each upload to disk, then hand the agent the filesystem paths (AIMU
                        # base64-inlines them for the model; persistence later compacts them back to the
                        # same /images/<hash> reference). Undecodable data URLs are dropped.
                        paths = []
                        for data_url in data_urls:
                            reference = images.save_data_url(connection_config.images_path, data_url)
                            if reference:
                                paths.append(str(images.reference_to_path(connection_config.images_path, reference)))
                        documents = await _prepare_documents(
                            channel,
                            connection_config.attachments_path,
                            document_urls,
                            sum(Path(path).stat().st_size for path in paths),
                        )
                        # A message that was only documents, all of them refused, has nothing left to
                        # send: each refusal has already been told, and an empty turn would be a reply to
                        # nothing.
                        if not text.strip() and not paths and not documents:
                            continue
                        await channel.feed_input(
                            text, paths, thinking=thinking, token=token, documents=documents or None
                        )
                        continue
                    if _is_approval_reply(raw):
                        reply = _parse_approval_reply(raw)
                        if reply is None:
                            logger.warning("Dropped a malformed approval reply from the page: %.200s", raw)
                        else:
                            await channel.feed_approval(*reply)
                        continue
                    control = _parse_control(raw)
                    if control is None:
                        await channel.feed(raw)
                        continue
                    # Settings controls only touch model config, not the conversation list, so they
                    # return the current settings and skip the sidebar/history refresh below.
                    if control["type"] == "get_settings":
                        await channel.send_settings(assistant.current_settings())
                        continue
                    if control["type"] == "settings":
                        try:
                            await assistant.apply_settings(control.get("values", {}))
                        except LifecyclePending as error:
                            # Falls through to the settings frame, which puts the page's controls back.
                            await channel.send(_pending_refusal(error, "those settings were not applied"))
                        except DecisionWaiting as error:
                            await channel.send(_waiting_refusal(error))
                        except Exception:
                            logger.warning("Could not apply settings", exc_info=True)
                            await channel.send("Sorry, those settings could not be applied.")
                        await channel.send_settings(assistant.current_settings())
                        continue
                    # An export reads a conversation rather than switching the view onto it, so
                    # (unlike select/new/delete) it too skips the sidebar/history refresh below: it
                    # changes nothing about what the page is showing.
                    if control["type"] == "export":
                        try:
                            await _export_conversation(
                                channel, assistant, connection_config, str(control.get("id", ""))
                            )
                        except Exception:
                            logger.warning("Could not export conversation", exc_info=True)
                            await channel.send("Sorry, that conversation could not be exported.")
                        continue
                    # A duplicate writes a new conversation without switching to it, so it answers with
                    # a fresh conversation list (the copy has to appear in the sidebar) and, unlike
                    # select/new/delete/branch, skips the history replay below: the page is still
                    # displaying the conversation it was already on.
                    if control["type"] == "duplicate":
                        try:
                            await assistant.duplicate_conversation(str(control.get("id", "")))
                        except ConversationNotFound:
                            # Not worth a log line, like the branch control's: a row for a conversation
                            # another tab has since deleted is a stale page, not a fault.
                            await channel.send("That conversation is gone, so there was nothing to copy.")
                            continue
                        except Exception:
                            logger.warning("Could not duplicate conversation", exc_info=True)
                            await channel.send("Sorry, that conversation could not be duplicated.")
                            continue
                        await channel.send_conversations(assistant.list_conversations())
                        continue
                    # A title is not part of a transcript, so both rename controls answer with the
                    # sidebar alone and skip the history replay below, like "duplicate".
                    if control["type"] == "rename":
                        try:
                            written = await assistant.rename_conversation(
                                str(control.get("id", "")),
                                str(control.get("title", "")),
                                replacing=str(control.get("replacing", "")),
                            )
                        except LifecyclePending as error:
                            await channel.send(_pending_refusal(error, "that conversation was not renamed"))
                            # The row shows the typed title until a sidebar frame says otherwise.
                            await channel.send_conversations(assistant.list_conversations())
                            continue
                        except Exception:
                            logger.warning("Could not rename conversation", exc_info=True)
                            await channel.send("Sorry, that conversation could not be renamed.")
                            continue
                        if not written:
                            # Covers both refusals ``rename_conversation`` can make, because the page
                            # can act on neither differently: a title that moved under a stale row, and
                            # a conversation another tab deleted. Not worth a log line for the same
                            # reason the branch control's ``ConversationNotFound`` is not.
                            await channel.send(
                                "That conversation was not renamed: it changed or was deleted since "
                                "the sidebar last drew it."
                            )
                            # The sidebar goes out even when nothing was written. Until this frame the
                            # typed title exists only in the page, so without it the row would sit
                            # showing a name the store never took.
                            await channel.send_conversations(assistant.list_conversations())
                        continue
                    # Returns as soon as the model call is *started*, not when it lands, so a local
                    # model does not hold up every control queued behind this one. The new title
                    # reaches the page as its own sidebar push whenever it arrives.
                    if control["type"] == "retitle":
                        try:
                            assistant.regenerate_title(str(control.get("id", "")))
                        except LifecyclePending as error:
                            await channel.send(_pending_refusal(error, "no new title was written"))
                            # The page holds the button disabled until a conversation list arrives.
                            await channel.send_conversations(assistant.list_conversations())
                        continue
                    # Task controls mostly touch only the scheduled-task registry, so like the settings
                    # controls they answer with a fresh task list and skip the history refresh.
                    if control["type"] == "get_tasks":
                        try:
                            # list_tasks raises rather than reading an empty list from a config a
                            # mid-session hand-edit left unparseable, so that failure never reads as
                            # "there are no tasks" and looks like every scheduled task was cancelled.
                            await channel.send_tasks(assistant.list_tasks())
                        except Exception:
                            logger.warning("Could not list tasks", exc_info=True)
                            await channel.send("Sorry, the task list could not be loaded.")
                        continue
                    if control["type"] == "get_collections":
                        refresh_collections()
                        continue
                    # A background card's Stop, naming the conversation the card was drawn in so it cannot reach
                    # another's worker. Nothing is repainted: the worker's "stopped" outcome is what reports the stop,
                    # as a turn of its own. A worker already gone has nothing to stop.
                    if control["type"] == "stop_background":
                        handle, conversation_id = str(control.get("handle", "")), str(control.get("id", ""))
                        if not assistant.stop_background(handle, conversation_id):
                            await channel.send("That background task had already ended.")
                        continue
                    if control["type"] == "task":
                        action = str(control.get("action", ""))
                        try:
                            # task_action allowlists the action, so an unrecognized one raises here
                            # rather than reaching the registry.
                            assistant.task_action(action, str(control.get("name", "")))
                        except LifecyclePending as error:
                            await channel.send(_pending_refusal(error, "that task was not run"))
                        except Exception:
                            logger.warning("Could not apply task action", exc_info=True)
                            await channel.send("Sorry, that task action could not be applied.")
                        # "stop" is the one action whose effect is not in the task list at all: the page
                        # reads whether a task is running off the running marker on its conversations, so
                        # the button it just used would otherwise linger until the run's own push landed.
                        # "delete" releases the task's conversations, which the page's copy still ties to it.
                        if action in ("stop", "delete"):
                            await channel.send_conversations(assistant.list_conversations())
                        try:
                            await channel.send_tasks(assistant.list_tasks())
                        except Exception:
                            logger.warning("Could not list tasks", exc_info=True)
                            await channel.send("Sorry, the task list could not be loaded.")
                        continue
                    if control["type"] == "new":
                        try:
                            await assistant.new_conversation()
                        except ModelClientError:
                            logger.warning("Could not build agent for new conversation", exc_info=True)
                            await channel.send("Sorry, that conversation could not be created.")
                            continue
                    elif control["type"] == "select":
                        try:
                            await assistant.select_conversation(control["id"])
                        except ModelClientError:
                            logger.warning("Could not build agent for conversation switch", exc_info=True)
                            await channel.send("Sorry, that conversation could not be opened.")
                            continue
                    elif control["type"] == "delete":
                        try:
                            await assistant.delete_conversation(control["id"])
                        except LifecyclePending as error:
                            await channel.send(_pending_refusal(error, "that conversation was not deleted"))
                            continue
                        except ModelClientError:
                            logger.warning("Could not build agent after conversation delete", exc_info=True)
                            await channel.send("Sorry, that conversation could not be deleted.")
                            continue
                    elif control["type"] == "delete_task_with_conversations":
                        try:
                            await assistant.delete_task_with_conversations(str(control.get("name", "")))
                        except LifecyclePending as error:
                            await channel.send(_pending_refusal(error, "nothing was deleted"))
                            continue
                        except Exception:
                            # Falls through to the repaint, since some conversations may already be gone.
                            logger.warning("Could not delete a task with its conversations", exc_info=True)
                            await channel.send("Sorry, that task and its conversations could not all be deleted.")
                    elif control["type"] == "branch":
                        try:
                            index = int(control.get("message_index", -1))
                        except TypeError, ValueError:
                            await channel.send("Sorry, that branch point could not be read.")
                            continue
                        try:
                            await assistant.branch_conversation(str(control.get("id", "")), index)
                        except TurnNotFound:
                            # Not a failure worth a log line: the turn is simply not stored yet, which
                            # a page holding a stale index can ask about honestly.
                            await channel.send("That turn isn't saved yet, so there is nothing to branch from.")
                            continue
                        except ModelClientError:
                            logger.warning("Could not build agent for conversation branch", exc_info=True)
                            await channel.send("Sorry, that conversation could not be branched.")
                            continue
                    elif control["type"] == "truncate":
                        try:
                            index = int(control.get("message_index", -1))
                        except TypeError, ValueError:
                            await channel.send("Sorry, that turn could not be read.")
                            continue
                        try:
                            await assistant.truncate_conversation(str(control.get("id", "")), index)
                        except LifecyclePending as error:
                            await channel.send(_pending_refusal(error, "nothing was deleted"))
                            continue
                        except TurnInFlight:
                            # Actionable, so it says what to do, without naming an affordance: the Stop
                            # button and /stop are the same act, and only one of them is on this page.
                            await channel.send(
                                "A turn is still running in that conversation, so nothing was deleted. "
                                "Stop the turn first, then try again."
                            )
                            continue
                        except ConversationNotFound:
                            await channel.send("That conversation is gone, so there was nothing to delete from.")
                            continue
                        except TurnNotFound:
                            # Not worth a log line, like the branch control's. Worded for all three
                            # causes rather than the pending-save one: an index from before an earlier
                            # deletion, and one naming a loop-injected message, name a turn that is gone
                            # rather than one on its way, and inviting a retry for those is pointless.
                            await channel.send(
                                "That turn isn't in the saved conversation, so there was nothing to delete."
                            )
                            continue
                    elif control["type"] == "retry":
                        try:
                            index = int(control.get("message_index", -1))
                        except TypeError, ValueError:
                            await channel.send("Sorry, that turn could not be read.")
                            continue
                        token = control.get("token")
                        try:
                            await assistant.retry_turn(
                                str(control.get("id", "")), index, token=token if isinstance(token, str) else None
                            )
                        except TurnInFlight:
                            await channel.send(
                                "A turn is still running in that conversation, so nothing was retried. "
                                "Stop the turn first, then try again."
                            )
                            continue
                        except LifecyclePending as error:
                            await channel.send(_pending_refusal(error, "nothing was retried"))
                            continue
                        except ConversationNotFound:
                            await channel.send("That conversation is gone, so there was nothing to retry.")
                            continue
                        except TurnNotFound:
                            await channel.send(
                                "That turn isn't in the saved conversation, so there was nothing to retry."
                            )
                            continue
                        except WorkflowUnavailable as error:
                            await channel.send(
                                f"That turn ran through /{error.command}, which this assistant no longer offers, "
                                "so nothing was retried."
                            )
                            continue
                        except ImagesUnavailable:
                            await channel.send("That turn's images are no longer on disk, so nothing was retried.")
                            continue
                        except ModelClientError:
                            # The one refusal that arrives after the cut, so it says the turn is gone, and
                            # falls through to the repaint so the page stops showing it.
                            logger.warning("Could not build agent for a retried turn", exc_info=True)
                            await channel.send(
                                "That turn was deleted, but it could not be sent again because the model client "
                                "could not be built. Check the model in your config.toml, then send the message "
                                "again."
                            )
                        # Falls through to the repaint below, which is what puts the resent message on the
                        # page: the catch-up record `retry_turn` opened carries its bubble, and the turn's
                        # own frames stream in after it.
                    await _sync_view(channel, assistant)

            async def read_socket() -> None:
                try:
                    # Not `while True`: a send to a vanished tab marks the socket disconnected without
                    # waking this loop, and Starlette's receive_text then raises RuntimeError rather than
                    # WebSocketDisconnect. Nothing awaits between this check and Starlette's own.
                    while websocket.application_state == WebSocketState.CONNECTED:
                        inbound.put_nowait(await websocket.receive_text())
                except WebSocketDisconnect:
                    pass

            # Whichever half finishes first ends the connection, in both directions. A disconnect ends
            # the reader, which is the ordinary case. An unexpected error in a control ends the applier,
            # and has to end the reader with it: left running, it would queue frames into a drain nobody
            # reads, which is this same wedge in a new place. `result()` re-raises that error rather than
            # letting `gather` below swallow it, so an unhandled failure still tears the connection down
            # the way it did when controls were applied inline.
            applying = asyncio.create_task(apply_frames())
            reading = asyncio.create_task(read_socket())
            try:
                done, _ = await asyncio.wait({applying, reading}, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task is applying and assistant.ending and task.exception() is not None:
                        # A frame already being applied when the drain finished met that same teardown.
                        # The connection is ending anyway, so this ends it quietly rather than with a trace.
                        logger.debug("A frame failed as the assistant was ending.", exc_info=task.exception())
                        continue
                    task.result()
            finally:
                # First, before anything here can wait: from this point the connection is only tearing
                # down, and a reload connecting now should queue behind it rather than be refused.
                guard["closing"] = True
                applying.cancel()
                reading.cancel()
                await asyncio.gather(applying, reading, return_exceptions=True)
                # The sentinel ends receive(), which stops the scheduler and assistant.run().
                await channel.feed(None)

        async def serve_assistant() -> None:
            await assistant.run()
            # `run` returns with the socket still open only when the assistant ended its own serve loop to
            # carry out a request. Ending the pump is what ends the connection then: the socket is closed
            # once this returns, and the page reconnects onto whatever the request leaves behind. When the
            # page closed first, the pump has already returned and this does nothing.
            pumping.cancel()

        try:
            async with asyncio.TaskGroup() as tg:
                pumping = tg.create_task(pump())
                tg.create_task(serve_assistant())
        finally:
            for listing in listings:
                listing.cancel()
            # Only once the group has exited has this connection's teardown finished: the turns are
            # cancelled and the assistant closed, so nothing is left running on the config about to be
            # replaced. In a `finally` because however the connection ended, a request left held is the
            # app's to carry out, and leaving it held would carry it out at some later disconnect instead.
            request = host.held if host is not None else None
            if request is not None:
                host.withdraw()
                if stopping():
                    # The server is exiting (Ctrl-C, or a termination signal), which is what closed the
                    # socket during the drain. A restart carried out now would exec a process the user just
                    # stopped, or leave a note for a restart that never happened.
                    logger.info("The server stopped while a %s was pending, so it was not carried out.", request.action)
                else:
                    carry_out_held(request)

    return Starlette(
        routes=[
            Route("/", index),
            Route("/download/{name:str}", download),  # generated files (e.g. markdown_to_pdf PDFs)
            Route("/images/{name:str}", image),  # uploaded + generated images
            Route("/attachments/{name:str}", attachment),  # documents attached to a message
            Route("/payloads/{name:str}", payload),  # oversized sub-agent tool responses
            Route("/fonts/{name:str}", static_font),  # vendored KaTeX woff2 fonts
            Route("/oauth-callback", oauth_callback, methods=["POST"]),  # an MCP sign-in pasted back by hand
            Route("/{name:str}", static_asset),  # the page's own css, js, and icon, plus vendored libraries
            WebSocketRoute("/ws", ws_endpoint),
        ]
    )


def _server(config: AssistantConfig, args: argparse.Namespace, **uvicorn_kwargs):
    """The uvicorn server for ``config``, whose app can reload from ``args`` and stops the server to restart.

    Both entry points build it here, because a restart needs this handle: stopping the server is what lets
    the front end return, and ``kokua.cli`` execs once it has.
    """
    import uvicorn

    from ..cli import flag_keys, print_access_summary, resolve_config

    print_access_summary(config, say=_console().info)

    def restart() -> None:
        server.should_exit = True

    app = build_app(
        config,
        resolve=functools.partial(resolve_config, args),
        startup_text=read_text(config.config_path) or "",
        flag_keys=flag_keys(args),
        on_restart=restart,
        stopping=lambda: server.should_exit,
    )
    server = uvicorn.Server(uvicorn.Config(app, host=config.host, port=config.port, **uvicorn_kwargs))
    return server


async def run(config: AssistantConfig, args: argparse.Namespace) -> None:
    """Run the web server within the current asyncio loop (for the unified `kokua --frontend web`)."""
    await _server(config, args).serve()


def serve(config: AssistantConfig, args: argparse.Namespace, **uvicorn_kwargs) -> None:
    """Blocking server start, used by the `kokua-web` console script.

    Runs the server itself rather than through `uvicorn.run`, which builds its own and so offers no handle
    to stop it by. Unlike `uvicorn.run`, an interrupt is not swallowed here: it propagates so
    `kokua.cli.main_web` can tell it from a normal return and not exec a restart the user just stopped.
    What `uvicorn.run` adds otherwise is kept: a server that never started (its port already taken) exits
    nonzero.
    """
    from uvicorn.main import STARTUP_FAILURE

    server = _server(config, args, **uvicorn_kwargs)
    server.run()
    if not server.started:
        raise SystemExit(STARTUP_FAILURE)


def serve_command_line() -> None:
    """Resolve config (defaults < file < flags) from this process's command line, then serve.

    Reached only through ``kokua.cli.main_web``, which runs the AIMU preflight first (importing *this*
    module already pulls in the AIMU surface that preflight exists to check, so the check cannot live
    here) and execs a restart once this returns.
    """
    from ..cli import build_arg_parser, resolve_config

    args = build_arg_parser("kokua-web").parse_args()
    serve(resolve_config(args), args)


def main() -> None:
    """``python -m kokua.frontends.web``: the ``kokua-web`` console script's own path, restart exec included.

    Routed through ``kokua.cli.main_web`` rather than serving here, because the exec that carries out a
    ``/restart`` happens there, after the server returns. This module is already imported by the time
    the preflight runs on this route, which is the one ordering ``main_web`` cannot keep for it; the
    console script keeps it.
    """
    from ..cli import main_web

    main_web()


FRONTEND = FrontEnd(
    name="web",
    description="Serve a browser chat UI over WebSocket (needs the 'web' extra).",
    run=run,
)


if __name__ == "__main__":
    main()
