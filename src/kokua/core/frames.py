"""Frames sent from synchronous code on any thread: an alert, a redrawn task list, a redrawn collection list.

A toolset building in a worker thread, or ``TaskService`` writing a task, cannot await ``ChannelUI``. Each
asks ``FrameSender`` instead, which schedules the send onto the event loop ``Assistant.start`` ran on. Also
here: what the collection list holds (:func:`collection_records`), since the redraw and a front end asking
for the list read the same records.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, Optional

from aimu.memory import DocumentStore

from kokua.config.schema import BUILTIN_COLLECTION
from kokua.registry.context import DOCUMENT_EXTENSIONS

if TYPE_CHECKING:
    from kokua.channels.ui import ChannelUI
    from kokua.config import AssistantConfig
    from kokua.registry.context import LiveState

logger = logging.getLogger(__name__)


def collection_records(config: AssistantConfig, state: LiveState) -> list[dict]:
    """Every document collection as fields, Kokua's own first, for a front end that renders its own rows.

    Answers "what can the assistant read?", so ``held`` and ``writable`` are the entry agent's actual reach
    (:func:`~kokua.core.agents.collections_held`), not what ``[[documents.collection]]`` declares. Walks every
    folder, so call it in a worker thread. ``error`` is ``"missing"`` or ``"unlistable"``, and the counts are
    None exactly when it is set.
    """
    # Imported here for the cycle `Assistant.create` documents.
    from kokua.core.agents import collections_held

    held = collections_held(config, state.registry, config.entry_agent)
    # Never built here: building a store creates its folder, turning a collection deleted since startup into an
    # empty one.
    shared = state.built_document_stores or {}
    folders = [(BUILTIN_COLLECTION, config.documents_path, "")]
    folders += [(entry.name, entry.path, entry.description or "") for entry in config.document_collections]
    return [
        {
            "name": name,
            "description": description,
            "path": str(path),
            "builtin": name == BUILTIN_COLLECTION,
            "held": name in held,
            "writable": held.get(name, False),
            **_folder_counts(path, shared.get(name), missing_is_empty=name == BUILTIN_COLLECTION),
        }
        for name, path, description in folders
    ]


def _folder_counts(path: Path, store: Optional[DocumentStore], *, missing_is_empty: bool) -> dict:
    """A collection folder's document and unreadable counts, or the reason there are none.

    Counted with ``DocumentStore.listing``, which opens no file; ``index_status`` would build the passage
    index and load the embedding model. So ``unreadable`` counts only files an earlier read found
    unreadable, which is why ``store`` is the shared one when a documents toolset has built it.
    ``missing_is_empty`` is for Kokua's own folder, which its first save creates.

    The folder is opened before the walk because ``os.walk`` skips a folder it cannot open without raising,
    and ``Path.is_dir`` answers False for one behind an unsearchable parent; either would count a locked
    folder as empty or missing. A locked *subfolder* is still skipped in silence, so a count can run low.
    """
    try:
        with os.scandir(path):
            pass
    except FileNotFoundError:
        if missing_is_empty:
            return {"documents": 0, "unreadable": 0, "error": None}
        return {"documents": None, "unreadable": None, "error": "missing"}
    except OSError:
        logger.warning("Could not open the document folder %s.", path, exc_info=True)
        return {"documents": None, "unreadable": None, "error": "unlistable"}
    try:
        listing = (store or DocumentStore(persist_path=str(path), extensions=DOCUMENT_EXTENSIONS)).listing()
    except OSError:
        logger.warning("Could not list the document folder %s.", path, exc_info=True)
        return {"documents": None, "unreadable": None, "error": "unlistable"}
    return {"documents": len(listing.paths), "unreadable": len(listing.unreadable), "error": None}


class FrameSender:
    """Schedules frames onto the assistant's event loop from any thread, and cancels the ones left at shutdown.

    Does nothing until :meth:`bind` gives it the loop. Dropping a frame before then is deliberate: every caller
    reports on serve-path work, so before it there is nobody to tell.
    """

    def __init__(self, ui: ChannelUI, config: AssistantConfig, state: Callable[[], Optional[LiveState]]):
        self._ui = ui
        self._config = config
        # A callable because `Assistant.create` builds the live state after this.
        self._state = state
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._tasks: set[asyncio.Task] = set()

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def alert_soon(self, text: str) -> None:
        """Raise ``text`` as an alert. For a deferred toolset building in a worker thread."""
        self._send_soon(lambda: self._ui.alert(text), f"alert: {text}")

    def tasks_changed(self) -> None:
        """Redraw the task list after a task write."""
        self._send_soon(self._push_tasks, "task list")

    def collections_changed(self) -> None:
        """Redraw the collection list after an add the model made mid-chat, outside the page's own controls."""
        self._send_soon(self._push_collections, "collection list")

    async def cancel(self) -> None:
        """Cancel frames still waiting to be sent: one must not outlive the channel it would write to."""
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _send_soon(self, send: Callable[[], Awaitable[None]], description: str) -> None:
        loop = self._loop
        if loop is None:
            return

        def schedule() -> None:
            task = loop.create_task(send())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        try:
            loop.call_soon_threadsafe(schedule)
        except RuntimeError:
            # The loop has closed (shutdown). Raising would replace the caller's own result (a toolset build's
            # error text for the model, say) with an error about a frame nobody can see.
            logger.debug("Dropping %s, the event loop is closed", description)

    async def _push_tasks(self) -> None:
        # Read when the frame is sent, so writes landing together each push the current list.
        try:
            items = self._state().tasks.list()
        except Exception:
            # An unreadable hand-edit raises; sending nothing leaves the last list on screen rather than one
            # that looks like every task was cancelled.
            logger.warning("Could not list tasks for the task list", exc_info=True)
            return
        await self._ui.push_tasks(items)

    async def _push_collections(self) -> None:
        try:
            items = await asyncio.to_thread(collection_records, self._config, self._state())
        except Exception:
            # Leaves the last list on screen, with its refresh button, rather than ending the frame task loudly.
            logger.warning("Could not list document collections for the collection list", exc_info=True)
            return
        await self._ui.push_collections(items)
