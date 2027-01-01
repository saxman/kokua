"""Browser-driven end-to-end tests of the web UI's client JS (opt-in: ``pytest -m e2e``).

These cover the one surface pytest otherwise can't reach: the page script in ``web_static/index.html``
turning server frames into DOM. The server-side frame contract (what frames are emitted, and the
muting/gating that decides them) is already unit-tested in ``test_web.py`` against a fake socket; here
we run the real page in headless Chromium against a live server so the client's rendering is exercised
too: alert cards, the inline "working" indicator, and that a background turn's output never leaks
into the conversation being viewed.

Deselected by default (``addopts = -m 'not e2e'``); run with ``uv run pytest -m e2e``. Needs the ``web``
extra and a Chromium (``uv run playwright install chromium``). The tests are skipped (not errored) when
those aren't installed, so the default mock-only suite stays green without them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import re
import socket
import threading
import time

import pytest

# Opt-in suite: skip cleanly at collection when the browser/server deps aren't installed, so the
# default `-m 'not e2e'` run never errors on a machine without the web extra or Playwright.
uvicorn = pytest.importorskip("uvicorn")
sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

from aimu.models import StreamChunk, StreamingContentType  # noqa: E402
from tests.channels import example_agents, shipped_default_confirm  # noqa: E402
from tests.fakes import code_and_state  # noqa: E402
from tests.helpers import MockAsyncModelClient  # noqa: E402

from kokua.config.schema import AgentConfig, AssistantConfig, MCPServerConfig  # noqa: E402
from kokua.frontends.web import build_app  # noqa: E402

pytestmark = pytest.mark.e2e

REPLY = "Hello from the assistant."

# The reconnect notice while a retry is pending. The seconds are the point: a bare "Reconnecting"
# matches the in-flight label too, which is not what these tests are asserting.
COUNTDOWN = re.compile(r"Reconnecting in \d+s")


class _SlowClient(MockAsyncModelClient):
    """A mock model client that streams its reply immediately, then holds the turn open for `delay`.

    Streaming the reply token up front makes the turn *observably* live and bound to the conversation
    it started in (the token renders there), so a test can wait for it before switching away -- which
    both eliminates the send-then-switch bind race and lets it then drive background muting, the
    completion notification, and the switch-in "working" indicator deterministically.

    `tail`, if given, is streamed as a second chunk *after* the delay, i.e. after the test has switched
    conversations. That is what makes a test of muting mean anything: with the reply alone, the only
    frame still in flight across the switch is the turn's `done` terminator, which renders no content,
    so a leak of the reply's remaining tokens would go unnoticed.

    `lead_delay` holds the turn open *before* its first chunk, which is the only way to observe the
    gap between sending and the first frame -- what the inline working indicator fills. Distinct from
    `delay`, which holds the turn open after the reply has already rendered.

    `tool_response`, if given, streams one TOOL_CALLING chunk carrying it ahead of the reply. AIMU yields
    that phase only once a call has returned, so the chunk carries the call and its result together --
    which is what a live tool card renders from. `tool_between` streams the same chunk *between* the
    reply and the tail instead, which is the shape of a turn that says something, calls a tool, and then
    says more -- the one that tells you whether the first half keeps its place above the card."""

    def __init__(
        self,
        delay: float = 0.0,
        reply: str = REPLY,
        tail: str = "",
        tool_response: str = "",
        tool_between: str = "",
        thinking: str = "",
        blank_lead: str = "",
        lead_delay: float = 0.0,
        emit_request: bool = False,
    ):
        super().__init__([])
        self._emit_request = emit_request
        self._delay = delay
        self._lead_delay = lead_delay
        self._reply = reply
        self._tail = tail
        self._tool_response = tool_response
        self._tool_between = tool_between
        self._thinking = thinking
        self._blank_lead = blank_lead

    async def _chat(self, user_message, generate_kwargs=None, use_tools=True, stream=False, images=None, audio=None):
        if stream:
            return self._chat_streamed(user_message, generate_kwargs, use_tools, images=images)
        await asyncio.sleep(self._delay)
        self.messages.append({"role": "user", "content": user_message})
        self.messages.append({"role": "assistant", "content": self._reply + self._tail})
        return self._reply + self._tail

    async def _chat_streamed(self, user_message, generate_kwargs=None, use_tools=True, images=None):
        self.messages.append({"role": "user", "content": user_message})
        if self._emit_request:
            # MockAsyncModelClient never reaches AIMU's request seam, so emit what a provider would.
            from aimu.events import RequestPrepared
            from aimu.models._internal.chat_state import _effective_sink

            sink = _effective_sink(self)
            if sink is not None:
                sink(RequestPrepared(provider="Mock", model="qwen", endpoint="http://x", payload={"messages": []}))
        await asyncio.sleep(self._lead_delay)  # the silence a sent message opens with
        if self._thinking:
            yield StreamChunk(StreamingContentType.THINKING, self._thinking)
        if self._blank_lead:
            # What a server that strips reasoning itself sends first: the newlines that followed it.
            yield StreamChunk(StreamingContentType.GENERATING, self._blank_lead)
        if self._tool_response:
            yield StreamChunk(
                StreamingContentType.TOOL_CALLING,
                {"name": "get_web_content", "arguments": {"url": "u"}, "response": self._tool_response},
            )
        yield StreamChunk(StreamingContentType.GENERATING, self._reply)  # renders now in the viewed conversation
        await asyncio.sleep(self._delay)  # hold the turn open so a test can switch away mid-reply
        if self._tool_between:
            yield StreamChunk(
                StreamingContentType.TOOL_CALLING,
                {"name": "get_web_content", "arguments": {"url": "u"}, "response": self._tool_between},
            )
        if self._tail:
            yield StreamChunk(StreamingContentType.GENERATING, self._tail)  # arrives after that switch
        self.messages.append({"role": "assistant", "content": self._reply + self._tail})


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(app, port: int, started: list) -> str:
    """Run `app` under uvicorn in a thread and return its base URL, appending it to `started`.

    Shared by both server fixtures below, which differ only in who chooses the port: the reconnect
    tests need the same port twice, since the page under test holds a URL and a server on a fresh
    port is a different server as far as the browser is concerned.
    """
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn server did not start in time"
    started.append((server, thread))
    return f"http://127.0.0.1:{port}"


def _stop(running: list) -> None:
    for server, thread in running:
        server.should_exit = True
        thread.join(timeout=10)
    running.clear()


@pytest.fixture
def live_server():
    """Factory: start the real web app (backed by a `_SlowClient`) under uvicorn in a thread.

    Returns a callable `start(delay=0.0, seed=None, reply=REPLY, tail="") -> base_url`. Servers are torn down after the
    test. Plugins are off so startup is fast and model-free; the mock client handles turns. The agents
    are the shipped ones (`Assistant.create` refuses an empty set), and nothing here spawns a
    sub-agent, so they only need to exist. `seed`, if given, is called with the `AssistantConfig`
    before the app is built, so a test can plant a conversation (e.g. a session with recorded
    sub-agent events) ahead of startup.
    """
    started: list[tuple] = []

    def start(
        delay: float = 0.0,
        seed=None,
        reply: str = REPLY,
        tail: str = "",
        tool_response: str = "",
        tool_between: str = "",
        thinking: str = "",
        blank_lead: str = "",
        lead_delay: float = 0.0,
        emit_request: bool = False,
        configured_effort: bool | str | None = None,
    ) -> str:
        agents = example_agents()
        config = AssistantConfig(
            agents=agents,
            entry_agent="assistant",
            default_confirm=shipped_default_confirm(agents),
            thinking=configured_effort,
        )
        if seed is not None:
            seed(config)
        app = build_app(
            config,
            client_factory=lambda conversation_id: _SlowClient(
                delay,
                reply=reply,
                tail=tail,
                tool_response=tool_response,
                tool_between=tool_between,
                thinking=thinking,
                blank_lead=blank_lead,
                lead_delay=lead_delay,
                emit_request=emit_request,
            ),
        )
        return _serve(app, _free_port(), started)

    yield start

    _stop(started)


@pytest.fixture
def restartable_server():
    """Factory: the same app, on a port fixed for the test, that can be stopped and brought back up.

    Yields `(start, stop)`. Both are idempotent enough for the reconnect tests: `start` brings a server
    up on the fixed port, `stop` takes down whatever is running on it. `$KOKUA_HOME` is the same temp
    dir across restarts (conftest), so the second server reads the store the first one wrote, which is
    what makes a reconnected page's resync meaningful rather than a fresh install's.
    """
    port = _free_port()
    running: list[tuple] = []

    def start() -> str:
        agents = example_agents()
        config = AssistantConfig(
            agents=agents, entry_agent="assistant", default_confirm=shipped_default_confirm(agents)
        )
        app = build_app(config, client_factory=lambda conversation_id: _SlowClient(0.0))
        return _serve(app, port, running)

    def stop() -> None:
        _stop(running)

    yield start, stop

    stop()


@pytest.fixture
def slow_boot_server(monkeypatch):
    """Factory: a server whose agent holds one MCP server from its first turn, slow to connect.

    `Assistant.start()` waits a bounded time for a server like that before it builds the first agent, which
    is what makes a boot window wide enough to observe. Without one, `start()` returns before a test's first
    assertion could run, and the state this is for would go untested whatever the page does.
    """

    class _FakeMCPClient:
        async def as_tools(self) -> list:
            return []

    async def _slow_connect(url, *, bearer_token=None, auth_mode=None, notify, retire_alert, oauth):
        await asyncio.sleep(1.5)
        return _FakeMCPClient(), "none"

    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", _slow_connect)

    started: list[tuple] = []

    def start() -> str:
        agents = {**example_agents(), "assistant": AgentConfig(available=["slow"])}
        config = AssistantConfig(
            agents=agents,
            entry_agent="assistant",
            default_confirm=[],
            mcp_servers=[MCPServerConfig(url="http://mcp.invalid", name="slow")],
        )
        app = build_app(config, client_factory=lambda conversation_id: _SlowClient(0.0))
        return _serve(app, _free_port(), started)

    yield start

    _stop(started)


def _open(page, url: str) -> None:
    """Load the page and wait until it is interactive.

    Two waits, not one. The sidebar list renders as soon as the conversation frame lands, which is now
    before the assistant has finished starting, and a row is deliberately not clickable until the
    `ready` frame clears the starting state. Waiting only for the row would hand a test a sidebar that
    ignores its click.
    """
    page.goto(url)
    page.wait_for_selector("#conv-list li")
    page.wait_for_selector("body:not(.booting)")


# A tool card's metric: "running…" on its label while the call runs, then its size in its hover section.
_METRIC = ":scope > .fold-header .fold-metric, :scope > .fold-meta > .fold-metric"

_BLOCK = "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' bubble ')][1]"


def _reveal(control):
    """Hover the transcript block a control belongs to, and return the control.

    A card's hover section takes no pointer events until its header is hovered (see `.fold-meta` in
    app.css), so a round button in it cannot be clicked or hovered straight from wherever the pointer
    was: Playwright reports the label underneath as intercepting the event. Hovering first is what a
    user does too. A control outside the transcript (a sidebar row's) has no block and is returned as is.
    """
    block = control.locator(_BLOCK)
    if block.count():
        # A card's hover section answers its header, not the whole card (see `.fold-meta`).
        header = block.first.locator("> .fold-header")
        (header if header.count() else block.first).hover()
    return control


def test_send_message_renders_reply(page, live_server):
    """Core frame->DOM path: a sent message renders a user bubble and the streamed reply."""
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "ping")
    page.click("#send")
    expect(page.locator(".bubble.user", has_text="ping")).to_be_visible()
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)


def test_collections_section_lists_held_and_unavailable_collections(page, live_server, tmp_path):
    """The section shows what the assistant can read: a collection it holds read-only, one it was never
    granted, and Kokua's own, each worded by the page."""
    import dataclasses

    from kokua.config.schema import DocumentCollectionConfig

    notes, papers = tmp_path / "notes", tmp_path / "papers"
    notes.mkdir()
    papers.mkdir()
    (notes / "a.md").write_text("alpha", encoding="utf-8")

    def seed(config):
        config.document_collections = [
            DocumentCollectionConfig("notes", notes, writable=True, description="My notes"),
            DocumentCollectionConfig("papers", papers),
        ]
        # The shipped agent with `notes` in place of the whole `documents` grant, so `papers` is declared but
        # not held. A part grant builds no write tools, so the shipped gates on them would gate nothing, which
        # startup refuses; they go too.
        assistant = config.agents["assistant"]
        available = [name for name in assistant.available if name != "documents"] + ["notes"]
        config.agents["assistant"] = dataclasses.replace(assistant, available=available)
        config.default_confirm = [entry for entry in config.default_confirm if not entry.startswith("documents.")]

    _open(page, live_server(seed=seed))

    section = page.locator("#collections")
    expect(section).to_be_visible()
    notes_row = section.locator(".collection-row", has_text="notes")
    expect(notes_row).to_contain_text("read-only")
    expect(notes_row).to_contain_text("My notes")
    expect(notes_row).to_contain_text("1 document")
    # The folder is on the row, not only in a tooltip: its tail is what tells two vaults apart.
    folder = notes_row.locator(".collection-folder")
    expect(folder).to_have_text(f"…/{tmp_path.name}/notes")
    expect(folder).to_have_attribute("title", str(notes))
    papers_row = section.locator(".collection-row", has_text="papers")
    expect(papers_row).to_have_class(re.compile(r"\bunavailable\b"))
    expect(papers_row).to_contain_text("not available to this assistant")
    expect(section.locator(".collection-row", has_text="kokua")).to_contain_text("Documents the assistant saves")


def test_welcome_chip_sends_suggestion(page, live_server, first_run):
    """A fresh store opens on the welcome bubble with one chip per suggestion. Clicking one sends it
    through the composer's own submit, so the user bubble is theirs and the chips go away."""
    _open(page, live_server())

    chips = page.locator(".welcome-chip")
    expect(chips).to_have_count(3)
    text_bottom = page.locator(".bubble.assistant .bubble-body.md > :not(.welcome-chips)").last.bounding_box()
    chip_box = chips.first.bounding_box()
    assert chip_box["y"] >= text_bottom["y"] + text_bottom["height"]
    chips.first.click()

    expect(page.locator(".bubble.user", has_text="Start a conversation to learn about me")).to_be_visible()
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    expect(page.locator(".welcome-chip")).to_have_count(0)


def test_welcome_chip_appends_to_a_draft_without_sending(page, live_server, first_run):
    """A chip never overwrites what the user has typed: it adds its words on a new line and leaves sending
    to them, so the chips stay."""
    _open(page, live_server())
    page.fill("#msg", "my draft")

    page.locator(".welcome-chip").first.click()

    assert page.input_value("#msg") == "my draft\nStart a conversation to learn about me"
    expect(page.locator(".bubble.user")).to_have_count(0)
    expect(page.locator(".welcome-chip")).to_have_count(3)

    page.click("#send")  # the user sends the combined draft: the chips go with it
    expect(page.locator(".welcome-chip")).to_have_count(0)


def test_welcome_chips_go_when_the_user_types_a_reply_instead(page, live_server, first_run):
    _open(page, live_server())
    expect(page.locator(".welcome-chip")).to_have_count(3)

    page.fill("#msg", "ping")
    page.click("#send")

    expect(page.locator(".bubble.user", has_text="ping")).to_be_visible()
    expect(page.locator(".welcome-chip")).to_have_count(0)


def test_welcome_after_a_reply_and_a_reload_keeps_its_bubble_and_drops_its_chips(page, live_server, first_run):
    """Once the user has written in, a reload replays the welcome as text alone: no chips."""
    _open(page, live_server())
    expect(page.locator(".welcome-chip")).to_have_count(3)
    page.fill("#msg", "ping")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)

    page.reload()
    page.wait_for_selector("body:not(.booting)")

    expect(page.locator(".bubble.assistant", has_text="Welcome to Kokua")).to_be_visible()
    expect(page.locator(".bubble.user", has_text="ping")).to_be_visible()
    expect(page.locator(".welcome-chip")).to_have_count(0)


def test_an_answer_stays_above_a_tool_call_that_followed_it(page, live_server):
    """A turn that writes prose, calls a tool, then writes more renders in that order. The answer bubble
    the user watched arrive first must not be relocated below the card when the second half starts
    streaming: the page closes the first bubble at the boundary and opens a second one under the card."""
    _open(page, live_server(delay=0.0, tail="And here is what it said.", tool_between="the page body"))
    page.fill("#msg", "fetch it")
    page.click("#send")

    tail = page.locator(".bubble.assistant", has_text="And here is what it said.")
    expect(tail).to_be_visible(timeout=10_000)
    blocks = page.locator("#log > .bubble")
    # user, the first answer, the tool card, the second answer -- in the order they were emitted.
    expect(blocks).to_have_count(4)
    expect(blocks.nth(1)).to_contain_text(REPLY)
    expect(blocks.nth(2)).to_have_class(re.compile(r"\btool\b"))
    expect(blocks.nth(3)).to_contain_text("And here is what it said.")
    expect(blocks.nth(1)).not_to_contain_text("And here is what it said.")


def test_markdown_renders_while_the_answer_is_still_streaming(page, live_server):
    """The reader should not have to wait for `done` to see structure. The client reparses the whole
    accumulated buffer on a throttled tick, so headings and emphasis are already markup while the turn
    is open. The single `.bubble-ts` is the assertion that the turn *is* still open: only the user
    bubble is stamped until `finalizeStreaming` stamps the answer."""
    reply = "## Live heading\n\nSome **bold** prose.\n"
    _open(page, live_server(delay=5.0, reply=reply))
    page.fill("#msg", "ping")
    page.click("#send")

    expect(page.locator(".bubble.assistant h2", has_text="Live heading")).to_be_visible(timeout=5_000)
    expect(page.locator(".bubble.assistant strong", has_text="bold")).to_be_visible()
    expect(page.locator("#log .bubble-ts")).to_have_count(1)


def test_an_unterminated_code_fence_renders_as_code_while_it_streams(page, live_server):
    """A fence that has not closed yet is the case a naive live render gets wrong: marked sees one
    stray ``` and emits the body as paragraph text, so the block would flicker from prose to code at
    `done`. The client closes the open fence before parsing, so the body is `<pre><code>` the whole
    way through."""
    _open(page, live_server(delay=5.0, reply="Here it is:\n\n```python\nx = 1\n"))
    page.fill("#msg", "ping")
    page.click("#send")

    expect(page.locator(".bubble.assistant pre code")).to_contain_text("x = 1", timeout=5_000)
    expect(page.locator("#log .bubble-ts")).to_have_count(1)  # still mid-turn


def test_math_is_typeset_only_once_the_turn_finishes(page, live_server):
    """KaTeX is the expensive half of the render and a half-typed `$x^` is noise, so `typesetMath` is
    deferred to `finalizeStreaming`: mid-stream the TeX stands as source text, and the completed answer
    carries KaTeX's markup."""
    _open(page, live_server(delay=2.0, reply="## Heading\n\nGiven $E = mc^2$ we proceed.\n"))
    page.fill("#msg", "ping")
    page.click("#send")

    bubble = page.locator(".bubble.assistant").first
    # The heading proves the live render already ran, which is what makes the absent KaTeX mean
    # "deferred" rather than "nothing has rendered yet".
    expect(bubble.locator("h2", has_text="Heading")).to_be_visible(timeout=5_000)
    expect(bubble).to_contain_text("$E = mc^2$")
    expect(bubble.locator(".katex")).to_have_count(0)

    expect(bubble.locator(".katex")).to_have_count(1, timeout=10_000)
    expect(bubble.locator(".bubble-ts")).to_be_visible()


def test_send_and_stop_swap_places(page, live_server):
    """One primary action, never a disabled button: Send is replaced by Stop for the duration of a
    turn. Switching conversations mid-turn must hand Send back, or the composer of the conversation you
    switched into would be unusable."""
    _open(page, live_server(delay=3.0))
    send, stop = page.locator("#send"), page.locator("#stop")
    expect(send).to_be_visible()
    expect(stop).to_be_hidden()

    page.fill("#msg", "ping")
    send.click()
    expect(stop).to_be_visible()
    expect(send).to_be_hidden()

    page.click("#new-conv")  # switching away leaves that turn running in the background
    expect(send).to_be_visible()  # ...and this conversation is idle, so it can be typed into
    expect(stop).to_be_hidden()

    page.locator("#conv-list li").nth(1).locator(".conv-title").click()  # back into the still-running one
    expect(stop).to_be_visible()  # the composer follows the conversation you are viewing
    expect(stop).to_be_hidden(timeout=10_000)  # ...and hands Send back when that turn ends


def test_enter_sends_and_shift_enter_makes_a_newline(page, live_server):
    """A textarea, not an input: a message can contain a newline. Enter still sends, because a chat
    composer that needs a button click for every message is worse than the multi-line it enables."""
    _open(page, live_server(delay=0.0))
    box = page.locator("#msg")
    box.click()
    box.type("first")
    page.keyboard.press("Shift+Enter")
    box.type("second")
    assert box.input_value() == "first\nsecond"

    page.keyboard.press("Enter")
    expect(page.locator(".bubble.user", has_text="first")).to_be_visible()
    assert box.input_value() == ""
    # Exactly one: the keydown handler calls requestSubmit(), and a second listener or a surviving
    # native submit would echo the message twice.
    expect(page.locator(".bubble.user")).to_have_count(1)


def test_bubbles_show_timestamp_caption(page, live_server):
    """The user bubble and the streamed reply each carry a datetime caption (`.bubble-ts`)."""
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "ping")
    page.click("#send")
    # User bubble stamped at submit; assistant bubble stamped when the stream finalizes.
    expect(page.locator(".bubble.user .bubble-ts")).to_be_visible()
    expect(page.locator(".bubble.assistant .bubble-ts")).to_be_visible(timeout=10_000)


def test_transcript_is_one_flat_column_with_hover_timestamps(page, live_server):
    """The flat transcript: user and assistant rows share a left edge instead of alternating sides,
    and the datetime caption is revealed on hover rather than printed under every block. The caption
    stays in the DOM at zero opacity, which is why the older visibility assertions still hold."""
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "ping")
    page.click("#send")
    user = page.locator(".bubble.user")
    assistant = page.locator(".bubble.assistant")
    expect(assistant).to_be_visible(timeout=10_000)

    # Same left edge: the bubble metaphor put these on opposite sides of the pane.
    assert abs(user.bounding_box()["x"] - assistant.bounding_box()["x"]) < 2

    # The user's turn is marked by a glyph, not by a fill.
    expect(user.locator(".row-marker")).to_have_text(">")

    # A prose block's caption is always shown, unhovered, in the header line above its content.
    page.mouse.move(0, 0)
    caption = user.locator(".bubble-ts")
    expect(caption).to_have_css("opacity", "1")


def test_prose_and_machine_rows_share_a_column_and_a_caption_edge(page, live_server):
    """One treatment for every kind of block: a prose bubble and a tool card share both edges, and the
    caption a prose bubble carries sits in the same right-hand column, in the header line above the
    block's top edge, as the caption riding a card's header.

    Read off `bounding_box` rather than off the declarations, because the two are placed from different
    parents (a bubble's meta cluster, a caption inside a fold header) and matching CSS would not prove
    matching geometry. The message is long enough to wrap, which is what makes the vertical assertion
    bite: on a one-line block "top edge" and "below the content" are nearly the same place.

    Captions sit at zero opacity until hovered, which `bounding_box` reads through: opacity does not
    affect layout, so no hover is needed here."""
    _open(page, live_server(delay=0.0, tail="And here is what it said.", tool_between="the page body"))
    page.fill("#msg", "please wrap this line onto several of them " * 12)
    page.click("#send")

    tool = page.locator("#log > .bubble.tool").first
    assistant = page.locator(".bubble.assistant").first
    answer_caption = assistant.locator(".bubble-ts")
    expect(tool).to_be_visible(timeout=10_000)
    expect(answer_caption).to_be_visible(timeout=10_000)

    prose, machine = assistant.bounding_box(), tool.bounding_box()
    assert abs(prose["x"] - machine["x"]) < 2, "prose and machine rows start at different left edges"
    right = (prose["x"] + prose["width"], machine["x"] + machine["width"])
    assert abs(right[0] - right[1]) < 2, f"right edges differ: {right}"

    # The caption column: every caption ends where a fold header's does, including the one on the turn
    # that also carries the branch and delete controls, which sit to its left rather than beyond it.
    # Measured at the text, not the element: a fold header's caption is its own toolbar chip, padding and
    # all, where a bubble's caption sits inside its header line, so their boxes differ and their words do not.
    def text_right(locator):
        return locator.evaluate(
            "(el) => { const r = document.createRange(); r.selectNodeContents(el); return r.getBoundingClientRect().right; }"
        )

    user = page.locator(".bubble.user")
    edge = text_right(tool.locator(".fold-ts"))
    sent = user.locator(".bubble-ts").bounding_box()
    for name, caption in (("answer", answer_caption), ("user turn", user.locator(".bubble-ts"))):
        assert abs(text_right(caption) - edge) < 2, f"{name} caption is out of the column"
    # Rightmost in the cluster, which is a visual order (`order: 1`) and not the DOM's: the caption is
    # appended when the block is drawn and the controls only once the turn ends.
    controls = user.locator(".bubble-branch, .bubble-truncate")
    assert controls.count() == 2
    for i in range(2):
        c = controls.nth(i).bounding_box()
        assert c["x"] + c["width"] < sent["x"], "a turn control sits beyond the caption"

    # In the wrapped user turn's header line, above its first line of text rather than beside or under
    # it, and holding no width beside the text: the body runs the full row.
    box = user.bounding_box()
    assert box["height"] > sent["height"] * 3, "message did not wrap; the check below proves nothing"
    body = user.locator(".bubble-body").bounding_box()
    assert box["y"] - 1 <= sent["y"] and sent["y"] + sent["height"] <= body["y"] + 1, "caption is not above the text"
    assert body["x"] + body["width"] > sent["x"] + sent["width"] - 2, "content still yields width to the caption"


def test_a_turn_control_hovers_like_a_sidebar_row_control(page, live_server):
    """A turn's branch and delete controls are the row control the sidebar already has, chip and all:
    hovered, the glyph brightens and lifts off the row onto a chip of the page's own background.

    Compared against a sidebar row's own control rather than against literal colours, because the claim
    is that there is one treatment and not two that happen to agree today. A literal-colour assertion
    would keep passing through exactly the drift this is here to catch."""
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "ping")
    page.click("#send")
    expect(page.locator(".bubble.assistant .bubble-ts")).to_be_visible(timeout=10_000)

    props = ["backgroundColor", "color", "borderRadius", "paddingTop", "paddingLeft"]

    def hovered(locator):
        _reveal(locator).hover()
        return locator.evaluate(
            "(el, props) => { const s = getComputedStyle(el); return props.map((p) => s[p]); }", props
        )

    sidebar = hovered(page.locator("#conv-list .conv-delete").first)
    turn = hovered(page.locator(".bubble-truncate").first)
    assert turn == sidebar, f"turn control {turn} does not match sidebar control {sidebar}"
    # Not the default transparent: the chip is the visible half of the treatment.
    assert turn[0] not in ("rgba(0, 0, 0, 0)", "transparent"), f"hovered chip has no background: {turn[0]}"

    # The constructive control of the pair takes the same chip and the page's plain foreground, where
    # the destructive one says so in a colour of its own.
    branch = hovered(page.locator(".bubble-branch").first)
    assert branch[0] == turn[0], "the pair do not share a chip"
    assert branch[1] != turn[1], "the destructive control's colour does not distinguish it"


TAIL = "And here is the rest of it."


def test_background_turn_notifies_and_does_not_leak(page, live_server):
    """Switching away mid-turn: the rest of the reply is muted (never rendered in the now-viewed
    conversation) and the turn's completion surfaces as a dismissible alert card instead.

    `tail` is the part of the reply that streams *after* the switch, which is the part a once-per-send
    mute decision would have leaked into the conversation the user moved to."""
    _open(page, live_server(delay=2.0, tail=TAIL))
    page.fill("#msg", "ping")
    page.click("#send")
    # Wait until the turn is observably running in this conversation (its token rendered here), so the
    # switch below can't race the turn's binding -- it is already bound to this conversation.
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)

    page.click("#new-conv")  # switch away mid-reply -> the rest of the turn finishes muted
    expect(page.locator("#conv-list li")).to_have_count(2)
    expect(page.locator(".bubble.assistant")).to_have_count(0)  # the fresh conversation shows no reply

    card = page.locator("#alerts .alert-card")
    expect(card).to_be_visible(timeout=15_000)  # the background turn's completion surfaces here instead
    expect(page.locator(".bubble.assistant")).to_have_count(0)  # nothing of the turn leaked into view
    assert TAIL not in page.locator("#log").inner_text()

    card.locator(".alert-close").click()  # sticky until dismissed, and only dismissal removes it
    expect(page.locator("#alerts .alert-card")).to_have_count(0)


def test_an_alert_card_opens_the_conversation_it_is_about(page, live_server):
    """The card is a pointer: it names work that happened somewhere else, and its control is the way
    there. Without it the user is left matching a title against the sidebar by hand."""
    _open(page, live_server(delay=2.0, tail=TAIL))
    page.fill("#msg", "ping")
    page.click("#send")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)

    page.click("#new-conv")  # switch away; the turn finishes in the background
    card = page.locator("#alerts .alert-card")
    expect(card).to_be_visible(timeout=15_000)

    card.locator(".alert-open").click()
    expect(page.locator(".bubble.user", has_text="ping")).to_be_visible(timeout=10_000)
    expect(page.locator(".bubble.assistant", has_text=TAIL)).to_be_visible()


def test_switching_back_mid_turn_shows_the_turn_so_far_and_keeps_streaming(page, live_server):
    """Switching back into a conversation whose turn is still running: the `history` frame it gets can
    only carry the store, which has none of this turn yet, so the turn's own output rides along as
    catch-up items -- the user bubble and the answer streamed so far -- and the rest streams into that
    same bubble."""
    url = live_server(delay=2.0, tail=TAIL)
    _open(page, url)
    page.fill("#msg", "ping")
    page.click("#send")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)

    page.click("#new-conv")  # away, mid-reply; sidebar becomes [new, original]
    expect(page.locator(".bubble.assistant")).to_have_count(0)
    # Aimed at the title, not the row's centre: the hover controls are invisible and still clickable,
    # so the centre point belongs to whichever one happens to sit there.
    page.locator("#conv-list li").nth(1).locator(".conv-title").click()  # ...and back, turn still in flight

    # Replayed from the catch-up record, not from the store: neither is persisted yet.
    expect(page.locator(".bubble.user", has_text="ping")).to_be_visible()
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible()
    expect(page.locator(".working-inline")).to_be_visible()  # still marked as running

    # The tail then streams into the bubble the replay left open: one bubble holding the whole reply.
    expect(page.locator(".bubble.assistant", has_text=TAIL)).to_be_visible(timeout=15_000)
    expect(page.locator(".bubble.assistant")).to_have_count(1)
    assert page.locator("#alerts .alert-card").count() == 0  # never backgrounded at the end


def test_sidebar_collapse_resize_persist(page, live_server):
    """The left panel collapses to the icon rail, drag-resizes within its clamp, and both the
    collapsed state and the width survive a reload (localStorage, applied pre-paint)."""
    url = live_server(delay=0.0)
    _open(page, url)
    root = page.locator("html")
    sidebar = page.locator("#sidebar")

    expect(root).not_to_have_attribute("data-sidebar-collapsed", "true")
    expanded_width = sidebar.bounding_box()["width"]
    assert expanded_width > 120

    page.click("#sidebar-toggle")  # collapse to the rail
    expect(root).to_have_attribute("data-sidebar-collapsed", "true")
    expect(page.locator("#conv-list")).to_be_hidden()
    expect(page.locator("#conversations-toggle")).to_be_hidden()  # the section's title row goes too
    assert sidebar.bounding_box()["width"] < 120

    page.reload()  # collapsed state persists across reloads
    page.wait_for_selector("#conv-list li", state="attached")  # list is display:none while collapsed
    expect(root).to_have_attribute("data-sidebar-collapsed", "true")

    page.click("#sidebar-toggle")  # expand again
    expect(root).not_to_have_attribute("data-sidebar-collapsed", "true")

    # Drag the divider left to shrink the panel, then confirm the new width persists on reload.
    handle = page.locator("#sidebar-resize").bounding_box()
    page.mouse.move(handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2)
    page.mouse.down()
    page.mouse.move(handle["x"] - 60, handle["y"] + handle["height"] / 2, steps=5)
    page.mouse.up()
    resized_width = sidebar.bounding_box()["width"]
    assert resized_width < expanded_width

    page.reload()
    page.wait_for_selector("#conv-list li")
    assert abs(sidebar.bounding_box()["width"] - resized_width) < 2


def test_the_sidebar_is_marked_starting_until_the_ready_frame(page, slow_boot_server):
    """The page renders its conversation list before the assistant has finished starting, and says so
    until the `ready` frame lands: both the mid-boot state and its clearing have to be observed, since
    a test that only waits for the end state would pass identically with the feature missing entirely.

    Needs `slow_boot_server` rather than the plain fixture: with no resident MCP server to wait on, `start()`
    returns before a test could ever catch the mid-boot state, so every assertion below the first
    `wait_for_selector` would be checking a boot that already finished.
    """
    page.goto(slow_boot_server())
    page.wait_for_selector("#conv-list li")

    # Still starting: the class is on, the notice exists and is shown, and the list cannot be clicked.
    expect(page.locator("body")).to_have_class(re.compile(r"\bbooting\b"))
    expect(page.locator("#booting-notice")).to_have_count(1)
    expect(page.locator("#booting-notice")).to_be_visible()
    # And it says which step startup is on: here, the slow server's handshake.
    expect(page.locator("#booting-notice")).to_have_text("Starting up: connecting to MCP servers: slow...")
    expect(page.locator("#conv-list")).to_have_css("pointer-events", "none")

    # Centered in the window, with a turning spinner, and letting clicks through to the page under it.
    box = page.locator("#booting-notice").bounding_box()
    window = page.viewport_size
    assert abs(box["x"] + box["width"] / 2 - window["width"] / 2) < 2
    assert abs(box["y"] + box["height"] / 2 - window["height"] / 2) < 2
    spinner = "getComputedStyle(document.getElementById('booting-notice'), '::before').animationName"
    assert page.evaluate(spinner) == "spin"
    expect(page.locator("#booting-notice")).to_have_css("pointer-events", "none")

    # The `ready` frame lands once the slow connection above finishes: starting state clears.
    expect(page.locator("body")).not_to_have_class(re.compile(r"\bbooting\b"), timeout=10_000)
    expect(page.locator("#booting-notice")).to_be_hidden()
    expect(page.locator("#conv-list")).to_have_css("pointer-events", "auto")


def test_the_startup_notice_does_not_spin_under_reduced_motion(page, slow_boot_server):
    """A rotating ring is the kind of motion that setting asks a page to drop; a fade still shows progress."""
    page.emulate_media(reduced_motion="reduce")
    page.goto(slow_boot_server())
    expect(page.locator("#booting-notice")).to_be_visible()
    spinner = "getComputedStyle(document.getElementById('booting-notice'), '::before').animationName"
    assert page.evaluate(spinner) == "pulse"


def test_sidebar_row_shows_the_conversation_age(page, live_server):
    """The `conversations` frame already carries `updated_at` and the page used to discard it. A second
    dim line per row answers 'which of these did I touch recently' without opening any."""
    _open(page, live_server(delay=0.0, seed=_seed_tool_call("the page body")))
    row = page.locator("#conv-list li").first
    expect(row.locator(".conv-title")).to_have_text("seeded")
    # Seeded at a fixed 2026-08-10 date, so this is a calendar date rather than a relative age.
    expect(row.locator(".conv-age")).to_have_text("Aug 10")


# --- Renaming a conversation ------------------------------------------------------------------------


def test_renaming_a_conversation_in_place_commits_on_enter(page, live_server):
    """The whole point of the inline editor: the row's title becomes an input, and Enter sends it. What
    the server stored is what comes back, so the assertion is on the re-rendered row rather than on the
    input's value."""
    _open(page, live_server(delay=0.0, seed=_seed_tool_call("the page body")))
    row = page.locator("#conv-list li").first
    expect(row.locator(".conv-title")).to_have_text("seeded")

    row.locator(".conv-rename").click()
    editor = row.locator(".conv-rename-input")
    expect(editor).to_be_visible()
    editor.fill("Kauai snorkelling")
    editor.press("Enter")

    expect(row.locator(".conv-title")).to_have_text("Kauai snorkelling")
    expect(row.locator(".conv-rename-input")).to_have_count(0)


def test_escape_abandons_a_rename_and_leaves_the_title_alone(page, live_server):
    _open(page, live_server(delay=0.0, seed=_seed_tool_call("the page body")))
    row = page.locator("#conv-list li").first

    row.locator(".conv-rename").click()
    editor = row.locator(".conv-rename-input")
    editor.fill("never sent")
    editor.press("Escape")

    expect(row.locator(".conv-title")).to_have_text("seeded")
    expect(row.locator(".conv-rename-input")).to_have_count(0)


def test_clicking_away_from_a_rename_commits_it(page, live_server):
    """Blur commits, which is the behaviour of every rename-in-place a user has met. Worth its own
    case because it is the one path where nothing the page can see says the edit is finished."""
    _open(page, live_server(delay=0.0, seed=_seed_tool_call("the page body")))
    row = page.locator("#conv-list li").first

    row.locator(".conv-rename").click()
    row.locator(".conv-rename-input").fill("Kauai snorkelling")
    page.locator("#msg").click()

    expect(row.locator(".conv-title")).to_have_text("Kauai snorkelling")


def test_opening_the_rename_editor_does_not_switch_conversations(page, live_server):
    """The row switches conversations on click and the pencil sits inside it, so without
    stopPropagation the edit would arrive on a conversation the user had just been moved off."""
    seed = _seed_tool_call("the page body")
    _open(page, live_server(delay=0.0, seed=seed))
    page.click("#new-conv")  # a second row, and the active one is now the new conversation
    expect(page.locator("#conv-list li")).to_have_count(2)
    # Located by position, not by its text: once the edit opens, the title is an input's *value* and
    # a has_text filter would stop matching the very row under test.
    seeded = page.locator("#conv-list li").nth(1)
    expect(seeded.locator(".conv-title")).to_have_text("seeded")
    assert "active" not in (seeded.get_attribute("class") or "")

    seeded.locator(".conv-rename").click()

    expect(seeded.locator(".conv-rename-input")).to_be_visible()
    assert "active" not in (seeded.get_attribute("class") or "")


def test_asking_the_model_for_a_title_closes_the_editor_and_leaves_no_stuck_row(page, live_server):
    """The editor hosts the ask-the-model button, and clicking it abandons the edit rather than
    pretending to still be one. Under test the title call declines (no reachable endpoint), which is
    the path that matters here: the row must come back to its real title rather than sit on the
    placeholder the click put there, and it does because the server pushes the list however the call
    ends."""
    _open(page, live_server(delay=0.0, seed=_seed_tool_call("the page body")))
    row = page.locator("#conv-list li").first

    row.locator(".conv-rename").click()
    row.locator(".conv-rename-input").fill("typed but abandoned")
    row.locator(".conv-retitle").click()

    expect(row.locator(".conv-rename-input")).to_have_count(0)
    expect(row.locator(".conv-title")).to_have_text("seeded")


# --- Theme control --------------------------------------------------------------------------------


def test_theme_button_cycles_and_persists(page, live_server):
    """The header button is the only theme control on the page, and it drives a three-state choice
    (auto/light/dark) through a two-valued attribute (`data-theme` is only ever light or dark). That
    mismatch is what this pins: `data-theme` follows the *resolved* theme while the button's glyph and
    label follow the stored *choice*, so "auto" stays distinguishable from whichever mode the OS
    resolved it to. The reload leg covers the hand-off to the pre-paint script in index.html, which
    reads the same localStorage key independently of app.js -- a key rename in one and not the other
    would show up here as a button that forgets what was picked.
    """
    _open(page, live_server(delay=0.0))
    button = page.locator("#theme-btn")
    html = page.locator("html")

    # Headless Chromium reports a light OS preference, so "auto" resolves to light here.
    expect(button).to_have_attribute("title", "Theme: auto (system)")
    expect(html).to_have_attribute("data-theme", "light")

    button.click()
    expect(button).to_have_attribute("title", "Theme: light")
    expect(html).to_have_attribute("data-theme", "light")

    button.click()
    expect(button).to_have_attribute("title", "Theme: dark")
    expect(html).to_have_attribute("data-theme", "dark")

    # The explicit choice survives a reload, applied before first paint.
    page.reload()
    page.wait_for_selector("#conv-list li")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(page.locator("#theme-btn")).to_have_attribute("title", "Theme: dark")

    page.locator("#theme-btn").click()  # dark -> back to auto
    expect(page.locator("#theme-btn")).to_have_attribute("title", "Theme: auto (system)")
    expect(page.locator("html")).to_have_attribute("data-theme", "light")


def test_header_names_the_model_answering(page, live_server):
    """The header label is the page's answer to "which model is this", and the `models` frame is the
    only place it can come from: a model is read as the agents are built, so nothing the page already
    holds knows it. This config declares none, so the label is what AIMU's default resolved to
    (`AIMU_LANGUAGE_MODEL`, pinned by the test suite), endpoint included, which is the form you could
    type back into config.toml. The tooltip names the agent it belongs to, since a session can run
    several models at once.
    """
    _open(page, live_server(delay=0.0))
    from tests.conftest import TEST_DEFAULT_MODEL

    label = page.locator("#model-label")
    expect(label).to_have_text(TEST_DEFAULT_MODEL)
    expect(label).to_have_attribute("title", f"assistant: {TEST_DEFAULT_MODEL}")


def test_working_indicator_on_switch_into_running(page, live_server):
    """Switching back into a conversation whose turn is still running shows the inline 'working'
    indicator at the foot of the replayed transcript, which clears once that turn completes."""
    _open(page, live_server(delay=3.0))
    page.fill("#msg", "ping")
    page.click("#send")
    # Confirm the turn is running here (token rendered) before switching, so it is bound to this
    # conversation and genuinely still in flight when we switch back into it below.
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)

    page.click("#new-conv")  # switch away; sidebar becomes [new, original]
    expect(page.locator("#conv-list li")).to_have_count(2)

    working = page.locator(".working-inline")
    expect(working).to_have_count(0)  # the fresh conversation is idle
    page.locator("#conv-list li").nth(1).locator(".conv-title").click()  # back into the original
    expect(working).to_be_visible()

    expect(working).to_have_count(0, timeout=10_000)  # clears once the turn completes


def test_working_indicator_appears_on_send_and_stays_until_the_turn_ends(page, live_server):
    """The gap a sent message used to leave. The row goes up locally on submit, counts up, and stays
    pinned at the foot of the transcript for the whole turn: the reply renders *above* it, and only
    the turn ending takes it down. A turn on a fast endpoint reaches its first token in tens of
    milliseconds, so an indicator that cleared on first content would never be seen at all."""
    # lead_delay makes the pre-reply gap observable; delay holds the turn open past the reply, so
    # "the answer did not displace the row" is checked while the turn is genuinely still running.
    _open(page, live_server(lead_delay=1.0, delay=3.0))
    working = page.locator(".working-inline")
    expect(working).to_have_count(0)  # idle before anything is sent

    page.fill("#msg", "ping")
    page.click("#send")
    expect(working).to_be_visible()
    expect(working).to_contain_text(re.compile(r"Working"))
    expect(working.locator(".working-elapsed")).to_contain_text(re.compile(r"\d+s"))

    reply = page.locator(".bubble.assistant", has_text=REPLY)
    expect(reply).to_be_visible(timeout=10_000)
    expect(working).to_be_visible()  # the answer did not displace it
    # ...because content is inserted ahead of the row, not appended after it.
    assert page.evaluate("() => document.querySelector('#log').lastElementChild.classList.contains('working-inline')")
    expect(working).to_have_count(0, timeout=10_000)  # gone once the turn ends


def test_working_indicator_survives_a_pause_without_splitting_the_answer(page, live_server):
    """A turn that streams, goes quiet, then streams again keeps one answer bubble. The regression the
    pinned row could cause: the page decides "did something land since the last token" from the log's
    last element, which is now always the indicator, so an unguarded check would open a fresh bubble
    for every pause."""
    _open(page, live_server(delay=3.0, tail=TAIL))
    page.fill("#msg", "ping")
    page.click("#send")

    working = page.locator(".working-inline")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)
    expect(working).to_be_visible()  # the turn is quiet but not over

    expect(page.locator(".bubble.assistant", has_text=TAIL)).to_be_visible(timeout=15_000)
    expect(page.locator(".bubble.assistant")).to_have_count(1)  # one bubble, not one per pause
    expect(working).to_have_count(0, timeout=10_000)


def test_working_indicator_counts_the_whole_turn_not_each_lull(page, live_server):
    """The count is the turn's age, so it is still climbing after the answer has started arriving."""
    _open(page, live_server(delay=4.0, tail=TAIL))
    page.fill("#msg", "ping")
    page.click("#send")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)
    expect(page.locator(".working-inline .working-elapsed")).to_have_text(re.compile(r"[2-9]\d*s"), timeout=10_000)


def test_stopping_a_turn_clears_the_working_indicator(page, live_server):
    """Stop hands the composer back, so it has to take the indicator down with it: there is no frame
    coming that would."""
    _open(page, live_server(delay=10.0))
    page.fill("#msg", "ping")
    page.click("#send")
    expect(page.locator(".working-inline")).to_be_visible()
    page.click("#stop")
    expect(page.locator(".working-inline")).to_have_count(0)


def test_subagent_card_replays_with_its_nested_trace(page, live_server):
    """A recorded spawn replays as one foldable card shaped like the `spawn_subagent` tool block it
    stands in for: the tool's name and the role on the collapsed header, its arguments on the first
    body line. Below those, the nested reasoning, tool call, and generated text are the page's own
    thinking/tool/assistant blocks, each individually foldable. Thinking and tool calls start
    collapsed as they do at the top level; the answer starts open, since it is what the reader
    opened the card for."""
    from aimu.sessions import Session, TinyDBSessionStore

    def seed(config):
        store = TinyDBSessionStore(str(config.sessions_path))
        store.save(
            Session(
                key="seeded",
                messages=[{"role": "user", "content": "research the vendors"}],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-08-10T00:00:00",
                    "updated_at": "2026-08-10T00:00:00",
                    "subagent": {
                        "0": [
                            {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
                            {"id": "r-1", "append": {"kind": "reasoning", "text": "fetch each page"}},
                            {
                                "id": "r-1",
                                "append": {"kind": "tool", "name": "get_web_content", "arguments": {"url": "u"}},
                            },
                            {"id": "r-1", "append": {"kind": "answer", "text": "**Vendor A** is cheaper."}},
                            {
                                "id": "r-1",
                                "append": {
                                    "kind": "loop",
                                    "reason": "final_answer",
                                    "text": "You have reached the tool-use limit.",
                                },
                            },
                            {"id": "r-1", "append": {"kind": "answer", "text": "Vendor A, then."}},
                            {"id": "r-1", "status": "done"},
                        ]
                    },
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    card = page.locator(".bubble.subagent")
    expect(card).to_have_count(1)
    expect(card).to_have_class(re.compile(r"\bspawn\b"))
    header_label = card.locator("> .fold-header > .fold-label")
    expect(header_label).to_contain_text("spawn_subagent(researcher)")
    expect(header_label).to_contain_text("done")
    # The task rides the argument line, not the header, so it is not truncated.
    expect(header_label).not_to_contain_text("compare pricing")
    card.locator("> .fold-header").click()

    args = card.locator("> .fold-body > .sa-args")
    expect(args).to_have_text('agent_type="researcher", task="compare pricing"')

    nested = card.locator("> .fold-body > .bubble")
    expect(nested).to_have_count(5)
    thinking, tool, answer, loop, answer2 = (nested.nth(i) for i in range(5))
    expect(thinking).to_have_class(re.compile(r"\bthinking\b"))
    expect(thinking).to_have_class(re.compile(r"\bcollapsed\b"))
    expect(tool).to_have_class(re.compile(r"\btool\b"))
    expect(tool).to_have_class(re.compile(r"\bcollapsed\b"))
    expect(tool.locator(".fold-label")).to_contain_text("get_web_content")
    # The answer block: open, and its markdown rendered as it is for the assistant's own reply.
    expect(answer).to_have_class(re.compile(r"\bassistant\b"))
    expect(answer).not_to_have_class(re.compile(r"\bcollapsed\b"))
    expect(answer.locator(".fold-body")).to_be_visible()
    expect(answer.locator("strong", has_text="Vendor A")).to_have_count(1)
    # The injected round: its own kind word, distinct from an ordinary continuation, and the second
    # answer block that follows it is where the worker's thinner reply lands.
    expect(loop).to_have_class(re.compile(r"\bloop\b"))
    expect(loop.locator(".fold-kind")).to_have_text("tool-use limit")
    expect(answer2).to_have_class(re.compile(r"\bassistant\b"))
    expect(answer2.locator(".fold-body")).to_contain_text("Vendor A, then.")
    # Expanding a nested block leaves the others closed: each folds on its own.
    thinking.locator(".fold-header").click()
    expect(thinking).not_to_have_class(re.compile(r"\bcollapsed\b"))
    expect(thinking.locator(".fold-body")).to_contain_text("fetch each page")
    expect(tool).to_have_class(re.compile(r"\bcollapsed\b"))


def _solid_png(width: int, height: int) -> bytes:
    """A single-colour PNG of the given size, built by hand so the suite needs no imaging library."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    row = b"\x00" + b"\xcc\x44\x44" * width
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(row * height))
        + chunk(b"IEND", b"")
    )


def test_a_workers_image_replays_in_the_main_log_right_after_its_card(page, live_server):
    """A composed worker's image is recorded on the turn, not the card, so it shows without opening
    the card, directly below it."""
    from aimu.sessions import Session, TinyDBSessionStore

    name = hashlib.sha256(_solid_png(240, 160)).hexdigest() + ".png"
    arguments = {"name": "cat-image-maker", "tools": ["image"], "instructions": "Make images.", "task": "draw a cat"}

    def seed(config):
        config.images_path.mkdir(parents=True, exist_ok=True)
        (config.images_path / name).write_bytes(_solid_png(240, 160))
        call = {
            "id": "1",
            "type": "function",
            "function": {"name": "compose_subagent", "arguments": json.dumps(arguments)},
        }
        store = TinyDBSessionStore(str(config.sessions_path))
        store.save(
            Session(
                key="seeded",
                messages=[
                    {"role": "user", "content": "generate an image of a cat"},
                    {"role": "assistant", "content": "", "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": "1", "content": "Done."},
                    {"role": "assistant", "content": "Here's your cat."},
                ],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-10-08T00:00:00",
                    "updated_at": "2026-10-08T00:00:00",
                    "subagent": {
                        "0": [
                            {"id": "c-1", "role": "cat-image-maker", "task": "draw a cat", "status": "running"},
                            {"id": "c-1", "status": "done", "append": {"kind": "answer", "text": "Done."}},
                        ]
                    },
                    "artifacts": {
                        "0": [{"url": f"/images/{name}", "filename": "a-cat.png", "mime": "image/png", "after": 1}]
                    },
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    image = page.locator("#log > .bubble.image img")
    expect(image).to_have_count(1)
    expect(image).to_have_attribute("src", f"/images/{name}")
    expect(image).to_have_attribute("alt", "a-cat.png")
    order = page.eval_on_selector_all(
        "#log > .bubble",
        "blocks => blocks.map((b) => b.classList.contains('subagent') ? 'card' : "
        "b.classList.contains('image') ? 'image' : 'other')",
    )
    assert order.index("image") == order.index("card") + 1

    bubble = page.locator("#log > .bubble.image")
    bubble.hover()
    link = bubble.locator("a.image-download")
    expect(link).to_be_visible()
    expect(link).to_have_attribute("download", "a-cat.png")
    expect(link).to_have_attribute("href", f"/images/{name}")
    with page.expect_download() as info:
        link.click()
    assert info.value.suggested_filename == "a-cat.png"


def test_images_keep_their_full_height_in_a_transcript_taller_than_the_window(page, live_server):
    """The transcript is a scrolling flex column, and an image block clips its overflow. A clipping
    flex item may shrink to nothing, so once the transcript outgrew the window every image was squeezed:
    only its top showed, and with enough other content (an expanded sub-agent card) none of it did."""
    from aimu.sessions import Session, TinyDBSessionStore

    # Content-addressed names, because replay only recognizes the names Kokua stores an image under.
    names = [f"{hashlib.sha256(str(i).encode()).hexdigest()}.png" for i in range(3)]

    def seed(config):
        config.images_path.mkdir(parents=True, exist_ok=True)
        for name in names:
            (config.images_path / name).write_bytes(_solid_png(400, 300))
        messages = [{"role": "user", "content": "draw three cats"}]
        for i, name in enumerate(names):
            call = {"id": str(i), "type": "function", "function": {"name": "generate_image", "arguments": "{}"}}
            messages.append({"role": "assistant", "content": "", "tool_calls": [call]})
            messages.append({"role": "tool", "tool_call_id": str(i), "content": f"Generated (/images/{name})."})
        messages.append({"role": "assistant", "content": "\n\n".join(f"Paragraph {i}." for i in range(40))})
        store = TinyDBSessionStore(str(config.sessions_path))
        store.save(
            Session(
                key="seeded",
                messages=messages,
                metadata={"title": "seeded", "created_at": "2026-10-08T00:00:00", "updated_at": "2026-10-08T00:00:00"},
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    images = page.locator(".bubble.image img")
    expect(images).to_have_count(3)
    page.wait_for_function("[...document.querySelectorAll('.bubble.image img')].every((img) => img.complete)")
    heights = page.eval_on_selector_all(
        ".bubble.image",
        "blocks => blocks.map((block) => [block.getBoundingClientRect().height,"
        " block.querySelector('img').getBoundingClientRect().height])",
    )
    for block_height, image_height in heights:
        assert image_height == 300
        assert block_height >= image_height


def test_a_composed_card_replays_in_place_of_its_call_naming_the_tool_and_capabilities(page, live_server):
    """A card stands in for the call that opened it, where that call was made: after the reasoning
    that led to it, not straight under the user's message, and with no tool block beside it. It names
    `compose_subagent` rather than `spawn_subagent`, and its argument line carries the capability names
    that call asked for, which nothing else on the card would show."""
    from aimu.sessions import Session, TinyDBSessionStore

    arguments = {"name": "dog-image-maker", "tools": ["image"], "instructions": "Make images.", "task": "draw a dog"}

    def seed(config):
        TinyDBSessionStore(str(config.sessions_path)).save(
            Session(
                key="seeded",
                messages=[
                    {"role": "user", "content": "create an image of a dog"},
                    {
                        "role": "assistant",
                        "thinking": "I lack the tool, so compose one",
                        "content": "",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {"name": "compose_subagent", "arguments": arguments},
                                "id": "1",
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "1", "content": "no image"},
                    {"role": "assistant", "content": "No image was created."},
                ],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-08-10T00:00:00",
                    "updated_at": "2026-08-10T00:00:00",
                    "subagent": {
                        "0": [
                            {
                                "id": "d-1",
                                "role": "dog-image-maker",
                                "task": "draw a dog",
                                "status": "running",
                                "tool": "compose_subagent",
                                "arguments": arguments,
                            },
                            {"id": "d-1", "status": "done", "append": {"kind": "answer", "text": "no image"}},
                        ]
                    },
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    log = page.locator("#log > .bubble")
    expect(log).to_have_count(4)
    expect(log.nth(1)).to_have_class(re.compile(r"\bthinking\b"))
    card = log.nth(2)
    expect(card).to_have_class(re.compile(r"\bsubagent\b"))
    expect(card.locator("> .fold-header .fold-label")).to_contain_text("compose_subagent(dog-image-maker)")
    expect(page.locator("#log > .bubble.tool")).to_have_count(0)
    card.locator("> .fold-header").click()
    expect(card.locator("> .fold-body > .sa-args")).to_contain_text('tools=["image"]')


def test_a_spawn_made_by_a_worker_replays_inside_its_parents_card(page, live_server):
    """A worker that spawns its own worker: the child card is drawn in the parent card's body, where in
    the parent's run the spawn happened, and closes the parent's open answer block so the parent's
    later text lands after it rather than above it. A spawn naming a parent this view never drew stays
    at the top level instead of disappearing."""
    from aimu.sessions import Session, TinyDBSessionStore

    def seed(config):
        store = TinyDBSessionStore(str(config.sessions_path))
        store.save(
            Session(
                key="seeded",
                messages=[{"role": "user", "content": "make an image"}],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-08-10T00:00:00",
                    "updated_at": "2026-08-10T00:00:00",
                    "subagent": {
                        "0": [
                            {"id": "outer", "role": "maker", "task": "make it", "status": "running"},
                            {"id": "outer", "append": {"kind": "answer", "text": "delegating now"}},
                            {
                                "id": "inner",
                                "role": "generator",
                                "task": "generate",
                                "status": "running",
                                "parent": "outer",
                            },
                            {"id": "inner", "status": "done", "append": {"kind": "answer", "text": "inner result"}},
                            {"id": "outer", "append": {"kind": "answer", "text": "outer result"}},
                            {"id": "outer", "status": "done"},
                            {"id": "orphan", "role": "stray", "task": "t", "status": "running", "parent": "gone"},
                            {"id": "orphan", "status": "done"},
                        ]
                    },
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    top = page.locator("#log > .bubble.subagent")
    expect(top).to_have_count(2)
    expect(top.nth(0).locator("> .fold-header .fold-label")).to_contain_text("spawn_subagent(maker)")
    expect(top.nth(1).locator("> .fold-header .fold-label")).to_contain_text("spawn_subagent(stray)")

    outer = top.nth(0)
    outer.locator("> .fold-header").click()
    blocks = outer.locator("> .fold-body > .bubble")
    expect(blocks).to_have_count(3)
    expect(blocks.nth(0).locator(".fold-body")).to_have_text("delegating now")
    expect(blocks.nth(1)).to_have_class(re.compile(r"\bsubagent\b"))
    expect(blocks.nth(1).locator("> .fold-header .fold-label")).to_contain_text("spawn_subagent(generator)")
    expect(blocks.nth(2).locator(".fold-body")).to_have_text("outer result")


def _seed_subagent_tool_response(config, *, response, response_ref=None, response_bytes=None):
    """A one-tool-call sub-agent conversation, with the append shape `core/subagents.py` records
    for a tool result (optionally oversized, carrying `response_ref`/`response_bytes`)."""
    from aimu.sessions import Session, TinyDBSessionStore

    append = {"kind": "tool", "name": "get_web_content", "arguments": {"url": "u"}, "response": response}
    if response_ref is not None:
        append["response_ref"] = response_ref
        append["response_bytes"] = response_bytes
    store = TinyDBSessionStore(str(config.sessions_path))
    store.save(
        Session(
            key="seeded",
            messages=[{"role": "user", "content": "fetch that page"}],
            metadata={
                "title": "seeded",
                "created_at": "2026-08-10T00:00:00",
                "updated_at": "2026-08-10T00:00:00",
                "subagent": {
                    "0": [
                        {"id": "r-1", "role": "researcher", "task": "fetch it", "status": "running"},
                        {"id": "r-1", "append": append},
                        {"id": "r-1", "status": "done"},
                    ]
                },
            },
        )
    )


def _open_nested_tool_output(page):
    """Drill from the top-level spawn card down to its tool entry's own output foldable, the same
    three clicks every nested-tool test needs: the card, then the tool row, then the output row."""
    card = page.locator(".bubble.subagent")
    card.locator("> .fold-header").click()
    tool = card.locator("> .fold-body > .bubble.tool")
    tool.locator("> .fold-header").click()
    output = tool.locator(".tool-output")
    output.locator("> .fold-header").click()
    return output


def test_subagent_tool_response_previews_and_expands_on_request(page, live_server):
    """A sub-agent tool response too large to record whole (core/subagents.py's RESPONSE_PREVIEW_CHARS)
    arrives with a `response_ref` alongside its truncated `response`. The card shows the truncation
    plus a control naming the full size; activating it fetches the payload and swaps it in, once."""
    preview = "P" * 4000
    full = preview + "T" * 16000  # 20,000 bytes total, past the preview
    digest = hashlib.sha256(full.encode()).hexdigest()

    def seed(config):
        config.payloads_path.mkdir(parents=True, exist_ok=True)
        (config.payloads_path / digest).write_text(full, encoding="utf-8")
        _seed_subagent_tool_response(
            config, response=preview, response_ref=f"/payloads/{digest}", response_bytes=len(full)
        )

    payload_requests: list[str] = []
    url = live_server(delay=0.0, seed=seed)
    page.on("request", lambda r: payload_requests.append(r.url) if "/payloads/" in r.url else None)
    _open(page, url)

    output = _open_nested_tool_output(page)
    text = output.locator(".output-text")
    expand = output.locator(".output-more")
    expect(text).to_have_text(preview)
    # 20,000 / 1024 rounds to 20 KB.
    expect(expand).to_have_text("Show full response (20 KB)")

    expand.click()
    expect(text).to_have_text(full)
    expect(output.locator(".output-more")).to_have_count(0)
    assert len(payload_requests) == 1, "a second activation must not re-fetch"


def test_subagent_tool_response_expand_failure_leaves_the_preview_in_place(page, live_server):
    """Payloads are never garbage collected, but a user can clear the folder by hand, so the
    reference can be real and the file gone. A failed fetch must not blank the card: the preview
    stays, and a short note replaces the control rather than a button that would only fail again."""
    preview = "P" * 4000

    def seed(config):
        _seed_subagent_tool_response(
            config, response=preview, response_ref="/payloads/" + "0" * 64, response_bytes=500_000
        )

    _open(page, live_server(delay=0.0, seed=seed))

    output = _open_nested_tool_output(page)
    text = output.locator(".output-text")
    expand = output.locator(".output-more")
    # 500,000 / 1024 rounds to 488 KB.
    expect(expand).to_have_text("Show full response (488 KB)")

    expand.click()
    expect(expand).to_have_text("could not load full response")
    expect(expand).to_be_disabled()
    expect(text).to_have_text(preview)


def test_a_cards_injected_round_says_the_cap_was_hit_and_quotes_the_prompt(page, live_server):
    """The row that tells a reader why a worker's answer got thinner. Its kind word distinguishes the
    cap from an ordinary continuation, and its body carries what the worker was actually told."""
    from aimu.sessions import Session, TinyDBSessionStore

    def seed(config):
        store = TinyDBSessionStore(str(config.sessions_path))
        store.save(
            Session(
                key="seeded",
                messages=[{"role": "user", "content": "research the vendors"}],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-08-10T00:00:00",
                    "updated_at": "2026-08-10T00:00:00",
                    "subagent": {
                        "0": [
                            {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
                            {
                                "id": "r-1",
                                "append": {
                                    "kind": "loop",
                                    "reason": "final_answer",
                                    "text": "You have reached the tool-use limit.",
                                },
                            },
                            {"id": "r-1", "status": "done"},
                        ]
                    },
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    card = page.locator(".bubble.subagent")
    card.locator("> .fold-header").click()
    row = card.locator("> .fold-body > .bubble.loop")
    expect(row).to_have_count(1)
    expect(row.locator(".fold-kind")).to_have_text("tool-use limit")
    row.locator("> .fold-header").click()
    expect(row.locator("> .fold-body")).to_contain_text("You have reached the tool-use limit.")


def test_a_loop_rows_two_fallbacks_answer_differently(page, live_server):
    """Absent and unrecognized must not collapse into one answer. Every producer sends a reason, so
    an absent one means a producer that omitted the key and is read as the commoner injection; an
    unrecognized one is shown as itself, because labelling a third kind AIMU might add "continuation"
    would assert the wrong thing about what the worker was told."""
    from aimu.sessions import Session, TinyDBSessionStore

    def seed(config):
        store = TinyDBSessionStore(str(config.sessions_path))
        store.save(
            Session(
                key="seeded",
                messages=[{"role": "user", "content": "research the vendors"}],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-08-10T00:00:00",
                    "updated_at": "2026-08-10T00:00:00",
                    "subagent": {
                        "0": [
                            {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
                            {"id": "r-1", "append": {"kind": "loop", "text": "keep going"}},
                            {"id": "r-1", "append": {"kind": "loop", "reason": "some_new_kind", "text": "do this"}},
                            {"id": "r-1", "status": "done"},
                        ]
                    },
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    card = page.locator(".bubble.subagent")
    card.locator("> .fold-header").click()
    rows = card.locator("> .fold-body > .bubble.loop")
    expect(rows).to_have_count(2)
    expect(rows.nth(0).locator(".fold-kind")).to_have_text("continuation")
    expect(rows.nth(1).locator(".fold-kind")).to_have_text("some_new_kind")


def _seed_tool_call(result: str | None):
    """Return a `seed` planting one conversation whose turn called a tool, with `result` as the tool's
    reply (or no result message at all when it is None)."""
    from aimu.sessions import Session, TinyDBSessionStore

    messages: list[dict] = [
        {"role": "user", "content": "look it up"},
        {
            "role": "assistant",
            "content": "done",
            "tool_calls": [
                {"type": "function", "function": {"name": "get_web_content", "arguments": {"url": "u"}}, "id": "1"}
            ],
        },
    ]
    if result is not None:
        messages.append({"role": "tool", "name": "get_web_content", "content": result, "tool_call_id": "1"})

    def seed(config):
        TinyDBSessionStore(str(config.sessions_path)).save(
            Session(
                key="seeded",
                messages=messages,
                metadata={
                    "title": "seeded",
                    "created_at": "2026-08-10T00:00:00",
                    "updated_at": "2026-08-10T00:00:00",
                },
            )
        )

    return seed


def test_tool_card_shows_what_the_call_returned(page, live_server):
    """The output rides a nested foldable of its own, so the arguments stay scannable when the card is
    opened and the result is one more click away rather than a wall of text."""
    _open(page, live_server(delay=0.0, seed=_seed_tool_call("the page body")))
    tool = page.locator(".bubble.tool")
    expect(tool).to_have_count(1)
    output = tool.locator(".bubble.tool-output")
    expect(output).to_have_count(1)
    expect(output).to_have_class(re.compile(r"\bcollapsed\b"))
    # The size is on the collapsed header, so a reader knows what opening it costs.
    expect(output.locator(".fold-label")).to_contain_text("13 chars")

    tool.locator("> .fold-header").click()
    expect(tool.locator("> .fold-body")).to_contain_text('url="u"')
    output.locator("> .fold-header").click()
    expect(output.locator(".output-text")).to_have_text("the page body")


def test_a_replayed_decision_draws_a_static_bubble_with_no_buttons(page, live_server):
    """A decision already made is a record, not a question: it sits right below its call, says who
    decided, and offers nothing to click. A call the transcript never stored shows its tool label."""
    from aimu.sessions import Session, TinyDBSessionStore

    event = {"agent": "assistant", "tool": "compute.run_command", "ts": "2026-12-10T09:00:00"}
    reviewed = {**event, "by": "reviewer", "outcome": "allowed", "model": "ollama:b", "reason": "lists files"}

    def seed(config):
        TinyDBSessionStore(str(config.sessions_path)).save(
            Session(
                key="seeded",
                messages=[
                    {"role": "user", "content": "list the files"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"id": "t1", "function": {"name": "run_command", "arguments": {"command": "ls"}}},
                            {"id": "t2", "function": {"name": "calculate", "arguments": {"expression": "1"}}},
                        ],
                    },
                    {"role": "tool", "tool_call_id": "t1", "content": "a.txt"},
                    {"role": "tool", "tool_call_id": "t2", "content": "1"},
                    {"role": "assistant", "content": "One file."},
                ],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-12-10T00:00:00",
                    "updated_at": "2026-12-10T00:00:00",
                    "approvals": {
                        "0": {
                            "t1": [{**event, "by": "user", "outcome": "allowed"}],
                            "t2": [reviewed],
                            "gone": [{**event, "by": "stopped", "outcome": "denied"}],
                        }
                    },
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    records = page.locator("#log > .bubble.approval")
    expect(records).to_have_count(3)
    expect(records.locator("button")).to_have_count(0)
    expect(records.nth(0)).to_have_text('You allowed assistant\'s run_command(command="ls")')
    expect(records.nth(1)).to_have_class(re.compile(r"\bauto-approved\b"))
    expect(records.nth(1)).to_have_text('ollama:b auto-approved assistant\'s calculate(expression="1"): lists files')
    expect(records.nth(2)).to_have_text("Not run: the turn stopped before assistant's compute.run_command ran")
    order = page.eval_on_selector_all(
        "#log > .bubble",
        "blocks => blocks.map((b) => b.classList.contains('approval') ? 'decision' : "
        "b.classList.contains('tool') ? 'tool' : 'other')",
    )
    assert order[order.index("tool") : order.index("tool") + 4] == ["tool", "decision", "tool", "decision"]


def test_a_large_tool_output_is_clamped_until_asked_for(page, live_server):
    """Output travels whole but renders clamped: a multi-megabyte result must not become a
    multi-megabyte DOM node just because someone opened its card."""
    _open(page, live_server(delay=0.0, seed=_seed_tool_call("x" * 4500)))
    tool = page.locator(".bubble.tool")
    output = tool.locator(".bubble.tool-output")
    expect(output.locator(".fold-label")).to_contain_text("4,500 chars")

    tool.locator("> .fold-header").click()
    output.locator("> .fold-header").click()
    assert len(output.locator(".output-text").inner_text()) == 4000

    output.locator("button.output-more").click()
    assert len(output.locator(".output-text").inner_text()) == 4500
    expect(output.locator("button.output-more")).to_have_count(0)


def test_a_live_tool_card_shows_the_output_as_it_arrives(page, live_server):
    """The streamed path, not just replay: a `tool` frame carries the result with the call, so the card
    is complete the moment it appears and needs no later update."""
    _open(page, live_server(delay=0.0, tool_response="the page body"))
    page.fill("#msg", "look it up")
    page.click("#send")
    tool = page.locator(".bubble.tool")
    expect(tool).to_have_count(1, timeout=10_000)
    output = tool.locator(".bubble.tool-output")
    expect(output.locator(".fold-label")).to_contain_text("13 chars")
    tool.locator("> .fold-header").click()
    output.locator("> .fold-header").click()
    expect(output.locator(".output-text")).to_have_text("the page body")


def test_a_call_with_no_recorded_result_renders_no_output_section(page, live_server):
    """A conversation stored before results were replayed has calls but no results, and must still
    render the card it always did rather than an empty output row."""
    _open(page, live_server(delay=0.0, seed=_seed_tool_call(None)))
    tool = page.locator(".bubble.tool")
    expect(tool).to_have_count(1)
    expect(tool.locator(".bubble.tool-output")).to_have_count(0)


def _seed_thinking_and_continuation(config):
    """Plant a conversation holding a reasoning block and a framework-injected continuation turn, the
    two rows whose whole visible line is their kind word."""
    from aimu.sessions import Session, TinyDBSessionStore

    TinyDBSessionStore(str(config.sessions_path)).save(
        Session(
            key="seeded",
            messages=[
                {"role": "user", "content": "find the pricing page"},
                {
                    "role": "assistant",
                    "content": "Looking.",
                    "thinking": "Search first.\nThen read it.",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "get_web_content", "arguments": {"url": "u"}},
                            "id": "1",
                        }
                    ],
                },
                {"role": "tool", "name": "get_web_content", "content": "body", "tool_call_id": "1"},
                {"role": "user", "content": "Continue working on the task.", "provenance": "continuation"},
                {"role": "assistant", "content": "Done."},
            ],
            metadata={"title": "seeded", "created_at": "2026-08-10T00:00:00", "updated_at": "2026-08-10T00:00:00"},
        )
    )


def test_a_row_whose_kind_word_is_its_only_content_stays_legible(page, live_server):
    """A thinking or continuation row carries no call, so its kind word is the entire visible line and
    has to be the row's primary content. Styled as the dimmer secondary label it wears beside a tool
    call's arguments, such a row reads as blank space and the reasoning looks like it never happened."""
    _open(page, live_server(delay=0.0, seed=_seed_thinking_and_continuation))
    thinking = page.locator(".bubble.thinking")
    loop = page.locator(".bubble.loop")
    expect(thinking).to_have_count(1)
    expect(loop).to_have_count(1)

    # The colour a machine row's primary content uses, taken from the one row that has a payload.
    primary = page.locator(".bubble.tool > .fold-header .fold-payload").evaluate("el => getComputedStyle(el).color")
    for row in (thinking, loop):
        kind = row.locator(".fold-kind")
        assert kind.evaluate("el => getComputedStyle(el).color") == primary
        # Not shrunk relative to its own row either: 0.82em of an already-small row is a whisper.
        ratio = kind.evaluate(
            "el => parseFloat(getComputedStyle(el).fontSize) / parseFloat(getComputedStyle(el.closest('.fold-header')).fontSize)"
        )
        assert ratio == 1, f"kind word is {ratio:.2f}x its row's font size"


def test_a_collapsed_tool_line_names_the_call_and_its_result_size(page, live_server):
    """Everything in the transcript stays folded, so the one always-visible line has to carry the
    call. The arguments ride the header (ellipsized, never wrapped) and the result size waits in the hover
    section at its right, so a reader learns what was called, and on hover what it cost, without opening
    anything."""
    _open(page, live_server(delay=0.0, seed=_seed_tool_call("the page body")))
    tool = page.locator(".bubble.tool")
    expect(tool).to_have_class(re.compile(r"\bcollapsed\b"))

    label = tool.locator("> .fold-header > .fold-label")
    expect(label.locator(".fold-kind")).to_have_text("tool")
    expect(label.locator(".fold-payload")).to_have_text('get_web_content(url="u")')
    expect(tool.locator("> .fold-meta > .fold-metric")).to_have_text("13 chars")

    # One line tall regardless of argument length: the payload ellipsizes, the row never wraps.
    header = tool.locator("> .fold-header")
    line_height = header.evaluate("el => parseFloat(getComputedStyle(el).lineHeight)")
    assert header.bounding_box()["height"] < line_height * 1.8


def test_reviewer_card_is_distinguishable_from_a_spawn(page, live_server):
    """A planning reviewer's verdict shares the same card frame and persisted map as a spawn's card
    (see `renderSubagent`), and the kind word is the only at-a-glance way to tell the two apart: a
    reviewer reads "review" and must not take the tool-call look a spawn gets, since no tool call
    backs a reviewer's verdict."""
    from aimu.sessions import Session, TinyDBSessionStore

    def seed(config):
        store = TinyDBSessionStore(str(config.sessions_path))
        store.save(
            Session(
                key="seeded",
                messages=[{"role": "user", "content": "plan the launch"}],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-08-10T00:00:00",
                    "updated_at": "2026-08-10T00:00:00",
                    "subagent": {
                        "0": [{"role": "Plan reviewer", "status": "rejected", "issues": ["too vague"], "round": 0}]
                    },
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    card = page.locator(".bubble.subagent")
    expect(card).to_have_count(1)
    expect(card).not_to_have_class(re.compile(r"\bspawn\b"))
    expect(card.locator(".fold-kind")).to_have_text("review")
    expect(card.locator(".fold-label")).to_contain_text("Plan reviewer")
    expect(card.locator(".sa-args")).to_have_count(0)
    card.locator(".fold-header").click()
    expect(card.locator("li", has_text="too vague")).to_have_count(1)


def test_a_card_built_from_an_append_alone_still_names_itself(page, live_server):
    """An `append` frame carries neither role nor status, so a card first created by one has no identity
    to put on its header. It must still label itself: a headerless card is an invisible failure, which is
    how the lost create event behind it (a switch-in mid-task, before `_run_unattended` recorded its
    turn) showed up in the first place -- as a block of sub-agent output with nothing above it."""
    from aimu.sessions import Session, TinyDBSessionStore

    def seed(config):
        TinyDBSessionStore(str(config.sessions_path)).save(
            Session(
                key="seeded",
                messages=[{"role": "user", "content": "research the vendors"}],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-08-10T00:00:00",
                    "updated_at": "2026-08-10T00:00:00",
                    "subagent": {"0": [{"id": "r-1", "append": {"kind": "answer", "text": "Vendor A is cheaper."}}]},
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))
    card = page.locator(".bubble.subagent")
    expect(card).to_have_count(1)
    expect(card.locator("> .fold-header > .fold-label")).to_contain_text("Sub-agent")
    expect(card.locator("> .fold-body")).to_contain_text("Vendor A is cheaper.")


# --- Scheduled tasks sidebar section -------------------------------------------------------------


def _seed_task_and_conversations(config, *, enabled=True, with_task=True):
    """Plant one interval task plus two conversations it minted and one ordinary chat."""
    from aimu.sessions import Session, TinyDBSessionStore

    from kokua.config import store as config_store

    name = "morning-brief"
    if with_task:
        config_store.write_task(
            config.config_path,
            name,
            {
                "name": name,
                "prompt": "Summarize my calendar and unread mail.",
                "schedule": {"type": "daily", "at": "07:00"},
                "max_conversations": 0,
                "created_at": "2026-08-01T00:00:00",
                "enabled": enabled,
            },
        )
    sessions = TinyDBSessionStore(str(config.sessions_path))
    sessions.save(
        Session(
            key="chat",
            messages=[{"role": "user", "content": "my own chat"}],
            metadata={"title": "my own chat", "created_at": "2026-08-12T00:00:00", "updated_at": "2026-08-12T00:00:00"},
        )
    )
    for index in (1, 2):
        sessions.save(
            Session(
                key=f"firing-{index}",
                messages=[{"role": "user", "content": "Summarize my calendar and unread mail."}],
                metadata={
                    "title": "morning-brief",
                    "created_at": f"2026-08-1{index}T07:00:00",
                    "updated_at": f"2026-08-1{index}T07:00:00",
                    "task_id": name,
                },
            )
        )


def test_tasks_section_is_absent_with_no_tasks(page, live_server):
    """The section costs nothing for a user who never schedules a task."""
    _open(page, live_server(delay=0.0))
    expect(page.locator("#tasks")).to_be_hidden()


def test_tasks_section_lists_a_task_with_its_schedule_and_countdown(page, live_server):
    _open(page, live_server(delay=0.0, seed=_seed_task_and_conversations))
    row = page.locator(".task-row")
    expect(row).to_have_count(1)
    expect(row).to_contain_text("morning-brief")
    expect(row.locator(".task-when")).to_contain_text("daily 07:00")
    expect(row.locator(".task-when")).to_contain_text("in ")  # a countdown, not raw seconds
    expect(page.locator("#tasks-count")).to_have_text("1")


def test_task_conversations_nest_under_the_task_and_leave_the_chat_list(page, live_server):
    """The whole point of the grouping: a task's firings are reachable under it, and the chat list
    holds only conversations the user started."""
    _open(page, live_server(delay=0.0, seed=_seed_task_and_conversations))
    expect(page.locator("#task-list .task-conv")).to_have_count(2)
    # The chat list keeps the user's own conversation plus the empty one the app opens at startup,
    # and neither firing appears in it.
    titles = page.locator("#conv-list .conv-title").all_inner_texts()
    assert "my own chat" in titles
    assert "morning-brief" not in titles


def test_a_task_conversation_can_be_opened_from_its_task(page, live_server):
    _open(page, live_server(delay=0.0, seed=_seed_task_and_conversations))
    page.locator("#task-list .task-conv").first.click()
    expect(page.locator("#conv-heading")).to_have_text("morning-brief")
    expect(page.locator(".bubble.user")).to_contain_text("Summarize my calendar and unread mail.")


def test_a_task_conversation_can_be_deleted_from_its_task(page, live_server):
    """A task that mints a conversation per firing piles them up under its row, so each one needs the
    delete its chat-list twin has always had. Reloaded at the end: the row must be gone because the
    server deleted the conversation, not because the click removed a node."""
    page.on("dialog", lambda dialog: dialog.accept())
    _open(page, live_server(delay=0.0, seed=_seed_task_and_conversations))
    rows = page.locator("#task-list .task-conv")
    expect(rows).to_have_count(2)
    surviving = rows.nth(1).locator(".task-conv-label").inner_text()

    rows.first.hover()
    rows.first.locator(".task-conv-delete").click()

    expect(rows).to_have_count(1)
    expect(rows.locator(".task-conv-label")).to_have_text(surviving)

    page.reload()
    page.wait_for_selector("#conv-list li")
    expect(page.locator("#task-list .task-conv")).to_have_count(1)


def test_deleting_a_task_conversation_does_not_also_open_it(page, live_server):
    """The row is click-to-switch, so the delete button has to stop the event reaching it: otherwise
    deleting a run first navigates into the run being deleted. Asserted on which row stays active
    rather than on the heading, because every firing of a task carries the same title and so a switch
    between two of them would not move it."""
    page.on("dialog", lambda dialog: dialog.accept())
    _open(page, live_server(delay=0.0, seed=_seed_task_and_conversations))
    rows = page.locator("#task-list .task-conv")
    expect(rows).to_have_count(2)
    active_label = page.locator("#task-list .task-conv.active .task-conv-label").inner_text()

    rows.nth(1).hover()  # the row that is NOT the conversation being viewed
    rows.nth(1).locator(".task-conv-delete").click()

    expect(rows).to_have_count(1)
    expect(page.locator("#task-list .task-conv.active .task-conv-label")).to_have_text(active_label)


def test_an_orphaned_task_conversation_falls_back_to_the_chat_list(page, live_server):
    """A conversation whose task is gone must stay reachable. Excluding every conversation carrying a
    task_id would hide it from the sidebar entirely."""
    _open(page, live_server(delay=0.0, seed=lambda c: _seed_task_and_conversations(c, with_task=False)))
    expect(page.locator("#tasks")).to_be_hidden()
    titles = page.locator("#conv-list .conv-title").all_inner_texts()
    assert titles.count("morning-brief") == 2


def _open_delete_task_dialog(page):
    row = page.locator(".task-row")
    row.hover()
    row.locator(".task-delete").click()
    dialog = page.locator("#delete-task-dialog")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("morning-brief")
    return dialog


def test_deleting_a_task_with_its_conversations(page, live_server):
    _open(page, live_server(delay=0.0, seed=_seed_task_and_conversations))
    expect(page.locator("#task-list .task-conv")).to_have_count(2)

    _open_delete_task_dialog(page).get_by_role("button", name="Delete task and 2 conversations").click()

    expect(page.locator("#tasks")).to_be_hidden()
    page.reload()
    page.wait_for_selector("#conv-list li")
    titles = page.locator("#conv-list .conv-title").all_inner_texts()
    assert "my own chat" in titles
    assert "morning-brief" not in titles


def test_deleting_a_task_and_keeping_its_conversations(page, live_server):
    _open(page, live_server(delay=0.0, seed=_seed_task_and_conversations))

    _open_delete_task_dialog(page).get_by_role("button", name="Delete task, keep conversations").click()

    expect(page.locator("#tasks")).to_be_hidden()
    expect(page.locator("#conv-list .conv-title", has_text="morning-brief")).to_have_count(2)


@pytest.mark.parametrize("dismiss", ["button", "escape"])
def test_dismissing_the_delete_task_dialog_deletes_nothing(page, live_server, dismiss):
    _open(page, live_server(delay=0.0, seed=_seed_task_and_conversations))
    dialog = _open_delete_task_dialog(page)

    if dismiss == "button":
        dialog.get_by_role("button", name="Cancel").click()
    else:
        page.keyboard.press("Escape")

    expect(dialog).to_be_hidden()
    page.reload()
    expect(page.locator(".task-row")).to_have_count(1)
    expect(page.locator("#task-list .task-conv")).to_have_count(2)


def test_disabling_a_task_round_trips_through_the_server(page, live_server):
    _open(page, live_server(delay=0.0, seed=_seed_task_and_conversations))
    row = page.locator(".task-row")
    expect(row).to_have_class(re.compile(r"(^|\s)enabled(\s|$)"))

    row.hover()
    row.locator(".task-actions button").first.click()  # the pause button

    expect(page.locator(".task-row")).not_to_have_class(re.compile(r"(^|\s)enabled(\s|$)"))
    expect(page.locator(".task-row .task-when")).to_contain_text("disabled")


def test_enabling_a_disabled_task_round_trips_through_the_server(page, live_server):
    _open(page, live_server(delay=0.0, seed=lambda c: _seed_task_and_conversations(c, enabled=False)))
    row = page.locator(".task-row")
    expect(row).not_to_have_class(re.compile(r"(^|\s)enabled(\s|$)"))

    row.hover()
    row.locator(".task-actions button").first.click()  # the play button

    expect(page.locator(".task-row")).to_have_class(re.compile(r"(^|\s)enabled(\s|$)"))
    expect(page.locator(".task-row .task-when")).to_contain_text("in ")


def test_tasks_section_collapses_and_remembers_it(page, live_server):
    url = live_server(delay=0.0, seed=_seed_task_and_conversations)
    _open(page, url)
    expect(page.locator("#task-list")).to_be_visible()

    page.click("#tasks-toggle")
    expect(page.locator("#task-list")).to_be_hidden()

    page.reload()
    page.wait_for_selector("#conv-list li")
    expect(page.locator("#tasks")).to_be_visible()
    expect(page.locator("#task-list")).to_be_hidden()  # the choice survived the reload


def test_the_conversations_section_counts_what_it_lists_and_folds_on_its_own(page, live_server):
    """The count is the rows the section shows, not every conversation the server sent.

    The seed plants three conversations, two of them a task's own firings, which are listed under
    that task rather than in this list; a count taken from the frame would say 3 beside a section
    showing 1. The fold is exercised alongside the tasks section's because they are wired by one
    helper over two storage keys, which is exactly the arrangement where one fold could move the
    other and nothing would notice."""
    url = live_server(delay=0.0, seed=_seed_task_and_conversations)
    _open(page, url)
    expect(page.locator("#conv-list li")).to_have_count(1)
    expect(page.locator("#task-list .task-conv")).to_have_count(2)
    expect(page.locator("#conversations-count")).to_have_text("1")

    page.click("#conversations-toggle")
    expect(page.locator("#conv-list")).to_be_hidden()
    expect(page.locator("#task-list")).to_be_visible()  # folding one leaves the other alone

    page.reload()
    page.wait_for_selector("#tasks")
    expect(page.locator("#conv-list")).to_be_hidden()  # the choice survived the reload
    expect(page.locator("#task-list")).to_be_visible()

    page.click("#conversations-toggle")
    expect(page.locator("#conv-list")).to_be_visible()


def test_a_running_task_offers_stop_in_place_of_run_now(page, live_server):
    """The whole loop the panel exists for: run a task now, watch the row report the firing in flight,
    stop it, and watch Stop hand its slot back to Run-now."""
    _open(page, live_server(delay=3.0, seed=_seed_task_and_conversations))
    row = page.locator(".task-row")
    row.hover()
    expect(row.locator(".task-actions button").nth(1)).to_have_text("⟲")

    row.locator(".task-actions button").nth(1).click()  # run it now

    expect(page.locator(".task-row")).to_have_class(re.compile(r"(^|\s)running(\s|$)"))
    expect(page.locator(".task-conv.running .task-conv-label")).to_have_text("running…")
    # Visible without hovering, which is the point: a control you have to go looking for is no use for
    # interrupting something already under way.
    expect(page.locator(".task-row .task-actions")).to_be_visible()
    stop = page.locator(".task-row .task-actions button").nth(1)
    expect(stop).to_have_text("■")

    stop.click()

    expect(page.locator(".task-row")).not_to_have_class(re.compile(r"(^|\s)running(\s|$)"))
    expect(page.locator(".task-row .task-actions button").nth(1)).to_have_text("⟲")
    # The task is still scheduled: stopping a run is not disabling it.
    expect(page.locator(".task-row")).to_have_class(re.compile(r"(^|\s)enabled(\s|$)"))
    expect(page.locator(".task-row .task-when")).to_contain_text("in ")


def test_a_chosen_effort_rides_the_message_it_was_set_for(page, live_server):
    """The picker's whole job, at the only layer that can see it: the frame the page puts on the wire.
    A message with no choice made carries no ``thinking`` key at all, since the core reads a missing one
    as "use the configured effort" and a present-but-empty one would be a second spelling of that.

    It is still an ``input`` frame, where it used to be a bare string: the page now names every message
    it draws a bubble for, so that the server can say which fate that bubble met, and a token
    has nowhere to ride on a bare string. The frame is no longer the exception it was when the effort
    picker was the only thing that needed one."""
    frames = []
    # Subscribed before the navigation, since the socket opens during it.
    page.on("websocket", lambda ws: ws.on("framesent", lambda payload: frames.append(payload)))
    _open(page, live_server(delay=0.0))

    page.fill("#msg", "ordinary question")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)

    page.select_option("#thinking-level", "high")
    page.fill("#msg", "think hard about this")
    page.click("#send")
    expect(page.locator(".bubble.user", has_text="think hard about this")).to_be_visible()
    expect(page.locator(".bubble", has_text=REPLY).nth(1)).to_be_visible(timeout=10_000)

    inputs = [json.loads(f) for f in frames if isinstance(f, str) and f.startswith('{"type":"input"')]
    assert [(f["text"], f.get("thinking")) for f in inputs] == [
        ("ordinary question", None),
        ("think hard about this", "high"),
    ]
    # Every message is named, and no two by the same name: the whole point of the token.
    tokens = [f["token"] for f in inputs]
    assert all(tokens) and len(set(tokens)) == len(tokens)


def test_the_effort_picker_goes_inert_while_plan_is_on(page, live_server):
    """A planned turn runs its own agents at their declared efforts, so a live-looking picker would be a
    silent no-op. Disabled rather than reset, so the choice is still there when Plan goes back off."""
    _open(page, live_server(delay=0.0))

    page.select_option("#thinking-level", "high")
    page.click("#plan-toggle")
    expect(page.locator("#thinking-level")).to_be_disabled()

    page.click("#plan-toggle")
    expect(page.locator("#thinking-level")).to_be_enabled()
    assert page.input_value("#thinking-level") == "high"


def test_a_non_default_effort_is_visible_without_reading_the_words(page, live_server):
    """The accent border is the only signal that a request is in force, and a picker that looks inert
    while changing every message is the failure this guards."""
    _open(page, live_server(delay=0.0))

    page.select_option("#thinking-level", "medium")
    expect(page.locator("#thinking-level")).to_have_class(re.compile(r"\bactive\b"))

    page.select_option("#thinking-level", "default")
    expect(page.locator("#thinking-level")).not_to_have_class(re.compile(r"\bactive\b"))


@pytest.mark.parametrize(
    ("configured", "shown", "entries"),
    [
        ("high", "Think: high", 4),
        (False, "Think: off", 4),
        (True, "Think: on", 5),
        (None, "Think: model default", 5),
    ],
)
def test_a_fresh_page_shows_the_configured_effort(page, live_server, configured, shown, entries):
    """The picker names what a message will run at. Only a config that names no level gets an extra
    entry, since a named one is already in the list."""
    _open(page, live_server(delay=0.0, configured_effort=configured))

    picker = page.locator("#thinking-level")
    expect(picker.locator("option:checked")).to_have_text(shown)
    expect(picker.locator("option")).to_have_count(entries)
    expect(picker).not_to_have_class(re.compile(r"\bactive\b"))


def test_the_configured_level_sends_no_request_and_another_level_does(page, live_server):
    frames = []
    page.on("websocket", lambda ws: ws.on("framesent", lambda payload: frames.append(payload)))
    _open(page, live_server(delay=0.0, configured_effort="high"))

    for count, level in enumerate(("high", "low", "high"), start=1):
        page.select_option("#thinking-level", level)
        page.fill("#msg", f"question {count}")
        page.click("#send")
        expect(page.locator(".bubble", has_text=REPLY)).to_have_count(count, timeout=10_000)

    inputs = [json.loads(f) for f in frames if isinstance(f, str) and f.startswith('{"type":"input"')]
    assert [f.get("thinking") for f in inputs] == [None, "low", None]


def test_a_changed_config_moves_the_picker_only_when_nothing_was_chosen(page, live_server):
    """A reconnect after a reload can bring a different configured effort to a page already open."""
    _open(page, live_server(delay=0.0, configured_effort="high"))
    picker = page.locator("#thinking-level")

    page.evaluate("renderConfiguredEffort('low')")
    expect(picker).to_have_value("low")
    page.evaluate("renderConfiguredEffort(null)")
    expect(picker).to_have_value("default")

    page.select_option("#thinking-level", "medium")
    page.evaluate("renderConfiguredEffort('high')")
    expect(picker).to_have_value("medium")
    expect(picker).to_have_class(re.compile(r"\bactive\b"))


def test_a_value_restored_without_a_change_event_still_shows_the_accent(page, live_server):
    """A browser restores a <select>'s value across an ordinary reload without ever firing "change" --
    the control ends up on a non-default choice the same silent way a script assigning `.value` does.
    (Verified directly: even with the markup exactly as the previous commit left it, `page.reload()`
    under headless Chromium never reproduces that native restore -- automation suppresses it -- so a
    test built on `page.reload()` would pass whether or not the fix is present and prove nothing.) This
    drives the actual case the fix has to cover instead: an init script patches `getElementById` to set
    the select's value the moment app.js's own top-level code first looks it up, which lands the value
    exactly where a restore would and exercises the same "no change event fired" path, without
    touching the network (a mocked navigation response trips Chromium's private-network-access check
    against the page's own WebSocket, which is a Playwright artifact and not this bug)."""
    page.add_init_script(
        """
        (() => {
          const original = document.getElementById.bind(document);
          document.getElementById = function (id) {
            const el = original(id);
            if (id === "thinking-level" && el) {
              el.value = "high";
              document.getElementById = original;  // one-shot: only the restored value is simulated
            }
            return el;
          };
        })();
        """
    )
    _open(page, live_server(delay=0.0))

    expect(page.locator("#thinking-level")).to_have_value("high")
    expect(page.locator("#thinking-level")).to_have_class(re.compile(r"\bactive\b"))


def _seed_blank_answer_segment(config):
    """Plant the conversation a tool-calling turn leaves behind on a server that strips reasoning
    itself: the assistant's tool-call message holds only the newlines that followed the reasoning."""
    from aimu.sessions import Session, TinyDBSessionStore

    TinyDBSessionStore(str(config.sessions_path)).save(
        Session(
            key="seeded",
            messages=[
                {"role": "user", "content": "what time is it?"},
                {
                    "role": "assistant",
                    "content": "\n\n",
                    "thinking": "The tool is available, so call it.",
                    "tool_calls": [{"type": "function", "function": {"name": "get_time", "arguments": {}}, "id": "1"}],
                },
                {"role": "tool", "name": "get_time", "content": "21:15", "tool_call_id": "1"},
                {"role": "assistant", "content": "It is 21:15."},
            ],
            metadata={"title": "seeded", "created_at": "2026-08-10T00:00:00", "updated_at": "2026-08-10T00:00:00"},
        )
    )


def test_a_blank_answer_segment_opens_no_bubble(page, live_server):
    """A server that separates reasoning itself leaves the newlines that followed it as the answer
    segment's first tokens. They render as nothing, so they must not open a bubble: between the
    reasoning block and the tool card the user would otherwise see an empty stamped bubble, which
    reads as a section whose content failed to arrive."""
    _open(page, live_server(delay=0.0, thinking="Call the tool first.", blank_lead="\n\n", tool_response="21:15"))
    page.fill("#msg", "what time is it?")
    page.click("#send")

    expect(page.locator(".bubble.tool")).to_have_count(1, timeout=10_000)
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)
    expect(page.locator(".bubble.thinking")).to_have_count(1)
    expect(page.locator(".bubble.assistant")).to_have_count(1)


def test_an_expanded_block_is_marked_by_a_rule_down_its_left(page, live_server):
    """A disclosed body carries a left rule, and a folded one carries nothing to carry it.

    The triangle in the header states the same thing in one character at one point; the rule states
    it for the whole height of what was disclosed, which is what a reader scanning a long turn is
    looking for. It is asserted on the computed style rather than by eye because the rule reaches
    every foldable through one selector, and the thing that would break it silently is another rule
    resetting `border-left` on one kind of block: the block would still open, and only its margin
    would stop saying so.

    The nesting is asserted too. An expanded tool holds its output block, whose own body is set off
    one level in, and a rule that leaked through a descendant selector instead of a child one would
    draw the outer bar twice at the same depth."""
    _open(page, live_server(delay=0.0, thinking="Call the tool first.", tool_response="21:15"))
    page.fill("#msg", "what time is it?")
    page.click("#send")

    thinking = page.locator(".bubble.thinking")
    expect(thinking).to_have_count(1, timeout=10_000)
    body = thinking.locator("> .fold-body")
    # Collapsed: display:none, so there is no rule to see, whatever the border says.
    expect(body).to_be_hidden()

    thinking.locator("> .fold-header").click()
    expect(body).to_be_visible()
    assert body.evaluate("(el) => getComputedStyle(el).borderLeftStyle") == "solid"
    assert body.evaluate("(el) => parseFloat(getComputedStyle(el).borderLeftWidth)") == 1

    tool = page.locator(".bubble.tool")
    tool.locator("> .fold-header").click()
    output = tool.locator(".tool-output")
    expect(output).to_be_visible()
    output.locator("> .fold-header").click()

    outer = tool.locator("> .fold-body")
    inner = output.locator("> .fold-body")
    expect(inner).to_be_visible()
    assert inner.evaluate("(el) => parseFloat(getComputedStyle(el).borderLeftWidth)") == 1
    # The inner rule sits to the right of the outer one: depth, not a doubled bar at one indent.
    assert inner.bounding_box()["x"] > outer.bounding_box()["x"]


def _surface_fill(page) -> str:
    """The computed colour of `--surface`, resolved by the page rather than written in here, so the
    theme tokens stay the one place the fill is defined and a token change is not a test change."""
    return page.evaluate(
        "() => { const probe = document.createElement('div');"
        " probe.style.background = 'var(--surface)'; document.body.append(probe);"
        " const fill = getComputedStyle(probe).backgroundColor; probe.remove(); return fill; }"
    )


def _background(locator) -> str:
    return locator.evaluate("(el) => getComputedStyle(el).backgroundColor")


def test_a_hovered_block_takes_the_sidebar_rows_fill(page, live_server):
    """Pointing at a block in the transcript marks it the way pointing at a row in the chat list
    does, which is what says the timestamp and branch controls that appear belong to *that* block.

    A foldable fills its header line only, and the assertion that its container does not fill is the
    load-bearing half: an expanded sub-agent card runs pages tall, and one rule on the container
    instead of the header would turn the whole card into a slab and light it up from anywhere inside
    it. Asserted on the computed colour because the resting state is transparent, so a fill that
    stopped arriving would leave the page looking exactly as it did before hover was ever added."""
    _open(page, live_server(delay=0.0, thinking="Call the tool first.", tool_response="21:15"))
    page.fill("#msg", "what time is it?")
    page.click("#send")

    fill = _surface_fill(page)
    answer = page.locator(".bubble.assistant", has_text=REPLY)
    expect(answer).to_be_visible(timeout=10_000)
    assert _background(answer) != fill
    answer.hover()
    assert _background(answer) == fill

    thinking = page.locator(".bubble.thinking")
    header = thinking.locator("> .fold-header")
    header.hover()
    assert _background(header) == fill
    assert _background(thinking) != fill


def test_hovering_inside_an_open_block_leaves_the_block_unfilled(page, live_server):
    """The other side of the header-only rule, and the reason it is written that way: a disclosed
    body holds the nested blocks of a sub-agent card, each of which fills on its own. If the fill sat
    on the container, hovering a nested block would fill the card underneath it too, and a reader
    could not tell which of the two the pointer was on."""
    _open(page, live_server(delay=0.0, thinking="Call the tool first.", tool_response="21:15"))
    page.fill("#msg", "what time is it?")
    page.click("#send")

    thinking = page.locator(".bubble.thinking")
    expect(thinking).to_have_count(1, timeout=10_000)
    thinking.locator("> .fold-header").click()
    body = thinking.locator("> .fold-body")
    expect(body).to_be_visible()

    body.hover()
    assert _background(thinking) != _surface_fill(page)


def test_a_replayed_blank_answer_segment_is_no_bubble(page, live_server):
    """The same turn on reload. The blank segment is persisted as the tool-call message's content, so
    a page that skips it live and replays it anyway would show the empty bubble again on switch-in."""
    _open(page, live_server(delay=0.0, seed=_seed_blank_answer_segment))

    expect(page.locator(".bubble.thinking")).to_have_count(1)
    expect(page.locator(".bubble.tool")).to_have_count(1)
    expect(page.locator(".bubble.assistant", has_text="It is 21:15.")).to_be_visible()
    expect(page.locator(".bubble.assistant")).to_have_count(1)


def _seed_kokua_opening(config):
    """Plant a conversation Kokua opened itself: its first user message is Kokua's words, tagged so."""
    from aimu.models import PROVENANCE_KEY
    from aimu.sessions import Session, TinyDBSessionStore

    from kokua.core.messages import PROVENANCE_OPENING

    TinyDBSessionStore(str(config.sessions_path)).save(
        Session(
            key="seeded",
            messages=[
                {"role": "user", "content": "Use the `about-you` skill to begin.", PROVENANCE_KEY: PROVENANCE_OPENING},
                {"role": "assistant", "content": "Hello! Tell me about yourself."},
            ],
            metadata={"title": "About you", "created_at": "2026-08-10T00:00:00", "updated_at": "2026-08-10T00:00:00"},
        )
    )


def test_a_replayed_opening_message_is_labelled_as_sent_by_kokua(page, live_server):
    _open(page, live_server(delay=0.0, seed=_seed_kokua_opening))

    bubble = page.locator(".bubble.user", has_text="Use the `about-you` skill to begin.")
    expect(bubble).to_be_visible()
    expect(bubble.locator(".origin-label")).to_have_text("Sent by Kokua")


def test_an_ordinary_user_bubble_carries_no_sent_by_kokua_label(page, live_server):
    _open(page, live_server(delay=0.0, seed=_seed_kokua_opening))
    expect(page.locator(".bubble.user .origin-label")).to_have_count(1)

    page.fill("#msg", "hello there")
    page.click("#send")

    typed = page.locator(".bubble.user", has_text="hello there")
    expect(typed).to_be_visible()
    expect(typed.locator(".origin-label")).to_have_count(0)


def _capture_assistant(monkeypatch) -> dict:
    """Patch `Assistant.create` so a test can reach the connection's assistant and the loop it runs on."""
    from kokua.core.assistant import Assistant

    captured: dict = {}
    create = Assistant.create.__func__

    async def capture(cls, *args, **kwargs):
        assistant = await create(cls, *args, **kwargs)
        captured.update(assistant=assistant, loop=asyncio.get_running_loop())
        return assistant

    monkeypatch.setattr(Assistant, "create", classmethod(capture))
    return captured


def _start_background_worker(captured: dict, release=None, spawned_at=None) -> str:
    """Start a real worker on the conversation in view whose run sends the create frame `SubagentReporter` sends
    for a background `compose_subagent` call (and records it, as the reporter does), then an `append` frame each
    time `release` is set, until stopped. `spawned_at` is the index of the turn that started it, recorded."""
    from kokua.core.background import TurnSpawns, current_turn_spawns
    from kokua.core.subagents import subagent_events

    assistant, loop = captured["assistant"], captured["loop"]

    async def run(handle):
        channel = assistant._ui.channel
        create = {"id": "s1", "role": "researcher", "task": "look into X", "status": "running"}
        create.update(tool="compose_subagent", arguments={"task": "look into X", "background": handle})
        subagent_events.get().append(create)
        await channel.send_frame({"type": "subagent", **create})
        while True:
            if release is None:
                await asyncio.Event().wait()
            while not release.is_set():  # polled, so a stop at shutdown leaves no thread blocked on it
                await asyncio.sleep(0.05)
            release.clear()
            await channel.send_frame({"type": "subagent", "id": "s1", "append": {"kind": "text", "text": "later"}})

    async def start():
        if spawned_at is not None:
            current_turn_spawns.set(TurnSpawns(events=[], user_index=spawned_at, recorded=True))
        return assistant._background.start(assistant.active_id, "r", "look into X", "research X", run)

    return asyncio.run_coroutine_threadsafe(start(), loop).result(timeout=5)


def test_a_wake_up_appends_a_labeled_marker(page, live_server, monkeypatch):
    """The page draws a due wake-up as Kokua's marker, never as something the user typed, live and replayed."""
    from kokua.core.background import BackgroundOutcome

    captured = _capture_assistant(monkeypatch)
    _open(page, live_server(delay=0.0))
    assistant, loop = captured["assistant"], captured["loop"]
    outcome = BackgroundOutcome(
        assistant.active_id,
        "wake-1",
        "check the agent",
        "due",
        "check the agent, log /tmp/a.log",
        "run it",
        source="timer",
    )
    loop.call_soon_threadsafe(assistant._deliver_background, outcome)

    marker = page.locator(".bubble.background-result")
    expect(marker.locator(".origin-label")).to_have_text("Wake-up: check the agent", timeout=10_000)
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)
    expect(page.locator(".bubble.user")).to_have_count(0)
    page.reload()
    page.wait_for_selector("body:not(.booting)")
    expect(marker.locator(".origin-label")).to_have_text("Wake-up: check the agent")


def test_a_background_card_offers_stop_and_a_result_bubble_is_labeled(page, live_server, monkeypatch):
    """A real worker on the conversation in view: its card says it runs in the background, the card's Stop
    reaches the server, and the stopped result is appended live as a compact marker, not a user bubble, with
    no reload or switch, which is the one way a page already showing the conversation learns of the turn."""
    captured = _capture_assistant(monkeypatch)
    _open(page, live_server(delay=0.0))
    _start_background_worker(captured)

    card = page.locator(".bubble.subagent")
    expect(card.locator(".sa-background")).to_contain_text("Running in the background")
    expect(card.locator("> .fold-body")).to_be_hidden()  # collapsed, and the control still shows
    card.locator(".sa-background-stop").click()

    marker = page.locator(".bubble.background-result")
    expect(marker.locator(".origin-label")).to_have_text('Background task "r" stopped', timeout=10_000)
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)
    expect(page.locator(".bubble.user")).to_have_count(0)
    # The result is folded behind the marker, and the turn it opened stamps its controls on it.
    expect(marker.locator(".background-result-text")).to_be_hidden()
    marker.locator("summary").click()
    expect(marker.locator(".background-result-text")).to_contain_text("was stopped before finishing")
    expect(marker.locator(".turn-badge")).to_have_text("turn 1", timeout=10_000)
    expect(marker.locator(".bubble-retry")).to_have_count(1)
    # Not appended twice by the repaint a reload draws from the store.
    page.reload()
    page.wait_for_selector("body:not(.booting)")
    expect(page.locator(".bubble.background-result .origin-label")).to_have_text('Background task "r" stopped')


def test_a_background_card_keeps_updating_after_the_user_sends_a_message(page, live_server, monkeypatch):
    """A message starts a new turn, which starts card ids afresh; a running worker's card is kept, so its next
    frame lands in it rather than opening a generic card at the bottom beside an orphaned Stop."""
    captured = _capture_assistant(monkeypatch)
    _open(page, live_server(delay=0.0))
    release = threading.Event()
    _start_background_worker(captured, release)
    card = page.locator(".bubble.subagent")
    expect(card.locator(".sa-background")).to_be_visible()

    page.fill("#msg", "meanwhile")
    page.click("#send")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)
    release.set()

    expect(card).to_have_count(1)
    card.locator("> .fold-header").click()
    expect(card.locator("> .fold-body")).to_contain_text("later", timeout=10_000)
    expect(card.locator(".sa-background-stop")).to_have_count(1)


def test_switching_away_and_back_keeps_a_running_background_card_and_its_stop(page, live_server, monkeypatch):
    """The card's events are in no record until the worker finishes; the repaint a switch back draws adds them at
    the turn that started it, so the card and its Stop survive the round trip."""
    captured = _capture_assistant(monkeypatch)
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "research X in the background")
    page.click("#send")
    expect(page.locator(".bubble.user .bubble-retry")).to_have_count(1, timeout=10_000)  # the turn has recorded
    _start_background_worker(captured, spawned_at=0)
    expect(page.locator(".bubble.subagent .sa-background")).to_be_visible()

    page.click("#new-conv")
    expect(page.locator(".bubble.subagent")).to_have_count(0)
    page.locator("#conv-list li").nth(1).locator(".conv-title").click()

    expect(page.locator(".bubble.subagent .sa-background")).to_contain_text("Running in the background")
    expect(page.locator(".bubble.subagent .sa-background-stop")).to_have_count(1)


# --- Sidebar export button ------------------------------------------------------------------------


def test_the_sidebar_export_button_downloads_the_conversation_without_navigating_away(page, live_server):
    """The server side of the "export" control is already unit-tested against a fake socket in
    test_web.py; what only a real browser can show is that clicking the button triggers an actual
    file save, with real bytes landing on disk, and that the page is still alive and usable
    afterward. `page.expect_download()` only fires on a genuine browser download, so this fails if the
    client-side handler is missing or a no-op (nothing to download, a timeout waiting for the event).

    It does not distinguish the synthetic-anchor `download` attribute from a plain `location.href`:
    `/download/{name}` currently answers as an attachment (`Content-Disposition`, from Starlette's
    `FileResponse(path, filename=name)`), which Chromium downloads rather than navigates to either
    way, so this test would still pass today if the handler used `location.href` instead. The anchor
    is kept anyway because it does not depend on the server continuing to answer that way; this test
    just cannot be the thing proving that, since proving it would require the attachment header to be
    absent."""
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "remember this for the export test")
    page.click("#send")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)

    with page.expect_download() as download_info:
        page.locator("#conv-list .conv-export").click()
    download = download_info.value

    assert download.suggested_filename.endswith(".md")
    content = Path(download.path()).read_text(encoding="utf-8")
    assert content.startswith("# ")
    assert "remember this for the export test" in content
    # The WebSocket survived the download: the page is still live, not on a blank error page.
    expect(page.locator("#conv-list li")).to_have_count(1)


# --- Sidebar duplicate button ---------------------------------------------------------------------


def test_the_sidebar_duplicate_button_adds_a_copy_and_leaves_the_view_where_it_was(page, live_server):
    """The server side of the "duplicate" control is unit-tested against a fake socket in test_web.py;
    what only a real browser shows is that the button reaches it without also switching the view, which
    is the whole point of putting the control on a sidebar row rather than on a turn."""
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "the conversation to copy")
    page.click("#send")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)
    original = page.locator("#conv-list li.active .conv-title").inner_text()

    page.locator("#conv-list li.active .conv-duplicate").click()

    expect(page.locator("#conv-list li")).to_have_count(2, timeout=10_000)
    expect(page.locator("#conv-list .conv-title", has_text=f"Copy of {original}")).to_have_count(1)
    # Still reading the original: the copy is a row in the list, not the conversation on screen.
    expect(page.locator("#conv-list li.active .conv-title")).to_have_text(original)
    expect(page.locator(".bubble.user", has_text="the conversation to copy")).to_be_visible()


def test_the_page_reconnects_after_the_server_restarts(page, restartable_server):
    """Restarting Kokua under an open browser brings the page back on its own.

    The three things a reconnect has to get right, in order: the page says it is retrying rather than
    just "disconnected", it comes back live once a server answers again, and it repaints rather than
    duplicating (the server resyncs on every connection, and a `history` frame replaces the transcript,
    so the retry notice is gone rather than stacked on top of the old view)."""
    start, stop = restartable_server
    _open(page, start())
    page.fill("#msg", "before the restart")
    page.click("#send")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)

    stop()
    expect(page.locator("#alerts .connection-card", has_text="Reconnecting")).to_be_visible(timeout=10_000)
    expect(page.locator("#msg")).to_be_disabled()

    start()
    expect(page.locator("#msg")).to_be_enabled(timeout=30_000)
    expect(page.locator("#alerts .connection-card", has_text="Reconnecting")).to_have_count(0)
    # Resynced from the store the first server wrote, not a blank page.
    expect(page.locator(".bubble.user", has_text="before the restart")).to_have_count(1)
    # And live again, not merely repainted.
    page.fill("#msg", "after the restart")
    page.click("#send")
    expect(page.locator(".bubble.user", has_text="after the restart")).to_be_visible()
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_have_count(2, timeout=10_000)


def test_a_reconnect_resets_the_startup_notice(page, restartable_server):
    """The notice keeps the last step it was told after `ready` hides it, so a reconnect has to put it back
    to "Connecting to Kokua...", or the next connection's notice opens on the previous one's step."""
    start, stop = restartable_server
    _open(page, start())
    notice_text = "() => document.getElementById('booting-notice').textContent"
    assert page.evaluate(notice_text) == "Starting up: building the assistant's tools..."

    stop()
    # The retry calls connect() whether or not a server answers, and connect() is where the reset happens.
    page.wait_for_function(f"({notice_text})() === 'Connecting to Kokua...'", timeout=10_000)


def test_the_notice_says_connecting_until_the_socket_opens(page, live_server):
    """Before the socket opens nothing is starting yet, so the notice says it is connecting. During an outage it
    stays hidden, since the connection card already says the page is retrying, and it returns once a retry opens.

    The socket is a stand-in the test opens and closes, because a local server answers too fast to observe."""
    page.add_init_script("window.WebSocket = class { constructor() { window.__socket = this; } send() {} close() {} };")
    page.goto(live_server(delay=0.0))
    notice = page.locator("#booting-notice")
    expect(notice).to_be_visible()
    expect(notice).to_have_text("Connecting to Kokua...")

    page.evaluate("window.__socket.onopen()")
    expect(notice).to_have_text("Starting up...")

    page.evaluate("window.__socket.onclose({ code: 1006 })")
    card = page.locator("#alerts .connection-card")
    # The retry timer has fired and its socket is still opening.
    expect(card).to_contain_text("Reconnecting...", timeout=10_000)
    expect(page.locator("body")).to_have_class(re.compile(r"\bbooting\b"))
    expect(notice).to_be_hidden()

    page.evaluate("window.__socket.onopen()")
    expect(card).to_have_count(0)
    expect(notice).to_be_visible()
    expect(notice).to_have_text("Starting up...")


def _mark_this_page_load(page) -> None:
    """Tag the current document, so a test can tell a reload (the tag is gone) from a reconnect."""
    page.evaluate("window.__sameLoad = true")


def _same_page_load(page) -> bool:
    return page.evaluate("window.__sameLoad === true")


def test_a_restart_that_changed_the_page_reloads_the_tab_keeping_its_draft(page, restartable_server, monkeypatch):
    """Reconnecting resyncs the data but not the script, so a tab left open across a restart that
    changed the page used to draw the new server's frames with the old code until someone reloaded it.
    The draft in the composer survives the reload, since it is the one thing a reader would lose."""
    from kokua.frontends import web as web_frontend

    start, stop = restartable_server
    _open(page, start())
    _mark_this_page_load(page)
    page.fill("#msg", "half-typed thought")

    stop()
    expect(page.locator("#alerts .connection-card", has_text="Reconnecting")).to_be_visible(timeout=10_000)
    monkeypatch.setattr(web_frontend, "_page_version", lambda: "after-restart")
    start()

    expect(page.locator("#msg")).to_be_enabled(timeout=30_000)
    expect(page.locator('meta[name="kokua-page-version"]')).to_have_attribute("content", "after-restart")
    assert not _same_page_load(page)
    expect(page.locator("#msg")).to_have_value("half-typed thought")


def test_a_restart_that_left_the_page_alone_does_not_reload_the_tab(page, restartable_server):
    start, stop = restartable_server
    _open(page, start())
    _mark_this_page_load(page)

    stop()
    expect(page.locator("#alerts .connection-card", has_text="Reconnecting")).to_be_visible(timeout=10_000)
    start()

    expect(page.locator("#msg")).to_be_enabled(timeout=30_000)
    expect(page.locator("#alerts .connection-card", has_text="Reconnecting")).to_have_count(0)
    assert _same_page_load(page)


def test_a_version_the_reload_cannot_bring_in_reloads_once_rather_than_forever(page, live_server, monkeypatch):
    """If the socket keeps naming a version the page route never serves, reloading cannot fix it. One
    attempt, then the tab stays on the page it has, which still works."""
    from kokua.channels.web import WebChannel

    original = WebChannel.send_page_version

    async def unreachable(self, version):
        await original(self, "never-served")

    monkeypatch.setattr(WebChannel, "send_page_version", unreachable)
    loads = []
    page.on("load", lambda _: loads.append(True))
    _open(page, live_server())
    page.wait_for_timeout(2000)
    assert len(loads) == 2, "the first load, then exactly one reload"
    expect(page.locator("#msg")).to_be_enabled()


def test_the_reconnect_notice_counts_down_to_its_next_attempt(page, restartable_server):
    """A retry the reader can see coming, rather than an indefinite "Reconnecting...".

    The backoff runs to a 10s ceiling, which is long enough that a static label reads as a stall. It
    is still one card for the whole outage: the countdown rewrites its label in place, so a
    long restart does not raise a card per attempt."""
    start, stop = restartable_server
    _open(page, start())

    stop()
    notice = page.locator("#alerts .connection-card", has_text="Disconnected")
    expect(notice).to_contain_text(COUNTDOWN, timeout=15_000)
    expect(notice.locator("button")).to_have_text("Retry now")
    expect(page.locator("#alerts .connection-card")).to_have_count(1)


def test_a_manual_retry_beats_the_pending_backoff(page, restartable_server):
    """ "Retry now" connects on the click rather than waiting out a wait that has grown to 10s.

    The assertion is a race the click has to win: the test waits until the countdown reads at least
    six seconds, so a reconnect inside four proves the button did it and not the timer firing
    underneath. `pageerror` is collected because the countdown is the page's first repeating timer
    that outlives its own element -- one that kept ticking after `ws.onopen` dropped the notice would
    throw here rather than fail an assertion."""
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    start, stop = restartable_server
    _open(page, start())

    stop()
    notice = page.locator("#alerts .connection-card", has_text="Disconnected")
    expect(notice).to_contain_text(re.compile(r"Reconnecting in (?:[6-9]|1\d)s"), timeout=30_000)

    start()
    notice.locator("button").click()
    expect(page.locator("#msg")).to_be_enabled(timeout=4_000)
    expect(page.locator("#alerts .connection-card")).to_have_count(0)
    page.wait_for_timeout(1_500)  # long enough for a leaked countdown tick to fire
    assert errors == []


def test_the_connection_card_stays_until_the_connection_is_back(page, restartable_server):
    """The outage is reported in the alert layer, above the other cards, and nothing is written into the
    transcript. Escape and "Clear all" dismiss the others and leave it, since the page is still offline."""
    start, stop = restartable_server
    _open(page, start())
    page.evaluate("() => { alerts = []; for (const text of ['one', 'two', 'three']) raiseAlert({ text }); }")

    stop()
    card = page.locator("#alerts .connection-card")
    expect(card).to_contain_text("Reconnecting", timeout=10_000)
    expect(page.locator("#log > .notice")).to_have_count(0)
    expect(page.locator("#alerts > :first-child")).to_have_class(re.compile("connection-card"))

    others = page.locator("#alerts .alert-card:not(.connection-card)")
    page.keyboard.press("Escape")
    expect(others).to_have_count(2)
    page.locator("#alerts-clear").click()
    expect(others).to_have_count(0)
    page.keyboard.press("Escape")
    expect(card).to_have_count(1)

    start()
    expect(page.locator("#msg")).to_be_enabled(timeout=30_000)
    expect(card).to_have_count(0)


def _column_offset(page, selector: str) -> float:
    """How far the element's middle sits from the middle of the conversation pane."""
    pane, box = page.locator("#main").bounding_box(), page.locator(selector).first.bounding_box()
    return (box["x"] + box["width"] / 2) - (pane["x"] + pane["width"] / 2)


def test_the_column_is_centered_and_moves_only_to_clear_the_cards(page, live_server):
    _open(page, live_server(delay=0.0))
    page.evaluate("() => { alerts = []; renderAlerts(); }")
    page.fill("#msg", "ping")
    page.click("#send")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)

    page.set_viewport_size({"width": 1785, "height": 900})
    assert abs(_column_offset(page, ".bubble.assistant")) < 2
    assert abs(_column_offset(page, "#composer")) < 2

    page.evaluate("() => raiseAlert({ text: 'a card' })")
    card = page.locator("#alerts .alert-card").bounding_box()
    for selector in (".bubble.assistant", "#composer"):
        box = page.locator(selector).first.bounding_box()
        assert box["x"] + box["width"] <= card["x"], f"{selector} runs under the cards"

    # Wide enough for both, so there is nothing to clear.
    page.set_viewport_size({"width": 2400, "height": 900})
    assert abs(_column_offset(page, ".bubble.assistant")) < 2

    # Too narrow to give up a card's width: the column keeps its place and the cards overlay it.
    page.set_viewport_size({"width": 900, "height": 900})
    pane, box = page.locator("#main").bounding_box(), page.locator(".bubble.assistant").first.bounding_box()
    assert box["width"] > pane["width"] - 80


def test_the_card_stack_can_run_to_the_bottom_of_the_window(page, live_server):
    _open(page, live_server(delay=0.0))
    page.set_viewport_size({"width": 1400, "height": 1200})
    page.evaluate("() => { for (let i = 0; i < 40; i++) raiseAlert({ text: `card ${i}` }); }")
    stack = page.locator("#alerts").bounding_box()
    assert 1200 - 16 <= stack["y"] + stack["height"] <= 1200


def test_a_refused_second_tab_does_not_retry(page, live_server):
    """A tab the one-connection guard refuses stays refused, and says so.

    This is the case retrying would make worse rather than better: the server is up and answering, so
    every attempt would be refused again and append the refusal a second time, burying the sentence
    that explains what happened under repetitions of itself. The page tells a refusal from a server
    that is not up yet by whether anything arrived before the close."""
    url = live_server(delay=0.0)
    _open(page, url)

    second = page.context.new_page()
    try:
        second.goto(url)
        card = second.locator("#alerts .connection-card", has_text="Kokua is open in another tab or browser")
        expect(card).to_be_visible(timeout=10_000)
        second.wait_for_timeout(2_000)  # long enough for several backoff attempts, had it retried
        expect(second.locator("#alerts .alert-card")).to_have_count(1)
        expect(card.get_by_role("button", name="Take over")).to_be_enabled()
        expect(second.locator("#msg")).to_be_disabled()
        # The close that follows a refusal never sends `ready`, so the class has to come off on the
        # close itself; left on, it would sit a "Starting up..." notice beside the card and
        # keep the sidebar's rows inert with nothing left to lift `pointer-events: none`.
        expect(second.locator("body")).not_to_have_class(re.compile(r"\bbooting\b"))
    finally:
        second.close()

    # The refused tab left the first one's session alone.
    expect(page.locator("#conv-list li")).to_have_count(1)


def test_a_session_moves_between_browsers_when_asked(page, browser, live_server):
    """Taking over brings the conversation along, and the page it was taken from stays put. If that page
    reconnected by itself, as it does after an outage, the two would take the session from each other forever."""
    url = live_server(delay=0.0)
    _open(page, url)
    page.fill("#msg", "started over here")
    page.click("#send")
    expect(page.locator(".bubble.assistant", has_text=REPLY)).to_be_visible(timeout=10_000)

    elsewhere = browser.new_context()
    try:
        other = elsewhere.new_page()
        other.goto(url)
        other.get_by_role("button", name="Take over").click(timeout=10_000)
        expect(other.locator(".bubble.user", has_text="started over here")).to_be_visible(timeout=10_000)
        other.wait_for_selector("body:not(.booting)")
        expect(other.locator("#alerts .connection-card")).to_have_count(0)

        taken = page.locator("#alerts .connection-card", has_text="taken over in another tab or browser")
        expect(taken).to_be_visible(timeout=10_000)
        expect(page.locator("#msg")).to_be_disabled()
        page.wait_for_timeout(2_000)  # long enough for several backoff attempts, had it retried
        expect(taken).to_be_visible()
        expect(other.locator("#msg")).to_be_enabled()

        page.get_by_role("button", name="Take back").click()
        expect(page.locator("#msg")).to_be_enabled(timeout=10_000)
        expect(taken).to_have_count(0)
        expect(other.locator("#alerts .connection-card", has_text="taken over")).to_be_visible(timeout=10_000)
    finally:
        elsewhere.close()


def test_branching_a_turn_forks_the_conversation(page, live_server):
    """The branch control on a finished turn forks a conversation holding that turn and switches to it.

    The control only appears once the server says the turn reached the store (the `turn_saved` frame),
    which is the half of this that no unit test can see: the page has no index for a live turn until
    then, and offering one it invented would name the wrong turn.

    Two turns are sent so the control's index is meaningfully exercised: a single-turn conversation
    cannot tell a real per-turn `message_index` from a hard-coded 0, and branching from the *first*
    turn while a second exists is what proves the fork was cut at the right place rather than copying
    the whole parent. The control is located inside `.bubble-meta` on a `.bubble.user`, which pins
    both halves of where it belongs: the trailing row beside the timestamp caption, on the bubble that
    opens the turn rather than on the answer that closes it.
    """
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "first")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    page.fill("#msg", "second")
    page.click("#send")
    expect(page.locator(".bubble.user", has_text="second")).to_be_visible(timeout=10_000)

    branches = page.locator(".bubble.user .bubble-meta .bubble-branch")
    expect(branches).to_have_count(2, timeout=10_000)
    # And nowhere else: an answer bubble carrying one would mean the move back to the turn's opening
    # bubble had regressed, while the count above still passed.
    expect(page.locator(".bubble.assistant .bubble-branch")).to_have_count(0)
    # `dataset.branchIndex` is stamped on the bubble itself (the control's click handler closes over
    # the value instead), so the index is read from the bubble, not the button.
    stamped = page.locator(".bubble[data-branch-index]")
    expect(stamped).to_have_count(2)
    first_index = stamped.nth(0).get_attribute("data-branch-index")
    second_index = stamped.nth(1).get_attribute("data-branch-index")
    assert first_index is not None and second_index is not None
    assert first_index != second_index

    _reveal(branches.nth(0)).click()  # branch from the first turn, not the last

    # The fork is the one now shown, not merely an item the sidebar grew.
    fork_item = page.locator("#conv-list li.active", has_text="Branch of first")
    expect(fork_item).to_be_visible(timeout=10_000)
    expect(page.locator("#conv-list li")).to_have_count(2)
    # It holds only the turn branched from, not the one that came after it in the parent.
    expect(page.locator(".bubble.user", has_text="first")).to_be_visible()
    expect(page.locator(".bubble.user", has_text="second")).to_have_count(0)
    expect(page.locator(".bubble.user .bubble-meta .bubble-branch")).to_have_count(1)


def test_the_branch_control_survives_a_reload(page, live_server):
    """A replayed turn carries the control too, stamped from the `message_index` on its user item.

    Two turns again, so replay is checked for more than presence: each control's index must come back
    unchanged, not renumbered by render order (which a naive replay that counted bubbles instead of
    reading `message_index` would do identically to the live page, since both turns render in order
    either way). The locator names `.bubble.user` for the reason its sibling above does: replay and
    the live page have to agree on which bubble carries the control, and they are stamped by different
    code paths."""
    url = live_server(delay=0.0)
    _open(page, url)
    page.fill("#msg", "first")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    page.fill("#msg", "second")
    page.click("#send")
    expect(page.locator(".bubble.user", has_text="second")).to_be_visible(timeout=10_000)

    expect(page.locator(".bubble.user .bubble-meta .bubble-branch")).to_have_count(2, timeout=10_000)
    stamped = page.locator(".bubble[data-branch-index]")
    expect(stamped).to_have_count(2)
    before = [stamped.nth(i).get_attribute("data-branch-index") for i in range(2)]
    assert before[0] is not None and before[1] is not None and before[0] != before[1]

    page.reload()
    page.wait_for_selector("#conv-list li")
    expect(page.locator(".bubble.user .bubble-meta .bubble-branch")).to_have_count(2, timeout=10_000)
    stamped = page.locator(".bubble[data-branch-index]")
    expect(stamped).to_have_count(2)
    after = [stamped.nth(i).get_attribute("data-branch-index") for i in range(2)]
    assert after == before


def test_deleting_from_a_turn_removes_it_and_everything_after_it(page, live_server):
    """The delete-from-here control on a user turn, end to end.

    Two turns, and the *first* one is deleted, so the assertion cannot pass on a page that merely
    cleared the transcript: the conversation has to survive with neither turn in it while the second
    turn's deletion is what proves the cut ran forward from the one that was clicked. The control is
    located inside `.bubble-meta`, the trailing row it belongs in beside the timestamp caption, so one
    rendered elsewhere in the bubble would not count.
    """
    page.on("dialog", lambda dialog: dialog.accept())
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "first")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    page.fill("#msg", "second")
    page.click("#send")
    expect(page.locator(".bubble.user", has_text="second")).to_be_visible(timeout=10_000)

    controls = page.locator(".bubble.user .bubble-meta .bubble-truncate")
    expect(controls).to_have_count(2, timeout=10_000)
    # Stamped on the bubble itself (the click handler closes over the value), so the index is read
    # from the bubble rather than the button, and the two turns must not share one.
    stamped = page.locator(".bubble.user[data-truncate-index]")
    expect(stamped).to_have_count(2)
    first_index = stamped.nth(0).get_attribute("data-truncate-index")
    second_index = stamped.nth(1).get_attribute("data-truncate-index")
    assert first_index is not None and second_index is not None
    assert first_index != second_index

    _reveal(controls.nth(0)).click()

    expect(page.locator(".bubble.user")).to_have_count(0, timeout=10_000)
    expect(page.locator(".bubble", has_text=REPLY)).to_have_count(0)
    # The conversation itself survives, emptied and renamed back to the placeholder.
    expect(page.locator("#conv-list li")).to_have_count(1)
    expect(page.locator("#conv-list li")).to_contain_text("New conversation")


def test_the_truncate_control_survives_a_reload(page, live_server):
    """A replayed turn carries the control too, stamped from the `message_index` on its user item.

    Two turns again, so replay is checked for more than presence: each index must come back unchanged
    across the repaint, and the two turns must not collapse onto a single index.

    What this does not catch, said plainly so nobody reads more into it: a page that derived an index by
    counting rendered bubbles rather than reading `message_index` would count the same way before and
    after the reload, so `before == after` would still hold. The sibling branch-control test says the
    same of itself. The stored indices are not 0 and 1 in any case, since the system message occupies
    index 0 of a stored transcript.
    """
    url = live_server(delay=0.0)
    _open(page, url)
    page.fill("#msg", "first")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    page.fill("#msg", "second")
    page.click("#send")
    expect(page.locator(".bubble.user", has_text="second")).to_be_visible(timeout=10_000)

    expect(page.locator(".bubble.user .bubble-meta .bubble-truncate")).to_have_count(2, timeout=10_000)
    stamped = page.locator(".bubble.user[data-truncate-index]")
    expect(stamped).to_have_count(2)
    before = [stamped.nth(i).get_attribute("data-truncate-index") for i in range(2)]
    assert before[0] is not None and before[1] is not None and before[0] != before[1]

    page.reload()
    page.wait_for_selector("#conv-list li")
    expect(page.locator(".bubble.user .bubble-meta .bubble-truncate")).to_have_count(2, timeout=10_000)
    stamped = page.locator(".bubble.user[data-truncate-index]")
    expect(stamped).to_have_count(2)
    after = [stamped.nth(i).get_attribute("data-truncate-index") for i in range(2)]
    assert after == before


def test_the_retry_control_survives_a_reload(page, live_server):
    """Stamped from the same `message_index` as its two siblings, live and on replay."""
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "first")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    page.fill("#msg", "second")
    page.click("#send")
    expect(page.locator(".bubble.user", has_text="second")).to_be_visible(timeout=10_000)

    expect(page.locator(".bubble.user .bubble-meta .bubble-retry")).to_have_count(2, timeout=10_000)
    stamped = page.locator(".bubble.user[data-retry-index]")
    before = [stamped.nth(i).get_attribute("data-retry-index") for i in range(2)]
    assert before[0] is not None and before[1] is not None and before[0] != before[1]

    page.reload()
    page.wait_for_selector("#conv-list li")
    expect(page.locator(".bubble.user .bubble-meta .bubble-retry")).to_have_count(2, timeout=10_000)
    after = [stamped.nth(i).get_attribute("data-retry-index") for i in range(2)]
    assert after == before


def test_retrying_a_turn_redraws_it_and_drops_the_turns_after_it(page, live_server):
    """The first of two turns is retried, so a page that merely re-sent the text at the end would leave
    two user bubbles. The resent bubble comes from the server's catch-up record, and it has to regain
    its controls once the turn is saved, or it could not be retried again."""
    page.on("dialog", lambda dialog: dialog.accept())
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "first")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    page.fill("#msg", "second")
    page.click("#send")
    expect(page.locator(".bubble.user .bubble-meta .bubble-retry")).to_have_count(2, timeout=10_000)

    _reveal(page.locator(".bubble.user .bubble-meta .bubble-retry").nth(0)).click()

    expect(page.locator(".bubble.user")).to_have_count(1, timeout=10_000)
    expect(page.locator(".bubble.user")).to_contain_text("first")
    expect(page.locator(".bubble", has_text=REPLY)).to_have_count(1, timeout=10_000)
    expect(page.locator(".bubble.user .bubble-meta .bubble-retry")).to_have_count(1, timeout=10_000)


def test_declining_the_confirmation_deletes_nothing(page, live_server):
    """The confirmation is the only thing standing in front of an irreversible delete."""
    page.on("dialog", lambda dialog: dialog.dismiss())
    _open(page, live_server(delay=0.0))
    page.fill("#msg", "first")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)

    control = page.locator(".bubble.user .bubble-meta .bubble-truncate").first
    expect(control).to_have_count(1, timeout=10_000)
    _reveal(control).click()

    expect(page.locator(".bubble.user", has_text="first")).to_be_visible()
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible()


def test_a_message_sent_mid_reply_is_marked_as_joining_that_turn_and_takes_no_control(page, live_server):
    """Two bubbles, two different fates, told apart by the token each was sent with.

    This used to assert the other half of the same rule: two turns pending a save at once, each
    stamped with its own index, which is what the page's positional queue of pending bubbles was for
    (before it, one overwritten reference stamped the second bubble with the first turn's index, so a
    user who clicked delete on their second message lost both). A message typed while a reply is
    still streaming now joins that reply's turn instead of starting one of its own, so the composer
    can no longer produce that pair at all, and the queue has been replaced by a map keyed on the
    token each message carries. What the browser can still show is that each frame lands on the right
    bubble: the turn's save stamps the bubble it was made of, and the message that joined it is marked
    as having joined rather than stamped.

    No control on the joining bubble is the point rather than an omission: it has no turn of its own,
    and the index that would truncate "here" points into the middle of one.

    `delay` here is well above zero, deliberately: the turn is held open past the point its reply
    renders, which is the window this test sends the second message inside, before the first turn's
    `turn_saved` can have arrived.
    """
    page.on("dialog", lambda dialog: dialog.accept())
    _open(page, live_server(delay=2.0))
    page.fill("#msg", "first")
    page.click("#send")
    # The first reply renders almost immediately (the mock streams it before its hold), well inside the
    # 2-second window still left before that turn persists and its `turn_saved` frame goes out. The
    # second message is sent inside that window, while the first turn's bubble is still pending a save.
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    page.fill("#msg", "second")
    # #send is hidden (not disabled) while a turn is processing, so submit the way the composer's own
    # keydown listener does rather than clicking a control Playwright would refuse to act on.
    page.locator("#msg").press("Enter")
    # The mark is the token round trip made visible: the server reported this message as having
    # joined the running turn, naming the bubble by the token the page sent with it, and nothing else
    # on the page carries that name.
    expect(page.locator(".bubble.user.mid-turn", has_text="second")).to_have_count(1, timeout=10_000)

    # One turn, two replies: the mid-turn message IS delivered here, by AIMU's `TERMINAL_HEALTHY`
    # branch, which drains the inbox and takes one more round, and that round is the second REPLY. So
    # waiting for it is waiting for the one turn to finish, which is what its save (and the control
    # below) depends on. The *other* outcome for a mid-turn message, accepted and never drained, which
    # `TurnRunner._resubmit_messages` then re-runs as a follow-up turn, is exercised by no test here:
    # that path ends with this same bubble stamped and its mark withdrawn, by the follow-up turn's own
    # save carrying the token the bus kept, so a reader must not take this line for coverage of it.
    expect(page.locator(".bubble", has_text=REPLY)).to_have_count(2, timeout=20_000)

    # Exactly one bubble was stamped, and it is the one whose turn the save was about.
    stamped = page.locator(".bubble.user[data-truncate-index]")
    expect(stamped).to_have_count(1, timeout=10_000)
    expect(stamped).to_contain_text("first")
    expect(page.locator(".bubble.user.mid-turn .bubble-truncate")).to_have_count(0)
    # The delivered message's entry is still in the map, and deliberately: an acceptance is not a
    # final fate (the turn could have ended without reading it, which runs it as a turn carrying this
    # same token), so the page cannot drop the entry when it marks the bubble. Inert either way, since
    # only a frame carrying that token can claim it. The first message's entry *was* claimed, by its
    # own save, which is the half that would strand if this map were keyed wrongly.
    assert page.evaluate("() => pendingBubbles.size") == 1

    _reveal(page.locator(".bubble.user .bubble-meta .bubble-truncate")).click()  # delete from the first turn

    expect(page.locator(".bubble.user", has_text="first")).to_have_count(0, timeout=10_000)
    expect(page.locator(".bubble", has_text=REPLY)).to_have_count(0)


def test_a_mid_turn_messages_absent_truncate_control_survives_a_reload(page, live_server):
    """`replay_items` gives a mid-turn message no `message_index`, so a page that reads controls from
    that field has nothing to stamp it with; this is the one test that reloads and checks the page
    actually behaves that way, rather than checking the index alone (see
    `test_replay_items_gives_a_mid_turn_message_no_index_to_truncate_at`, which does the latter)."""
    page.on("dialog", lambda dialog: dialog.accept())
    _open(page, live_server(delay=2.0))
    page.fill("#msg", "first")
    page.click("#send")
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    page.fill("#msg", "second")
    page.locator("#msg").press("Enter")
    expect(page.locator(".bubble", has_text=REPLY)).to_have_count(2, timeout=20_000)

    page.reload()
    page.wait_for_selector("#conv-list li")
    expect(page.locator(".bubble.user .bubble-meta .bubble-truncate")).to_have_count(1, timeout=10_000)
    expect(page.locator("#log")).to_contain_text("second")


def test_the_three_senders_of_a_mid_turn_message_are_told_apart_on_the_page(page, live_server):
    """One seeded turn carrying all three mid-turn senders, plus a worker's own received note, and the
    claim is that a reader can tell them apart rather than that any one of them appears.

    `replay_items` decides which of the three a stored message was (`from` absent for the user's own
    words, `"agent"`, `"mixed"`) and the default suite pins that decision, so the question left here is
    the one only a browser answers: whether the page turns those three values into three *different*
    rows. Three dimensions, deliberately, because each fails on its own. The kind word is the only
    thing separating `mixed` from the plain case, since a mixed delivery keeps the undimmed colour on
    purpose. The class list is what `app.css` selects on. And the computed colour is what a reader
    actually sees: collapse `renderMidTurn`'s class ternary to a bare `"inbox"`, or delete
    `.inbox.agent`'s one CSS rule, and a worker's note renders in the user's own foreground with every
    Python test still green.

    The fourth row is the recipient's side, which is where this feature is watched rather than read
    back: a card entry for a message that reached a worker mid-run. It carries no `from` field at all
    (addressing stays out of the channel), so `cardMessageFrom` recovers "agent" from the leading
    `[message from ...]` marker in the text, and the row has to land on the same labelled, dimmed
    treatment the main log's own agent row gets. The undelivered notice below it is the third
    observation point reaching a reader: a send nobody drained, reported at the turn's end.
    """
    from aimu.models import PROVENANCE_KEY
    from aimu.sessions import Session, TinyDBSessionStore

    from kokua.core.messages import PROVENANCE_AGENT, PROVENANCE_MIXED

    def seed(config):
        store = TinyDBSessionStore(str(config.sessions_path))
        store.save(
            Session(
                key="seeded",
                messages=[
                    {"role": "user", "content": "compare the vendors"},
                    {"role": "user", "content": "actually, use the cache"},
                    {
                        "role": "user",
                        "content": "[message from researcher#1] vendor B is cheaper",
                        PROVENANCE_KEY: PROVENANCE_AGENT,
                    },
                    {
                        "role": "user",
                        "content": "and check shipping\n[message from researcher#2] shipping is free",
                        PROVENANCE_KEY: PROVENANCE_MIXED,
                    },
                    {"role": "assistant", "content": "Vendor B, with free shipping."},
                ],
                metadata={
                    "title": "seeded",
                    "created_at": "2026-10-05T00:00:00",
                    "updated_at": "2026-10-05T00:00:00",
                    # The user's own mid-turn message is untagged, deliberately, so the per-turn index
                    # is the only thing that keeps it out of a plain user bubble.
                    "messages": {"0": [1]},
                    "subagent": {
                        "0": [
                            {"id": "c-1", "role": "coder", "task": "price the options", "status": "running"},
                            {
                                "id": "c-1",
                                "append": {
                                    "kind": "message",
                                    "text": "[message from researcher#1] vendor B is cheaper",
                                },
                            },
                            {"id": "c-1", "status": "done"},
                        ]
                    },
                    "undelivered": {"0": [{"sender": "researcher#2", "to": "coder#9", "text": "check the warranty"}]},
                },
            )
        )

    _open(page, live_server(delay=0.0, seed=seed))

    rows = page.locator("#log > .bubble.inbox")
    expect(rows).to_have_count(3)
    typed, from_agent, mixed = (rows.nth(i) for i in range(3))

    # The kind word: three different ones, which is the whole of what separates `mixed` from the
    # user's own words, since that row keeps the undimmed colour on purpose.
    expect(typed.locator(".fold-kind")).to_have_text("inbox")
    expect(from_agent.locator(".fold-kind")).to_have_text("agent")
    expect(mixed.locator(".fold-kind")).to_have_text("mixed")

    # The class list: what app.css selects on, and what a collapsed ternary would flatten.
    expect(typed).not_to_have_class(re.compile(r"\b(agent|mixed)\b"))
    expect(from_agent).to_have_class(re.compile(r"\bagent\b"))
    expect(mixed).to_have_class(re.compile(r"\bmixed\b"))

    # The rendered colour, which is the one a reader sees and no Python test can: a worker's note is
    # dimmed to the machine-event colour, and both of the rows carrying the user's own words are not.
    colour = "el => getComputedStyle(el).color"
    typed_colour = typed.evaluate(colour)
    assert from_agent.evaluate(colour) != typed_colour
    assert mixed.evaluate(colour) == typed_colour

    # Each row holds its own words, so the three are not merely three differently-labelled copies.
    from_agent.locator(".fold-header").click()
    expect(from_agent.locator(".fold-body")).to_contain_text("vendor B is cheaper")

    # The recipient's side: a card entry for a message delivered to a running worker, labelled and
    # dimmed off the text's own leading marker rather than a field the channel does not send.
    card = page.locator(".bubble.subagent")
    expect(card).to_have_count(1)
    card.locator("> .fold-header").click()
    card_row = card.locator("> .fold-body > .bubble.inbox")
    expect(card_row).to_have_count(1)
    expect(card_row).to_have_class(re.compile(r"\bagent\b"))
    expect(card_row.locator(".fold-kind")).to_have_text("agent")

    # And the send nobody drained, reported at the end of the turn it was sent in.
    notice = page.locator("#log > .bubble.notice")
    expect(notice).to_have_count(1)
    expect(notice).to_contain_text("researcher#2 -> coder#9")
    expect(notice).to_contain_text("check the warranty")


def test_alert_cards_group_and_guard_their_controls(page, live_server):
    """Three page-side rules, driven by injecting frames rather than by arranging three server states:
    a later card supersedes its own group, a card whose conversation is gone keeps its text and loses
    its control, and only an http(s) address becomes a link."""
    _open(page, live_server(delay=0.0))

    def raise_alert(**frame):
        page.evaluate("(f) => raiseAlert(f)", frame)

    raise_alert(text="first run finished", group="Digest", conversation_id="pruned")
    raise_alert(text="second run finished", group="Digest", conversation_id="pruned")
    cards = page.locator("#alerts .alert-card")
    expect(cards).to_have_count(1)  # same group, so the newer card replaced the older
    expect(cards.first).to_contain_text("second run finished")
    # "pruned" is in no sidebar row, which is what a task's own retention does to its older runs.
    expect(cards.first.locator(".alert-open")).to_have_count(0)

    raise_alert(text="authorize at javascript:alert(1)", url="javascript:alert(1)")
    expect(cards.first).to_contain_text("authorize")  # the text still reaches the user
    expect(cards.first.locator(".alert-link")).to_have_count(0)  # but nothing scheme-shy becomes a link

    raise_alert(text="authorize at https://auth.example/x", url="https://auth.example/x")
    expect(cards.first.locator(".alert-link")).to_have_attribute("href", "https://auth.example/x")


def test_an_alert_retired_frame_takes_down_only_its_own_card(page, live_server):
    """An MCP authorization card leaves once the callback arrives, the way an answered approval's
    controls do, while a task's card beside it stays until the user dismisses it."""
    _open(page, live_server(delay=0.0))

    page.evaluate("(f) => raiseAlert(f)", {"text": "Digest finished", "group": "Digest"})
    page.evaluate(
        "(f) => raiseAlert(f)",
        {"text": "authorize here", "url": "https://auth.example/x", "group": "mcp-auth:https://svc/mcp"},
    )
    cards = page.locator("#alerts .alert-card")
    expect(cards).to_have_count(2)

    page.evaluate(
        "frame => handleFrame({data: JSON.stringify(frame)})",
        {"type": "alert_retired", "group": "mcp-auth:https://svc/mcp"},
    )
    expect(cards).to_have_count(1)
    expect(cards.first).to_contain_text("Digest finished")
    expect(page.locator("#alerts-clear")).to_have_count(0)  # one card left, so no "Clear all"


# --- What the model saw: round buttons, the round panel, the size-safe viewer, turn badges -------

_REQUEST_BODY = {
    "messages": [
        {"role": "system", "content": "line one\nline two"},
        {"role": "user", "content": "hi"},
    ],
    "tools": [{"name": "t"}],
}


def _request_seed(
    body=None,
    *,
    call=None,
    ending=None,
    subagent=None,
    saved=True,
    response=None,
    messages=None,
    rounds=None,
    artifacts=None,
):
    """A seeded conversation whose one turn recorded its requests and its ending, as `replay_items` reads them.

    `response`, when given, is saved as the first round's recorded response (`{"text", "thinking",
    "tool_calls"}`). `rounds` is a list of per-round overrides of the call record (round numbers follow the
    list), for a turn with more than one model call; `messages` replaces the stored transcript.
    """
    from aimu.sessions import Session, TinyDBSessionStore

    from kokua import payloads

    def seed(config):
        text = json.dumps(_REQUEST_BODY if body is None else body)
        response_ref = payloads.save_text(config.payloads_path, json.dumps(response)) if response else None
        calls = []
        for number, override in enumerate(rounds or [call or {}]):
            record = {
                "run_id": "entry-1",
                "parent_run_id": None,
                "agent": "assistant",
                "round": number,
                "provider": "Mock",
                "endpoint": "http://batlin.local:8000/v1",
                "model": "qwen",
                "message_count": 2,
                "tool_count": 1,
                "payload_chars": len(text),
                "payload_ref": payloads.save_text(config.payloads_path, text) if saved else None,
                "stop_reason": "stop",
                "response_ref": response_ref if number == 0 else None,
                "error": None,
                "ts": "2026-08-10T00:00:00",
            }
            record.update(override)
            calls.append(record)
        ending_record = {
            "run_id": "entry-1",
            "parent_run_id": None,
            "agent": "assistant",
            "ended_by": "answered",
            "round": len(calls) - 1,
            "max_iterations": 10,
            "error": None,
            "ts": "2026-08-10T00:00:00",
        }
        ending_record.update(ending or {})
        metadata = {
            "title": "seeded",
            "created_at": "2026-08-10T00:00:00",
            "updated_at": "2026-08-10T00:00:00",
            "requests": {"0": {"entry_run_id": "entry-1", "calls": calls, "endings": [ending_record]}},
        }
        if subagent:
            metadata["subagent"] = {"0": subagent}
        if artifacts:
            metadata["artifacts"] = {"0": artifacts}
        TinyDBSessionStore(str(config.sessions_path)).save(
            Session(
                key="seeded",
                messages=messages or [{"role": "user", "content": "go"}, {"role": "assistant", "content": "done"}],
                metadata=metadata,
            )
        )

    return seed


_TOOL_TURN = [
    {"role": "user", "content": "what time is it?"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"type": "function", "function": {"name": "get_time", "arguments": {}}, "id": "1"}],
    },
    {"role": "tool", "name": "get_time", "content": "21:15", "tool_call_id": "1"},
    {"role": "assistant", "content": "It is 21:15."},
]


def _open_round(page, index=0):
    """Click the index-th round button in the log and return the panel it opens."""
    _reveal(page.locator("#log button.round-button").nth(index)).click()
    panel = page.locator("#round-panel")
    expect(panel).to_be_visible()
    return panel


def _open_first_message(panel):
    """Open the request's `messages` node, then its first message, so that message's strings render."""
    messages = panel.locator(".json-node", has_text="messages").first
    messages.locator("> summary").click()
    messages.locator(".json-node").first.locator("> summary").click()
    return messages


def test_a_round_button_opens_the_panel_and_expands_lazily(page, live_server):
    requested = []
    page.on("request", lambda request: requested.append(request.url))
    _open(page, live_server(seed=_request_seed()))

    button = page.locator("#log button.round-button")
    expect(button).to_have_count(1)
    expect(button).to_have_text("\u24d8")
    _reveal(button).hover()
    expect(button).to_have_attribute("title", "turn 1, round 1")
    expect(button).to_have_attribute("data-round", "1")
    expect(button).to_have_attribute("aria-controls", "round-panel")
    expect(button).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#round-panel")).to_be_hidden()
    assert not any("/payloads/" in url for url in requested)  # nothing fetched until a round is shown

    panel = _open_round(page)
    expect(button).to_have_attribute("aria-expanded", "true")
    expect(panel.locator(".round-panel-title")).to_have_text("Turn 1 · round 1")
    expect(panel.locator(".round-panel-agent")).to_have_text("assistant")
    expect(panel.locator(".round-summary")).to_contain_text("2 messages · 1 tools")
    expect(panel.locator(".request-note")).to_contain_text("batlin.local")
    expect(panel.locator(".request-download")).to_have_attribute("href", re.compile(r"\?download=turn-1-round-1"))
    messages = panel.locator(".json-node", has_text="messages").first
    expect(messages.locator(".json-string")).to_have_count(0)  # children not rendered until opened
    messages.locator("> summary").click()
    expect(messages.locator(".json-string")).to_have_count(0)  # the first message is still unopened
    messages.locator(".json-node").first.locator("> summary").click()
    expect(panel.locator(".json-string", has_text="line one")).to_be_visible()
    assert "\\n" not in panel.locator(".json-string", has_text="line one").inner_text()
    expect(page.locator("#log .bubble.request")).to_have_count(0)
    expect(page.locator("#log .ending")).to_have_count(0)
    expect(page.locator(".bubble.user .turn-badge").first).to_have_text("turn 1")


def _assert_button_on_header_line(card):
    """A foldable card's round button rides the hover section on its header line, not wrapped below
    the card."""
    button = card.locator("> .fold-meta > .round-button").first.bounding_box()
    header = card.locator("> .fold-header").bounding_box()
    assert button is not None and header is not None
    assert header["y"] - 2 <= button["y"] < header["y"] + header["height"], (button, header)
    assert button["x"] + button["width"] <= header["x"] + header["width"] + 2, (button, header)


def test_a_foldable_cards_round_button_sits_on_its_header_line(page, live_server):
    _open(page, live_server(seed=_request_seed(messages=_TOOL_TURN, rounds=[{}, {}])))
    tool = page.locator("#log > .bubble.tool").first
    _assert_button_on_header_line(tool)
    collapsed = "collapsed" in (tool.get_attribute("class") or "")
    _reveal(tool.locator("> .fold-meta > .round-button")).click()
    expect(page.locator("#round-panel")).to_be_visible()
    assert ("collapsed" in (tool.get_attribute("class") or "")) == collapsed  # opening the panel does not fold


def test_a_round_button_inside_a_sub_agent_card_sits_on_its_entrys_header_line(page, live_server):
    entries = [
        {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
        {"id": "r-1", "append": {"kind": "tool", "name": "web_search", "arguments": {"q": "x"}, "response": "ok"}},
        {
            "id": "r-1",
            "append": {
                "kind": "request",
                "round": 0,
                "payload_ref": None,
                "payload_chars": 100,
                "message_count": 3,
                "tool_count": 1,
                "endpoint": "http://x",
                "stop_reason": "tool_use",
                "error": None,
                "agent": "researcher",
            },
        },
        {"id": "r-1", "status": "done"},
    ]
    _open(page, live_server(seed=_request_seed(subagent=entries)))
    card = page.locator(".bubble.subagent")
    card.locator("> .fold-header").click()
    nested = card.locator("> .fold-body > .bubble.tool").first
    _assert_button_on_header_line(nested)


def _live_frame(page, frame):
    """Deliver one frame through the page's own handler, in the order a live turn sends them."""
    page.evaluate("frame => handleFrame({data: JSON.stringify(frame)})", frame)


_LIVE_CALL = {
    "type": "request",
    "run_id": "live-1",
    "parent_run_id": None,
    "agent": "assistant",
    "round": 0,
    "provider": "Mock",
    "endpoint": "http://x",
    "model": "m",
    "message_count": 1,
    "tool_count": 1,
    "payload_chars": 10,
    "payload_ref": None,
    "stop_reason": "tool_use",
    "tool_call_count": 1,
    "response_ref": None,
    "error": None,
}


def test_a_live_tool_round_moves_its_button_onto_the_tool_card_that_follows(page, live_server):
    """Live, a tool round's request arrives before its tool card (the record completes when the model's
    response ends, and the tool runs after), so its button starts with nothing beneath it; the tool card
    it asked for then takes the button, the same output a reload attaches it to."""
    _open(page, live_server(seed=_request_seed()))
    _live_frame(page, {"type": "thinking", "text": "I should check the clock."})
    _live_frame(page, _LIVE_CALL)
    _live_frame(page, {"type": "tool", "name": "get_current_date_and_time", "arguments": {}, "response": "08:48"})
    tool = page.locator("#log > .bubble.tool").last
    expect(tool.locator("> .fold-meta > .round-button")).to_have_count(1)
    expect(page.locator("#log > .round-orphan")).to_have_count(0)
    thinking = page.locator("#log > .bubble.thinking").last
    expect(thinking.locator(".round-button")).to_have_count(0)
    expect(thinking.locator("> .fold-meta > .fold-ts")).to_have_count(1)  # its caption stays put


def test_a_tool_card_names_its_toolset_and_one_without_stays_bare(page, live_server):
    _open(page, live_server())
    _live_frame(page, {"type": "tool", "name": "calculate", "arguments": {}, "response": "4", "toolset": "compute"})
    _live_frame(page, {"type": "tool", "name": "mystery", "arguments": {}, "response": "x"})
    labels = page.locator("#log > .bubble.tool > .fold-header > .fold-label")
    expect(labels.nth(0)).to_contain_text("compute.calculate()")
    expect(labels.nth(1)).to_contain_text("mystery()")
    expect(labels.nth(1)).not_to_contain_text(".mystery")


def test_a_live_tool_round_with_two_calls_puts_its_button_on_the_last(page, live_server):
    _open(page, live_server(seed=_request_seed()))
    _live_frame(page, {**_LIVE_CALL, "tool_call_count": 2})
    _live_frame(page, {"type": "tool", "name": "first", "arguments": {}, "response": "a"})
    _live_frame(page, {"type": "tool", "name": "second", "arguments": {}, "response": "b"})
    tools = page.locator("#log > .bubble.tool")
    expect(tools).to_have_count(2)
    expect(tools.first.locator(".round-button")).to_have_count(0)
    expect(tools.last.locator(".round-button")).to_have_count(1)
    expect(page.locator("#log > .round-orphan")).to_have_count(0)


def _announced(name, call_id, round_index=0):
    return {"type": "tool_requested", "name": name, "arguments": {}, "id": call_id, "round": round_index}


def _returned(name, call_id, response):
    return {"type": "tool", "name": name, "arguments": {}, "id": call_id, "response": response}


def test_an_announced_call_shows_while_it_runs_and_its_result_fills_the_same_card(page, live_server):
    _open(page, live_server())
    _live_frame(page, _announced("generate_image", "c1"))
    tools = page.locator("#log > .bubble.tool")
    expect(tools).to_have_count(1)
    expect(tools.first).to_have_class(re.compile(r"\bpending\b"))
    expect(tools.first.locator(_METRIC)).to_have_text("running…")
    _live_frame(page, _returned("generate_image", "c1", "Generated image."))
    expect(tools).to_have_count(1)
    expect(tools.first).not_to_have_class(re.compile(r"\bpending\b"))
    expect(tools.first.locator(_METRIC)).to_have_text("16 chars")
    expect(tools.first.locator("> .fold-body")).to_contain_text("output")  # the result's own foldable


@pytest.mark.parametrize("request_first", [True, False], ids=["request-first", "announcement-first"])
def test_a_two_round_tool_turn_puts_one_button_on_each_rounds_card(page, live_server, request_first):
    """The turn that loads a toolset and then calls its tool. Each round's request frame is scheduled from
    AIMU's event sink while the announcement comes down the stream, so either can arrive first; the
    card's `round` is what keeps the second round's button off the first round's card either way."""
    _open(page, live_server(seed=_request_seed()))
    _live_frame(page, _LIVE_CALL)
    _live_frame(page, _announced("load_tools", "c0"))
    _live_frame(page, _returned("load_tools", "c0", "Loaded 'image': generate_image."))
    second_request = {**_LIVE_CALL, "round": 1}
    if request_first:
        _live_frame(page, second_request)
        _live_frame(page, _announced("generate_image", "c1", 1))
    else:
        _live_frame(page, _announced("generate_image", "c1", 1))
        _live_frame(page, second_request)
    tools = page.locator("#log > .bubble.tool")
    expect(tools).to_have_count(2)
    # While the image is still generating, which is when two buttons used to sit on load_tools.
    expect(tools.nth(0).locator(".round-button")).to_have_count(1)
    expect(tools.nth(1).locator(".round-button")).to_have_count(1)
    expect(tools.nth(1).locator(".round-button")).to_have_attribute("data-round", "2")
    _live_frame(page, _returned("generate_image", "c1", "Generated image."))
    expect(tools).to_have_count(2)
    expect(tools.nth(0).locator(".round-button")).to_have_count(1)
    expect(tools.nth(1).locator(".round-button")).to_have_count(1)
    expect(page.locator("#log > .round-orphan")).to_have_count(0)


def test_a_call_still_running_when_its_turn_ends_says_it_has_no_result(page, live_server):
    """A stopped turn never sends the result, so the card must not keep claiming the call is running."""
    _open(page, live_server())
    _live_frame(page, _announced("generate_image", "c1"))
    _live_frame(page, {"type": "done"})
    tool = page.locator("#log > .bubble.tool")
    expect(tool).not_to_have_class(re.compile(r"\bpending\b"))
    expect(tool.locator(_METRIC)).to_have_text("no result")


def test_switching_into_a_running_call_shows_it_pending_and_its_result_fills_it(page, live_server):
    """A switch-in mid-call replays the call as the catch-up record holds it, pending, and the result that
    arrives live afterwards completes that card rather than adding one beside it."""
    _open(page, live_server())
    item = {"type": "tool", "name": "generate_image", "arguments": {}, "id": "c1", "round": 0, "pending": True}
    _live_frame(page, {"type": "history", "items": [{"type": "user", "text": "draw"}, item]})
    tools = page.locator("#log > .bubble.tool")
    expect(tools.first.locator(_METRIC)).to_have_text("running…")
    _live_frame(page, _returned("generate_image", "c1", "Generated image."))
    expect(tools).to_have_count(1)
    expect(tools.first.locator(_METRIC)).to_have_text("16 chars")


def test_switching_into_running_reasoning_continues_its_block(page, live_server):
    """A switch-in while the model is still reasoning re-opens that block, so the reasoning that arrives live
    afterwards joins it, and the block after the next tool call is a new one."""
    _open(page, live_server())
    reasoning = {"type": "thinking", "text": "first half, ", "open": True}
    _live_frame(page, {"type": "history", "items": [{"type": "user", "text": "ping"}, reasoning]})
    _live_frame(page, {"type": "thinking", "text": "second half"})
    blocks = page.locator("#log > .bubble.thinking")
    expect(blocks).to_have_count(1)
    expect(blocks.first).to_contain_text("first half, second half")
    _live_frame(page, _announced("clock", "c1"))
    _live_frame(page, {"type": "thinking", "text": "next round"})
    expect(blocks).to_have_count(2)


def test_reasoning_that_ended_before_a_switch_in_stays_closed(page, live_server):
    """A stored transcript can end in reasoning (a turn stopped there); a later turn's must not join it."""
    _open(page, live_server())
    _live_frame(page, {"type": "history", "items": [{"type": "thinking", "text": "stopped here"}]})
    _live_frame(page, {"type": "thinking", "text": "a new turn"})
    expect(page.locator("#log > .bubble.thinking")).to_have_count(2)


def _card_opened(card_id):
    return {"id": card_id, "role": "researcher", "task": "look it up", "status": "running"}


def _card_announced(card_id, call_id, round_index=0):
    entry = {
        "kind": "tool",
        "name": "search",
        "arguments": {},
        "call_id": call_id,
        "round": round_index,
        "pending": True,
    }
    return {"id": card_id, "append": entry}


def _card_returned(card_id, call_id, response):
    return {
        "id": card_id,
        "append": {"kind": "tool", "name": "search", "arguments": {}, "call_id": call_id, "response": response},
    }


def _card_request(card_id, round_index):
    entry = {
        "kind": "request",
        "round": round_index,
        "payload_ref": None,
        "payload_chars": 10,
        "message_count": 1,
        "tool_count": 1,
        "endpoint": "http://x",
        "model": "m",
        "stop_reason": "tool_use",
        "response_ref": None,
        "tool_call_count": 1,
        "error": None,
        "agent": "researcher",
    }
    return {"id": card_id, "append": entry}


def _card_tools(page, card_id):
    """The tool entries in a card, found by position: these tests open "r-1" before "r-2"."""
    card = page.locator("#log .bubble.subagent").nth({"r-1": 0, "r-2": 1}[card_id])
    return card.locator("> .fold-body > .bubble.tool")


def test_a_workers_call_shows_in_its_card_while_it_runs_and_its_result_fills_it(page, live_server):
    _open(page, live_server())
    _live_frame(page, {"type": "subagent", **_card_opened("r-1")})
    _live_frame(page, {"type": "subagent", **_card_announced("r-1", "c1")})
    tools = _card_tools(page, "r-1")
    expect(tools).to_have_count(1)
    expect(tools.first.locator(_METRIC)).to_have_text("running…")
    _live_frame(page, {"type": "subagent", **_card_returned("r-1", "c1", "three results")})
    expect(tools).to_have_count(1)
    expect(tools.first).not_to_have_class(re.compile(r"\bpending\b"))
    expect(tools.first.locator(_METRIC)).to_have_text("13 chars")


def test_a_workers_call_still_running_when_its_card_finishes_says_it_has_no_result(page, live_server):
    _open(page, live_server())
    _live_frame(page, {"type": "subagent", **_card_opened("r-1")})
    _live_frame(page, {"type": "subagent", **_card_announced("r-1", "c1")})
    _live_frame(page, {"type": "subagent", "id": "r-1", "status": "stopped"})
    expect(_card_tools(page, "r-1").first.locator(_METRIC)).to_have_text("no result")


def test_two_workers_with_the_same_call_id_each_fill_their_own_card(page, live_server):
    """Two workers' providers can mint the same id, so a pending call is found within its own card."""
    _open(page, live_server())
    for card_id in ("r-1", "r-2"):
        _live_frame(page, {"type": "subagent", **_card_opened(card_id)})
        _live_frame(page, {"type": "subagent", **_card_announced(card_id, "c1")})
    _live_frame(page, {"type": "subagent", **_card_returned("r-2", "c1", "second")})
    expect(_card_tools(page, "r-1").first.locator(_METRIC)).to_have_text("running…")
    expect(_card_tools(page, "r-2")).to_have_count(1)
    expect(_card_tools(page, "r-2").first.locator(_METRIC)).to_have_text("6 chars")


@pytest.mark.parametrize("request_first", [True, False], ids=["request-first", "announcement-first"])
def test_a_workers_two_tool_rounds_put_one_button_on_each_rounds_card(page, live_server, request_first):
    """Inside a card the same race as at the top level: a round's request entry comes from AIMU's event
    sink and the announcement from the worker's stream."""
    _open(page, live_server())
    _live_frame(page, {"type": "subagent", **_card_opened("r-1")})
    _live_frame(page, {"type": "subagent", **_card_request("r-1", 0)})
    _live_frame(page, {"type": "subagent", **_card_announced("r-1", "c0", 0)})
    _live_frame(page, {"type": "subagent", **_card_returned("r-1", "c0", "first")})
    second = [_card_request("r-1", 1), _card_announced("r-1", "c1", 1)]
    for frame in second if request_first else reversed(second):
        _live_frame(page, {"type": "subagent", **frame})
    tools = _card_tools(page, "r-1")
    expect(tools).to_have_count(2)
    expect(tools.nth(0).locator(".round-button")).to_have_count(1)
    expect(tools.nth(1).locator(".round-button")).to_have_count(1)
    expect(tools.nth(1).locator(".round-button")).to_have_attribute("data-round", "2")


def test_a_reloaded_card_whose_call_was_stored_ahead_of_its_request_keeps_each_button_on_its_round(page, live_server):
    """A stored card keeps a call where it was announced, which can be ahead of its own round's request
    entry; the entry's `round` keeps the earlier round's button where it belongs on reload too."""

    def call(call_id, round_index, response):
        entry = {"kind": "tool", "name": "search", "arguments": {}, "call_id": call_id, "round": round_index}
        return {"id": "r-1", "append": {**entry, "response": response}}

    entries = [
        _card_opened("r-1"),
        _card_request("r-1", 0),
        call("c0", 0, "first"),
        call("c1", 1, "second"),
        _card_request("r-1", 1),
        {"id": "r-1", "status": "done"},
    ]
    _open(page, live_server(seed=_request_seed(subagent=entries)))
    card = page.locator(".bubble.subagent")
    card.locator("> .fold-header").click()
    tools = card.locator("> .fold-body > .bubble.tool")
    expect(tools).to_have_count(2)
    expect(tools.nth(0).locator(".round-button")).to_have_count(1)
    expect(tools.nth(1).locator(".round-button")).to_have_count(1)


def test_a_card_after_a_round_that_asked_for_no_tools_does_not_take_its_button(page, live_server):
    """A round that only answered has no dispatch results, so a card that follows it is not its output."""
    _open(page, live_server(seed=_request_seed()))
    _live_frame(page, {"type": "token", "text": "Here is the answer."})
    _live_frame(page, {"type": "done"})
    _live_frame(page, {**_LIVE_CALL, "stop_reason": "stop", "tool_call_count": 0})
    _live_frame(page, {"type": "tool", "name": "unrelated", "arguments": {}, "response": "x"})
    expect(page.locator("#log > .bubble.tool").last.locator(".round-button")).to_have_count(0)
    expect(page.locator("#log > .bubble.assistant").last.locator(".round-button")).to_have_count(1)


def test_the_next_rounds_answer_does_not_take_the_previous_rounds_button(page, live_server):
    _open(page, live_server(seed=_request_seed()))
    _live_frame(page, _LIVE_CALL)
    _live_frame(page, {"type": "tool", "name": "clock", "arguments": {}, "response": "08:48"})
    _live_frame(page, {"type": "token", "text": "It's 8:48."})
    _live_frame(page, {"type": "done"})
    expect(page.locator("#log > .bubble.tool").last.locator(".round-button")).to_have_count(1)


def test_a_sub_agent_cards_tool_round_puts_its_button_on_the_tool_entry(page, live_server):
    """A card's entries are stored in arrival order, request before tool entry, so this holds on reload too."""
    entries = [
        {"id": "r-1", "role": "researcher", "task": "t", "status": "running"},
        {"id": "r-1", "append": {"kind": "reasoning", "text": "look it up"}},
        {
            "id": "r-1",
            "append": {
                "kind": "request",
                "round": 0,
                "payload_ref": None,
                "payload_chars": 10,
                "message_count": 1,
                "tool_count": 1,
                "endpoint": "http://x",
                "stop_reason": "tool_use",
                "tool_call_count": 1,
                "error": None,
                "agent": "researcher",
            },
        },
        {"id": "r-1", "append": {"kind": "tool", "name": "web_search", "arguments": {"q": "x"}, "response": "ok"}},
        {"id": "r-1", "status": "done"},
    ]
    _open(page, live_server(seed=_request_seed(subagent=entries)))
    card = page.locator(".bubble.subagent")
    card.locator("> .fold-header").click()
    expect(card.locator("> .fold-body > .bubble.tool .round-button")).to_have_count(1)
    expect(card.locator(".round-orphan")).to_have_count(0)


def test_a_two_round_turn_puts_each_button_on_its_own_output(page, live_server):
    _open(page, live_server(seed=_request_seed(messages=_TOOL_TURN, rounds=[{}, {}])))
    first = page.locator("#log > .bubble.tool .round-button")
    second = page.locator("#log > .bubble.assistant .round-button")
    expect(first).to_have_count(1)
    expect(first).to_have_attribute("data-round", "1")
    expect(second).to_have_count(1)
    expect(second).to_have_attribute("data-round", "2")
    expect(page.locator("#log .round-button")).to_have_count(2)
    expect(page.locator("#log .bubble.request")).to_have_count(0)
    expect(page.locator("#log .ending")).to_have_count(0)


# Two rounds in a row that each only called a tool, with no reasoning or text between the cards: the shape
# a scheduled task's turn often takes.
_TWO_TOOL_ROUNDS = [
    {"role": "user", "content": "back it up"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"type": "function", "function": {"name": "load_tools", "arguments": {}}, "id": "1"}],
    },
    {"role": "tool", "name": "load_tools", "content": "loaded", "tool_call_id": "1"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"type": "function", "function": {"name": "backup", "arguments": {}}, "id": "2"}],
    },
    {"role": "tool", "name": "backup", "content": "done", "tool_call_id": "2"},
    {"role": "assistant", "content": "Backed up."},
]


def test_consecutive_tool_only_rounds_each_keep_their_own_button_on_reload(page, live_server):
    """On reload a round's tool card lands before its record, so the next round's card, landing straight
    after it, looks exactly like a second call of the same round. Its round number is what tells them
    apart; without it the first round's button moved onto the second card, which then held two."""
    rounds = [{"tool_call_count": 1}, {"tool_call_count": 1}, {"tool_call_count": 0}]
    _open(page, live_server(seed=_request_seed(messages=_TWO_TOOL_ROUNDS, rounds=rounds)))
    tools = page.locator("#log > .bubble.tool")
    expect(tools).to_have_count(2)
    expect(tools.nth(0).locator(".round-button")).to_have_count(1)
    expect(tools.nth(0).locator(".round-button")).to_have_attribute("data-round", "1")
    expect(tools.nth(1).locator(".round-button")).to_have_count(1)
    expect(tools.nth(1).locator(".round-button")).to_have_attribute("data-round", "2")


def test_a_round_buttons_title_names_its_turn_and_round(page, live_server):
    _open(page, live_server(seed=_request_seed(messages=_TOOL_TURN, rounds=[{}, {}])))
    tool = page.locator("#log > .bubble.tool")
    answer = page.locator("#log > .bubble.assistant")
    tool.hover()
    tool.locator(".round-button").hover()
    expect(tool.locator(".round-button")).to_have_attribute("title", "turn 1, round 1")
    expect(tool.locator(".round-button")).to_have_attribute("aria-label", "turn 1, round 1")
    answer.hover()
    answer.locator(".round-button").hover()
    expect(answer.locator(".round-button")).to_have_attribute("title", "turn 1, round 2")


def _opacity(locator):
    return float(locator.evaluate("e => getComputedStyle(e).opacity"))


def test_turn_badge_round_button_and_tool_metric_reveal_on_hover(page, live_server):
    _open(page, live_server(seed=_request_seed(messages=_TOOL_TURN, rounds=[{}, {}])))
    page.mouse.move(0, 0)
    user = page.locator("#log > .bubble.user")
    tool = page.locator("#log > .bubble.tool")
    answer = page.locator("#log > .bubble.assistant")
    quiet = {
        "badge": user.locator(".turn-badge"),
        "tool button": tool.locator(".round-button"),
        "answer button": answer.locator(".round-button"),
        "metric": tool.locator(_METRIC),
    }
    page.wait_for_timeout(300)
    for name, target in quiet.items():
        assert _opacity(target) == 0, name
    for card, names in ((user, ["badge"]), (tool, ["tool button", "metric"]), (answer, ["answer button"])):
        card.hover()
        page.wait_for_timeout(300)
        for name in names:
            assert _opacity(quiet[name]) == 1, name
        page.mouse.move(0, 0)
        page.wait_for_timeout(300)


def test_a_warn_round_button_stays_visible_without_hover(page, live_server):
    ending = {"ended_by": "wrap_up", "round": 1, "max_iterations": 10}
    _open(page, live_server(seed=_request_seed(messages=_TOOL_TURN, rounds=[{}, {}], ending=ending)))
    page.mouse.move(0, 0)
    page.wait_for_timeout(300)
    assert _opacity(page.locator("#log > .bubble.assistant .round-button")) == 1
    assert _opacity(page.locator("#log > .bubble.tool .round-button")) == 0


def _right(locator):
    box = locator.bounding_box()
    return box["x"] + box["width"]


def test_the_right_edge_reads_info_buttons_timestamp_in_one_column(page, live_server):
    stamped = [{**message, "timestamp": "2026-08-10T00:00:00"} for message in _TOOL_TURN]
    _open(page, live_server(seed=_request_seed(messages=stamped, rounds=[{}, {}])))
    tool = page.locator("#log > .bubble.tool")
    answer = page.locator("#log > .bubble.assistant")
    tool_ts = tool.locator(".fold-ts")
    answer_ts = answer.locator(".bubble-ts")
    assert abs(_right(tool_ts) - _right(answer_ts)) <= 2
    assert _right(tool.locator(".round-button")) <= tool_ts.bounding_box()["x"] + 0.5
    assert _right(answer.locator(".round-button")) <= answer_ts.bounding_box()["x"] + 0.5
    # The character count shows only on hover, which also raises the toolbar, so it is read hovered: the
    # header makes room then, or the count would always sit under the toolbar that came up with it.
    tool.hover()
    assert _right(tool.locator(_METRIC)) <= tool.locator(".round-button").bounding_box()["x"] + 0.5
    # Last in the cluster: flush with the inside of the toolbar's chip, past its padding and border.
    meta = answer.locator(".bubble-meta")
    inner_right = meta.evaluate(
        "(el) => { const s = getComputedStyle(el); return el.getBoundingClientRect().right"
        " - parseFloat(s.paddingRight) - parseFloat(s.borderRightWidth); }"
    )
    assert abs(inner_right - _right(answer_ts)) <= 2


def test_the_panel_opens_selects_swaps_and_closes(page, live_server):
    _open(page, live_server(seed=_request_seed(messages=_TOOL_TURN, rounds=[{}, {}])))
    tool_card = page.locator("#log > .bubble.tool")
    answer = page.locator("#log > .bubble.assistant")
    panel = page.locator("#round-panel")
    expect(panel).to_be_hidden()
    expect(page.locator("body")).not_to_have_class(re.compile("round-panel-open"))

    _open_round(page, 0)
    expect(tool_card).to_have_class(re.compile(r"\bround-selected\b"))
    expect(page.locator("body")).to_have_class(re.compile("round-panel-open"))
    expect(panel.locator(".round-panel-title")).to_have_text("Turn 1 · round 1")

    _open_round(page, 1)  # the other round's button swaps the contents
    expect(panel.locator(".round-panel-title")).to_have_text("Turn 1 · round 2")
    expect(answer).to_have_class(re.compile(r"\bround-selected\b"))
    expect(tool_card).not_to_have_class(re.compile(r"\bround-selected\b"))
    expect(page.locator("#log .round-selected")).to_have_count(1)

    _reveal(page.locator("#log button.round-button").nth(1)).click()  # the same button again closes it
    expect(panel).to_be_hidden()
    expect(answer).not_to_have_class(re.compile(r"\bround-selected\b"))
    expect(page.locator("body")).not_to_have_class(re.compile("round-panel-open"))

    _open_round(page, 0)
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(page.locator("#log .round-selected")).to_have_count(0)

    _open_round(page, 0)
    page.locator("#round-panel .round-panel-close").click()
    expect(panel).to_be_hidden()
    expect(page.locator("#log .round-selected")).to_have_count(0)
    expect(page.locator("#log button.round-button").first).to_have_attribute("aria-expanded", "false")


def test_a_long_string_is_clamped_until_show_all(page, live_server):
    body = {"messages": [{"role": "user", "content": "x" * 10_000}]}
    _open(page, live_server(seed=_request_seed(body)))
    panel = _open_round(page)
    _open_first_message(panel)
    content = panel.locator(".json-string", has_text="xxxx")
    assert len(content.inner_text()) == 4000
    expect(panel.locator(".json-more")).to_have_text("show all (10000 chars)")
    panel.locator(".json-more").click()
    expect(panel.locator(".json-more")).to_have_count(0)
    assert len(content.inner_text()) == 10_000


def test_a_long_image_data_string_shows_as_image_data(page, live_server):
    data = "data:image/png;base64," + "A" * 4978
    body = {"messages": [{"role": "user", "content": data}]}
    _open(page, live_server(seed=_request_seed(body)))
    panel = _open_round(page)
    _open_first_message(panel)
    expect(panel.locator(".json-image")).to_contain_text("image data")
    expect(panel.locator(".json-more")).to_have_text("show all (5000 chars)")


def test_a_request_over_the_ceiling_is_download_only(page, live_server):
    requested = []
    page.on("request", lambda request: requested.append(request.url))
    _open(page, live_server(seed=_request_seed(call={"payload_chars": 3_000_000})))
    panel = _open_round(page)
    expect(panel.locator(".round-request .request-empty")).to_contain_text("too large to show here")
    expect(panel.locator(".request-download")).to_have_count(1)
    assert not any("/payloads/" in url for url in requested)


def test_a_request_with_no_payload_says_not_captured(page, live_server):
    _open(page, live_server(seed=_request_seed(saved=False)))
    panel = _open_round(page)
    expect(panel.locator(".round-request .request-empty")).to_have_text("not captured")
    expect(panel.locator(".request-download")).to_have_count(0)


def test_a_round_shows_its_request_and_its_response(page, live_server):
    """A round is one request and the one response it got; both belong in the same panel."""
    response = {
        "text": "done",
        "thinking": "I should look it up first",
        "tool_calls": [{"name": "lookup", "arguments": {"q": "aimu"}, "id": "x"}],
    }
    _open(page, live_server(seed=_request_seed(response=response)))
    panel = _open_round(page)

    request = panel.locator(".round-request")
    expect(request.locator(".round-section-title")).to_have_text("Request")
    expect(request.locator(".request-download")).to_have_attribute("href", re.compile(r"-request\.json$"))
    expect(request.locator(".json-node", has_text="messages")).to_have_count(1)

    reply = panel.locator(".round-response")
    expect(reply.locator(".round-section-title")).to_have_text("Response")
    expect(reply.locator(".response-download")).to_have_attribute("href", re.compile(r"-response\.json$"))
    expect(reply.locator(".response-thinking")).to_contain_text("I should look it up first")
    expect(reply.locator(".response-tool .response-tool-name")).to_have_text("lookup")
    expect(reply.locator(".response-tool .json-string")).to_have_text("aimu")
    expect(reply.locator(".response-text")).to_have_text("done")


def test_a_round_with_no_recorded_response_says_so(page, live_server):
    _open(page, live_server(seed=_request_seed()))
    panel = _open_round(page)
    expect(panel.locator(".round-response .request-empty")).to_have_text("not captured")
    expect(panel.locator(".round-response .response-download")).to_have_count(0)


def test_a_request_with_no_endpoint_names_its_nearest_equivalent(page, live_server):
    _open(page, live_server(seed=_request_seed(call={"endpoint": None})))
    panel = _open_round(page)
    expect(panel.locator(".request-note")).to_contain_text("nearest equivalent: no wire request")


def test_an_answered_ending_is_shown_in_the_panel_and_does_not_tint(page, live_server):
    _open(page, live_server(seed=_request_seed()))
    button = page.locator("#log button.round-button")
    expect(button).not_to_have_class(re.compile(r"\bwarn\b"))
    panel = _open_round(page)
    expect(panel.locator(".round-ending")).to_have_text("ended: answered at round 1 of 10")


def test_an_error_ending_is_worded_like_the_terminal_and_tints_the_button(page, live_server):
    ending = {"ended_by": "error", "error": "boom", "round": 0, "max_iterations": None}
    _open(page, live_server(seed=_request_seed(ending=ending)))
    expect(page.locator("#log button.round-button")).to_have_class(re.compile(r"\bwarn\b"))
    panel = _open_round(page)
    expect(panel.locator(".round-ending")).to_have_text("ended: error (boom) at round 1")
    expect(page.locator("#log .ending")).to_have_count(0)


def test_a_reply_cut_off_at_the_output_limit_says_so_and_tints_the_button(page, live_server):
    ending = {"ended_by": "answered", "round": 0, "max_iterations": 10, "truncated": True}
    _open(page, live_server(seed=_request_seed(ending=ending)))
    expect(page.locator("#log button.round-button")).to_have_class(re.compile(r"\bwarn\b"))
    panel = _open_round(page)
    expect(panel.locator(".round-ending")).to_have_text(
        "ended: answered at round 1 of 10; the reply was cut off at the output limit"
    )


def test_a_wrap_up_ending_reads_as_the_tool_use_limit_and_tints_the_last_round(page, live_server):
    ending = {"ended_by": "wrap_up", "round": 1, "max_iterations": 10}
    _open(page, live_server(seed=_request_seed(messages=_TOOL_TURN, rounds=[{}, {}], ending=ending)))
    buttons = page.locator("#log button.round-button")
    expect(buttons.nth(0)).not_to_have_class(re.compile(r"\bwarn\b"))
    expect(buttons.nth(1)).to_have_class(re.compile(r"\bwarn\b"))
    panel = _open_round(page, 1)
    expect(panel.locator(".round-ending")).to_have_text(
        "ended: tool-use limit of 10 rounds reached; answered on a forced wrap-up call"
    )
    _open_round(page, 0)
    expect(panel.locator(".round-ending")).to_have_count(0)  # only the last round carries the ending


def test_an_ending_with_no_known_cause_or_error_name_reads_plainly(page, live_server):
    ending = {"ended_by": None, "round": 1, "max_iterations": 10}
    _open(page, live_server(seed=_request_seed(ending=ending)))
    panel = _open_round(page)
    expect(panel.locator(".round-ending")).to_have_text("ended at round 2 of 10")


def test_a_round_with_no_output_gets_an_orphan_button(page, live_server):
    seed = _request_seed(messages=[{"role": "user", "content": "go"}])
    _open(page, live_server(seed=seed))
    orphan = page.locator("#log > .round-orphan")
    expect(orphan).to_have_count(1)
    expect(orphan.locator("button.round-button")).to_have_count(1)
    expect(page.locator("#log .bubble.user .round-button")).to_have_count(0)
    panel = _open_round(page)
    expect(panel.locator(".round-panel-title")).to_have_text("Turn 1 · round 1")


def test_a_narrow_viewport_overlays_the_panel_instead_of_narrowing_the_log(page, live_server):
    page.set_viewport_size({"width": 700, "height": 900})
    _open(page, live_server(seed=_request_seed()))
    before = page.locator("#log").bounding_box()["width"]
    _open_round(page)
    assert page.locator("#log").bounding_box()["width"] == before


def test_a_wide_viewport_narrows_the_log_for_the_panel(page, live_server):
    page.set_viewport_size({"width": 1400, "height": 900})
    _open(page, live_server(seed=_request_seed()))
    before = page.locator("#log").bounding_box()["width"]
    _open_round(page)
    assert page.locator("#log").bounding_box()["width"] < before


def test_a_subagent_card_carries_its_round_button_and_ending_inside_its_body(page, live_server):
    entries = [
        {"id": "r-1", "role": "researcher", "task": "compare pricing", "status": "running"},
        {
            "id": "r-1",
            "append": {
                "kind": "request",
                "round": 0,
                "payload_ref": None,
                "payload_chars": 100,
                "message_count": 3,
                "tool_count": 0,
                "endpoint": "http://x",
                "stop_reason": "stop",
                "error": None,
                "agent": "researcher",
            },
        },
        {"id": "r-1", "status": "done"},
        {"id": "r-1", "append": {"kind": "ending", "ended_by": "wrap_up", "round": 0, "max_iterations": 5}},
    ]
    _open(page, live_server(seed=_request_seed(subagent=entries)))
    card = page.locator(".bubble.subagent")
    card.locator("> .fold-header").click()
    expect(card.locator(".bubble.request")).to_have_count(0)
    expect(card.locator(".ending")).to_have_count(0)
    button = card.locator("button.round-button")
    expect(button).to_have_count(1)
    expect(button).to_have_class(re.compile(r"\bwarn\b"))  # the ending arrived after the card's status
    button.click()
    panel = page.locator("#round-panel")
    expect(panel).to_be_visible()
    expect(panel.locator(".round-summary")).to_contain_text("3 messages")
    expect(panel.locator(".round-panel-agent")).to_have_text("researcher")
    expect(panel.locator(".round-ending")).to_contain_text("tool-use limit of 5 rounds reached")


def test_a_live_turn_draws_a_round_button_and_numbers_the_user_bubble(page, live_server):
    _open(page, live_server(emit_request=True))
    page.fill("#msg", "hello")
    page.click("#send")
    expect(page.locator("#log button.round-button")).to_have_count(1, timeout=10_000)
    expect(page.locator("#log .bubble.request")).to_have_count(0)
    expect(page.locator("#log .ending")).to_have_count(0)
    expect(page.locator(".bubble.user .turn-badge").first).to_have_text("turn 1")
    expect(page.locator(".bubble.user", has_text="hello")).to_be_visible()
    expect(page.locator(".bubble", has_text=REPLY)).to_be_visible(timeout=10_000)
    expect(page.locator("#log .bubble.assistant .round-button")).to_have_count(1)
    _open_round(page)
    expect(page.locator("#round-panel .round-summary")).to_be_visible()


def test_a_round_button_looks_past_a_mid_turn_message_to_the_output_above_it(page, live_server):
    """Live, a message typed into the running turn is drawn at once (marked `sent-mid-turn`, the server's
    `mid-turn` mark comes later) and can sit between a round's output and its request."""
    _open(page, live_server(seed=_request_seed()))
    page.evaluate(
        """() => {
          const typed = addBubble("user", "typed mid-turn", new Date());
          typed.classList.add("sent-mid-turn");
          notice("a notice");
          renderRequest({ round: 1, run_id: "entry-1", agent: "assistant", payload_chars: 1, message_count: 1 });
        }"""
    )
    expect(page.locator("#log .round-orphan")).to_have_count(0)
    expect(page.locator("#log > .bubble.assistant .round-button")).to_have_count(2)


@pytest.mark.parametrize("with_image", [False, True])
def test_a_reloaded_image_does_not_take_a_rounds_button_from_its_tool_row(page, live_server, with_image):
    """Live, a generated image arrives between a round's request and its tool row, and on reload after
    both. The image bubble is looked past either way, so the button sits on the tool row with or without
    the image in the turn."""
    name = hashlib.sha256(_solid_png(40, 40)).hexdigest() + ".png"
    call = {
        "id": "1",
        "type": "function",
        "function": {"name": "generate_image", "arguments": json.dumps({"prompt": "a cat"})},
    }
    messages = [
        {"role": "user", "content": "draw a cat"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "1", "name": "generate_image", "content": "Generated image."},
        {"role": "assistant", "content": "Here it is."},
    ]
    record = {"url": f"/images/{name}", "filename": "cat.png", "mime": "image/png", "after": 1}
    # The count is what lets a dispatch result adopt the round's button, so it is what the image must not do.
    base = _request_seed(messages=messages, call={"tool_call_count": 1}, artifacts=[record] if with_image else None)

    def seed(config):
        config.images_path.mkdir(parents=True, exist_ok=True)
        (config.images_path / name).write_bytes(_solid_png(40, 40))
        base(config)

    _open(page, live_server(delay=0.0, seed=seed))
    expect(page.locator("#log > .bubble.image")).to_have_count(1 if with_image else 0)
    expect(page.locator("#log > .bubble.image .round-button")).to_have_count(0)
    expect(page.locator("#log .round-button")).to_have_count(1)
    expect(page.locator("#log > .bubble.tool > .fold-meta > .round-button")).to_have_count(1)


def test_a_turn_opening_user_bubble_still_orphans_a_round(page, live_server):
    _open(page, live_server(seed=_request_seed()))
    page.evaluate(
        """() => {
          addBubble("user", "a fresh turn", new Date());
          renderRequest({ round: 0, run_id: "entry-2", agent: "assistant", payload_chars: 1, message_count: 1 });
        }"""
    )
    expect(page.locator("#log > .round-orphan")).to_have_count(1)


def test_the_panel_scrolls_on_its_own_and_returns_focus_when_closed(page, live_server):
    page.set_viewport_size({"width": 1400, "height": 600})
    body = {"messages": [{"role": "user", "content": f"message {n}"} for n in range(60)]}
    _open(page, live_server(seed=_request_seed(body)))
    panel = _open_round(page)
    messages = panel.locator(".json-node", has_text="messages").first
    messages.locator("> summary").click()
    expect(panel.locator(".json-node")).to_have_count(61)
    for node in panel.locator(".json-node").all()[1:]:
        node.locator("> summary").click()
    sizes = page.evaluate(
        """() => {
          const panel = document.getElementById("round-panel");
          const root = document.documentElement;
          return { own: panel.scrollHeight - panel.clientHeight, page: root.scrollHeight - root.clientHeight,
                   scrolled: window.scrollY };
        }"""
    )
    assert sizes["own"] > 0  # the panel scrolls itself
    assert sizes["page"] <= 0 and sizes["scrolled"] == 0  # and the page does not

    page.keyboard.press("Escape")
    expect(page.locator("#log button.round-button")).to_be_focused()
    _open_round(page)
    page.locator("#round-panel .round-panel-close").click()
    expect(page.locator("#log button.round-button")).to_be_focused()


def test_an_approval_prompt_for_another_conversation_is_dropped(page, live_server):
    """The page-side half of the switched-away denial, driven by injecting the frame.

    The server asks whether the turn is still on screen last thing before sending this
    (`HumanGate.approve`, under the lock that orders a round's concurrently dispatched gated calls),
    so in a live run the prompt below never leaves the server. This covers what the page does with one
    that raced even that check: asking the reader in front of conversation B to allow a call belonging
    to conversation A's turn is a question they cannot answer, and an Allow would run it unwatched.
    """
    _open(page, live_server(delay=0.0))
    active = page.evaluate("() => (lastConversations.find((c) => c.active) || {}).id")
    assert active  # the sidebar has landed, so the page has something to compare against

    def render(**frame):
        page.evaluate("(f) => renderApproval(f)", frame)

    render(name="run_command", arguments={"command": "ls"}, conversation_id="another-conversation")
    expect(page.locator(".bubble.approval")).to_have_count(0)

    render(name="run_command", arguments={"command": "ls"}, conversation_id=active)
    expect(page.locator(".bubble.approval")).to_have_count(1)


def test_a_plan_review_for_another_conversation_is_dropped(page, live_server):
    """The plan review's half of the same rule the approval prompt follows: a question about one
    turn must not be put to the reader of another. The server refuses to ask at all
    (`HumanGate.decide`); this is the page's backstop for one that raced that check."""
    _open(page, live_server(delay=0.0))
    active = page.evaluate("() => (lastConversations.find((c) => c.active) || {}).id")

    def render(**frame):
        page.evaluate("(f) => renderPlanReview(f)", frame)

    render(plan="step 1", critique=None, conversation_id="another-conversation")
    expect(page.locator(".bubble.approval")).to_have_count(0)

    render(plan="step 1", critique=None, conversation_id=active)
    expect(page.locator(".bubble.approval")).to_have_count(1)


def test_a_retired_prompt_keeps_its_card_and_loses_its_buttons(page, live_server):
    """A question can stop waiting without this page having answered it: a typed "y" resolves it
    without touching the buttons, and a /stop cancels the turn it belonged to. The controls have to
    go dead either way, because a click after that sends a reply nothing is waiting for and the
    serve loop can only read it as an ordinary message, turning "y" into a turn saying "y". The card
    itself stays: it is the record of what was asked."""
    _open(page, live_server(delay=0.0))
    active = page.evaluate("() => (lastConversations.find((c) => c.active) || {}).id")

    def frame(**payload):
        page.evaluate("(f) => handleFrame({ data: JSON.stringify(f) })", payload)

    frame(type="approval", id=1, name="run_command", arguments={"command": "ls"}, conversation_id=active)
    card = page.locator(".bubble.approval")
    expect(card.locator("button").first).to_be_enabled()

    frame(type="prompt_retired", id=1)
    expect(card).to_have_count(1)
    expect(card.locator("button").first).to_be_disabled()
    expect(card.locator("button").last).to_be_disabled()


def test_two_approvals_are_both_live_and_answered_independently(page, live_server):
    """Several gated calls can wait at once, and a prompt the user has not reached must not hide or block
    the ones after it: each card is live, a click answers its own call by id, and closing one leaves the
    other's buttons alone."""
    _open(page, live_server(delay=0.0))
    active = page.evaluate("() => (lastConversations.find((c) => c.active) || {}).id")
    page.evaluate(
        "() => { window.__sent = []; const send = ws.send.bind(ws); ws.send = (d) => { window.__sent.push(d); send(d); }; }"
    )

    def frame(**payload):
        page.evaluate("(f) => handleFrame({ data: JSON.stringify(f) })", payload)

    frame(type="approval", id=1, name="run_command", arguments={"command": "one"}, conversation_id=active)
    frame(type="approval", id=2, name="run_command", arguments={"command": "two"}, conversation_id=active)
    cards = page.locator(".bubble.approval")
    expect(cards).to_have_count(2)
    first, second = cards.nth(0), cards.nth(1)
    expect(first.locator("button").first).to_be_enabled()
    expect(second.locator("button").first).to_be_enabled()

    second.locator("button", has_text="Allow").click()
    sent = page.evaluate("() => window.__sent.map((d) => JSON.parse(d))")
    assert sent[-1] == {"type": "approval_reply", "id": 2, "allow": True}
    expect(second.locator("button").first).to_be_disabled()
    expect(first.locator("button").first).to_be_enabled()

    frame(type="prompt_retired", id=1)
    expect(cards).to_have_count(2)
    expect(first.locator("button").first).to_be_disabled()
    expect(first.locator("button").last).to_be_disabled()


# --- attached documents ------------------------------------------------------------------------------


def _record_sent(page) -> None:
    page.evaluate(
        "() => { window.__sent = []; const send = ws.send.bind(ws); ws.send = (d) => { window.__sent.push(d); send(d); }; }"
    )


def test_staging_a_document_shows_a_named_chip_and_sends_it(page, live_server):
    _open(page, live_server(delay=0.0))
    _record_sent(page)

    page.set_input_files("#image-input", files=[{"name": "notes.md", "mimeType": "", "buffer": b"# Notes"}])
    expect(page.locator("#attach-previews .document-chip", has_text="notes.md")).to_be_visible()
    page.locator("#msg").fill("summarize")
    page.locator("#msg").press("Enter")

    expect(page.locator(".bubble.document", has_text="notes.md")).to_be_visible()
    frames = [json.loads(d) for d in page.evaluate("() => window.__sent") if d.startswith("{")]
    (sent,) = [f for f in frames if f.get("type") == "input"]
    assert sent["text"] == "summarize"
    assert [d["name"] for d in sent["documents"]] == ["notes.md"]
    assert sent["documents"][0]["dataUrl"].startswith("data:")
    expect(page.locator("#attach-previews .document-chip")).to_have_count(0)


def test_attachments_over_ten_megabytes_are_refused_before_staging(page, live_server):
    _open(page, live_server(delay=0.0))

    page.set_input_files(
        "#image-input", files=[{"name": "big.pdf", "mimeType": "application/pdf", "buffer": b"0" * (11 * 1024 * 1024)}]
    )

    expect(page.locator(".bubble.notice", has_text="big.pdf")).to_be_visible()
    expect(page.locator("#attach-previews .document-chip")).to_have_count(0)


def test_an_unlisted_file_type_is_refused_with_a_notice(page, live_server):
    _open(page, live_server(delay=0.0))

    page.set_input_files("#image-input", files=[{"name": "page.html", "mimeType": "text/html", "buffer": b"<p>"}])

    expect(page.locator(".bubble.notice", has_text="page.html")).to_be_visible()
    expect(page.locator("#attach-previews .chip")).to_have_count(0)


def test_a_replayed_document_item_draws_a_linked_chip(page, live_server):
    _open(page, live_server(delay=0.0))
    url = "/attachments/" + "e" * 64 + ".pdf"

    page.evaluate(
        "(items) => handleFrame({ data: JSON.stringify({ type: 'history', items }) })",
        [{"type": "document", "name": 'r "1".pdf', "url": url, "from": "user", "message_index": 1, "turn": 1}],
    )

    link = page.locator(".bubble.document a.document-name")
    expect(link).to_have_text('📄 r "1".pdf')
    assert link.get_attribute("href") == url


def test_a_replayed_message_with_text_and_a_document_gets_one_set_of_turn_controls(page, live_server):
    _open(page, live_server(delay=0.0))
    url = "/attachments/" + "e" * 64 + ".pdf"

    page.evaluate(
        "(items) => handleFrame({ data: JSON.stringify({ type: 'history', items }) })",
        [
            {"type": "user", "text": "summarize", "message_index": 1, "turn": 1},
            {"type": "document", "name": "r.pdf", "url": url, "from": "user", "message_index": 1, "turn": 1},
        ],
    )

    expect(page.locator(".bubble.document")).to_have_count(1)
    expect(page.locator(".bubble-retry")).to_have_count(1)


def test_a_replayed_document_chip_says_it_was_cut_or_unreadable(page, live_server):
    _open(page, live_server(delay=0.0))
    url = "/attachments/" + "e" * 64 + ".pdf"

    page.evaluate(
        "(items) => handleFrame({ data: JSON.stringify({ type: 'history', items }) })",
        [
            {
                "type": "document",
                "name": "long.pdf",
                "url": url,
                "truncated": True,
                "unreadable": None,
                "from": "user",
                "message_index": 1,
                "turn": 1,
            },
            {
                "type": "document",
                "name": "scan.pdf",
                "url": url,
                "truncated": False,
                "unreadable": "no text layer",
                "from": "user",
                "message_index": 3,
                "turn": 2,
            },
        ],
    )

    expect(page.locator(".bubble.document", has_text="long.pdf")).to_contain_text("cut short")
    expect(page.locator(".bubble.document", has_text="scan.pdf")).to_contain_text("could not be read")


def test_a_notice_frame_draws_a_notice_not_a_proactive_message(page, live_server):
    _open(page, live_server(delay=0.0))

    page.evaluate("() => handleFrame({ data: JSON.stringify({ type: 'notice', text: 'long.txt was cut' }) })")

    expect(page.locator(".bubble.notice", has_text="long.txt was cut")).to_be_visible()


# --- signing in to an MCP server from a browser on another machine ------------------------------------


def test_a_pasted_callback_finishes_a_sign_in_posted_at_startup(page, monkeypatch, tmp_path):
    """The whole path, against FastMCP's own callback listener, on a page already usable while it waits."""
    from fastmcp.client.auth.oauth import OAuth

    from kokua.mcp.auth import OAuthSettings, build_chat_oauth

    class _FakeMCPClient:
        async def as_tools(self) -> list:
            return []

    async def no_browser(self, authorization_url: str) -> None: ...

    codes = []

    async def connect(url, *, bearer_token=None, auth_mode=None, notify, retire_alert, oauth):
        settings = OAuthSettings(tmp_path / "oauth", callback_host="127.0.0.1", callback_port=_free_port())
        provider = build_chat_oauth(url, notify=notify, retire_alert=retire_alert, oauth=settings)
        await provider.redirect_handler("https://auth.example/authorize?state=expected")
        codes.append(code_and_state(await provider.callback_handler()))
        return _FakeMCPClient(), "oauth"

    monkeypatch.setattr(OAuth, "redirect_handler", no_browser)
    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", connect)
    agents = example_agents()
    config = AssistantConfig(
        agents=agents,
        entry_agent="assistant",
        default_confirm=shipped_default_confirm(agents),
        mcp_servers=[MCPServerConfig(url="http://mcp.invalid", name="remote")],
    )
    started: list[tuple] = []
    try:
        page.goto(_serve(build_app(config, client_factory=lambda _: _SlowClient(0.0)), _free_port(), started))
        card = page.locator("#alerts .alert-card")
        expect(card.locator(".alert-link")).to_be_visible()
        page.wait_for_selector("body:not(.booting)")
        field = card.locator(".alert-paste input")
        expect(field).to_be_hidden()  # opened at a loopback address, so the redirect probably works
        card.locator("summary").click()

        field.fill("http://localhost:1/callback?code=c&state=stale")
        card.locator(".alert-paste button").click()
        expect(card.locator(".alert-paste-status")).to_contain_text("No sign-in is waiting")
        page.evaluate("raiseAlert({text: 'another card'})")
        expect(field).to_have_value("http://localhost:1/callback?code=c&state=stale")  # survives the redraw

        field.fill("http://localhost:1/callback?code=c&state=expected")
        card.locator(".alert-paste button").click()
        expect(page.locator(".alert-paste")).to_have_count(0)
        expect(page.locator("#alerts")).to_contain_text("Signed in. The MCP server 'remote' is connected.")
        assert codes == [("c", "expected")]
    finally:
        _stop(started)


def test_the_page_answers_while_a_server_never_connects(page, monkeypatch):
    async def connect(url, **_):
        await asyncio.Event().wait()

    monkeypatch.setattr("kokua.mcp.servers.connect_mcp", connect)
    agents = example_agents()
    config = AssistantConfig(
        agents=agents,
        entry_agent="assistant",
        default_confirm=shipped_default_confirm(agents),
        mcp_servers=[MCPServerConfig(url="http://mcp.invalid", name="remote")],
    )
    started: list[tuple] = []
    try:
        _open(page, _serve(build_app(config, client_factory=lambda _: _SlowClient(0.0)), _free_port(), started))
        page.fill("#msg", "ping")
        page.click("#send")
        expect(page.locator(".bubble.assistant")).to_be_visible()
    finally:
        _stop(started)


def test_the_paste_field_starts_open_when_the_page_is_not_at_a_loopback_address(page, live_server):
    url = live_server(delay=0.0)
    page.route(
        "http://kokua.test/**", lambda route: route.fulfill(response=route.fetch(url=url + route.request.url[17:]))
    )
    page.goto("http://kokua.test/")
    page.evaluate("raiseAlert({text: 'authorize', url: 'https://auth.example/x'})")
    expect(page.locator(".alert-paste input")).to_be_visible()
